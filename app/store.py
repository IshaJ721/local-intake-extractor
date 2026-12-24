"""Local SQLite store: reviewed records, the patient registry, and the drug list.

records   one row per reviewed document, one column per canonical field (+ JSON list columns).
          Linked to a patient by patient_id; "Remove PII" blanks identifiers in the record.
patients  the clinic's patients with a stable ID (PT-000001). Holds the identity; erasing it
          leaves only the ID, which fully de-identifies that patient's records.
drugs     local drug reference (seeded with common neurology PA drugs; import formulary / FDA NDC).

The DB file is created 0600; protect the disk with FileVault/BitLocker.
"""
import csv
import io
import json
import os
import re
import sqlite3
import threading
from datetime import datetime

from . import config, deid
from .validators import same_date
from .fields import (DRUG_COLS, FIELD_LIST, LISTS, PATIENT_COLS, PATIENT_PII, PATIENT_PII_COLS,
                     RECORD_TO_PATIENT)

_lock = threading.RLock()
META_COLS = ["id", "created_at", "reviewed_by", "source_file_type", "pages", "patient_code", "deidentified"]
JSON_COLS = list(LISTS) + ["other_fields"]

SEED_DRUGS = [  # brand, generic, route, dosage form — names/routes only; codes left for the clinic to fill
    ("Botox", "onabotulinumtoxinA", "intramuscular", "injection, powder"),
    ("Aimovig", "erenumab-aooe", "subcutaneous", "injection"),
    ("Ajovy", "fremanezumab-vfrm", "subcutaneous", "injection"),
    ("Emgality", "galcanezumab-gnlm", "subcutaneous", "injection"),
    ("Vyepti", "eptinezumab-jjmr", "intravenous", "injection"),
    ("Nurtec ODT", "rimegepant", "oral", "tablet, orally disintegrating"),
    ("Ubrelvy", "ubrogepant", "oral", "tablet"),
    ("Qulipta", "atogepant", "oral", "tablet"),
    ("Zavzpret", "zavegepant", "nasal", "spray"),
    ("Ocrevus", "ocrelizumab", "intravenous", "injection"),
    ("Kesimpta", "ofatumumab", "subcutaneous", "injection"),
    ("Tysabri", "natalizumab", "intravenous", "injection"),
    ("Leqembi", "lecanemab-irmb", "intravenous", "injection"),
    ("Xcopri", "cenobamate", "oral", "tablet"),
    ("Briviact", "brivaracetam", "oral", "tablet"),
    ("Austedo", "deutetrabenazine", "oral", "tablet"),
    ("Ingrezza", "valbenazine", "oral", "capsule"),
]


def _now() -> str:
    return datetime.now().isoformat(sep=" ", timespec="minutes")


def _q(c: str) -> str:
    return '"' + c + '"'


