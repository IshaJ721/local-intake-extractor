"""FDA NDC sync. The real download is stubbed; a tiny synthetic openFDA-format zip stands in."""
import io
import json
import zipfile

from app import fda, store
from tests.test_app import H, client, login  # noqa: F401


def fake_zip(n_extra=0):
    results = [
        {"product_ndc": "55513-843", "brand_name": "AIMOVIG", "generic_name": "erenumab-aooe",
         "dosage_form": "INJECTION, SOLUTION", "route": ["SUBCUTANEOUS"], "product_type": "HUMAN PRESCRIPTION DRUG",
         "active_ingredients": [{"name": "ERENUMAB", "strength": "140 mg/mL"}], "labeler_name": "Amgen, Inc",
         "openfda": {"rxcui": ["2045627", "2045632", "2045636", "2045638"]}},
        {"product_ndc": "55513-841", "brand_name": "AIMOVIG", "generic_name": "erenumab-aooe",
         "dosage_form": "INJECTION, SOLUTION", "route": ["SUBCUTANEOUS"], "product_type": "HUMAN PRESCRIPTION DRUG",
         "active_ingredients": [{"name": "ERENUMAB", "strength": "70 mg/mL"}], "labeler_name": "Amgen, Inc"},
        {"product_ndc": "1111-1", "brand_name": "Pain Relief", "generic_name": "acetaminophen",
         "product_type": "HUMAN OTC DRUG"},
        {"product_ndc": "2222-2", "brand_name": "Neurozam", "generic_name": "testazepam",
         "product_type": "HUMAN PRESCRIPTION DRUG", "route": ["ORAL"], "dosage_form": "TABLET"},
    ]
    results += [{"product_ndc": f"9-{i}", "generic_name": f"drug{i}", "product_type": "HUMAN PRESCRIPTION DRUG"} for i in range(n_extra)]
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("drug-ndc-0001-of-0001.json", json.dumps({"meta": {"last_updated": "2026-12-01"}, "results": results}))
    return buf.getvalue()


def test_parse_keeps_prescription_only():
    rows, info = fda.parse_ndc_zip(fake_zip())
    assert [r["ndc"] for r in rows] == ["55513-843", "55513-841", "2222-2"]  # OTC dropped
    a = rows[0]
    assert a["strength"] == "140 mg/mL" and a["route"] == "SUBCUTANEOUS" and a["rxcui"] == "2045627, 2045632, 2045636"
    assert info["fda_last_updated"] == "2026-12-01" and info["fda_count"] == 3
    assert fda.is_openfda_zip(fake_zip()) and not fda.is_openfda_zip(b"brand,generic\n")


def test_sync_endpoint_replaces_fda_rows_keeps_clinic_rows(client, monkeypatch):
    login(client, "admin1")
    client.post("/api/drugs", json={"data": {"brand_name": "Clinic Special", "hcpcs": "J9999"}}, headers=H)
    starter = len(store.SEED_DRUGS) + 1
    monkeypatch.setattr(fda, "download_ndc", lambda: fake_zip(n_extra=5))
    r = client.post("/api/drugs/sync-fda", headers=H).json()
    assert r["added"] == 8 and r["replaced"] == 0
    # Re-sync replaces FDA rows instead of duplicating them.
    monkeypatch.setattr(fda, "download_ndc", lambda: fake_zip())
    r = client.post("/api/drugs/sync-fda", headers=H).json()
    assert r["added"] == 3 and r["replaced"] == 8
    d = client.get("/api/drugs").json()
    assert d["total"] == starter + 3
    assert d["fda"]["fda_last_updated"] == "2026-12-01" and d["fda"]["fda_count"] == "3"
    assert client.get("/api/drugs?q=Clinic Special").json()["rows"][0]["hcpcs"] == "J9999"


def test_matching_prefers_clinic_entries_and_dedupes(client, monkeypatch):
    login(client, "admin1")
    monkeypatch.setattr(fda, "download_ndc", fake_zip)
    client.post("/api/drugs/sync-fda", headers=H)
    m = store.match_drug("Aimovig 70 mg/mL autoinjector")
    assert m[0]["source"] == "starter list"            # clinic's entry first
    assert sum(1 for x in m if x["source"].startswith("FDA")) == 0  # same drug collapsed, not repeated
    m = store.match_drug("Neurozam 10 mg")             # only in FDA data
    assert m[0]["ndc"] == "2222-2" and m[0]["source"] == "FDA NDC 2026-12-01"


def test_sync_errors_and_permissions(client, monkeypatch):
    login(client)
    assert client.post("/api/drugs/sync-fda", headers=H).status_code == 403  # reviewer
    login(client, "admin1")

    def boom():
        raise fda.FDAError("Couldn't reach the FDA download site")
    monkeypatch.setattr(fda, "download_ndc", boom)
    r = client.post("/api/drugs/sync-fda", headers=H)
    assert r.status_code == 502 and "FDA" in r.json()["detail"]


def test_manual_zip_import(client):
    login(client, "admin1")
    r = client.post("/api/drugs/import", files={"file": ("drug-ndc.json.zip", fake_zip(), "application/zip")}, headers=H)
    assert r.status_code == 200 and r.json()["added"] == 3
    assert client.get("/api/drugs?q=neurozam").json()["rows"][0]["source"] == "FDA NDC 2026-12-01"
