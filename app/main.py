"""Local intake extractor: one process, bound to 127.0.0.1 only.

Run:  python -m app.main
"""
from datetime import datetime

import uvicorn
from fastapi import Depends, FastAPI, File, HTTPException, Request, Response, UploadFile
from fastapi.middleware.trustedhost import TrustedHostMiddleware
from fastapi.responses import FileResponse
from pydantic import BaseModel
from starlette.concurrency import run_in_threadpool
from starlette.formparsers import MultiPartParser

from . import audit, auth, config, crypto, fda, inbox, llm, store, text_extract, validators
from .fields import DRUG_COLS, FIELDS, LISTS, PATIENT_COLS

# Starlette spools uploads over 1 MB to a temp file on disk; keep them in memory instead.
MultiPartParser.max_file_size = config.MAX_UPLOAD_BYTES + 1

app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
# Blocks DNS-rebinding: requests must address localhost directly.
app.add_middleware(TrustedHostMiddleware, allowed_hosts=["127.0.0.1", "localhost"])

STATIC = config.BASE_DIR / "app" / "static"
COOKIE = "intake_session"


@app.middleware("http")
async def security_headers(request: Request, call_next):
    # CSRF defense: state-changing requests must carry a custom header (not settable cross-site
    # without a CORS preflight, which we never approve).
    if request.method == "POST" and request.headers.get("x-intake") != "1":
        return Response("Missing X-Intake header", status_code=403)
    resp = await call_next(request)
    resp.headers["Content-Security-Policy"] = (
        "default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; font-src 'self'; "
        "connect-src 'self'; frame-ancestors 'none'; form-action 'self'; base-uri 'none'"
    )
    resp.headers["X-Content-Type-Options"] = "nosniff"
    resp.headers["Referrer-Policy"] = "no-referrer"
    resp.headers["Cache-Control"] = "no-store"
    return resp


def current_user(request: Request) -> dict:
    s = auth.session(request.cookies.get(COOKIE))
    if not s:
        raise HTTPException(401, "Not logged in or session expired")
    return s


# ---------- pages ----------

@app.get("/")
def index():
    return FileResponse(STATIC / "index.html")


@app.get("/static/{name:path}")
def static(name: str):
    root = STATIC.resolve()
    path = (root / name).resolve()
    if not path.is_relative_to(root) or not path.is_file():
        raise HTTPException(404)
    return FileResponse(path)


# ---------- auth ----------

class LoginBody(BaseModel):
    username: str
    password: str


@app.post("/api/login")
def login(body: LoginBody, response: Response):
    token = auth.login(body.username, body.password)
    audit.log(body.username if token else "-", "login", result="ok" if token else "fail")
    if not token:
        raise HTTPException(401, "Invalid username or password")
    response.set_cookie(COOKIE, token, httponly=True, samesite="strict", max_age=config.SESSION_TTL_S)
    return {"ok": True}


@app.post("/api/logout")
def logout(request: Request, response: Response):
    s = auth.session(request.cookies.get(COOKIE))
    auth.logout(request.cookies.get(COOKIE))
    response.delete_cookie(COOKIE)
    if s:
        audit.log(s["user"], "logout")
    return {"ok": True}


@app.get("/api/me")
def me(request: Request):
    s = auth.session(request.cookies.get(COOKIE))
    return {"user": s["user"] if s else None, "role": s["role"] if s else None,
            "setup_needed": not auth.has_users()}


@app.get("/api/health")
def health(user: dict = Depends(current_user)):
    return {"ollama": llm.health(), "tesseract": text_extract.tesseract_available(),
            "db_path": str(config.DB_PATH)}


@app.get("/api/schema")
def schema(user: dict = Depends(current_user)):
    return {
        "fields": [{"name": f.name, "label": f.label, "section": f.section, "type": f.type}
                   for f in FIELDS.values()],
        "lists": {k: {"label": label, "columns": cols} for k, (label, cols) in LISTS.items()},
    }


# ---------- document inbox ----------
# Uploads are stored encrypted and read by a background worker (see inbox.py), so nothing is lost
# on a page reload, sign-out or restart. Each person sees only their own documents.

@app.get("/api/inbox")
def inbox_list(user: dict = Depends(current_user)):
    return inbox.list_for(user["user"])