def _connect() -> sqlite3.Connection:
    config.DATA_DIR.mkdir(parents=True, exist_ok=True)
    new = not config.DB_PATH.exists()
    conn = sqlite3.connect(config.DB_PATH)
    conn.row_factory = sqlite3.Row
    if new:
        os.chmod(config.DB_PATH, 0o600)
    conn.execute("PRAGMA journal_mode=DELETE")
    conn.execute("PRAGMA secure_delete=ON")  # overwrite deleted content
    conn.execute("""CREATE TABLE IF NOT EXISTS records (
        id INTEGER PRIMARY KEY AUTOINCREMENT, created_at TEXT NOT NULL, reviewed_by TEXT NOT NULL,
        source_file_type TEXT, pages INTEGER)""")
    _add_cols(conn, "records", [f.name for f in FIELD_LIST] + JSON_COLS
              + ["patient_id INTEGER", "patient_code", "deidentified INTEGER DEFAULT 0"])
    conn.execute("""CREATE TABLE IF NOT EXISTS patients (
        id INTEGER PRIMARY KEY AUTOINCREMENT, patient_code TEXT UNIQUE,
        created_at TEXT, updated_at TEXT, erased INTEGER DEFAULT 0, source TEXT)""")
    _add_cols(conn, "patients", PATIENT_COLS)
    conn.execute("""CREATE TABLE IF NOT EXISTS drugs (
        id INTEGER PRIMARY KEY AUTOINCREMENT, source TEXT, updated_at TEXT)""")
    _add_cols(conn, "drugs", DRUG_COLS)
    conn.execute("CREATE INDEX IF NOT EXISTS drugs_brand ON drugs(lower(brand_name))")
    conn.execute("CREATE INDEX IF NOT EXISTS drugs_generic ON drugs(lower(generic_name))")
    conn.execute("CREATE INDEX IF NOT EXISTS drugs_source ON drugs(source)")
    conn.execute("CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT)")
    # Documents waiting for review; name, file and result are encrypted (see inbox.py).
    conn.execute("""CREATE TABLE IF NOT EXISTS inbox (
        id INTEGER PRIMARY KEY AUTOINCREMENT, owner TEXT NOT NULL, name_enc BLOB, file_type TEXT,
        status TEXT NOT NULL, error TEXT, note TEXT, file_enc BLOB, result_enc BLOB,
        created_at TEXT, updated_at TEXT)""")
    conn.execute("CREATE INDEX IF NOT EXISTS inbox_owner ON inbox(owner)")
    # Sign-in sessions; only a SHA-256 of each token is stored (see auth.py).
    conn.execute("""CREATE TABLE IF NOT EXISTS sessions (
        token_hash TEXT PRIMARY KEY, user TEXT NOT NULL, role TEXT NOT NULL, last_seen REAL NOT NULL)""")
    if conn.execute("SELECT COUNT(*) FROM drugs").fetchone()[0] == 0 and \
            not conn.execute("SELECT 1 FROM sqlite_master WHERE name='drugs_seeded'").fetchone():
        conn.executemany("INSERT INTO drugs (brand_name, generic_name, route, dosage_form, source, updated_at) "
                         "VALUES (?,?,?,?,'starter list',?)", [(*d, _now()) for d in SEED_DRUGS])
        conn.execute("CREATE TABLE drugs_seeded (x)")  # don't re-seed if the clinic deletes them
    return conn


def _add_cols(conn, table, cols):
    existing = {r["name"] for r in conn.execute(f"PRAGMA table_info({table})")}
    for col in cols:
        name, _, typ = col.partition(" ")
        if name not in existing:
            conn.execute(f'ALTER TABLE {table} ADD COLUMN "{name}" {typ or "TEXT"}')


def _csv_safe(v) -> str:
    v = "" if v is None else str(v)
    # Neutralize spreadsheet formula injection from document text.
    return "'" + v if v[:1] in ("=", "+", "-", "@", "\t", "\r") else v


def _norm(s) -> str:
    return re.sub(r"[^a-z0-9]", "", (s or "").lower())


# ======================= patients =======================

def _patient_code(pid: int) -> str:
    return f"PT-{pid:06d}"


def find_patient(conn, p: dict) -> sqlite3.Row | None:
    """Match on MRN, or member ID + DOB, or first + last name + DOB (case/punctuation-insensitive)."""
    rows = conn.execute("SELECT * FROM patients WHERE erased = 0").fetchall()
    for r in rows:
        if p.get("mrn") and _norm(p["mrn"]) == _norm(r["mrn"]):
            return r
    for r in rows:
        if same_date(p.get("dob"), r["dob"]):
            if p.get("member_id") and _norm(p["member_id"]) == _norm(r["member_id"]):
                return r
            if (p.get("last_name") and p.get("first_name")
                    and _norm(p["last_name"]) == _norm(r["last_name"])
                    and _norm(p["first_name"]) == _norm(r["first_name"])):
                return r
    return None


def patient_from_fields(fields: dict) -> dict:
    return {col: fields.get(f) for f, col in RECORD_TO_PATIENT.items() if fields.get(f)}


