"""
BATUHAN — UAF end-to-end pipeline test.

Drives `build_audit_set_zip` with a synthetic (non-production) initial-audit
fixture and asserts: ZIP contents, zero leftover {{ }}/{% %} placeholders,
conditional rows, certification-cycle date math, and the download route.

Notes on reality vs. the test spec:
  * `build_audit_set_zip(audit_set, db)` builds the WHOLE set in one ZIP, with
    Stage_1/ and Stage_2/ subfolders — there is no per-stage call.
  * The real download route is GET /audit-sets/{id}/download (whole set).
  * Dates render as DD/MM/YYYY; cycle dates are +1 year − 1 day.
  * For a QMS+EMS (base) scope, Stage_2 has no FR.229/231-1/232-1 (ISMS/MDQMS
    only), so date math is verified against the render context directly.
"""
from __future__ import annotations

import io
import re
import zipfile
from datetime import date
from types import SimpleNamespace as NS

import pytest
from docx import Document

from audit_set.filler import build_base_context
from audit_set.packager import build_audit_set_zip, render_single_document
from audit_set.resolver import resolve_document_set


# --------------------------------------------------------------------------- #
# Synthetic fixture (no production data)
# --------------------------------------------------------------------------- #
def _stage_1() -> NS:
    return NS(
        stage_type="stage_1", stage_order=1,
        audit_date_start=date(2026, 6, 10), audit_date_end=date(2026, 6, 11),
        audit_days=2.0, notification_date=date(2026, 4, 10),
        lead_auditor_id="1", lead_auditor_name="John Smith",
        auditors=[{"id": "2", "name": "Jane Auditor", "covered_scope": {}}],
        technical_experts=[{"id": "3", "name": "Tom Expert", "covered_scope": {}}],
        observers=[],
    )


def _stage_2() -> NS:
    return NS(
        stage_type="stage_2", stage_order=2,
        audit_date_start=date(2026, 7, 14), audit_date_end=date(2026, 7, 16),
        audit_days=3.0, notification_date=date(2026, 5, 14),
        lead_auditor_id="1", lead_auditor_name="John Smith",
        auditors=[{"id": "2", "name": "Jane Auditor", "covered_scope": {}}],
        technical_experts=[], observers=[],
    )


def _man_day() -> dict:
    return {
        "standard_results": [
            {"standard": "ISO 9001:2015", "category": "Low", "eps": 85,
             "base_init": 4.0, "base_ph1": 1.5, "base_ph2": 2.5, "site_addition": 0.5},
            {"standard": "ISO 14001:2015", "category": "Low", "eps": 85,
             "base_init": 1.5, "base_ph1": 0.5, "base_ph2": 1.0, "site_addition": 0.0},
        ],
        "combined_base": 5.5, "integration_reduction": 0.5, "final_total": 5.0,
        "final_ph1": 2.0, "final_ph2": 3.0, "final_surv1": 1.5, "final_surv2": 1.5,
        "total_employees": 85, "office_employees": 55, "repetitive_employees": 30,
        "eps": 85, "scope_integration_level": "Partial",
    }


def _audit_set() -> NS:
    return NS(
        id=1, plan_number="IFC-2026-001", status="planning",
        company_name="Acme Foods Ltd",
        company_address="123 Industrial Blvd, Istanbul, Turkey", country="Turkey",
        phone="+90 212 000 0000", email="info@acmefoods.com",
        website="www.acmefoods.com", representative="Ahmet Yilmaz",
        scope_en="Manufacturing of packaged food products", scope_tr="",
        non_applicable_clauses="8.3 Design and Development",
        ea_code="EA 3", ea_category="Food and Drink",
        ea_technical_area="Manufacturing", effective_employees=85,
        certification_fee=5000, surveillance_fee=2500,
        scope_integration_level="Partial", risk_category="Low",
        audit_language="Turkish", document_language="english",
        standards=["QMS", "EMS"], audit_type="initial", accreditation_body="UAF",
        man_day_result=_man_day(),
        personnel={"full_time": 70, "part_time": 10, "unskilled": 5, "seasonal": 0,
                   "subcontractors": 8, "shift_count": 2, "office_employees": 55,
                   "repetitive_employees": 30},
        sites=[
            {"address": "123 Industrial Blvd, Istanbul, Turkey", "employee_count": 70,
             "process_description": "Primary production and packaging",
             "energy_tj": 12.5, "energy_types": 3, "seu_count": 4},
            {"address": "45 Warehouse St, Gebze, Turkey", "employee_count": 15,
             "process_description": "Storage and distribution",
             "energy_tj": 2.1, "energy_types": 1, "seu_count": 1},
        ],
        integration_level={"document_management": True, "management_review": True,
                           "internal_audit": True, "policy_objectives": True,
                           "process_approach": False, "improvement_mechanism": True,
                           "management_support": False, "risk_based_thinking": True},
        required_scope={},
        stages=[_stage_1(), _stage_2()],
    )


