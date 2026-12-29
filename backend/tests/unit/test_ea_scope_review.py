from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from api.routes.audit_sets import router
from audit_set import service
from audit_set.db_models import AuditSet, AuditSetStatusEvent, Base, get_db
from audit_set.schemas import AuditSetResponse, QuickCalcSchema
from auth.dependencies import get_current_user


DAG_SCOPE = (
    "Installation and assembly of electronic security systems, technical servicing, "
    "general cleaning services, provision of personnel for these services, and "
    "provision of reception and information desk personnel."
)


@pytest.fixture
def review():
    engine = create_engine("sqlite://", poolclass=StaticPool, connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    with Session(engine, autoflush=False) as db:
        app = FastAPI()
        app.include_router(router, prefix="/audit-sets")
        actor = SimpleNamespace(id="planner-1", role="planner")
        app.dependency_overrides[get_db] = lambda: db
        app.dependency_overrides[get_current_user] = lambda: actor
        with TestClient(app) as client:
            yield db, client, actor
    engine.dispose()


def make_case(db, employees=9, scope=DAG_SCOPE, standards=None, audit_type="initial"):
    case = AuditSet(
        company_name="Example", plan_number=1000 + employees, audit_type=audit_type,
        submitted_via_portal=True, workflow_status="pending_review",
        standards=standards or ["QMS", "EMS", "OHSMS"], scope_en=scope,
        personnel={"full_time": employees}, scope_integration_level="Medium",
        application_data={"company_document_manifest": [{"id": "evidence"}]},
    )
    db.add(case)
    db.flush()
    service._create_auto_stages(db, case, None)
    db.commit()
    return case


def payload(case):
    rows = case.scope_suggestions
    for iso, risk in zip(("ISO 9001", "ISO 14001", "ISO 45001"), ("High", "Low", "High")):
        rows[iso]["risk"] = risk
    return {"expected_updated_at": case.updated_at.isoformat(), "required_scope": rows}


@pytest.mark.parametrize("employees", [9, 13])
def test_dag_review_and_recalculation(review, employees):
    db, client, _ = review
    case = make_case(db, employees)
    # Reproduce the existing applications: empty EA rows and provisional days.
    service.quick_calculate(db, case.id, QuickCalcSchema())
    initial_total = case.man_day_result["final_total"]
    assert case.ea_code is None
    assert all(not row["codes"] for row in case.required_scope.values())
    preview = AuditSetResponse.model_validate(case)
    proposals = preview.scope_suggestions
    assert [r["risk"] for r in proposals.values()] == ["High", "High", "High"]
    assert preview.provisional_man_day_result["eps"] == employees
    assert case.man_day_result["final_total"] == initial_total
    assert set(proposals) == {"ISO 9001", "ISO 14001", "ISO 45001"}
    assert all(row["codes"] == ["EA 28", "EA 35"] for row in proposals.values())
    assert case.ea_code is None
    request = payload(case)
    url = f"/audit-sets/{case.id}/confirm-ea-scope"
    response = client.post(url, json=request)
    assert response.status_code == 200, response.text
    saved = response.json()
    assert saved["scope_suggestions"] is None
    assert saved["ea_code"] == "EA 28, EA 35"
    assert saved["workflow_status"] == "pending_review"
    assert saved["application_data"]["company_document_manifest"] == [{"id": "evidence"}]
    result = saved["man_day_result"]
    assert result["eps"] == employees
    assert [s["category"] for s in result["standard_results"]] == [
        "High Risk", "Low Complexity", "High Complexity",
    ]
    assert result["final_total"] != initial_total
    assert [s["audit_days"] for s in saved["stages"]] == [result["final_ph1"], result["final_ph2"]]
    assert client.post(url, json=request).status_code == 409
    assert db.query(AuditSetStatusEvent).one().triggered_by == "planner-1"


@pytest.mark.parametrize("employees", [9, 13])
def test_preview_matches_confirmation_without_ai(review, employees, monkeypatch):
    from audit_set import ea_assist
    db, client, _ = review
    case = make_case(db, employees)
    monkeypatch.setattr(ea_assist, "suggest_codes", lambda *_: pytest.fail("unexpected AI call"))
    assert client.post(f"/audit-sets/{case.id}/suggest-ea").json() is None
    preview = AuditSetResponse.model_validate(case)
    assert case.man_day_result is None and case.ea_code is None
    result = client.post(f"/audit-sets/{case.id}/confirm-ea-scope", json={
        "expected_updated_at": case.updated_at.isoformat(), "required_scope": preview.scope_suggestions,
    }).json()
    assert result["man_day_result"] == preview.provisional_man_day_result
    assert result["provisional_man_day_result"] is None


def test_ai_only_for_missing_codes_and_preserves_case(review, monkeypatch):
    from audit_set import ea_assist
    db, client, actor = review
    case = make_case(db, scope="Structural design")
    url = f"/audit-sets/{case.id}/suggest-ea"
    monkeypatch.setattr(ea_assist, "suggest_codes", lambda *_: None)
    assert client.post(url).json() == {"eaAssistUnavailable": True}
    monkeypatch.setattr(ea_assist, "suggest_codes", lambda *_: [34])
    result = client.post(url).json()
    assert result["scope_suggestions"]["ISO 9001"]["codes"] == ["EA 34"]
    assert result["provisional_man_day_result"]["eps"] == 9
    assert case.ea_code is None and case.man_day_result is None
    actor.role = "client"
    assert client.post(url).status_code == 403


def test_reject_unsupported_ai_evidence(monkeypatch):
    import json
    import httpx
    from audit_set import ea_assist
    settings = SimpleNamespace(anthropic_api_key="test", scope_review_model="test")
    def response(*args, **kwargs):
        return httpx.Response(200, request=httpx.Request("POST", args[0]), json={
            "stop_reason": "end_turn", "content": [{"type": "text", "text": json.dumps({
                "matches": [{"code": 28, "quote": "construction"}],
            })}],
        })
    monkeypatch.setattr(ea_assist.httpx, "post", response)
    with pytest.raises(ValueError):
        ea_assist._classify("Structural design", settings)
    assert ea_assist._classify("Building construction", settings) == [28]


def test_invalid_or_failed_review_preserves_existing_record(review, monkeypatch):
    db, client, actor = review
    case = make_case(db)
    url = f"/audit-sets/{case.id}/confirm-ea-scope"
    request = payload(case)
    actor.role = "auditor"
    assert client.post(url, json=request).status_code == 403
    actor.role = "planner"
    request["required_scope"]["ISO 9001"]["codes"] = []
    assert client.post(url, json=request).status_code == 422
    request = payload(case)
    request["required_scope"]["ISO 14001"].pop("risk")
    assert client.post(url, json=request).status_code == 422
    monkeypatch.setattr(service, "_run_calculation", lambda _: None)
    assert client.post(url, json=payload(case)).status_code == 422
    db.refresh(case)
    assert case.ea_code is None and case.required_scope is None and case.man_day_result is None
    assert db.query(AuditSetStatusEvent).count() == 0


def test_mixed_standards_and_manual_days_preserved(review):
    db, client, _ = review
    case = make_case(db, standards=["QMS", "EMS", "OHSMS", "ISMS"])
    case.required_scope = {"ISO 27001": {"type": "isms", "codes": ["B", "C"]}}
    case.stages[0].audit_days = 7.5
    db.commit()
    response = client.post(f"/audit-sets/{case.id}/confirm-ea-scope", json=payload(case))
    assert response.status_code == 200, response.text
    assert response.json()["stages"][0]["audit_days"] == 7.5
    assert response.json()["required_scope"]["ISO 27001"]["codes"] == ["B", "C"]
    case.workflow_status = "certified"
    db.commit()
    assert case.scope_suggestions is None
    assert client.post(f"/audit-sets/{case.id}/confirm-ea-scope", json=payload_for_closed(case)).status_code == 409


def payload_for_closed(case):
    return {"expected_updated_at": case.updated_at.isoformat(), "required_scope": case.required_scope}


CHEMICAL_SCOPE = "Production and sales of industrial, food, feed and pharmaceutical chemicals"


@pytest.mark.parametrize("empty_row", [False, True])
def test_surveillance_qms_fsms_chemical_review(review, empty_row):
    db, client, _ = review
    case = make_case(db, 5, CHEMICAL_SCOPE, ["QMS", "FSMS"], "surveillance_1")
    if empty_row:
        case.required_scope = {"ISO 22000": {"type": "food", "codes": []}}
    case.application_data = {**case.application_data, "fsms_haccp_studies": 2}
    db.commit()
    before = case.updated_at
    preview = client.get(f"/audit-sets/{case.id}").json()
    assert preview["scope_suggestions"] == {
        "ISO 9001": {"type": "ea", "codes": ["EA 12"], "risk": "High"},
        "ISO 22000": {"type": "food", "codes": ["K"]},
    }
    assert case.updated_at == before and case.man_day_result is None
    assert not case.ea_code and case.stages[0].audit_days is None
    assert preview["provisional_man_day_result"]["standard_results"][1]["fsms_category_codes"] == ["K"]
    request = {"expected_updated_at": before.isoformat(), "required_scope": preview["scope_suggestions"]}
    response = client.post(f"/audit-sets/{case.id}/confirm-ea-scope", json=request)
    assert response.status_code == 200, response.text
    saved = response.json()
    assert saved["scope_suggestions"] is None
    assert saved["required_scope"] == preview["scope_suggestions"]
    assert saved["ea_code"] == "EA 12" and saved["ea_category"] == "ISO 22000: K"
    assert saved["man_day_result"] == preview["provisional_man_day_result"]
    assert saved["stages"][0]["stage_type"] == "surveillance"
    assert saved["stages"][0]["audit_days"] == saved["man_day_result"]["final_surv1"]
    assert saved["workflow_status"] == "pending_review"
    assert "ISO 22000: K" in db.query(AuditSetStatusEvent).one().notes


def test_fee_save_does_not_confirm_food_or_replace_earlier_ea_selection(review):
    db, client, _ = review
    case = make_case(db, scope=CHEMICAL_SCOPE, standards=["QMS", "FSMS"])
    case.ea_code = "EA 29"
    db.commit()
    response = client.put(f"/audit-sets/{case.id}/planning", json={"certification_fee": 400})
    assert response.status_code == 200, response.text
    assert case.required_scope["ISO 22000"]["codes"] == []
    assert case.scope_suggestions["ISO 22000"]["codes"] == ["K"]
    assert case.scope_suggestions["ISO 9001"]["codes"] == ["EA 29"]
    assert case.man_day_result is None


def test_food_review_preserves_manual_codes_and_overrides_form_for_recalculation(review):
    db, client, _ = review
    case = make_case(db, standards=["QMS", "FSMS", "ISMS"])
    case.application_data = {**case.application_data, "fsms_food_chain_categories": ["FI"]}
    case.required_scope = {"ISO 22000": {"type": "food", "codes": ["CII"]},
                           "ISO 27001": {"type": "isms", "codes": ["B"]}}
    db.commit()
    rows = client.get(f"/audit-sets/{case.id}").json()["scope_suggestions"]
    assert rows["ISO 22000"]["codes"] == ["CII"]
    rows["ISO 22000"]["codes"] = ["ci", "CIII", "CI"]
    rows["ISO 27001"]["codes"] = ["D"]
    response = client.post(f"/audit-sets/{case.id}/confirm-ea-scope", json={
        "expected_updated_at": case.updated_at.isoformat(), "required_scope": rows,
    })
    assert response.status_code == 200, response.text
    assert case.required_scope["ISO 22000"]["codes"] == ["CI", "CIII"]
    assert case.required_scope["ISO 27001"]["codes"] == ["B"]
    assert case.application_data["fsms_food_chain_categories"] == ["FI"]
    assert case.man_day_result["standard_results"][1]["fsms_category_codes"] == ["CI", "CIII"]
    assert service._run_calculation(case) == case.man_day_result


def test_food_only_does_not_request_ea_or_guess_category(review, monkeypatch):
    from audit_set import ea_assist
    db, client, _ = review
    case = make_case(db, scope="Production of industrial chemicals", standards=["FSMS"])
    monkeypatch.setattr(ea_assist, "suggest_codes", lambda *_: pytest.fail("unexpected AI call"))
    assert client.post(f"/audit-sets/{case.id}/suggest-ea").json() is None
    assert case.scope_suggestions["ISO 22000"]["codes"] == []
    assert case.provisional_man_day_result is None
    response = client.post(f"/audit-sets/{case.id}/confirm-ea-scope", json={
        "expected_updated_at": case.updated_at.isoformat(),
        "required_scope": {"ISO 22000": {"type": "food", "codes": ["K"]}},
    })
    assert response.status_code == 200, response.text
    assert case.ea_code is None and case.scope_suggestions is None
    assert case.man_day_result["standard_results"][0]["fsms_category_codes"] == ["K"]


@pytest.mark.parametrize("codes", [None, [], ["EA 12"], ["K", "invalid"], "K"])
def test_food_category_required_before_saving_any_scope_changes(review, codes):
    db, client, _ = review
    case = make_case(db, scope=CHEMICAL_SCOPE, standards=["QMS", "FSMS"])
    rows = case.scope_suggestions
    if codes is None:
        del rows["ISO 22000"]
    else:
        rows["ISO 22000"]["codes"] = codes
    response = client.post(f"/audit-sets/{case.id}/confirm-ea-scope", json={
        "expected_updated_at": case.updated_at.isoformat(), "required_scope": rows,
    })
    assert response.status_code == 422
    assert "food-chain category" in response.json()["detail"]
    assert case.required_scope is None and case.ea_code is None and case.man_day_result is None
    assert db.query(AuditSetStatusEvent).count() == 0


@pytest.mark.parametrize("text,codes", [
    ("Installation of CCTV systems", ["EA 28"]),
    ("General cleaning services and reception personnel", ["EA 35"]),
    ("General cleaning and installation of electronic security systems", ["EA 28", "EA 35"]),
    ("Sale of electronic security systems", []),
    ("Undescribed activity", []),
])
def test_activity_suggestions_do_not_confuse_products_with_installation(text, codes):
    result = service.derive_required_scope(["QMS"], "", text, None)
    assert result["ISO 9001"]["codes"] == codes
    assert service.derive_required_scope(["QMS"], "", text, "EA 17")["ISO 9001"]["codes"] == ["EA 17"]