def match_patient(fields: dict) -> dict | None:
    p = patient_from_fields(fields)
    if not p:
        return None
    with _lock, _connect() as conn:
        r = find_patient(conn, p)
    return {"id": r["id"], "patient_code": r["patient_code"],
            "name": ", ".join(x for x in (r["last_name"], r["first_name"]) if x)} if r else None


def upsert_patient(conn, p: dict, source: str) -> tuple[int, str, bool]:
    """Returns (id, code, created). Existing patients only get blank columns filled in."""
    r = find_patient(conn, p)
    if r:
        fill = {k: v for k, v in p.items() if v and not r[k]}
        if fill:
            conn.execute(f"UPDATE patients SET {', '.join(_q(k) + '=?' for k in fill)}, updated_at=? WHERE id=?",
                         [*fill.values(), _now(), r["id"]])
        return r["id"], r["patient_code"], False
    cols = [c for c in PATIENT_COLS if p.get(c)]
    pid = conn.execute(
        f"INSERT INTO patients ({', '.join(map(_q, cols + ['created_at', 'updated_at', 'source']))}) "
        f"VALUES ({','.join('?' * (len(cols) + 3))})", [p[c] for c in cols] + [_now(), _now(), source]).lastrowid
    code = _patient_code(pid)
    conn.execute("UPDATE patients SET patient_code=? WHERE id=?", (code, pid))
    return pid, code, True


def list_patients(q: str = "", limit: int = 500) -> list[dict]:
    sql = ("SELECT p.*, (SELECT COUNT(*) FROM records r WHERE r.patient_id = p.id) AS records "
           "FROM patients p")
    args: list = []
    if q:
        like = f"%{q.lower()}%"
        sql += (" WHERE lower(patient_code) LIKE ? OR lower(mrn) LIKE ? OR lower(first_name) LIKE ? "
                "OR lower(last_name) LIKE ? OR lower(member_id) LIKE ? OR dob LIKE ?")
        args = [like] * 6
    sql += " ORDER BY id DESC LIMIT ?"
    with _lock, _connect() as conn:
        return [dict(r) for r in conn.execute(sql, args + [limit]).fetchall()]


def get_patient(pid: int) -> dict | None:
    with _lock, _connect() as conn:
        r = conn.execute("SELECT * FROM patients WHERE id=?", (pid,)).fetchone()
        if not r:
            return None
        recs = conn.execute("SELECT id, created_at, form_type, issuer_name, medication_name, deidentified "
                            "FROM records WHERE patient_id=? ORDER BY id DESC", (pid,)).fetchall()
    return {**dict(r), "record_list": [dict(x) for x in recs]}


def save_patient(data: dict, pid: int | None = None) -> int:
    vals = {c: (str(data.get(c)).strip() or None) if data.get(c) is not None else None for c in PATIENT_COLS}
    with _lock, _connect() as conn:
        if pid is None:
            pid = conn.execute(
                f"INSERT INTO patients ({', '.join(map(_q, PATIENT_COLS))}, created_at, updated_at, source) "
                f"VALUES ({','.join('?' * len(PATIENT_COLS))},?,?,'manual')",
                [*vals.values(), _now(), _now()]).lastrowid
            conn.execute("UPDATE patients SET patient_code=? WHERE id=?", (_patient_code(pid), pid))
        else:
            n = conn.execute(f"UPDATE patients SET {', '.join(_q(c) + '=?' for c in PATIENT_COLS)}, updated_at=? "
                             "WHERE id=? AND erased=0", [*vals.values(), _now(), pid]).rowcount
            if not n:
                raise KeyError(pid)
    return pid


def erase_patient(pid: int) -> int:
    """Wipe the patient's identity (keep the ID) and de-identify all their records."""
    with _lock, _connect() as conn:
        if not conn.execute("SELECT 1 FROM patients WHERE id=?", (pid,)).fetchone():
            raise KeyError(pid)
        conn.execute(f"UPDATE patients SET {', '.join(_q(c) + '=NULL' for c in PATIENT_PII_COLS)}, "
                     "erased=1, updated_at=? WHERE id=?", (_now(), pid))
        ids = [r["id"] for r in conn.execute("SELECT id FROM records WHERE patient_id=?", (pid,))]
    for rid in ids:
        deidentify_record(rid)
    return len(ids)


