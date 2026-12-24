"""Patient registry, PII removal, and drug list. Synthetic data only."""
import csv
import io

from app import deid, store
from tests.test_app import H, client, login, upload_and_wait  # noqa: F401  (fixture)

FIELDS = {
    "patient_first_name": "Jordan", "patient_last_name": "Testperson", "patient_dob": "1980-04-12",
    "patient_phone": "5555550123", "patient_address_line1": "123 Example Ave", "patient_city": "Springfield",
    "patient_state": "TX", "patient_zip": "75001", "insurance_member_id": "ZZX000111222",
    "prescriber_name": "Avery Sample, MD", "prescriber_npi": "1234567893", "medication_name": "Erenumab",
    "request_date": "2026-11-03",
    "clinical_justification": "Jordan Testperson (DOB 04/12/1980, ph 555-555-0123) failed topiramate.",
}
LISTS = {"prior_drugs": [{"drug_name": "Topiramate", "dates": "01/2025-06/2025", "response": "Testperson reported fatigue"}]}
OTHER = [{"label": "Patient Name", "value": "Jordan Testperson"}, {"label": "Tried first-line agents?", "value": "Yes"}]


def save(c, fields=FIELDS, remove_pii=False):
    body = {"fields": fields, "lists": LISTS, "other_fields": OTHER, "confirmed": True, "remove_pii": remove_pii}
    r = c.post("/api/records", json=body, headers=H)
    assert r.status_code == 200, r.text
    return r.json()


def test_patient_created_and_linked(client):
    login(client)
    a = save(client)
    assert a["patient_code"] == "PT-000001" and a["new_patient"]
    # Same person (different case/punctuation) links to the same patient.
    b = save(client, {**FIELDS, "patient_last_name": "TESTPERSON", "insurance_member_id": "zzx-000111222"})
    assert b["patient_code"] == "PT-000001" and not b["new_patient"]
    c = save(client, {**FIELDS, "patient_first_name": "Riley", "patient_last_name": "Fakename", "insurance_member_id": "QQ1"})
    assert c["patient_code"] == "PT-000002"
    p = client.get("/api/patients?q=testperson").json()["rows"]
    assert len(p) == 1 and p[0]["records"] == 2


def test_remove_pii_record(client):
    login(client, "admin1")
    rid = save(client)["id"]
    assert client.post(f"/api/records/{rid}/remove-pii", headers=H).status_code == 200
    r = client.get(f"/api/records/{rid}").json()
    blob = str(r)
    for pii in ("Jordan", "Testperson", "5555550123", "(555) 555-0123", "555-555-0123", "ZZX000111222", "123 Example Ave",
                "Springfield", "75001", "04/12/1980", "1980-04-12"):
        assert pii not in blob, pii
    assert r["patient_code"] == "PT-000001" and r["deidentified"] == 1
    assert r["patient_dob"] == "1980"                       # birth year kept
    assert r["request_date"] == "2026"                      # other dates -> year
    assert r["prescriber_npi"] == "1234567893"              # provider data kept
    assert r["medication_name"] == "Erenumab"
    assert "failed topiramate" in r["clinical_justification"]
    assert r["prior_drugs"][0]["dates"] == "2025-2025"
    assert r["other_fields"][0]["value"] == deid.REDACTED and r["other_fields"][1]["value"] == "Yes"


def test_remove_pii_on_save_and_all(client):
    login(client)
    r = client.get(f"/api/records/{save(client, remove_pii=True)['id']}").json()
    assert r["deidentified"] == 1 and r["patient_last_name"] is None
    save(client)
    assert client.post("/api/records/remove-pii-all", headers=H).status_code == 403  # reviewer
    login(client, "admin1")
    assert client.post("/api/records/remove-pii-all", headers=H).json()["count"] == 1


def test_deidentified_csv_export(client):
    login(client, "admin1")
    save(client)
    text = client.get("/api/records.csv?deidentified=true").text
    assert "Testperson" not in text and "ZZX000111222" not in text and "5555550123" not in text and "555-0123" not in text
    row = next(csv.DictReader(io.StringIO(text)))
    assert row["patient_code"] == "PT-000001" and row["birth_year"] == "1980"
    assert "patient_last_name" not in row
    # The stored record is unchanged by a de-identified export.
    assert "Testperson" in client.get("/api/records.csv").text