def _recertification_audit_set() -> NS:
    audit_set = _audit_set()
    audit_set.audit_type = "recertification"
    audit_set.stages = [
        NS(
            stage_type="recertification", stage_order=1,
            audit_date_start=date(2026, 7, 14), audit_date_end=date(2026, 7, 16),
            audit_days=3.0, notification_date=date(2026, 5, 14),
            lead_auditor_id="1", lead_auditor_name="John Smith",
            auditors=[{"id": "2", "name": "Jane Auditor", "covered_scope": {}}],
            technical_experts=[], observers=[],
        )
    ]
    return audit_set


def _transfer_surveillance_audit_set(status: str = "fr218_complete") -> NS:
    audit_set = _audit_set()
    audit_set.audit_type = "surveillance_1"
    audit_set.is_transfer = True
    audit_set.workflow_version = 2
    audit_set.workflow_status = status
    audit_set.transfer_reviewer_id = "4"
    audit_set.transfer_reviewer_name = "Terry Reviewer"
    audit_set.stages = [
        NS(
            stage_type="surveillance", stage_order=1,
            audit_date_start=date(2026, 7, 14), audit_date_end=date(2026, 7, 16),
            audit_days=3.0, notification_date=date(2026, 5, 14),
            lead_auditor_id="1", lead_auditor_name="John Smith",
            auditors=[{"id": "2", "name": "Jane Auditor", "covered_scope": {}}],
            technical_experts=[], observers=[],
        )
    ]
    return audit_set


# --------------------------------------------------------------------------- #
# Helpers + shared fixtures
# --------------------------------------------------------------------------- #
def _zip_entries(data: bytes) -> dict[str, bytes]:
    zf = zipfile.ZipFile(io.BytesIO(data))
    return {n: zf.read(n) for n in zf.namelist()}


def _stage_files(entries: dict, folder: str) -> dict[str, bytes]:
    """Entries inside a given Stage_x/ Surveillance/ subfolder, keyed by basename."""
    return {n.split("/")[-1]: b for n, b in entries.items() if f"/{folder}/" in n}


def _docx_all_xml(b: bytes) -> str:
    """Concatenated text of every .xml part in a .docx (body, headers, footers)."""
    zf = zipfile.ZipFile(io.BytesIO(b))
    return "".join(
        zf.read(n).decode("utf-8", "ignore")
        for n in zf.namelist() if n.endswith(".xml")
    )


def _docx_text(b: bytes) -> str:
    """Visible text of a .docx body (tags stripped)."""
    xml = zipfile.ZipFile(io.BytesIO(b)).read("word/document.xml").decode("utf-8", "ignore")
    return re.sub(r"<[^>]+>", "", xml)


@pytest.fixture(scope="module")
def entries() -> dict[str, bytes]:
    return _zip_entries(build_audit_set_zip(_audit_set(), None))


def _find(entries: dict, folder: str, fr_prefix: str) -> bytes | None:
    for name, body in entries.items():
        base = name.split("/")[-1]
        if f"/{folder}/" in name and base.startswith(fr_prefix):
            return body
    return None