_PATIENT_ALIASES = {
    "mrn": ["mrn", "medical record number", "medical record #", "chart number", "patient id", "account number"],
    "first_name": ["first name", "first", "given name", "patient first name", "fname"],
    "middle_initial": ["middle initial", "mi", "middle", "middle name"],
    "last_name": ["last name", "last", "surname", "family name", "patient last name", "lname"],
    "dob": ["dob", "date of birth", "birth date", "birthdate", "birthday"],
    "sex": ["sex", "gender"],
    "phone": ["phone", "phone number", "home phone", "cell phone", "mobile", "telephone"],
    "address_line1": ["address", "address 1", "address line 1", "street", "street address"],
    "city": ["city"], "state": ["state", "st"], "zip": ["zip", "zip code", "zipcode", "postal code"],
    "member_id": ["member id", "member number", "insurance id", "subscriber id", "policy number", "medicaid id"],
    "group_no": ["group", "group number", "group #", "group no"],
    "notes": ["notes", "comments"],
}
_DRUG_ALIASES = {  # includes FDA NDC Directory product.txt headers
    "brand_name": ["brand name", "brand", "proprietaryname", "proprietary name", "trade name", "drug name", "name"],
    "generic_name": ["generic name", "generic", "nonproprietaryname", "nonproprietary name", "active ingredient"],
    "strength": ["strength", "active_numerator_strength", "dose"],
    "dosage_form": ["dosage form", "form", "dosageformname"],
    "route": ["route", "routename", "route of administration"],
    "ndc": ["ndc", "productndc", "product ndc", "ndc code"],
    "rxcui": ["rxcui", "rxnorm", "rxnorm cui"],
    "hcpcs": ["hcpcs", "hcpcs code", "j code", "j-code"],
    "pa_required": ["pa required", "prior auth", "prior authorization", "requires pa", "pa"],
    "notes": ["notes", "comments", "tier"],
}


def _read_table(data: bytes, aliases: dict) -> list[dict]:
    text = data.decode("utf-8-sig", errors="replace")
    sample = text[:5000]
    delim = "\t" if sample.count("\t") > sample.count(",") else ","
    reader = csv.DictReader(io.StringIO(text), delimiter=delim)
    lookup = {}
    for h in reader.fieldnames or []:
        key = " ".join(h.lower().replace("_", " ").split())
        for col, names in aliases.items():
            if col not in lookup.values() and (key in names or key.replace(" ", "") in names):
                lookup[h] = col
                break
    if not lookup:
        raise ValueError("No recognizable columns. Expected headers like: " +
                         ", ".join(n[0] for n in aliases.values()))
    rows = []
    for raw in reader:
        row = {col: (raw.get(h) or "").strip() or None for h, col in lookup.items()}
        if any(row.values()):
            rows.append(row)
    return rows


def import_patients(data: bytes) -> dict:
    from .validators import normalize
    rows = _read_table(data, _PATIENT_ALIASES)
    added = matched = skipped = 0
    with _lock, _connect() as conn:
        for row in rows[:200000]:
            if not (row.get("last_name") or row.get("mrn") or row.get("member_id")):
                skipped += 1
                continue
            if row.get("dob"):
                row["dob"] = normalize("date", row["dob"])
            if row.get("phone"):
                row["phone"] = normalize("phone", row["phone"])
            if row.get("sex"):
                row["sex"] = normalize("sex", row["sex"])
            _, _, created = upsert_patient(conn, row, "import")
            added += created
            matched += not created
    return {"rows": len(rows), "added": added, "matched_existing": matched, "skipped": skipped}


# ======================= drugs =======================

