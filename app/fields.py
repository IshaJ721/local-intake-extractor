"""Single source of truth for what we extract and store.

Prior-authorization forms vary by state and payer (Texas standard Rx PA, Texas health-care-services
PA, payer-specific forms like Archimedes or BCBS). We use one canonical schema covering the union
of common fields, plus:
  - LISTS: repeating rows (drugs tried, labs, services, compound ingredients)
  - "other_fields": any labeled field on the form that isn't in the canonical schema
    (state- or payer-specific questions), kept as label/value pairs so nothing is lost.

Scalar fields come back from the model as plain strings (or null). The schema is kept flat on
purpose: nested {value, source} objects doubled output tokens and slowed constrained decoding.
Source lines are located in code instead (validators.find_source).
"""
from dataclasses import dataclass


@dataclass(frozen=True)
class Field:
    name: str
    label: str
    section: str
    type: str = "text"  # text|date|npi|phone|state|zip|sex|number|icd|ndc|hcpcs|bin|pcn|yesno|enum
    hint: str = ""


_F = Field
FIELD_LIST: list[Field] = [
    # Form / submission
    _F("form_type", "Form type", "Form", "enum",
       "One of: rx_prior_auth, service_prior_auth, prescription, fax_cover, other"),
    _F("form_title", "Form title", "Form", hint="Title printed on the form"),
    _F("form_state", "Form state", "Form", "state", "State whose standard form this is, if stated (e.g. TX)"),
    _F("issuer_name", "Issuer / plan / PBM", "Form", hint="Insurer, health plan or PBM the request is sent to"),
    _F("issuer_phone", "Issuer phone", "Form", "phone"),
    _F("issuer_fax", "Issuer fax", "Form", "phone"),
    _F("request_date", "Request date", "Form", "date"),
    _F("review_type", "Review type", "Form", "enum", "standard or urgent"),
    _F("request_type", "Request type", "Form", "enum", "initial or renewal"),
    _F("prev_auth_number", "Previous auth #", "Form"),
    # Patient
    _F("patient_first_name", "First name", "Patient"),
    _F("patient_middle_initial", "Middle initial", "Patient"),
    _F("patient_last_name", "Last name", "Patient"),
    _F("patient_dob", "Date of birth", "Patient", "date"),
    _F("patient_sex", "Sex", "Patient", "sex", "M, F, O (other) or U (unknown)"),
    _F("patient_phone", "Phone", "Patient", "phone"),
    _F("patient_address_line1", "Address", "Patient"),
    _F("patient_city", "City", "Patient"),
    _F("patient_state", "State", "Patient", "state"),
    _F("patient_zip", "ZIP", "Patient", "zip"),
    _F("subscriber_name", "Subscriber (if different)", "Patient"),
    _F("patient_height", "Height", "Patient"),
    _F("patient_weight", "Weight", "Patient"),
    _F("drug_allergies", "Drug allergies", "Patient"),
    # Insurance
    _F("insurance_member_id", "Member / Medicaid ID", "Insurance"),
    _F("insurance_group", "Group #", "Insurance"),
    _F("insurance_bin", "Rx BIN", "Insurance", "bin"),
    _F("insurance_pcn", "Rx PCN", "Insurance", "pcn"),
    # Prescriber / requesting provider
    _F("prescriber_name", "Name", "Prescriber"),
    _F("prescriber_npi", "NPI", "Prescriber", "npi"),
    _F("prescriber_tin", "TIN", "Prescriber"),
    _F("prescriber_specialty", "Specialty", "Prescriber"),
    _F("prescriber_clinic", "Clinic name", "Prescriber"),
    _F("prescriber_address_line1", "Address", "Prescriber"),
    _F("prescriber_city", "City", "Prescriber"),
    _F("prescriber_state", "State", "Prescriber", "state"),
    _F("prescriber_zip", "ZIP", "Prescriber", "zip"),
    _F("prescriber_phone", "Phone", "Prescriber", "phone"),
    _F("prescriber_fax", "Fax", "Prescriber", "phone"),
    _F("office_contact_name", "Office contact", "Prescriber"),
    _F("office_contact_phone", "Contact phone", "Prescriber", "phone"),
    # Service provider (services PA)
    _F("service_provider_name", "Service provider", "Service provider"),
    _F("service_provider_npi", "Service provider NPI", "Service provider", "npi"),
    _F("service_provider_specialty", "Specialty", "Service provider"),
    _F("service_provider_phone", "Phone", "Service provider", "phone"),
    _F("service_provider_fax", "Fax", "Service provider", "phone"),
    _F("pcp_name", "Primary care provider", "Service provider"),
    _F("service_setting", "Setting", "Service provider",
       hint="e.g. Inpatient, Outpatient, Provider Office, Home, DME"),
    # Medication
    _F("medication_name", "Drug name", "Medication"),
    _F("medication_strength", "Strength", "Medication"),
    _F("medication_route", "Route", "Medication"),
    _F("medication_frequency", "Dosing frequency / sig", "Medication"),
    _F("medication_quantity", "Quantity", "Medication", "number"),
    _F("medication_days_supply", "Days supply", "Medication", "number"),
    _F("therapy_duration", "Expected therapy duration", "Medication"),
    _F("therapy_status", "New or continuation", "Medication", "enum", "new or continuation"),
    _F("therapy_start_date", "Therapy start date", "Medication", "date"),
    _F("medication_ndc", "NDC", "Medication", "ndc"),
    _F("medication_hcpcs", "HCPCS", "Medication", "hcpcs"),
    _F("dose_per_administration", "Dose per administration", "Medication"),
    _F("device_name", "Device name", "Medication"),
    _F("compound_name", "Compound drug name", "Medication"),
    # Clinical
    _F("diagnosis_description", "Diagnosis", "Clinical"),
    _F("icd_version", "ICD version", "Clinical"),
    _F("icd_code", "ICD code", "Clinical", "icd"),
    _F("clinical_justification", "Justification / medical necessity", "Clinical",
       hint="Summary of the justification text, quoted from the document"),
    _F("chart_notes_attached", "Chart notes attached", "Clinical", "yesno"),
]
FIELDS: dict[str, Field] = {f.name: f for f in FIELD_LIST}