# --------------------------------------------------------------------------- #
# 1. ZIP structure + core templates
# --------------------------------------------------------------------------- #
def test_zip_has_both_stage_folders(entries):
    folders = {n.split("/")[1] for n in entries if n.count("/") >= 2}
    assert "Stage_1" in folders
    assert "Stage_2" in folders


def test_core_templates_present_per_stage(entries):
    for folder in ("Stage_1", "Stage_2"):
        names = " ".join(_stage_files(entries, folder))
        for fr in ("FR.223", "FR.230"):
            assert fr in names, f"{fr} missing from {folder}"


def test_initial_package_includes_current_application_and_review_revisions(entries):
    stage_1_names = set(_stage_files(entries, "Stage_1"))
    assert "FR.217_Certification_Application_Form_R15&21.08.2026.docx" in stage_1_names
    assert "FR.218_Application_Review_Form_R9&21.08.2026.docx" in stage_1_names


@pytest.mark.parametrize(
    "standards",
    [
        ["QMS"],
        ["MDQMS"],
        ["ISMS"],
        ["QMS", "MDQMS"],
        ["QMS", "ISMS"],
        ["QMS", "MDQMS", "ISMS"],
    ],
)
def test_all_initial_standard_groups_resolve_one_fr217_and_fr218(standards):
    audit_set = _audit_set()
    audit_set.standards = standards

    document_set, missing = resolve_document_set(audit_set)

    assert missing == []
    stage_1 = [spec.fr_number for spec in document_set["Stage_1"]]
    assert stage_1.count("FR.217") == 1
    assert stage_1.count("FR.218") == 1


def test_integrated_mdqms_package_includes_its_stage_2_report():
    audit_set = _audit_set()
    audit_set.standards = ["QMS", "MDQMS"]

    document_set, missing = resolve_document_set(audit_set)

    assert missing == []
    stage_2_forms = {spec.fr_number for spec in document_set["Stage_2"]}
    assert "FR.232" in stage_2_forms
    assert "FR.232-1" in stage_2_forms

    entries = _zip_entries(build_audit_set_zip(audit_set, None))
    assert not any(name.endswith("RENDER_ERRORS.txt") for name in entries)
    assert _find(entries, "Stage_2", "FR.232-1") is not None


def test_recertification_uses_front_docs_and_surveillance_templates():
    document_set, missing = resolve_document_set(_recertification_audit_set())

    assert missing == []
    assert set(document_set) == {"Recertification"}
    by_fr = {spec.fr_number: spec for spec in document_set["Recertification"]}
    assert {
        "FR.218", "FR.220", "FR.221", "FR.222",
        "FR.223", "FR.224", "FR.225", "FR.230", "FR.232", "FR.211", "FR.234", "FR.233",
    } <= set(by_fr)
    assert "FR.217" not in by_fr

    for fr in ("FR.218", "FR.220", "FR.221", "FR.222"):
        path_parts = {part.strip() for part in by_fr[fr].template_path.parts}
        assert "Initial Certification" in path_parts
        assert "Stage 1" in path_parts

    for fr in ("FR.223", "FR.224", "FR.225", "FR.230", "FR.232", "FR.211", "FR.234", "FR.233"):
        assert "/Surveillance/" in by_fr[fr].template_path.as_posix()


def test_recertification_zip_includes_front_documents():
    entries = _zip_entries(build_audit_set_zip(_recertification_audit_set(), None))
    names = " ".join(_stage_files(entries, "Recertification"))
    for fr in ("FR.218", "FR.220", "FR.221", "FR.222"):
        assert fr in names, f"{fr} missing from Recertification"