@app.post("/api/inbox")
async def inbox_upload(file: UploadFile = File(...), user: dict = Depends(current_user)):
    data = await file.read(config.MAX_UPLOAD_BYTES + 1)
    if len(data) > config.MAX_UPLOAD_BYTES:
        raise HTTPException(413, "File too large")
    if not data:
        raise HTTPException(400, "The file is empty")
    name = (file.filename or "document")[:200]
    file_type = name.rsplit(".", 1)[-1].lower()[:5] if "." in name else ""
    try:
        iid = await run_in_threadpool(inbox.add, user["user"], name, file_type, data)
    except crypto.CryptoError as e:
        raise HTTPException(503, str(e))
    finally:
        del data
    audit.log(user["user"], "upload", inbox_id=iid, file_type=file_type)
    return {"id": iid}


@app.get("/api/inbox/{iid:int}")
async def inbox_open(iid: int, user: dict = Depends(current_user)):
    try:
        item = await run_in_threadpool(inbox.get_for, user["user"], iid)
    except crypto.CryptoError as e:
        raise HTTPException(503, str(e))
    if not item or item["status"] != "ready" or not item["result"]:
        raise HTTPException(404, "Document not found or not ready")
    r = item.pop("result")
    try:  # page images are rebuilt in memory each time; never stored
        page_images = await run_in_threadpool(text_extract.render_pages, item["data"], item["name"])
    except ValueError:
        page_images = []
    audit.log(user["user"], "open_document", inbox_id=iid)
    return {
        **{k: r[k] for k in ("fields", "lists", "other_fields", "document_text", "pages", "ocr_pages", "warnings")},
        "id": iid, "name": item["name"], "file_type": item["file_type"], "page_images": page_images,
        # Lookups against the local patient registry and drug list, shown to the reviewer.
        "patient_match": store.match_patient({k: v["value"] for k, v in r["fields"].items()}),
        "drug_matches": store.match_drug(r["fields"]["medication_name"]["value"]),
    }


@app.post("/api/inbox/{iid:int}/retry")
def inbox_retry(iid: int, user: dict = Depends(current_user)):
    if not inbox.retry(user["user"], iid):
        raise HTTPException(404, "Nothing to retry")
    return {"ok": True}


@app.post("/api/inbox/{iid:int}/delete")
def inbox_delete(iid: int, user: dict = Depends(current_user)):
    if not inbox.remove(user["user"], iid):
        raise HTTPException(409, "Document not found, or it's being read right now")
    audit.log(user["user"], "discard_document", inbox_id=iid)
    return {"ok": True}


@app.post("/api/inbox/clear-finished")
def inbox_clear(user: dict = Depends(current_user)):
    return {"removed": inbox.clear_finished(user["user"])}


class SaveBody(BaseModel):
    fields: dict[str, str | None]
    lists: dict[str, list[dict]] = {}
    other_fields: list[dict] = []
    file_type: str = ""
    pages: int = 0
    confirmed: bool
    remove_pii: bool = False
    inbox_id: int | None = None


def require_admin(user: dict, what: str):
    if user["role"] != "admin":
        raise HTTPException(403, f"Only admins can {what}")


def _s(v) -> str:
    return str(v).strip() if isinstance(v, (str, int, float)) else ""


@app.post("/api/records")
def save_record(body: SaveBody, user: dict = Depends(current_user)):
    if not body.confirmed:
        raise HTTPException(400, "Reviewer must confirm the fields before saving")
    if set(body.fields) - set(FIELDS) or set(body.lists) - set(LISTS):
        raise HTTPException(400, "Unknown fields")

    fields = {k: ((v or "").strip() and validators.normalize(FIELDS[k].type, v, k)) or None
              for k, v in body.fields.items() if k in FIELDS}
    # Re-check formats of the human-edited values; hard errors block saving.
    errors = {}
    for k, v in fields.items():
        if v and (p := validators.check_type(FIELDS[k].type, v, k)) and p[0] == "error":
            errors[k] = p[1]
    if errors:
        raise HTTPException(422, {"errors": errors})

    # Keep only known columns as strings; extra keys (e.g. validation issues) are dropped.
    lists = {
        lname: [{c: _s(r.get(c)) or None for c in cols}
                for r in body.lists.get(lname, [])[:100] if any(_s(r.get(c)) for c in cols)]
        for lname, (_, cols) in LISTS.items()
    }
    other = [{"label": _s(o.get("label"))[:200], "value": _s(o.get("value"))[:2000]}
             for o in body.other_fields[:200] if _s(o.get("label"))]
    out = store.save(fields, lists, other, user["user"], body.file_type[:5], body.pages,
                     remove_pii=body.remove_pii)
    if body.inbox_id is not None:  # the saved record replaces the waiting document, which is erased
        note = f"Record #{out['id']}" + (f" · {out['patient_code']}" + (" (new patient)" if out["new_patient"] else "")
                                         if out.get("patient_code") else "")
        inbox.mark_saved(user["user"], body.inbox_id, note)
    audit.log(user["user"], "save_record", result="ok", record_id=out["id"],
              new_patient=out["new_patient"], removed_pii=body.remove_pii)
    return {"ok": True, **out}


