# Local Intake Extractor

Extracts data from prior-authorization forms, prescriptions, and faxes into a local records
table, **entirely on this machine**. No cloud APIs: PDF text via `pypdf`, OCR via
Tesseract, LLM via Ollama on `127.0.0.1`.

```
browser (127.0.0.1:8765) ──► Python process (FastAPI)
                               ├─ inbox (encrypted, AES-256; key in macOS Keychain) ─► background reader
                               ├─ pypdf / Tesseract OCR
                               ├─ Ollama 127.0.0.1:11434  (JSON-schema constrained output)
                               ├─ validators              (NPI checksum, BIN, DOB, grounding)
                               └─ human review ─► data/records.sqlite3 (0600) ─► Records tab / CSV
```

## Setup (macOS)

```bash
brew install ollama tesseract
ollama serve &                        # or open the Ollama app
ollama pull llama3.1:8b               # ~4.9 GB; any model works, see "Choosing a model"

python3 -m venv .venv
.venv/bin/pip install -r requirements.txt       # requirements-dev.txt for tests/samples
.venv/bin/python -m scripts.add_user alice --role admin   # admins can export CSV / delete
.venv/bin/python -m app.main                    # http://127.0.0.1:8765
```

Once the model is pulled, the app needs no network access. Turn on the firewall or
disconnect to confirm.

## Fields: one table for every state's form

PA forms differ by state and payer, so `app/fields.py` defines one combined set of fields
(form/issuer, patient, insurance, prescriber, service provider, medication, clinical), drawn
from the Texas standard Rx PA, the Texas health-care-services PA, and payer fax forms
(Archimedes, BCBS). Each reviewed document becomes one row in `records`:

- **Scalar fields** become one column each. Add a field to `FIELD_LIST` and the column is added automatically.
- **Repeating sections** (drugs tried, labs, services, compound ingredients) are stored as JSON columns.
- **Other fields** holds any labeled field that isn't in the main set (state- or payer-specific questions), so nothing is lost.

Fillable PDFs are handled: typed values in form fields are read and labeled with their section
("Section III – Patient Information > Name"). Multi-page fax TIFFs are OCR'd page by page.

## Tabs

- **Documents:** select several files at once. They're queued and read one at a time by the local model;
  review each as it becomes ready ("Save and review next"). The review shows whether the patient is
  already in the patient list and whether the drug is in the drug list.
- **Records:** every saved document. Admins can export CSV (with or without PII), remove PII from one
  record or all records, and delete records.
- **Patients:** the clinic's patients, each with a permanent ID (`PT-000001`). Documents link
  automatically by MRN, member ID + DOB, or name + DOB. Import an existing patient list from CSV
  (headers like First Name, Last Name, DOB, MRN, Member ID). "Erase identity" deletes a patient's
  identifying details everywhere and leaves only the ID.
- **Drugs:** local drug reference: the clinic's own entries (starter neurology list, manual adds,
  formulary CSV) plus the FDA NDC Directory (~57k human prescription drugs, with NDC, strength,
  route, dosage form and RxCUI). **Update from FDA** (admin) downloads the latest openFDA file from
  `download.open.fda.gov` and replaces the FDA rows; the clinic's entries are kept and rank first
  when matching. This is the app's only outbound connection and it sends no patient data. Matching
  during review is fully offline. On an air-gapped machine, download
  `drug-ndc-0001-of-0001.json.zip` elsewhere and use **Import file**.

### Remove PII

"Remove PII" (per record, all records, or a checkbox at save time) blanks the patient's name, address,
city, ZIP, phone, member ID and subscriber name. It reduces dates to the year (DOB becomes birth
year, or "90+" for ages over 89) and scrubs those values out of free text, lists and other fields.
The patient ID, state, clinical, drug, prescriber and payer data are kept. As long as the patient
list holds that patient's identity, records are pseudonymized (re-linkable through the ID); erasing
the identity in the Patients tab makes them de-identified. This follows the HIPAA Safe Harbor
identifier list as far as this data goes, but it's a technical aid; compliance staff should sign off.

## Testing with synthetic data

