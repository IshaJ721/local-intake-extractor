"""De-identification: strip patient identifiers from a record, keeping only the patient ID.

Follows the HIPAA Safe Harbor identifier list as far as this data goes (names, sub-state
geography, dates except year, phone numbers, plan member IDs, plus scrubbing those same values
out of free text). Prescriber and payer details are not patient identifiers and are kept.
This is a technical aid, not a compliance determination.
"""
import re
from datetime import date

from .fields import FREE_TEXT, LISTS, PATIENT_DATES, PATIENT_PII

REDACTED = "[REDACTED]"
_DATE_RE = re.compile(r"\b(\d{1,2})[/\-.](\d{1,2})[/\-.](\d{2,4})\b|\b(\d{4})-(\d{2})-(\d{2})\b|\b(\d{1,2})/(\d{4})\b")
_PHONE_RE = re.compile(r"\(?\b\d{3}\)?[\s.\-]?\d{3}[\s.\-]?\d{4}\b")
_SSN_RE = re.compile(r"\b\d{3}-\d{2}-\d{4}\b")
_EMAIL_RE = re.compile(r"\b[\w.+-]+@[\w-]+\.[\w.]+\b")
_IDENTITY_LABEL = re.compile(r"(patient|subscriber|member|first|last)\s*name|^\s*name\b|birth|dob|address|street|city|zip|phone|fax|e-?mail|member|"
                             r"medicaid|subscriber|ssn|social security|mrn|medical record|account", re.I)


def _year_only(m: re.Match) -> str:
    g = m.groups()
    if g[2]:
        y = g[2]
        return y if len(y) == 4 else ("19" if int(y) > (date.today().year % 100) else "20") + y
    return g[3] or g[7]


def _birth_year(dob: str | None) -> str | None:
    if not dob:
        return None
    m = re.search(r"\b(19|20)\d{2}\b", dob)
    if not m:
        return None
    y = int(m.group(0))
    return "90+" if date.today().year - y > 89 else str(y)  # Safe Harbor: ages over 89 aggregated


def _identifiers(rec: dict) -> list[str]:
    vals = []
    for k in ("patient_first_name", "patient_last_name", "subscriber_name", "insurance_member_id",
              "patient_address_line1"):
        v = rec.get(k)
        if v:
            vals.append(v)
            vals.extend(p for p in re.split(r"[\s,]+", v) if len(p) >= 3)
    return sorted({v for v in vals if v}, key=len, reverse=True)


def scrub_text(text: str | None, identifiers: list[str]) -> str | None:
    if not text:
        return text
    for ident in identifiers:
        text = re.sub(re.escape(ident), REDACTED, text, flags=re.I)
    text = _SSN_RE.sub(REDACTED, text)
    text = _EMAIL_RE.sub(REDACTED, text)
    text = _PHONE_RE.sub(REDACTED, text)
    return _DATE_RE.sub(_year_only, text)


def deidentify(rec: dict) -> dict:
    """Return the column updates that de-identify this record (fields, lists, other_fields)."""
    ids = _identifiers(rec)
    upd: dict = {name: None for name in PATIENT_PII}
    upd["patient_dob"] = _birth_year(rec.get("patient_dob"))  # birth year only
    for name in PATIENT_DATES:
        v = rec.get(name)
        upd[name] = (re.search(r"\d{4}", v).group(0) if v and re.search(r"\d{4}", v) else None)
    for name in FREE_TEXT:
        upd[name] = scrub_text(rec.get(name), ids)
    for lname, (_, cols) in LISTS.items():
        upd[lname] = [{c: scrub_text(row.get(c), ids) for c in cols} for row in rec.get(lname) or []]
    upd["other_fields"] = [
        {"label": o.get("label"), "value": REDACTED if _IDENTITY_LABEL.search(o.get("label") or "")
         else scrub_text(o.get("value"), ids)}
        for o in rec.get("other_fields") or []
    ]
    upd["deidentified"] = 1
    return upd
