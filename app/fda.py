"""FDA drug data (openFDA NDC Directory) synced into the local drug list.

This is the app's only outbound network call, and it's reference data only: it downloads the
FDA's public NDC file. No patient data, document content, or search terms are ever sent; drug
matching during review stays fully offline against the local copy. The call happens only when an
admin clicks "Update from FDA". On an air-gapped machine, download the same zip elsewhere and
use "Import file" instead.
"""
import io
import json
import zipfile
from datetime import datetime
from urllib.parse import urlparse

import httpx

FDA_NDC_URL = "https://download.open.fda.gov/drug/ndc/drug-ndc-0001-of-0001.json.zip"
_ALLOWED_HOST = "download.open.fda.gov"
_MAX_ZIP_BYTES = 150 * 1024 * 1024
KEEP_TYPES = {"HUMAN PRESCRIPTION DRUG"}  # PA requests are for prescription products


class FDAError(RuntimeError):
    pass


def download_ndc() -> bytes:
    u = urlparse(FDA_NDC_URL)
    if u.scheme != "https" or u.hostname != _ALLOWED_HOST:
        raise FDAError("FDA download URL is not the official openFDA host")
    try:
        with httpx.stream("GET", FDA_NDC_URL, timeout=httpx.Timeout(30, read=120), follow_redirects=False,
                          headers={"User-Agent": "local-intake-extractor"}) as r:
            r.raise_for_status()
            buf = io.BytesIO()
            for chunk in r.iter_bytes():
                buf.write(chunk)
                if buf.tell() > _MAX_ZIP_BYTES:
                    raise FDAError("FDA file is unexpectedly large; aborted")
            return buf.getvalue()
    except httpx.HTTPError as e:
        raise FDAError(f"Couldn't reach the FDA download site ({type(e).__name__}). "
                       "If this computer is firewalled, allow download.open.fda.gov or import the file manually.") from e


def is_openfda_zip(data: bytes) -> bool:
    if data[:2] != b"PK":
        return False
    try:
        names = zipfile.ZipFile(io.BytesIO(data)).namelist()
    except zipfile.BadZipFile:
        return False
    return any(n.startswith("drug-ndc") and n.endswith(".json") for n in names)


def _join(items, limit=None) -> str | None:
    items = [str(i).strip() for i in (items or []) if str(i).strip()]
    if limit:
        items = items[:limit]
    return ", ".join(items) or None


def parse_ndc_zip(data: bytes) -> tuple[list[dict], dict]:
    """Return (drug rows for the local table, metadata)."""
    try:
        z = zipfile.ZipFile(io.BytesIO(data))
        name = next(n for n in z.namelist() if n.endswith(".json"))
        doc = json.load(z.open(name))
    except (zipfile.BadZipFile, StopIteration, json.JSONDecodeError, KeyError) as e:
        raise FDAError("Not a valid openFDA NDC file") from e
    rows = []
    for p in doc.get("results", []):
        if p.get("product_type") not in KEEP_TYPES or not (p.get("brand_name") or p.get("generic_name")):
            continue
        ingredients = p.get("active_ingredients") or []
        rows.append({
            "brand_name": (p.get("brand_name") or "").strip() or None,
            "generic_name": (p.get("generic_name") or "").strip() or None,
            "strength": _join([i.get("strength") for i in ingredients], 4),
            "dosage_form": p.get("dosage_form"),
            "route": _join(p.get("route")),
            "ndc": p.get("product_ndc"),
            "rxcui": _join((p.get("openfda") or {}).get("rxcui"), 3),
            "hcpcs": None,
            "pa_required": None,
            "notes": p.get("labeler_name"),
        })
    meta = doc.get("meta") or {}
    info = {
        "fda_last_updated": meta.get("last_updated"),
        "fda_synced_at": datetime.now().isoformat(sep=" ", timespec="minutes"),
        "fda_count": len(rows),
    }
    return rows, info
