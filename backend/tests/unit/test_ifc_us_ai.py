"""Offline only. Install fakeredis[lua]==2.42.1 in the test environment for ledger checks."""
import json
import time
from types import SimpleNamespace

import httpx
import pytest
from fastapi import HTTPException

from ai import ifc_us as ai
from ai.openai_client import OpenAIClient
from audit_set import ea_assist, scope_second_check as check
from config import settings
from vera import service as vera


@pytest.fixture
def setup(monkeypatch):
    now = int(time.time())
    cfg = settings.Settings(
        _env_file=None, ifc_us_anthropic_enabled=True, ifc_us_anthropic_org_id="org-test",
        ifc_us_anthropic_api_key="sk-ant-" + "dummy", ifc_us_ai_cycle_start=now - 100,
        ifc_us_ai_cycle_end=now + 3600, ifc_us_ai_budget_cents=100,
        ifc_us_ai_other_forecast_cents=17866,
    )
    for module in (settings, check, vera, ea_assist):
        monkeypatch.setattr(module, "get_settings", lambda: cfg)
    monkeypatch.setattr(OpenAIClient, "_get_client", lambda self: pytest.fail("wrong provider"))
    return cfg


@pytest.fixture
def trial(setup, monkeypatch):
    redis = pytest.importorskip("fakeredis")
    ledger = redis.FakeRedis()
    key = f"ifc-us:ai:usd-micro:{setup.ifc_us_ai_cycle_start}"
    ledger.set(key, "0", nx=True)
    for module in (ai, check):
        monkeypatch.setattr(module, "_redis", lambda s: ledger)
    t = SimpleNamespace(cfg=setup, ledger=ledger, key=key, calls=[], org="org-test",
                        status=200, stop="end_turn", text="Reply", timeout=False)

    def route(req):
        assert req.headers["x-api-key"] == setup.ifc_us_anthropic_api_key
        if req.method == "GET":
            assert str(req.url) == "https://api.anthropic.com/v1/models/claude-opus-5-5"
            return httpx.Response(200, json={"id": ai.MODEL}, headers={"anthropic-organization-id": t.org})
        assert str(req.url) == "https://api.anthropic.com/v1/messages"
        t.calls.append(json.loads(req.content))
        if t.timeout:
            raise httpx.ReadTimeout("sensitive data")
        return httpx.Response(t.status, json={
            "model": ai.MODEL, "stop_reason": t.stop, "usage": {"input_tokens": 10, "output_tokens": 5},
            "content": [{"type": "thinking", "thinking": "ignore"}, {"type": "text", "text": t.text}],
        })

    factory = httpx.Client
    monkeypatch.setattr(httpx, "Client", lambda **kw: factory(transport=httpx.MockTransport(route), **kw))
    return t


def run(**kw):
    return OpenAIClient(api_key="").messages.create(
        model="ignored", messages=[{"role": "user", "content": "scope"}], max_tokens=500,
        temperature=0, **kw,
    )


@pytest.mark.parametrize("field,value", [
    ("ifc_us_anthropic_api_key", ""), ("ifc_us_anthropic_org_id", ""),
    ("ifc_us_ai_budget_cents", 0), ("ifc_us_ai_cycle_end", 1),
    ("ifc_us_ai_other_forecast_cents", 19901),
])
def test_missing_authority_never_calls_provider(setup, monkeypatch, field, value):
    setattr(setup, field, value)
    setup.anthropic_api_key = "legacy"
    monkeypatch.setattr(ai, "_send", lambda *args: pytest.fail("should be offline"))
    with pytest.raises(ai.Unavailable):
        run()


def test_active_model_vera_and_accounting(trial):
    t = trial
    assert t.cfg.ai_model == t.cfg.vera_model == t.cfg.scope_review_model == ai.MODEL
    text, usage, model = vera.answer_with_vera(
        question="What comes next?", history=[], user=SimpleNamespace(role="planner", full_name="Example"),
        pathname="/dashboard", snapshot=None, portal_snapshot=None)
    assert (text, model, usage["output_tokens"]) == ("Reply", ai.MODEL, 5)
    assert t.ledger.get(t.key) == b"140"
    assert t.calls[0]["model"] == ai.MODEL and "temperature" not in t.calls[0]
    assert "read-only" in t.calls[0]["system"]
    assert t.calls[0]["output_config"]["effort"] == "low"

