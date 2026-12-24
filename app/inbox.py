"""Server-side document inbox: uploads wait here (encrypted) until they're saved or discarded.

- The original file, its name and the extracted fields are stored encrypted (see crypto.py).
- Page images are never stored; they're rebuilt in memory when a document is opened.
- Saving or discarding erases the document (the database overwrites deleted content).
- Each person sees only their own uploads.
- One background thread reads documents in upload order, so it survives page reloads and
  sign-outs, and a restart picks up where it left off.
"""
import json
import threading
import time

from . import audit, crypto, pipeline, store

_wake = threading.Event()
_worker: threading.Thread | None = None
_worker_lock = threading.Lock()


def _now() -> str:
    return store._now()


def _enc_json(obj, label) -> bytes:
    return crypto.encrypt(json.dumps(obj).encode(), label)


def _dec_json(blob, label):
    return json.loads(crypto.decrypt(blob, label))


# ---------------- storage ----------------

def add(owner: str, filename: str, file_type: str, data: bytes) -> int:
    name_enc = crypto.encrypt(filename.encode(), "inbox:name")
    file_enc = crypto.encrypt(data, "inbox:file")
    with store._lock, store._connect() as conn:
        iid = conn.execute(
            "INSERT INTO inbox (owner, name_enc, file_type, status, file_enc, created_at, updated_at) "
            "VALUES (?,?,?,'queued',?,?,?)", (owner, name_enc, file_type, file_enc, _now(), _now())).lastrowid
    kick()
    return iid


def list_for(owner: str) -> list[dict]:
    with store._lock, store._connect() as conn:
        rows = conn.execute("SELECT id, name_enc, file_type, status, error, note, created_at FROM inbox "
                            "WHERE owner = ? ORDER BY id", (owner,)).fetchall()
    out = []
    for r in rows:
        try:
            name = crypto.decrypt(r["name_enc"], "inbox:name").decode()
        except crypto.CryptoError:
            name = "(unreadable)"
        out.append({"id": r["id"], "name": name, "file_type": r["file_type"], "status": r["status"],
                    "error": r["error"], "note": r["note"], "created_at": r["created_at"]})
    return out


def get_for(owner: str, iid: int) -> dict | None:
    """The full item (decrypted file bytes + extraction result) if it belongs to owner."""
    with store._lock, store._connect() as conn:
        r = conn.execute("SELECT * FROM inbox WHERE id = ? AND owner = ?", (iid, owner)).fetchone()
    if not r:
        return None
    item = {k: r[k] for k in ("id", "file_type", "status", "error", "note")}
    item["name"] = crypto.decrypt(r["name_enc"], "inbox:name").decode()
    item["data"] = crypto.decrypt(r["file_enc"], "inbox:file") if r["file_enc"] else None
    item["result"] = _dec_json(r["result_enc"], "inbox:result") if r["result_enc"] else None
    return item


def retry(owner: str, iid: int) -> bool:
    with store._lock, store._connect() as conn:
        n = conn.execute("UPDATE inbox SET status='queued', error=NULL, updated_at=? "
                         "WHERE id=? AND owner=? AND status='error' AND file_enc IS NOT NULL",
                         (_now(), iid, owner)).rowcount
    kick()
    return bool(n)


def remove(owner: str, iid: int) -> bool:
    """Discard: erase the document entirely. A document being read right now can't be removed."""
    with store._lock, store._connect() as conn:
        return bool(conn.execute("DELETE FROM inbox WHERE id=? AND owner=? AND status != 'extracting'",
                                 (iid, owner)).rowcount)


def mark_saved(owner: str, iid: int, note: str) -> bool:
    """After saving a record: erase the file and extracted data, keep only the name and a note."""
    with store._lock, store._connect() as conn:
        return bool(conn.execute(
            "UPDATE inbox SET status='saved', note=?, file_enc=NULL, result_enc=NULL, updated_at=? "
            "WHERE id=? AND owner=? AND status='ready'", (note, _now(), iid, owner)).rowcount)


def clear_finished(owner: str) -> int:
    with store._lock, store._connect() as conn:
        return conn.execute("DELETE FROM inbox WHERE owner=? AND status='saved'", (owner,)).rowcount


# ---------------- worker ----------------

def _claim():
    with store._lock, store._connect() as conn:
        r = conn.execute("SELECT id, owner, name_enc, file_type, file_enc FROM inbox "
                         "WHERE status='queued' ORDER BY id LIMIT 1").fetchone()
        if r:
            conn.execute("UPDATE inbox SET status='extracting', updated_at=? WHERE id=?", (_now(), r["id"]))
        return r


def _finish(iid: int, status: str, result=None, error=None):
    with store._lock, store._connect() as conn:
        conn.execute("UPDATE inbox SET status=?, result_enc=?, error=?, updated_at=? WHERE id=?",
                     (status, _enc_json(result, "inbox:result") if result is not None else None,
                      error, _now(), iid))


def process_one() -> bool:
    """Read the next waiting document. Returns False when nothing is waiting."""
    r = _claim()
    if not r:
        return False
    try:
        name = crypto.decrypt(r["name_enc"], "inbox:name").decode()
        result = pipeline.run(crypto.decrypt(r["file_enc"], "inbox:file"), name)
    except pipeline.PipelineError as e:
        _finish(r["id"], "error", error=str(e))
        audit.log(r["owner"], "extract", result=e.result, file_type=r["file_type"])
        return True
    except Exception as e:  # never let one bad file stop the worker
        _finish(r["id"], "error", error=f"Couldn't read this document ({type(e).__name__}).")
        audit.log(r["owner"], "extract", result="failed", file_type=r["file_type"])
        return True
    counts = {s: sum(1 for f in result["fields"].values() if f["status"] == s)
              for s in ("ok", "warn", "error", "missing")}
    _finish(r["id"], "ready", result=result)
    audit.log(r["owner"], "extract", result="ok", file_type=r["file_type"], pages=result["pages"],
              ocr_pages=len(result["ocr_pages"]), injection_lines=result["injection_lines"], **counts)
    return True


def _loop():
    while True:
        try:
            while process_one():
                pass
        except Exception:
            time.sleep(5)  # e.g. database briefly unavailable; try again
        _wake.wait(timeout=30)
        _wake.clear()


def start() -> None:
    """Start the worker once. Documents left half-read by a crash or restart go back in line."""
    global _worker
    with _worker_lock:
        if _worker and _worker.is_alive():
            return
        with store._lock, store._connect() as conn:
            conn.execute("UPDATE inbox SET status='queued' WHERE status='extracting'")
        _worker = threading.Thread(target=_loop, name="inbox-worker", daemon=True)
        _worker.start()


def kick() -> None:
    start()
    _wake.set()