SUMMARY_COLS = ["id", "created_at", "patient_code", "patient_last_name", "patient_first_name", "patient_dob",
                "form_type", "issuer_name", "medication_name", "icd_code", "prescriber_name", "deidentified"]


@app.get("/api/records")
def list_records(user: dict = Depends(current_user)):
    audit.log(user["user"], "list_records")
    return {"columns": SUMMARY_COLS,
            "rows": [{c: r.get(c) for c in SUMMARY_COLS} for r in store.list_records()]}


@app.get("/api/records/{record_id:int}")
def get_record(record_id: int, user: dict = Depends(current_user)):
    r = store.get(record_id)
    if not r:
        raise HTTPException(404)
    audit.log(user["user"], "view_record", record_id=record_id)
    return r


@app.post("/api/records/{record_id:int}/delete")
def delete_record(record_id: int, user: dict = Depends(current_user)):
    require_admin(user, "delete records")
    if not store.delete(record_id):
        raise HTTPException(404)
    audit.log(user["user"], "delete_record", record_id=record_id)
    return {"ok": True}


@app.post("/api/records/{record_id:int}/remove-pii")
def remove_pii(record_id: int, user: dict = Depends(current_user)):
    require_admin(user, "remove PII")
    if not store.deidentify_record(record_id):
        raise HTTPException(404)
    audit.log(user["user"], "remove_pii", record_id=record_id)
    return {"ok": True}


@app.post("/api/records/remove-pii-all")
def remove_pii_all(user: dict = Depends(current_user)):
    require_admin(user, "remove PII")
    n = store.deidentify_all()
    audit.log(user["user"], "remove_pii_all", count=n)
    return {"ok": True, "count": n}


@app.get("/api/records.csv")
def export_csv(deidentified: bool = False, user: dict = Depends(current_user)):
    require_admin(user, "export records")
    audit.log(user["user"], "export_csv", deidentified=deidentified)
    name = f"records{'-deidentified' if deidentified else ''}-{datetime.now():%Y%m%d}.csv"
    return Response(store.to_csv(deidentified), media_type="text/csv",
                    headers={"Content-Disposition": f'attachment; filename="{name}"'})


# ---------- patients ----------

class PatientBody(BaseModel):
    data: dict[str, str | None]


@app.get("/api/patients")
def patients(q: str = "", user: dict = Depends(current_user)):
    audit.log(user["user"], "list_patients")
    return {"rows": store.list_patients(q[:100])}


@app.get("/api/patients/{pid:int}")
def patient(pid: int, user: dict = Depends(current_user)):
    p = store.get_patient(pid)
    if not p:
        raise HTTPException(404)
    audit.log(user["user"], "view_patient", patient_id=pid)
    return p


@app.post("/api/patients")
def create_patient(body: PatientBody, user: dict = Depends(current_user)):
    data = _clean_patient(body.data)
    pid = store.save_patient(data)
    audit.log(user["user"], "create_patient", patient_id=pid)
    return {"ok": True, "id": pid}


@app.post("/api/patients/{pid:int}")
def update_patient(pid: int, body: PatientBody, user: dict = Depends(current_user)):
    try:
        store.save_patient(_clean_patient(body.data), pid)
    except KeyError:
        raise HTTPException(404, "Patient not found or identity erased")
    audit.log(user["user"], "update_patient", patient_id=pid)
    return {"ok": True}


def _clean_patient(d: dict) -> dict:
    types = {"dob": "date", "phone": "phone", "sex": "sex", "state": "state", "zip": "zip"}
    out = {}
    for k in PATIENT_COLS:
        v = _s(d.get(k))[:200]
        if v and k in types:
            v = validators.normalize(types[k], v)
            if (p := validators.check_type(types[k], v, "patient_dob" if k == "dob" else k)) and p[0] == "error":
                raise HTTPException(422, f"{k}: {p[1]}")
        out[k] = v or None
    if not (out.get("last_name") or out.get("mrn") or out.get("member_id")):
        raise HTTPException(422, "Enter at least a last name, MRN, or member ID")
    return out