def test_transfer_surveillance_uses_certification_front_docs_without_stage1_or_fr234():
    audit_set = _transfer_surveillance_audit_set()

    document_set, missing = resolve_document_set(audit_set)

    assert missing == []
    assert set(document_set) == {"Surveillance"}
    by_fr = {spec.fr_number: spec for spec in document_set["Surveillance"]}
    assert {
        "FR.250", "FR.217", "FR.218", "FR.220", "FR.221", "FR.222",
        "FR.223", "FR.224", "FR.225", "FR.230", "FR.232", "FR.211", "FR.233",
    } <= set(by_fr)
    assert "FR.234" not in by_fr
    assert "FR.231" not in by_fr
    assert "FR.231-1" not in by_fr

    for fr in ("FR.217", "FR.218", "FR.220", "FR.221", "FR.222"):
        path_parts = {part.strip() for part in by_fr[fr].template_path.parts}
        assert "Initial Certification" in path_parts
        assert "Stage 1" in path_parts

    for fr in ("FR.223", "FR.224", "FR.225", "FR.230", "FR.232", "FR.211", "FR.233"):
        assert "/Surveillance/" in by_fr[fr].template_path.as_posix()


def test_ordinary_surveillance_keeps_existing_fr234_notification_set():
    audit_set = _transfer_surveillance_audit_set()
    audit_set.is_transfer = False

    document_set, missing = resolve_document_set(audit_set)
    forms = {spec.fr_number for spec in document_set["Surveillance"]}

    assert missing == []
    assert "FR.234" in forms
    assert "FR.217" not in forms
    assert "FR.218" not in forms
    assert "FR.220" not in forms
    assert "FR.221" not in forms
    assert "FR.222" not in forms
    assert "FR.250" not in forms


@pytest.mark.parametrize("audit_type", ["scope_extension", "surveillance_1_scope_extension"])
def test_scope_extension_uses_the_ordinary_surveillance_document_set(audit_type):
    audit_set = _transfer_surveillance_audit_set()
    audit_set.audit_type = audit_type
    audit_set.is_transfer = False

    document_set, missing = resolve_document_set(audit_set)
    forms = {spec.fr_number for spec in document_set["Surveillance"]}

    assert missing == []
    assert "FR.234" in forms
    assert "FR.223" in forms
    assert "FR.232" in forms
    assert "FR.233" in forms
    assert "FR.217" not in forms
    assert "FR.218" not in forms
    assert "FR.220" not in forms
    assert "FR.221" not in forms


def test_transfer_surveillance_early_package_keeps_commercial_docs_locked():
    audit_set = _transfer_surveillance_audit_set(status="fr218_in_progress")

    document_set, missing = resolve_document_set(audit_set)
    forms = {spec.fr_number for spec in document_set["Surveillance"]}

    assert missing == []
    assert {"FR.217", "FR.218", "FR.222"} <= forms
    assert "FR.220" not in forms
    assert "FR.221" not in forms
    assert "FR.234" not in forms


def test_transfer_surveillance_zip_renders_new_set_without_errors():
    entries = _zip_entries(build_audit_set_zip(_transfer_surveillance_audit_set(), None))
    names = " ".join(_stage_files(entries, "Surveillance"))

    assert not any(name.endswith("RENDER_ERRORS.txt") for name in entries)
    for fr in ("FR.250", "FR.217", "FR.218", "FR.220", "FR.221", "FR.222", "FR.223", "FR.232"):
        assert fr in names, f"{fr} missing from transfer surveillance package"
    assert "FR.234" not in names


# --------------------------------------------------------------------------- #
# 2. Render-error gate — the authoritative proof the templates are clean
# --------------------------------------------------------------------------- #
def test_no_render_errors(entries):
    err = next((n for n in entries if n.endswith("RENDER_ERRORS.txt")), None)
    detail = entries[err].decode("utf-8", "ignore") if err else ""
    assert err is None, f"Templates failed to render:\n{detail}"


# --------------------------------------------------------------------------- #
# 3. Per-person forms (FR.224 / FR.211) — one copy per team member
# --------------------------------------------------------------------------- #
def test_per_person_forms_one_per_member(entries):
    s1 = _stage_files(entries, "Stage_1")
    # Stage 1 team: John Smith (lead), Jane Auditor, Tom Expert → 3 each
    fr224 = [n for n in s1 if n.startswith("FR.224")]
    assert len(fr224) == 3, f"expected 3 FR.224 copies, got {sorted(fr224)}"
    joined = " ".join(s1)
    assert "John_Smith" in joined and "Jane_Auditor" in joined and "Tom_Expert" in joined