def list_drugs(q: str = "", limit: int = 300) -> list[dict]:
    sql, args = "SELECT * FROM drugs", []
    if q:
        like = f"%{q.lower()}%"
        sql += " WHERE lower(brand_name) LIKE ? OR lower(generic_name) LIKE ? OR ndc LIKE ? OR hcpcs LIKE ?"
        args = [like] * 4
    sql += " ORDER BY lower(coalesce(brand_name, generic_name)) LIMIT ?"
    with _lock, _connect() as conn:
        return [dict(r) for r in conn.execute(sql, args + [limit]).fetchall()]


def count_drugs() -> int:
    with _lock, _connect() as conn:
        return conn.execute("SELECT COUNT(*) FROM drugs").fetchone()[0]


def match_drug(name: str | None, limit: int = 3) -> list[dict]:
    """Find drugs whose brand or generic name matches the first word(s) of the extracted name.
    The clinic's own entries (starter list, manual, formulary import) rank above FDA rows, and
    FDA rows are collapsed so one drug doesn't fill the list with every package/labeler."""
    if not name:
        return []
    words = re.findall(r"[a-z][a-z\-]{2,}", name.lower())
    if not words:
        return []
    with _lock, _connect() as conn:
        for probe in (" ".join(words[:2]), words[0]):
            rows = conn.execute(
                "SELECT * FROM drugs WHERE lower(brand_name) = ? OR lower(generic_name) = ? "
                "OR lower(brand_name) LIKE ? OR lower(generic_name) LIKE ? "
                "ORDER BY CASE WHEN source LIKE 'FDA%' THEN 1 ELSE 0 END, "
                "CASE WHEN lower(brand_name) = ? OR lower(generic_name) = ? THEN 0 ELSE 1 END LIMIT 200",
                (probe, probe, probe + "%", probe + "%", probe, probe)).fetchall()
            out, seen = [], set()
            for r in rows:
                key = (_norm(r["brand_name"]), _norm(r["generic_name"]))
                if key in seen:
                    continue
                seen.add(key)
                out.append(dict(r))
                if len(out) == limit:
                    break
            if out:
                return out
    return []


def save_drug(data: dict, did: int | None = None) -> int:
    vals = [(str(data.get(c)).strip() or None) if data.get(c) is not None else None for c in DRUG_COLS]
    with _lock, _connect() as conn:
        if did is None:
            return conn.execute(f"INSERT INTO drugs ({', '.join(map(_q, DRUG_COLS))}, source, updated_at) "
                                f"VALUES ({','.join('?' * len(DRUG_COLS))},'manual',?)", [*vals, _now()]).lastrowid
        if not conn.execute(f"UPDATE drugs SET {', '.join(_q(c) + '=?' for c in DRUG_COLS)}, updated_at=? WHERE id=?",
                            [*vals, _now(), did]).rowcount:
            raise KeyError(did)
    return did


def delete_drug(did: int) -> bool:
    with _lock, _connect() as conn:
        return conn.execute("DELETE FROM drugs WHERE id=?", (did,)).rowcount > 0


def import_drugs(data: bytes, source: str) -> dict:
    rows = _read_table(data, _DRUG_ALIASES)
    rows = [r for r in rows if r.get("brand_name") or r.get("generic_name")][:300000]
    with _lock, _connect() as conn:
        conn.executemany(f"INSERT INTO drugs ({', '.join(map(_q, DRUG_COLS))}, source, updated_at) "
                         f"VALUES ({','.join('?' * len(DRUG_COLS))},?,?)",
                         [[r.get(c) for c in DRUG_COLS] + [source[:60], _now()] for r in rows])
    return {"added": len(rows)}


def replace_fda_drugs(rows: list[dict], info: dict) -> dict:
    """Swap in a fresh FDA copy. Clinic entries (starter list, manual, formulary imports) are untouched."""
    with _lock, _connect() as conn:
        removed = conn.execute("DELETE FROM drugs WHERE source LIKE 'FDA%'").rowcount
        label = f"FDA NDC {info.get('fda_last_updated') or ''}".strip()
        conn.executemany(f"INSERT INTO drugs ({', '.join(map(_q, DRUG_COLS))}, source, updated_at) "
                         f"VALUES ({','.join('?' * len(DRUG_COLS))},?,?)",
                         [[r.get(c) for c in DRUG_COLS] + [label, info["fda_synced_at"]] for r in rows])
        for k, v in info.items():
            conn.execute("INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)", (k, str(v)))
    return {"added": len(rows), "replaced": removed, **info}


