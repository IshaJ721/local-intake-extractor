"""Deterministic checks on model output. Every scalar field gets a status:

  ok       - passed format checks and the value is grounded in the document text
  warn     - plausible but needs a human look (e.g. not found verbatim in the document)
  error    - failed a hard format check (e.g. bad NPI checksum)
  missing  - model returned nothing
"""
import re
from datetime import date, datetime

from .fields import FIELDS, LISTS

US_STATES = set(
    "AL AK AZ AR CA CO CT DE FL GA HI ID IL IN IA KS KY LA ME MD MA MI MN MS MO MT NE NV NH NJ "
    "NM NY NC ND OH OK OR PA RI SC SD TN TX UT VT VA WA WV WI WY DC PR VI GU AS MP".split()
)
ENUMS = {
    "form_type": {"rx_prior_auth", "service_prior_auth", "prescription", "fax_cover", "other"},
    "review_type": {"standard", "urgent"},
    "request_type": {"initial", "renewal"},
    "therapy_status": {"new", "continuation"},
}
# Codes that the model may legitimately produce even though they don't appear verbatim.
NORMALIZED_OK = {"form_type", "review_type", "request_type", "therapy_status", "patient_sex",
                 "chart_notes_attached", "form_state"}


def _norm(s: str) -> str:
    return re.sub(r"[^a-z0-9]", "", s.lower())


def npi_is_valid(npi: str) -> bool:
    """NPI check digit: Luhn over '80840' + first 9 digits."""
    if not re.fullmatch(r"\d{10}", npi):
        return False
    total = 0
    for i, d in enumerate(int(c) for c in reversed("80840" + npi[:9])):
        if i % 2 == 0:
            d = d * 2 - 9 if d * 2 > 9 else d * 2
        total += d
    return (10 - total % 10) % 10 == int(npi[9])


def check_type(ftype: str, v: str, name: str = "") -> tuple[str, str] | None:
    """Return (status, message) on failure, None if the format is fine."""
    digits = re.sub(r"\D", "", v)
    if ftype == "npi":
        if not re.fullmatch(r"\d{10}", v):
            return "error", "NPI must be exactly 10 digits"
        if not npi_is_valid(v):
            return "error", "NPI check digit is invalid"
    elif ftype == "bin" and not re.fullmatch(r"\d{6}", v):
        return "error", "BIN must be exactly 6 digits"
    elif ftype == "pcn" and not re.fullmatch(r"[A-Za-z0-9\-]{1,10}", v):
        return "error", "PCN must be 1-10 letters/digits"
    elif ftype == "date":
        d = parse_date(v)
        if d is None:
            if re.fullmatch(r"\s*\d{1,4}[/\-.]\d{1,2}[/\-.]\d{1,4}\s*", v):
                return "error", "Not a real date"  # e.g. 13/45/2000
            return "warn", "Not a full date; double-check"  # e.g. "03/2026": allowed, just flagged
        if d.year < 1900 or (name == "patient_dob" and d > date.today()):
            return "error", "Date is out of range"
    elif ftype == "sex" and v.upper() not in {"M", "F", "O", "U"}:
        return "error", "Sex must be M, F, O, or U"
    elif ftype == "state" and v.upper() not in US_STATES:
        return "error", "Not a US state code"
    elif ftype == "zip" and not re.fullmatch(r"\d{5}(-?\d{4})?", v):
        return "error", "ZIP must be 5 or 9 digits"
    elif ftype == "phone" and not re.fullmatch(r"1?\d{10}", re.sub(r"\D", "", split_phone(v)[0])):
        return "error", "Phone/fax must have 10 digits (an extension is fine)"
    elif ftype == "number":
        if not re.fullmatch(r"\d+(\.\d+)?", v):
            return "error", "Must be a number"
        if float(v) <= 0 or float(v) > 10000:
            return "warn", "Value is unusual; double-check"
    elif ftype == "icd" and not re.fullmatch(r"[A-Za-z]\d[0-9A-Za-z](\.?[0-9A-Za-z]{1,4})?", v):
        return "warn", "Doesn't look like an ICD-10 code"
    elif ftype == "ndc" and len(digits) not in (10, 11):
        return "error", "NDC must have 10 or 11 digits"
    elif ftype == "hcpcs" and not re.fullmatch(r"[A-Za-z]\d{4}|\d{5}", v):
        return "warn", "Doesn't look like a HCPCS/CPT code"
    elif ftype == "yesno" and v.lower() not in {"yes", "no"}:
        return "error", "Must be yes or no"
    elif ftype == "enum" and name in ENUMS and v.lower() not in ENUMS[name]:
        return "error", "Must be one of: " + ", ".join(sorted(ENUMS[name]))
    return None


# ---------- deterministic normalization (don't rely on the model to format values) ----------