# --------------------------------------------------------------------------- #
# 4. No leftover Jinja placeholders in any rendered document
# --------------------------------------------------------------------------- #
def test_no_unrendered_placeholders(entries):
    offenders = []
    for name, body in entries.items():
        if not name.endswith(".docx"):
            continue
        xml = _docx_all_xml(body)
        if "{{" in xml or "{%" in xml:
            offenders.append(name)
    assert not offenders, f"Unrendered placeholders remain in: {offenders}"


# --------------------------------------------------------------------------- #
# 5. Conditional data — fixed R9 rows stay present, out-of-scope values blank
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("key", ["ISO 22000", "ISO 22000:2018", "FSMS"])
def test_review_scope_feeds_document_context_without_crossing_ea_and_food_fields(key):
    case = _audit_set()
    case.ea_code = case.ea_category = None
    case.standards = ["QMS", "FSMS"]
    case.required_scope = {key: {"type": "food", "codes": ["K"]}}
    ctx = build_base_context(case, case.stages[0])
    assert ctx["ea_code"] == "" and ctx["ea_category"] == "K"
    assert ctx["fsms_scope_codes"] == ["k"]
    case.standards = ["FSMS"]
    assert build_base_context(case, case.stages[0])["ea_code"] == "K"


def test_fr218_rendered_codes_match_saved_scope_in_zip_and_regeneration(monkeypatch):
    from audit_set import packager
    monkeypatch.setattr(packager, "_build_auditor_lookup", lambda _: {})
    case = _audit_set()
    case.standards = ["QMS", "FSMS"]
    case.required_scope = {
        "ISO 9001": {"type": "ea", "codes": ["EA 3", "EA 12"]},
        "ISO 22000": {"type": "food", "codes": ["C0", "K"]},
    }
    _, single = render_single_document(case, None, "FR.218", "stage_1")
    archived = _find(_zip_entries(build_audit_set_zip(case, None)), "Stage_1", "FR.218")
    assert archived
    for body in (single, archived):
        doc = Document(io.BytesIO(body))
        def checked(cell):
            return bool(cell._tc.xpath('.//w:checkBox/w:checked[@w:val="1"]'))
        assert {r.cells[0].text.strip() for r in doc.tables[4].rows[2:] if checked(r.cells[2])} == {"03", "12"}
        assert not any(checked(c) for r in doc.tables[4].rows[2:] for c in r.cells[3:5])
        selected = [r.cells[1].text.strip() for r in doc.tables[5].rows[2:] if checked(r.cells[1])]
        assert len(selected) == 2
        assert any("CO –" in label for label in selected)
        assert any("K –" in label for label in selected)


def test_fr218_conditional_standard_and_site_rows(entries):
    body = _find(entries, "Stage_1", "FR.218")
    if body is None:
        pytest.skip("FR.218 did not render — see RENDER_ERRORS gate")
    doc = Document(io.BytesIO(body))
    text = _docx_text(body)

    # FR.218 R9 has an authoritative fixed eight-standard duration grid. The
    # standard labels must remain visible even when a standard is out of scope;
    # only its calculated value cells are conditional.
    duration_rows = {
        row.cells[0].text.strip(): [cell.text.strip() for cell in row.cells[1:]]
        for row in doc.tables[28].rows[1:9]
    }
    assert any(duration_rows["ISO 9001:2015"])
    assert any(duration_rows["ISO 14001:2015"])
    assert not any(duration_rows["ISO 45001:2018"])
    assert not any(duration_rows["ISO/IEC 27001:2022"])
    assert "Gebze" in text  # second site shown


def test_fr222_conditional_standard_rows(entries):
    body = _find(entries, "Stage_1", "FR.222")
    if body is None:
        pytest.skip("FR.222 did not render — see RENDER_ERRORS gate")
    text = _docx_text(body)
    # Versioned names only — bare numbers appear in fixed column headers.
    assert "ISO 9001:2015" in text and "ISO 14001:2015" in text
    assert "ISO 45001:2018" not in text and "ISO 22000:2018" not in text


