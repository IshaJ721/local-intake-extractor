"""End-to-end API test with the LLM call stubbed out. Uses synthetic data only."""
import csv
import io
import json
import secrets

import pytest
from fastapi.testclient import TestClient
from pypdf import PdfWriter
from pypdf.generic import ArrayObject, DictionaryObject, FloatObject, NameObject, TextStringObject

import time

from app import auth, config, inbox, llm, main, text_extract
from app.fields import FIELDS, LISTS
from scripts.make_dummy_docs import RX_LINES, digital_pdf

H = {"X-Intake": "1"}
PW = "correct horse battery"


@pytest.fixture
def client(tmp_path, monkeypatch):
    users = {}
    for name, role in (("reviewer1", "reviewer"), ("admin1", "admin")):
        salt = secrets.token_bytes(16)
        users[name] = {"salt": salt.hex(), "hash": auth.hash_password(PW, salt), "role": role}
    (tmp_path / "users.json").write_text(json.dumps(users))
    monkeypatch.setattr(auth, "USERS_FILE", tmp_path / "users.json")
    monkeypatch.setattr(config, "DATA_DIR", tmp_path / "data")
    monkeypatch.setattr(config, "DB_PATH", tmp_path / "data" / "records.sqlite3")
    monkeypatch.setattr(config, "AUDIT_LOG", tmp_path / "audit.log")
    return TestClient(main.app, base_url="http://127.0.0.1")


def login(c, user="reviewer1"):
    c.cookies.clear()
    assert c.post("/api/login", json={"username": user, "password": PW}, headers=H).status_code == 200


def fake_llm(text):
    assert "Testperson" in text
    out = {k: {"value": None, "source": None} for k in FIELDS}
    out["prescriber_npi"] = {"value": "1234567893", "source": "NPI #: 1234567893"}
    out["patient_dob"] = {"value": "1980-04-12", "source": "DOB: 04/12/1980"}
    out["patient_last_name"] = {"value": "Testperson", "source": "Name: Jordan Testperson"}
    out["icd_code"] = {"value": "G43.709", "source": "ICD Code: G43.709"}
    out["form_type"] = {"value": "rx_prior_auth", "source": None}
    lists = {k: [] for k in LISTS}
    lists["prior_drugs"] = [
        {"drug_name": "Topiramate", "strength": "50 mg", "frequency": "BID", "dates": "01/2025-06/2025",
         "response": "inadequate response"},
        {"drug_name": "Gabapentin", "strength": None, "frequency": None, "dates": None, "response": None},
    ]
    other = [{"label": "Section IX - Justification", "value": "16 headache days per month"}]
    return {"fields": out, "lists": lists, "other_fields": other}


def test_requires_login_and_header(client):
    assert client.get("/api/health").status_code == 401
    assert client.post("/api/login", json={"username": "x", "password": "y"}).status_code == 403
    assert client.post("/api/login", json={"username": "reviewer1", "password": "wrong"}, headers=H).status_code == 401


def test_rejects_foreign_host(client):
    assert client.get("/", headers={"host": "evil.example.com"}).status_code == 400


def test_static_fonts_and_traversal(client):
    assert client.get("/static/fonts/OpenSans.woff2").status_code == 200
    assert client.get("/static/logo.png").status_code == 200
    assert client.get("/static/../main.py").status_code == 404


def test_extract_save_list_csv(client, tmp_path, monkeypatch):
    login(client)
    pdf = tmp_path / "doc.pdf"
    digital_pdf(RX_LINES, pdf)
    monkeypatch.setattr(llm, "extract_fields", fake_llm)

    iid = upload_and_wait(client, "Testperson_rx.pdf", pdf.read_bytes())
    r = client.get(f"/api/inbox/{iid}")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["page_images"] and body["name"] == "Testperson_rx.pdf"
    f = body["fields"]
    assert f["prescriber_npi"]["status"] == "ok"
    assert f["patient_dob"]["status"] == "ok"
    assert f["icd_code"]["status"] == "ok"
    assert f["form_type"]["status"] == "ok"
    assert f["patient_city"]["status"] == "missing"
    rows = body["lists"]["prior_drugs"]
    assert rows[0]["issues"] == []
    assert rows[1]["issues"]  # Gabapentin is not in the document -> flagged
    assert body["other_fields"][0]["issues"] == []

    values = {k: v["value"] for k, v in f.items()}
    lists = {k: [x["row"] for x in v] for k, v in body["lists"].items()}
    payload = {"fields": values, "lists": lists, "other_fields": body["other_fields"],
               "file_type": "pdf", "pages": 1, "inbox_id": iid}
    assert client.post("/api/records", json={**payload, "confirmed": False}, headers=H).status_code == 400
    bad = {**payload, "fields": {**values, "prescriber_npi": "1111111111"}, "confirmed": True}
    assert client.post("/api/records", json=bad, headers=H).status_code == 422
    r = client.post("/api/records", json={**payload, "confirmed": True}, headers=H)
    assert r.status_code == 200
    rid = r.json()["id"]
    # Saving erases the waiting document; only the name and a note remain until cleared.
    item = client.get("/api/inbox").json()[0]
    assert item["status"] == "saved" and item["note"].startswith(f"Record #{rid}")
    assert client.get(f"/api/inbox/{iid}").status_code == 404
    assert client.post("/api/inbox/clear-finished", headers=H).json() == {"removed": 1}

    rec = client.get(f"/api/records/{rid}").json()
    assert rec["prescriber_npi"] == "1234567893" and rec["reviewed_by"] == "reviewer1"
    assert rec["prior_drugs"][0]["drug_name"] == "Topiramate"
    assert client.get("/api/records").json()["rows"][0]["patient_last_name"] == "Testperson"

    # Reviewers can't export or delete; admins can.
    assert client.get("/api/records.csv").status_code == 403
    assert client.post(f"/api/records/{rid}/delete", headers=H).status_code == 403
    login(client, "admin1")
    rows = list(csv.DictReader(io.StringIO(client.get("/api/records.csv").text)))
    assert rows[0]["icd_code"] == "G43.709"
    assert client.post(f"/api/records/{rid}/delete", headers=H).status_code == 200
    assert client.get(f"/api/records/{rid}").status_code == 404

    log = (tmp_path / "audit.log").read_text()
    assert "1234567893" not in log and "Testperson" not in log and "Topiramate" not in log