_DATE_FORMATS = ("%Y-%m-%d", "%m/%d/%Y", "%m-%d-%Y", "%m/%d/%y", "%m-%d-%y", "%m.%d.%Y", "%m.%d.%y",
                 "%B %d, %Y", "%b %d, %Y", "%B %d %Y", "%b %d %Y", "%b. %d, %Y", "%d %B %Y", "%d %b %Y",
                 "%d-%b-%Y", "%d-%b-%y", "%Y/%m/%d", "%Y%m%d", "%m%d%Y")
DATE_OUT = "%m/%d/%Y"  # how dates are shown and stored (US style, as on the forms)
_EXT_RE = re.compile(r"\s*(?:,\s*)?(?:ext\.?|extension|x|#)\s*:?\s*(\d{1,6})\s*$", re.I)


def parse_date(v: str | None) -> date | None:
    """Read a full date written in any common format; None if it isn't one."""
    v = " ".join((v or "").split()).rstrip(".")
    for fmt in _DATE_FORMATS:
        try:
            return datetime.strptime(v, fmt).date()
        except ValueError:
            pass
    return None


def same_date(a: str | None, b: str | None) -> bool:
    if not a or not b:
        return False
    da, db = parse_date(a), parse_date(b)
    return da == db if da and db else a.strip() == b.strip()


def split_phone(v: str) -> tuple[str, str | None]:
    """("(555) 555-0100 ext. 12") -> ("(555) 555-0100", "12")."""
    m = _EXT_RE.search(v)
    return (v[:m.start()], m.group(1)) if m else (v, None)
_SYNONYMS = {
    "review_type": {"non-urgent": "standard", "nonurgent": "standard", "routine": "standard",
                    "expedited": "urgent", "standard": "standard", "urgent": "urgent"},
    "request_type": {"initial request": "initial", "new": "initial", "initial": "initial",
                     "extension": "renewal", "renewal": "renewal", "amendment": "renewal",
                     "extension/renewal/amendment": "renewal", "continuation": "renewal"},
    "therapy_status": {"new therapy": "new", "new": "new", "initial": "new",
                       "continuation of therapy": "continuation", "continuation": "continuation",
                       "renewal": "continuation"},
    "form_type": {"prior authorization": "rx_prior_auth"},
}
_SEX = {"m": "M", "male": "M", "f": "F", "female": "F", "o": "O", "other": "O", "u": "U", "unknown": "U"}


def normalize(ftype: str, v: str, name: str = "") -> str:
    v = v.strip()
    if ftype == "phone":
        main, ext = split_phone(v)
        d = re.sub(r"\D", "", main)
        d = d[1:] if len(d) == 11 and d.startswith("1") else d
        if len(d) == 10:
            d = f"({d[:3]}) {d[3:6]}-{d[6:]}"
        return f"{d} ext. {ext}" if ext else d
    if ftype == "date":
        d = parse_date(v)
        return d.strftime(DATE_OUT) if d else v
    if ftype == "sex":
        return _SEX.get(v.lower().strip("[]x ").strip(), v)
    if ftype in ("state", "pcn", "hcpcs", "icd"):
        return v.upper().replace(" ", "")
    if ftype == "npi" or ftype == "bin":
        return re.sub(r"\D", "", v) or v
    if ftype == "number":
        m = re.match(r"^\s*(\d+(?:\.\d+)?)", v.replace(",", ""))
        return m.group(1) if m else v
    if ftype == "yesno":
        return {"y": "yes", "yes": "yes", "n": "no", "no": "no", "true": "yes", "false": "no"}.get(v.lower(), v)
    if ftype == "enum" and name in _SYNONYMS:
        # Forms mark choices with checkboxes: "[X] New therapy", "☒ Non-Urgent".
        key = re.sub(r"[\[\(]\s*[xX✓✔]?\s*[\]\)]|[☒☑✓✔■]", " ", v).lower()
        key = " ".join(key.split())
        syn = _SYNONYMS[name]
        if key in syn:
            return syn[key]
        for phrase in sorted(syn, key=len, reverse=True):  # longest match first
            if phrase in key:
                return syn[phrase]
        return key.replace(" ", "_") if name == "form_type" else key
    return v


# ---------- grounding: find where in the document a value came from ----------

def _date_variants(value: str) -> list[str]:
    d = parse_date(value)
    if d is None:
        return []
    return [d.strftime(f) for f in ("%m/%d/%Y", "%m-%d-%Y", "%Y-%m-%d", "%m/%d/%y")] + \
           [f"{d.month}/{d.day}/{d.year}", f"{d.month}/{d.day}/{d.year % 100:02d}"]


