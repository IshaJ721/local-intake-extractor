"""Local text extraction: pypdf for digital PDFs, Tesseract OCR for scans/images.

Everything happens in memory; no temp files are written.
"""
import io
import re
import shutil
from dataclasses import dataclass, field

import pypdfium2 as pdfium
from PIL import Image, ImageSequence
from pypdf import PdfReader

from . import config

MIN_CHARS_PER_PAGE = 40  # below this, treat the page as scanned and OCR it
OCR_DPI_SCALE = 300 / 72


@dataclass
class ExtractedText:
    text: str
    pages: int
    ocr_pages: list[int] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)


def tesseract_available() -> bool:
    return shutil.which("tesseract") is not None


def _ocr_image(img: Image.Image) -> str:
    import pytesseract  # imported lazily so the app starts without tesseract

    return pytesseract.image_to_string(img.convert("L"))


def extract(data: bytes, filename: str) -> ExtractedText:
    name = filename.lower()
    if data[:5] == b"%PDF-" or name.endswith(".pdf"):
        return _extract_pdf(data)
    if name.endswith((".png", ".jpg", ".jpeg", ".tif", ".tiff")):
        if not tesseract_available():
            raise ValueError("Image upload requires Tesseract, which is not installed.")
        # Faxes are usually multi-page TIFFs: OCR every frame.
        img = Image.open(io.BytesIO(data))
        chunks, n = [], 0
        for n, frame in enumerate(ImageSequence.Iterator(img), start=1):
            if n > config.MAX_PAGES:
                raise ValueError(f"Image has more than {config.MAX_PAGES} pages.")
            chunks.append(f"--- page {n} ---\n{_ocr_image(frame.copy()).strip()}")
        return ExtractedText(text="\n\n".join(chunks), pages=n, ocr_pages=list(range(1, n + 1)))
    if name.endswith(".txt"):
        return ExtractedText(text=data.decode("utf-8", errors="replace"), pages=1)
    raise ValueError("Unsupported file type. Upload a PDF, PNG, JPG, TIFF, or TXT.")


def _extract_pdf(data: bytes) -> ExtractedText:
    reader = PdfReader(io.BytesIO(data))
    if reader.is_encrypted:
        raise ValueError("Encrypted PDFs are not supported.")
    n = len(reader.pages)
    if n > config.MAX_PAGES:
        raise ValueError(f"PDF has {n} pages; limit is {config.MAX_PAGES}.")

    result = ExtractedText(text="", pages=n)
    pdf = None
    chunks = []
    for i, page in enumerate(reader.pages):
        text = (page.extract_text() or "").strip()
        if len(text) < MIN_CHARS_PER_PAGE:
            if tesseract_available():
                pdf = pdf or pdfium.PdfDocument(data)
                bitmap = pdf[i].render(scale=OCR_DPI_SCALE)
                text = _ocr_image(bitmap.to_pil()).strip()
                result.ocr_pages.append(i + 1)
            else:
                result.warnings.append(
                    f"Page {i + 1} looks scanned but Tesseract is not installed; skipped OCR."
                )
        chunks.append(f"--- page {i + 1} ---\n{text}")
    if pdf is not None:
        pdf.close()

    # Fillable PDFs (e.g. the Texas standard PA forms) keep typed answers in AcroForm fields,
    # which page text extraction does not include.
    filled = _form_field_values(reader)
    if filled:
        chunks.append("--- filled form fields ---\n" + "\n".join(f"{k}: {v}" for k, v in filled))
    result.text = "\n\n".join(chunks)
    return result


_HEADING = re.compile(r"^\s*(section\s+[ivx]+\b.*|[A-Z][A-Z /&’'-]{6,} INFORMATION)\s*$", re.I)


def _headings(page) -> list[tuple[float, str]]:
    """(y, text) of section headings on a page, so ambiguous field names ('Name', 'Name_2')
    can be labeled with the section they sit under."""
    found: list[tuple[float, str]] = []

    def visit(text, cm, tm, *_):
        for line in text.splitlines():
            if _HEADING.match(line) and len(line) < 80:
                found.append((tm[5] * cm[3] + cm[5], line.strip()))

    try:
        page.extract_text(visitor_text=visit)
    except Exception:
        pass
    return found


def _attr(annot, key):
    while annot is not None:
        if key in annot:
            return annot[key]
        annot = annot.get("/Parent")
        annot = annot.get_object() if annot is not None else None
    return None


def _form_field_values(reader: PdfReader) -> list[tuple[str, str]]:
    out = []
    for pno, page in enumerate(reader.pages, start=1):
        annots = page.get("/Annots")
        if not annots:
            continue
        heads = None
        for ref in annots.get_object():
            a = ref.get_object()
            if a.get("/Subtype") != "/Widget":
                continue
            v = _attr(a, "/V")
            if v is None:
                continue
            v = str(v).strip()
            if not v or v in ("/Off", "Off"):
                continue
            if v.startswith("/"):  # checkbox/radio export value like /Yes
                v = v[1:]
            label = str(_attr(a, "/TU") or _attr(a, "/T") or "field").strip().rstrip(":")
            if heads is None:
                heads = _headings(page)
            y = float(a["/Rect"][3]) if "/Rect" in a else 0.0
            above = [h for h in heads if h[0] >= y - 2]
            section = min(above, key=lambda h: h[0])[1] if above else ""
            out.append((f"p{pno} {section} > {label}" if section else f"p{pno} {label}", v))
    return out


# ---------- page images for the review viewer (in memory, returned as data URLs) ----------

VIEW_WIDTH = 1100  # px; sharp enough to read, small enough to send to the browser


def _to_data_url(img: Image.Image) -> str:
    import base64

    img = img.convert("L") if img.mode not in ("L", "RGB") else img
    if img.width > VIEW_WIDTH:
        img = img.resize((VIEW_WIDTH, round(img.height * VIEW_WIDTH / img.width)), Image.LANCZOS)
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=78, optimize=True)
    return "data:image/jpeg;base64," + base64.b64encode(buf.getvalue()).decode()


def render_pages(data: bytes, filename: str) -> list[str]:
    """Render each page to a JPEG data URL for side-by-side review. Nothing touches disk."""
    name = filename.lower()
    pages: list[str] = []
    try:
        if data[:5] == b"%PDF-" or name.endswith(".pdf"):
            pdf = pdfium.PdfDocument(data)
            try:
                for i in range(min(len(pdf), config.MAX_PAGES)):
                    page = pdf[i]
                    scale = VIEW_WIDTH / page.get_width()
                    pages.append(_to_data_url(page.render(scale=scale, may_draw_forms=True).to_pil()))
            finally:
                pdf.close()
        elif name.endswith((".png", ".jpg", ".jpeg", ".tif", ".tiff")):
            img = Image.open(io.BytesIO(data))
            for n, frame in enumerate(ImageSequence.Iterator(img)):
                if n >= config.MAX_PAGES:
                    break
                pages.append(_to_data_url(frame.copy()))
    except Exception:
        return []  # the viewer falls back to the extracted text
    return pages