@app.post("/api/patients/{pid:int}/erase")
def erase_patient(pid: int, user: dict = Depends(current_user)):
    require_admin(user, "erase patient identities")
    try:
        n = store.erase_patient(pid)
    except KeyError:
        raise HTTPException(404)
    audit.log(user["user"], "erase_patient", patient_id=pid, records=n)
    return {"ok": True, "records_deidentified": n}


async def _read_upload(file: UploadFile) -> bytes:
    data = await file.read(150 * 1024 * 1024 + 1)
    if len(data) > 150 * 1024 * 1024:
        raise HTTPException(413, "File too large (150 MB max)")
    return data


@app.post("/api/patients/import")
async def import_patients(file: UploadFile = File(...), user: dict = Depends(current_user)):
    require_admin(user, "import patients")
    try:
        out = store.import_patients(await _read_upload(file))
    except ValueError as e:
        raise HTTPException(400, str(e))
    audit.log(user["user"], "import_patients", **out)
    return out


# ---------- drugs ----------

class DrugBody(BaseModel):
    data: dict[str, str | None]


@app.get("/api/drugs")
def drugs(q: str = "", user: dict = Depends(current_user)):
    meta = store.get_meta()
    return {"rows": store.list_drugs(q[:100]), "total": store.count_drugs(),
            "fda": {k: meta.get(k) for k in ("fda_synced_at", "fda_last_updated", "fda_count")}}


@app.post("/api/drugs/sync-fda")
async def sync_fda(user: dict = Depends(current_user)):
    """Download the FDA's public NDC Directory into the local drug list. Sends no patient data."""
    require_admin(user, "update the drug list from FDA")
    try:
        data = await run_in_threadpool(fda.download_ndc)
        rows, info = await run_in_threadpool(fda.parse_ndc_zip, data)
        del data
        out = await run_in_threadpool(store.replace_fda_drugs, rows, info)
    except fda.FDAError as e:
        audit.log(user["user"], "sync_fda", result="failed")
        raise HTTPException(502, str(e))
    audit.log(user["user"], "sync_fda", result="ok", added=out["added"])
    return out


def _clean_drug(d: dict) -> dict:
    out = {k: _s(d.get(k))[:500] or None for k in DRUG_COLS}
    if not (out.get("brand_name") or out.get("generic_name")):
        raise HTTPException(422, "Enter a brand or generic name")
    return out


@app.post("/api/drugs")
def create_drug(body: DrugBody, user: dict = Depends(current_user)):
    did = store.save_drug(_clean_drug(body.data))
    audit.log(user["user"], "create_drug", drug_id=did)
    return {"ok": True, "id": did}


@app.post("/api/drugs/{did:int}")
def update_drug(did: int, body: DrugBody, user: dict = Depends(current_user)):
    try:
        store.save_drug(_clean_drug(body.data), did)
    except KeyError:
        raise HTTPException(404)
    audit.log(user["user"], "update_drug", drug_id=did)
    return {"ok": True}


@app.post("/api/drugs/{did:int}/delete")
def delete_drug(did: int, user: dict = Depends(current_user)):
    require_admin(user, "delete drugs")
    if not store.delete_drug(did):
        raise HTTPException(404)
    audit.log(user["user"], "delete_drug", drug_id=did)
    return {"ok": True}


@app.post("/api/drugs/import")
async def import_drugs(file: UploadFile = File(...), user: dict = Depends(current_user)):
    require_admin(user, "import drugs")
    data = await _read_upload(file)
    try:
        if fda.is_openfda_zip(data):  # the openFDA zip, downloaded on another machine
            rows, info = await run_in_threadpool(fda.parse_ndc_zip, data)
            out = await run_in_threadpool(store.replace_fda_drugs, rows, info)
        else:
            out = store.import_drugs(data, source=f"import {datetime.now():%Y-%m-%d}")
    except (ValueError, fda.FDAError) as e:
        raise HTTPException(400, str(e))
    audit.log(user["user"], "import_drugs", **out)
    return out


def run():
    if not auth.has_users():
        print("No users configured. Create one first:  python -m scripts.add_user <username>")
        raise SystemExit(1)
    inbox.start()  # resume reading any documents left waiting
    print(f"Serving on http://{config.HOST}:{config.PORT}  (localhost only)")
    uvicorn.run(app, host=config.HOST, port=config.PORT, log_level="warning",
                access_log=False, server_header=False)


if __name__ == "__main__":
    run()