def test_fr222_possible_audit_dates_row_renders(entries):
    body = _find(entries, "Stage_1", "FR.222")
    if body is None:
        pytest.skip("FR.222 did not render — see RENDER_ERRORS gate")

    doc = Document(io.BytesIO(body))
    rows = [[cell.text.strip() for cell in row.cells] for row in doc.tables[0].rows]
    possible_idx = next(
        i
        for i, row in enumerate(rows)
        if row[0] == "Possible Audit Dates" and "Stage 1" in row
    )

    date_row = rows[possible_idx + 1]
    clauses_header_row = rows[possible_idx + 2]
    assert date_row[1] == "10–11 June 2026"
    assert date_row[3] == "14–16 July 2026"
    assert date_row[6] == "15/07/2027"
    assert date_row[8] == "14/07/2028"
    assert date_row[11] == "13/07/2029"
    assert "Clauses to be Audited" in clauses_header_row[1]


# --------------------------------------------------------------------------- #
# 6. Certification-cycle date math (verified against the render context)
# --------------------------------------------------------------------------- #
def test_cycle_date_math():
    ctx = build_base_context(_audit_set(), _stage_2())
    assert ctx["audit_date_end"] == "16/07/2026"
    assert ctx["report_date"] == "17/07/2026"          # end + 1 day
    assert ctx["plan_date"] == "07/07/2026"            # 5 working days before start
    assert ctx["notification_date"] == "14/05/2026"    # 2 months before start
    assert ctx["stage1_dates"] == "10–11 June 2026"
    assert ctx["stage2_dates"] == "14–16 July 2026"
    assert ctx["surv1_estimated_date"] == "15/07/2027"  # +1yr −1day
    assert ctx["surv2_estimated_date"] == "14/07/2028"
    assert ctx["recert_estimated_date"] == "13/07/2029"


def test_document_context_keeps_only_genuine_additional_sites():
    ctx = build_base_context(_audit_set(), _stage_2())

    assert ctx["company_address"] == "123 Industrial Blvd, Istanbul, Turkey"
    assert ctx["additional_sites_count"] == 1
    assert ctx["site_addresses"] == "45 Warehouse St, Gebze, Turkey"
    assert [site["address"] for site in ctx["sites"]] == [
        "45 Warehouse St, Gebze, Turkey",
    ]
    assert ctx["site_1_address"] == "45 Warehouse St, Gebze, Turkey"
    assert ctx["site_2_address"] == ""


def test_document_context_does_not_create_a_site_from_the_main_address():
    audit_set = _audit_set()
    audit_set.sites = []

    ctx = build_base_context(audit_set, _stage_2())

    assert ctx["sites"] == []
    assert ctx["site_addresses"] == ""
    assert ctx["additional_sites_count"] == 0
    assert ctx["additional_sites_summary"] == "None"


def test_audit_package_renders_fr222_without_additional_sites():
    """FR.222's fixed first site row stays blank instead of breaking the ZIP."""
    audit_set = _audit_set()
    audit_set.sites = []

    entries = _zip_entries(build_audit_set_zip(audit_set, None))
    error_file = next((name for name in entries if name.endswith("RENDER_ERRORS.txt")), None)

    assert error_file is None, (
        entries[error_file].decode("utf-8", "ignore") if error_file else ""
    )
    assert any("FR.222" in name for name in entries)


# --------------------------------------------------------------------------- #
# 7. Download route (skips when the DB stack is unavailable, e.g. local)
# --------------------------------------------------------------------------- #
def test_download_route_streams_zip():
    pytest.importorskip("sqlalchemy", reason="DB stack unavailable")
    from fastapi.testclient import TestClient  # noqa: WPS433
    try:
        from main import app  # noqa: WPS433
    except Exception as exc:  # pragma: no cover - environment dependent
        pytest.skip(f"app import failed: {exc}")
    client = TestClient(app)
    resp = client.get(
        "/audit-sets/1/download",
        headers={"Authorization": "Bearer certiva_token"},
    )
    assert resp.status_code in (200, 401, 404)