@pytest.mark.parametrize("reason", ["org", "budget", "lost"])
def test_preflight_blocks_before_any_customer_text(trial, reason):
    if reason == "org":
        trial.org = "other"
    elif reason == "lost":
        trial.ledger.delete(trial.key)
    else:
        trial.ledger.set(trial.key, 999999)
    with pytest.raises(ai.Unavailable):
        run()
    assert trial.calls == []


def test_timed_out_call_keeps_reservation_and_never_replays(trial):
    trial.timeout = True
    with pytest.raises(ai.Unavailable) as exc:
        run()
    assert "sensitive" not in str(exc.value)
    assert len(trial.calls) == 1 and int(trial.ledger.get(trial.key)) > 0


def test_incomplete_response_still_charged_and_rejection_released(trial):
    trial.stop = "max_tokens"
    with pytest.raises(ai.Unavailable):
        run()
    trial.status = 429
    with pytest.raises(ai.Unavailable):
        run()
    assert trial.ledger.get(trial.key) == b"140"


def test_worker_and_api_share_limit_and_warn_on_projection(trial, caplog):
    ai._adjust(trial.ledger, trial.cfg, 600000, "reserve")
    with pytest.raises(ai.Unavailable):
        ai._adjust(trial.ledger, trial.cfg, 500000, "reserve")
    ai._adjust(trial.ledger, trial.cfg, -100000, "settle")
    assert trial.ledger.get(trial.key) == b"500000" and "projected=" in caplog.text


def test_structured_document_and_plan_contracts(trial):
    from assembly.llm_mapper import _CELL_MAPPING_TOOL
    from audit_plan.schedule_generator import _SCHEDULE_TOOL
    for tool, obj in [
        (_CELL_MAPPING_TOOL, {"cells": [{"coordinate": "T1R1C1", "content": "checked"}]}),
        (_SCHEDULE_TOOL, {"days": [{"day_number": 1, "date": "2026-12-21", "site": "HQ", "slots": []}]}),
    ]:
        trial.text = json.dumps(obj)
        response = run(tools=[tool], tool_choice={"type": "tool", "name": tool["name"]})
        assert response.content[0].type == "tool_use" and response.content[0].input == obj
        assert trial.calls[-1]["output_config"]["format"]["type"] == "json_schema"
    assert _SCHEDULE_TOOL["input_schema"]["properties"]["days"]["minItems"] == 1
    trial.text = '{"days":[]}'
    with pytest.raises(ai.Unavailable):
        run(tools=[tool], tool_choice={"type": "tool", "name": tool["name"]})


def test_ea_fallback_preserves_evidence_checks(trial):
    trial.text = '{"matches":[{"code":28,"quote":"construction"}]}'
    assert ea_assist._classify("construction of buildings", trial.cfg) == [28]
    with pytest.raises(ValueError):
        ea_assist._classify("retail only", trial.cfg)


def test_blind_integrated_review_is_case_scoped_and_advisory(trial):
    trial.text = json.dumps({"matches": [
        {"kind": "food", "code": "CI", "quote": "meat processing"},
        {"kind": "ea", "code": "EA 3", "quote": "meat processing"},
    ]})
    rows = {"ISO 22000": {"type": "food", "codes": ["CI"]},
            "ISO 9001": {"type": "ea", "codes": ["EA 29"], "risk": "High"},
            "ISO 50001": {"type": "energy", "codes": ["Medium"]}}
    for case in ["planner:1", "planner:1", "sales:1"]:
        report = check.review(case, "meat processing", rows)
        assert [r["status"] for r in report] == ["Matches", "Review difference", "Local rules only"]
    assert rows["ISO 9001"]["codes"] == ["EA 29"] and len(trial.calls) == 2
    prompt = json.loads(trial.calls[0]["messages"][0]["content"])
    assert set(prompt) == {"scope", "catalogues"}
    assert set(prompt["catalogues"]) == {"food", "ea"}


@pytest.mark.parametrize("code,quote", [("EA 999", "sale"), ("EA 3", "manufacture")])
def test_untrusted_suggestion_never_accepted(trial, code, quote):
    trial.text = json.dumps({"matches": [{"kind": "ea", "code": code, "quote": quote}]})
    with pytest.raises(HTTPException) as exc:
        check.review("planner:2", "sale only", {"ISO 9001": {"type": "ea", "codes": []}})
    assert exc.value.status_code == 503
