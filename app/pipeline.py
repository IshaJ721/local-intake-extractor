"""Reading one document: text/OCR -> injection screen -> local model -> validation.

Runs on the inbox worker thread, so a slow document never blocks the web app.
"""
from . import llm, text_extract, validators


class PipelineError(Exception):
    def __init__(self, message: str, result: str):
        super().__init__(message)
        self.result = result  # short code for the audit log


def run(data: bytes, filename: str) -> dict:
    try:
        doc = text_extract.extract(data, filename)
    except ValueError as e:
        raise PipelineError(str(e), "rejected") from e

    if not doc.text.strip() or all(not line.strip() or line.startswith("--- page")
                                   for line in doc.text.splitlines()):
        raise PipelineError("No text could be extracted. " + " ".join(doc.warnings), "no_text")

    # Lines that read like instructions to an AI never reach the model; the reviewer is told.
    text, removed = validators.screen_injection(doc.text)
    if removed:
        doc.warnings.append(f"{removed} line(s) looked like instructions aimed at an AI system and were "
                            "removed before extraction. Review this document carefully.")
    try:
        raw = llm.extract_fields(text)
    except llm.LLMError as e:
        raise PipelineError(str(e), "llm_error") from e

    rows = validators.validate_rows(raw["lists"], raw["other_fields"], text)
    return {
        "fields": validators.validate(raw["fields"], text),
        "lists": rows["lists"],
        "other_fields": rows["other_fields"],
        "document_text": text,
        "pages": doc.pages,
        "ocr_pages": doc.ocr_pages,
        "warnings": doc.warnings,
        "injection_lines": removed,
    }