def test_erase_patient_identity(client):
    login(client, "admin1")
    rid = save(client)["id"]
    pid = client.get("/api/patients").json()["rows"][0]["id"]
    assert client.post(f"/api/patients/{pid}/erase", headers=H).json()["records_deidentified"] == 1
    p = client.get(f"/api/patients/{pid}").json()
    assert p["erased"] == 1 and p["last_name"] is None and p["dob"] is None and p["patient_code"] == "PT-000001"
    assert client.get(f"/api/records/{rid}").json()["patient_last_name"] is None
    # An erased identity can't be matched again: the same person later gets a new ID.
    assert save(client)["patient_code"] == "PT-000002"


def test_patient_import_and_manual(client):
    login(client, "admin1")
    data = ("MRN,First Name,Last Name,Date of Birth,Gender,Phone Number,Member ID\n"
            "A100,Jordan,Testperson,4/12/1980,Female,(555) 555-0123,ZZX000111222\n"
            "A101,Riley,Fakename,09/30/1975,M,,\n"
            ",,,,,,\n")
    r = client.post("/api/patients/import", files={"file": ("p.csv", data, "text/csv")}, headers=H).json()
    assert r == {"rows": 2, "added": 2, "matched_existing": 0, "skipped": 0}
    rows = {p["mrn"]: p for p in client.get("/api/patients").json()["rows"]}
    assert rows["A100"]["dob"] == "04/12/1980" and rows["A100"]["sex"] == "F" and rows["A100"]["phone"] == "(555) 555-0123"
    # A document for an imported patient links to them.
    assert save(client)["patient_code"] == rows["A100"]["patient_code"]
    # Manual add / validation
    assert client.post("/api/patients", json={"data": {"first_name": "No"}}, headers=H).status_code == 422
    assert client.post("/api/patients", json={"data": {"last_name": "Person", "dob": "13/45/2000"}}, headers=H).status_code == 422
    assert client.post("/api/patients", json={"data": {"last_name": "Person", "dob": "01/02/2000"}}, headers=H).status_code == 200
    # Reviewer can't import.
    login(client)
    assert client.post("/api/patients/import", files={"file": ("p.csv", data, "text/csv")}, headers=H).status_code == 403


def test_drugs_seed_match_import(client):
    login(client, "admin1")
    assert client.get("/api/drugs").json()["total"] == len(store.SEED_DRUGS)
    assert store.match_drug("Erenumab 70 mg/mL")[0]["brand_name"] == "Aimovig"
    assert store.match_drug("AIMOVIG autoinjector")[0]["generic_name"] == "erenumab-aooe"
    assert store.match_drug("Unknownium") == []
    fda = ("PRODUCTID\tPRODUCTNDC\tPROPRIETARYNAME\tNONPROPRIETARYNAME\tDOSAGEFORMNAME\tROUTENAME\n"
           "x\t0000-0001\tTestabrand\ttestamab\tINJECTION\tSUBCUTANEOUS\n")
    r = client.post("/api/drugs/import", files={"file": ("product.txt", fda, "text/plain")}, headers=H)
    assert r.json() == {"added": 1}
    d = client.get("/api/drugs?q=testamab").json()["rows"][0]
    assert d["ndc"] == "0000-0001" and d["route"] == "SUBCUTANEOUS"
    assert client.post("/api/drugs", json={"data": {"brand_name": "Mydrug", "hcpcs": "J9999"}}, headers=H).status_code == 200
    assert client.post(f"/api/drugs/{d['id']}/delete", headers=H).status_code == 200
    assert client.post("/api/drugs/import", files={"file": ("x.csv", "foo,bar\n1,2\n", "text/csv")}, headers=H).status_code == 400


def test_extract_reports_matches(client, tmp_path, monkeypatch):
    from app import llm
    from scripts.make_dummy_docs import RX_LINES, digital_pdf
    from tests.test_app import fake_llm
    login(client)
    save(client)
    pdf = tmp_path / "d.pdf"
    digital_pdf(RX_LINES, pdf)

    def fake(text):
        out = fake_llm(text)
        out["fields"]["patient_first_name"] = {"value": "Jordan"}
        out["fields"]["medication_name"] = {"value": "Erenumab"}
        return out
    monkeypatch.setattr(llm, "extract_fields", fake)
    r = client.get(f"/api/inbox/{upload_and_wait(client, 'd.pdf', pdf.read_bytes())}").json()
    assert r["patient_match"]["patient_code"] == "PT-000001"
    assert r["drug_matches"][0]["brand_name"] == "Aimovig"