def get_meta() -> dict:
    with _lock, _connect() as conn:
        return {r["key"]: r["value"] for r in conn.execute("SELECT key, value FROM meta")}


# ======================= records =======================

def save(fields: dict, lists: dict, other_fields: list, user: str, file_type: str, pages: int,
         remove_pii: bool = False) -> dict:
    with _lock, _connect() as conn:
        pid = code = None
        created = False
        p = patient_from_fields(fields)
        if p.get("last_name") or p.get("member_id"):
            pid, code, created = upsert_patient(conn, p, "document")
        cols = ["created_at", "reviewed_by", "source_file_type", "pages", "patient_id", "patient_code"]
        vals: list = [_now(), user, file_type, pages, pid, code]
        for f in FIELD_LIST:
            cols.append(f.name)
            vals.append(fields.get(f.name))
        for lname in LISTS:
            cols.append(lname)
            vals.append(json.dumps(lists.get(lname, [])))
        cols.append("other_fields")
        vals.append(json.dumps(other_fields))
        rid = conn.execute(f"INSERT INTO records ({','.join(map(_q, cols))}) VALUES ({','.join('?' * len(cols))})",
                           vals).lastrowid
    if remove_pii:
        deidentify_record(rid)
    return {"id": rid, "patient_code": code, "new_patient": created}


def _row_to_dict(r: sqlite3.Row) -> dict:
    d = dict(r)
    for c in JSON_COLS:
        d[c] = json.loads(d[c]) if d.get(c) else []
    return d


def list_records(limit: int = 500) -> list[dict]:
    with _lock, _connect() as conn:
        rows = conn.execute("SELECT * FROM records ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
    return [_row_to_dict(r) for r in rows]


def get(record_id: int) -> dict | None:
    with _lock, _connect() as conn:
        r = conn.execute("SELECT * FROM records WHERE id = ?", (record_id,)).fetchone()
    return _row_to_dict(r) if r else None


def delete(record_id: int) -> bool:
    with _lock, _connect() as conn:
        return conn.execute("DELETE FROM records WHERE id = ?", (record_id,)).rowcount > 0


def deidentify_record(record_id: int) -> bool:
    rec = get(record_id)
    if not rec:
        return False
    upd = deid.deidentify(rec)
    for c in JSON_COLS:
        upd[c] = json.dumps(upd.get(c, []))
    with _lock, _connect() as conn:
        conn.execute(f"UPDATE records SET {', '.join(_q(k) + '=?' for k in upd)} WHERE id=?",
                     [*upd.values(), record_id])
    return True


def deidentify_all() -> int:
    with _lock, _connect() as conn:
        ids = [r["id"] for r in conn.execute("SELECT id FROM records WHERE coalesce(deidentified,0)=0")]
    for rid in ids:
        deidentify_record(rid)
    return len(ids)


def to_csv(deidentified: bool = False) -> str:
    """Flat CSV: one row per record; list/other columns serialized as JSON.
    deidentified=True drops patient identifiers from the export without changing stored records."""
    buf = io.StringIO()
    cols = META_COLS + [f.name for f in FIELD_LIST if not (deidentified and f.name in PATIENT_PII)] + JSON_COLS
    if deidentified:
        cols.insert(cols.index("patient_code") + 1, "birth_year")
    w = csv.writer(buf)
    w.writerow(cols)
    for r in list_records(limit=1000000):
        if deidentified and not r.get("deidentified"):
            r = {**r, **deid.deidentify(r)}
        if deidentified:
            r["birth_year"] = r.get("patient_dob")
        w.writerow([_csv_safe(json.dumps(r.get(c)) if c in JSON_COLS else r.get(c)) for c in cols])
    return buf.getvalue()