def upload_and_wait(c, name, data):
    r = c.post("/api/inbox", files={"file": (name, data, "application/pdf")}, headers=H)
    assert r.status_code == 200, r.text
    iid = r.json()["id"]
    for _ in range(200):
        item = next(i for i in c.get("/api/inbox").json() if i["id"] == iid)
        if item["status"] in ("ready", "error"):
            return iid
        time.sleep(0.05)
    raise AssertionError("document was never read")


def test_inbox_is_encrypted_private_and_survives_restart(client, tmp_path, monkeypatch):
    login(client)
    pdf = tmp_path / "doc.pdf"
    digital_pdf(RX_LINES, pdf)
    monkeypatch.setattr(llm, "extract_fields", fake_llm)
    iid = upload_and_wait(client, "Testperson_rx.pdf", pdf.read_bytes())

    # Nothing readable at rest: not the file name, the document text, or the extracted values.
    raw = config.DB_PATH.read_bytes()
    for s in (b"Testperson", b"1234567893", b"G43.709", b"%PDF"):
        assert s not in raw

    # Another reviewer can't see or open it.
    other = TestClient(main.app, base_url="http://127.0.0.1")
    login(other, "admin1")
    assert other.get("/api/inbox").json() == []
    assert other.get(f"/api/inbox/{iid}").status_code == 404
    assert other.post(f"/api/inbox/{iid}/delete", headers=H).status_code == 409

    # A "restart" (fresh in-memory state) keeps the session and the document.
    assert client.get("/api/inbox").json()[0]["status"] == "ready"
    assert client.get(f"/api/inbox/{iid}").status_code == 200

    # Discard erases it.
    assert client.post(f"/api/inbox/{iid}/delete", headers=H).status_code == 200
    assert client.get("/api/inbox").json() == []


def test_sessions_store_only_token_hash_and_expire(client, monkeypatch):
    login(client)
    token = client.cookies.get(main.COOKIE)
    assert token.encode() not in config.DB_PATH.read_bytes()
    assert client.get("/api/inbox").status_code == 200
    monkeypatch.setattr(config, "SESSION_TTL_S", -1)
    assert client.get("/api/inbox").status_code == 401
    monkeypatch.setattr(config, "SESSION_TTL_S", 900)
    assert client.get("/api/inbox").status_code == 401  # expired sessions are deleted
    login(client)
    assert client.post("/api/logout", headers=H).status_code == 200
    client.cookies.set(main.COOKIE, token)
    assert client.get("/api/inbox").status_code == 401


def test_failed_document_can_be_retried(client, monkeypatch):
    login(client)
    def boom(text):
        raise llm.LLMError("Local AI is not running")
    monkeypatch.setattr(llm, "extract_fields", boom)
    iid = upload_and_wait(client, "note.txt", b"Patient: Jordan Testperson\nDrug: Erenumab")
    item = client.get("/api/inbox").json()[0]
    assert item["status"] == "error" and "not running" in item["error"]
    monkeypatch.setattr(llm, "extract_fields", fake_llm)
    assert client.post(f"/api/inbox/{iid}/retry", headers=H).status_code == 200
    for _ in range(200):
        if client.get("/api/inbox").json()[0]["status"] == "ready":
            break
        time.sleep(0.05)
    assert client.get("/api/inbox").json()[0]["status"] == "ready"


def test_fillable_pdf_values_are_extracted(tmp_path):
    """Filled AcroForm values (not in page text) must reach the model, labeled by field."""
    w = PdfWriter()
    page = w.add_blank_page(612, 792)
    field = w._add_object(DictionaryObject({
        NameObject("/Type"): NameObject("/Annot"), NameObject("/Subtype"): NameObject("/Widget"),
        NameObject("/FT"): NameObject("/Tx"), NameObject("/T"): TextStringObject("Member or Medicaid ID"),
        NameObject("/V"): TextStringObject("ZZX000111222"),
        NameObject("/Rect"): ArrayObject([FloatObject(x) for x in (100, 600, 300, 620)]),
    }))
    page[NameObject("/Annots")] = ArrayObject([field])
    w._root_object[NameObject("/AcroForm")] = DictionaryObject({NameObject("/Fields"): ArrayObject([field])})
    buf = io.BytesIO()
    w.write(buf)
    out = text_extract.extract(buf.getvalue(), "f.pdf")
    assert "Member or Medicaid ID: ZZX000111222" in out.text


def test_multipage_tiff_requires_tesseract_or_ocrs(tmp_path):
    from scripts.make_dummy_docs import FAX_COVER, fax_tiff
    p = tmp_path / "fax.tiff"
    fax_tiff([FAX_COVER, RX_LINES], p)
    if not text_extract.tesseract_available():
        with pytest.raises(ValueError):
            text_extract.extract(p.read_bytes(), "fax.tiff")
    else:
        out = text_extract.extract(p.read_bytes(), "fax.tiff")
        assert out.pages == 2 and out.ocr_pages == [1, 2]