This repository contains **no real patient data**. `samples/` holds only fictional test
documents made by `scripts/make_dummy_docs.py` (patients like "Jordan Testperson", 555 phone
numbers, test member IDs), plus `samples/expected.json` with the values each should produce.
The clinic's records database (`data/`), user accounts (`users.json`) and audit log are
git-ignored and stay on the clinic's machine. Never commit real forms or faxes.

```bash
.venv/bin/pip install -r requirements-dev.txt
.venv/bin/python -m pytest -q                   # LLM stubbed; no Ollama needed
.venv/bin/python -m scripts.make_dummy_docs     # samples/: Rx PA (typed, scanned, fax TIFF, injection), services PA
.venv/bin/python -m scripts.benchmark --models llama3.1:8b qwen2.5:7b-instruct
```

`benchmark` prints per-field accuracy and how many wrong values the validators caught.
It never prints values. To benchmark on real documents, label them in an `expected.json`
in a separate folder outside the repo and pass `--dir`.

## Choosing a model

Set `OLLAMA_MODEL` to switch models. Benchmark a few on the synthetic set first, and
weigh accuracy against speed on the clinic's actual hardware. 7–8B models need about
8 GB of free RAM; larger models are more accurate but slower.

## Security controls

| Control | Where |
|---|---|
| Binds to 127.0.0.1 only; Host header must be localhost (blocks DNS rebinding) | `app/main.py` |
| Ollama URL must be loopback or the app refuses to start | `app/config.py` |
| Waiting documents (file, file name, extracted fields) stored encrypted with AES-256-GCM; key kept in the macOS Keychain, not with the data | `app/crypto.py`, `app/inbox.py` |
| Saving or discarding a document erases it (SQLite `secure_delete` overwrites it); page images are rebuilt in memory, never stored | `app/inbox.py`, `app/main.py` |
| Each person sees and opens only their own uploads | `app/inbox.py` |
| Login (scrypt hashes), 15-min idle timeout, HttpOnly/SameSite=Strict cookie; sessions survive restarts but only a SHA-256 of each token is stored | `app/auth.py` |
| CSRF: POSTs require `X-Intake` header; strict CSP, no external assets | `app/main.py` |
| Model treats doc as data, no tools, schema-constrained output | `app/llm.py` |
| Validators + "is this value actually in the document" grounding check | `app/validators.py` |
| Saving requires reviewer confirmation; invalid fields block saving | `app/main.py` |
| Only admins can export CSV or delete records; CSV is protected against formula injection | `app/main.py`, `app/store.py` |
| Fonts and logo bundled locally; the page loads nothing from the internet | `app/static/` |
| Audit log: who/when/counts only, no values | `app/audit.py` |

**Outside the app (clinic setup):** full-disk encryption (FileVault/BitLocker), OS user
accounts, outbound firewall, backups/retention policy for `data/`, and a compliance
review. `users.json`, `audit.log` and `data/` are git-ignored.
The DB is plain SQLite on an encrypted disk; switch to SQLCipher if per-file encryption is required.

## Document inbox

Uploads are kept on this machine until you save or discard them, so they're still there after a
page reload, signing out, or restarting the app. A background reader processes them one at a
time in upload order; a document interrupted by a restart is read again. Waiting documents are
encrypted, and the key is in the macOS Keychain under "local-intake-extractor" (the first upload
may ask you to allow access). **Losing that Keychain item makes waiting documents unreadable**;
saved records aren't affected. Nothing is erased automatically: a document waits until someone
saves or discards it.

## Not done yet / next steps

- Code lookups: ICD-10, NDC and HCPCS are format-checked only. Load offline code sets (ICD-10, RxNorm, NDC) to verify them.
- Desktop packaging (Tauri/Electron) if a browser tab isn't acceptable.
- DoseSpot hand-off: map record fields to the DoseSpot patient API.
- Benchmark against the clinic's real forms locally (label them in an `expected.json` outside the repo).

## Branding

Colors and type follow cnntexas.com: Open Sans for body text, Merriweather for headings, brand
navy `#1e5490` and the logo's secondary blues. Fonts are bundled under `app/static/fonts`
(SIL Open Font License).