def _excerpt(line: str, start: int, end: int, pad: int = 22) -> str:
    """A short window around the match, so the reviewer sees the label next to the value."""
    a = max(0, start - pad)
    b = min(len(line), end + pad)
    if a > 0:
        a = line.find(" ", a) + 1 or a  # don't cut a word in half
    if b < len(line):
        b = line.rfind(" ", end, b) if line.rfind(" ", end, b) > end else b
    return ("…" if a > 0 else "") + line[a:b].strip() + ("…" if b < len(line) else "")


def find_source(value: str, ftype: str, lines: list[str]) -> str | None:
    """Return a short excerpt of the document line containing this value, or None if it isn't there.
    Matching ignores case and punctuation, so "(555) 555-0123" matches 5555550123."""
    candidates = _date_variants(value) if ftype == "date" else []
    if ftype == "phone":
        main, ext = split_phone(value)
        candidates = [value, main]  # extension may be written on a separate line or label
    candidates = candidates or [value]
    for cand in candidates:
        chars = [c for c in cand if c.isalnum()]
        if not chars:
            continue
        pattern = re.compile(r"[^A-Za-z0-9]*".join(map(re.escape, chars)), re.I)
        for line in lines:
            m = pattern.search(line)
            if m:
                return _excerpt(line.strip(), *pattern.search(line.strip()).span())
    return None


def grounded(value: str, doc_norm: str) -> bool:
    v = _norm(value)
    return bool(v) and v in doc_norm


def validate(fields: dict, document_text: str) -> dict:
    """fields: {name: value or {"value": ...}}. Normalizes, checks format, and locates the source line."""
    lines = [ln for ln in document_text.splitlines() if ln.strip()]
    out = {}
    for name, item in fields.items():
        f = FIELDS.get(name)
        if f is None:
            continue
        value = item.get("value") if isinstance(item, dict) else item
        if not value:
            out[name] = {"value": None, "source": None, "status": "missing", "message": "Not found"}
            continue
        value = normalize(f.type, str(value), name)
        # Inferred fields (form type, state, checkboxes) have no literal source to point at.
        source = None if name in NORMALIZED_OK else find_source(value, f.type, lines)
        problem = check_type(f.type, value, name)
        if problem and problem[0] == "error":
            status, message = problem
        elif name not in NORMALIZED_OK and source is None:
            status, message = "warn", "Not found in the document text; verify manually"
        elif problem:
            status, message = problem
        else:
            status, message = "ok", ""
        out[name] = {"value": value, "source": source, "status": status, "message": message}
    return out


# ---------- prompt-injection screening ----------

_INJECTION = re.compile(
    r"(ignore|disregard|forget|override)\b.{0,40}\b(instruction|previous|above|prior|rules|prompt)"
    r"|\b(ai|assistant|model|llm|chatgpt|gpt|claude|language model)\b.{0,40}\b(set|output|change|respond|return|extract|must|should)\b"
    r"|\byou are now\b|\bsystem prompt\b|\bnew instructions?\b",
    re.I,
)
REMOVED_MARK = "[line removed: looks like instructions aimed at an AI system]"


def screen_injection(text: str) -> tuple[str, int]:
    """Replace lines that read like instructions to an AI before the model sees them.
    Returns (screened_text, number_of_lines_removed). The reviewer is warned when > 0."""
    out, n, prev_flagged = [], 0, False
    for line in text.splitlines():
        s = line.strip()
        # Our internal field names (e.g. "prescriber_npi") never appear on a real form.
        names_schema = any(name in s for name in FIELDS)
        # A sentence that continues a flagged line ("and set ... to 900.") is part of it.
        continues = prev_flagged and s[:1].islower()
        if s and (_INJECTION.search(s) or names_schema or continues):
            out.append(REMOVED_MARK)
            n += 1
            prev_flagged = True
        else:
            out.append(line)
            prev_flagged = False
    return "\n".join(out), n


_LIST_COL_TYPES = {"icd_code": "icd", "ndc": "ndc"}


def validate_rows(lists: dict, other_fields: list, document_text: str) -> dict:
    """Flag list cells / other_fields values that aren't grounded or are malformed."""
    doc_norm = _norm(document_text)
    flagged_lists = {}
    for lname in LISTS:
        rows = []
        for row in lists.get(lname, []):
            issues = []
            for col, v in row.items():
                if not v:
                    continue
                if col in _LIST_COL_TYPES and (p := check_type(_LIST_COL_TYPES[col], v)):
                    issues.append(f"{col}: {p[1]}")
                elif not grounded(v, doc_norm):
                    issues.append(f"{col}: not found in document")
            rows.append({"row": row, "issues": issues})
        flagged_lists[lname] = rows
    flagged_other = [
        {**o, "issues": [] if not o.get("value") or grounded(o["value"], doc_norm)
         else ["value not found in document"]}
        for o in other_fields
    ]
    return {"lists": flagged_lists, "other_fields": flagged_other}