# Repeating sections: list name -> (label, columns)
LISTS: dict[str, tuple[str, list[str]]] = {
    "prior_drugs": ("Drugs previously tried", ["drug_name", "strength", "frequency", "dates", "response"]),
    "labs": ("Lab values", ["date", "test", "value"]),
    "services": ("Services requested", ["service", "code", "start_date", "end_date",
                                        "diagnosis", "icd_code"]),
    "compound_ingredients": ("Compound ingredients", ["ingredient", "ndc", "quantity"]),
}


def json_schema() -> dict:
    scalar = {"type": ["string", "null"]}
    props: dict = {name: scalar for name in FIELDS}
    for lname, (_, cols) in LISTS.items():
        props[lname] = {
            "type": "array",
            "items": {"type": "object",
                      "properties": {c: {"type": ["string", "null"]} for c in cols},
                      "required": cols},
        }
    props["other_fields"] = {
        "type": "array",
        "items": {"type": "object",
                  "properties": {"label": {"type": "string"}, "value": {"type": ["string", "null"]}},
                  "required": ["label", "value"]},
    }
    return {"type": "object", "properties": props, "required": list(props)}

# ---------- PII handling ----------
# Direct patient identifiers (HIPAA Safe Harbor categories: names, sub-state geography, dates,
# phone numbers, health plan beneficiary numbers). Removed by "Remove PII"; the patient ID stays.
PATIENT_PII = [
    "patient_first_name", "patient_middle_initial", "patient_last_name", "patient_dob",
    "patient_phone", "patient_address_line1", "patient_city", "patient_zip",
    "subscriber_name", "insurance_member_id",
]
# Other dates tied to the patient are reduced to the year.
PATIENT_DATES = [f.name for f in FIELD_LIST if f.type == "date" and f.name not in PATIENT_PII]
# Free-text fields that may mention the patient and get scrubbed.
FREE_TEXT = ["clinical_justification", "diagnosis_description", "drug_allergies", "medication_frequency"]

PATIENT_COLS = ["mrn", "first_name", "middle_initial", "last_name", "dob", "sex", "phone",
                "address_line1", "city", "state", "zip", "member_id", "group_no", "notes"]
PATIENT_PII_COLS = ["mrn", "first_name", "middle_initial", "last_name", "dob", "phone",
                    "address_line1", "city", "zip", "member_id", "notes"]
# record field -> patient column
RECORD_TO_PATIENT = {
    "patient_first_name": "first_name", "patient_middle_initial": "middle_initial",
    "patient_last_name": "last_name", "patient_dob": "dob", "patient_sex": "sex",
    "patient_phone": "phone", "patient_address_line1": "address_line1", "patient_city": "city",
    "patient_state": "state", "patient_zip": "zip", "insurance_member_id": "member_id",
    "insurance_group": "group_no",
}

DRUG_COLS = ["brand_name", "generic_name", "strength", "dosage_form", "route", "ndc", "rxcui",
             "hcpcs", "pa_required", "notes"]
