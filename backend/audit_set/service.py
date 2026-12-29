"""
BATUHAN — Audit Set: Service layer (CRUD + calculation bridge).
"""
from __future__ import annotations
import json
import math
import re
import uuid
import logging
from datetime import date, datetime
from pathlib import Path

from fastapi import HTTPException
from sqlalchemy import cast, func, or_, String
from sqlalchemy.orm import Session, selectinload
from sqlalchemy.orm.attributes import flag_modified

from audit_set.db_models import AuditSet, AuditSetSharedDocument, AuditSetStage, AuditSetStatusEvent
from audit_set.audit_types import is_surveillance_like_audit_type
from audit_set.scope_fields import ea_code_from_required_scope, planning_scope, planning_standard
from calculator.scope_rules import category_for_standard, infer_ea_codes, infer_food_categories
from calculator.tables import ISO22000_CATEGORY_TIME
from audit_set.schemas import (
    AuditSetCertUpdateSchema,
    AuditSetCreateSchema,
    AuditSetUpdatePlanningSchema,
    QuickCalcSchema,
)
from site_addresses import additional_sites

logger = logging.getLogger(__name__)


def _stage_member_ids(stage: AuditSetStage) -> set[str]:
    ids: set[str] = set()
    if stage.lead_auditor_id:
        ids.add(stage.lead_auditor_id)
    for attr in ("auditors", "technical_experts", "observers", "trainees", "ik_experts", "evaluators"):
        for member in getattr(stage, attr, None) or []:
            if isinstance(member, dict) and member.get("id"):
                ids.add(str(member["id"]))
    return ids


def _committee_member_ids(audit_set: AuditSet) -> set[str]:
    ids: set[str] = set()
    for member in audit_set.committee_members or []:
        if not isinstance(member, dict):
            continue
        auditor_id = member.get("id") or member.get("auditor_id") or member.get("auditorId")
        if auditor_id:
            ids.add(str(auditor_id))
    return ids


def _validate_transfer_reviewer_choice(audit_set: AuditSet, auditor_id: str | None) -> None:
    """Transfer Reviewer must be separate from the audit/team/review/committee roles."""
    if not auditor_id:
        return
    involved: set[str] = set()
    for stage in audit_set.stages or []:
        involved.update(_stage_member_ids(stage))
    involved.update(_committee_member_ids(audit_set))
    if audit_set.fr218_reviewer_id:
        involved.add(audit_set.fr218_reviewer_id)

    if auditor_id in involved:
        from fastapi import HTTPException
        raise HTTPException(
            status_code=400,
            detail=(
                "Transfer Reviewer must be independent from this audit: choose an auditor "
                "who is not on the audit team, not a technical expert/reviewer, and not "
                "on the certification committee."
            ),
        )

# Standard code → full ISO name understood by calculator/engine.py
_CODE_TO_ISO: dict[str, str] = {
    "QMS":        "ISO 9001",
    "EMS":        "ISO 14001",
    "OHSMS":      "ISO 45001",
    "FSMS":       "ISO 22000",
    "FSSC 22000": "FSSC 22000",
    "MDQMS":      "ISO 13485",
    "MDMS":       "ISO 13485",
    "ISMS":       "ISO 27001",
    "ENMS":       "ISO 50001",
    "EnMS":       "ISO 50001",
    "ABMS":       "ISO 37001",
    "CMS":        "ISO 37301",
}

# Country → default spoken audit language (coordinator may override).
COUNTRY_LANGUAGE: dict[str, str] = {
    "Turkey": "Turkish", "Türkiye": "Turkish",
    "Russia": "Russian", "Bangladesh": "Bengali",
    "United States": "English", "United Kingdom": "English",
    "Germany": "German", "France": "French",
}

# ── Scope-derivation keyword maps ──────────────────────────────────────────


_MEDICAL_TA_KW: dict[str, tuple[str, ...]] = {
    "A1.1": (
        "bandage", "wound care", "catheter", "surgical instrument", "syringe",
        # Turkish
        "yara örtüsü", "pansuman", "kateter", "cerrahi alet", "şırınga", "enjektör",
        "tek kullanımlık", "disposable",
    ),
    "A1.2": (
        "hip replacement", "dental implant", "non-active implant", "orthopaedic",
        # Turkish
        "kalça protezi", "diş implantı", "kemik çivisi", "ortopedik implant",
        "pasif implant", "aktif olmayan implant",
    ),
    "A1.3": (
        "imaging equipment", "monitoring equipment", "ventilator",
        # Turkish
        "görüntüleme cihazı", "hasta monitörü", "solunum cihazı", "ventilatör",
        "ultrason cihazı", "mri", "tomografi", "endoskop",
    ),
    "A1.4": (
        "pacemaker", "active implant", "defibrillator",
        # Turkish
        "kalp pili", "defibrilatör", "aktif implant", "koklear implant",
    ),
    "A1.5": (
        "sterilization", "sterilisation", "ethylene oxide", "gamma steriliz",
        # Turkish
        "sterilizasyon", "etilen oksit", "gama sterilizasyon", "steril",
        "dezenfeksiyon hizmeti",
    ),
    "A1.6": (
        "software as medical device", "samd", "medical software", "ai medical",
        # Turkish
        "tıbbi yazılım", "tıbbi yapay zeka", "klinik karar destek",
        "sağlık bilgi sistemi", "hastane yönetim sistemi",
    ),
    "A1.7": (
        "medical device component", "medical parts supplier",
        # Turkish
        "tıbbi cihaz bileşeni", "tıbbi parça", "medikal komponent",
        "tıbbi malzeme tedarikçisi",
    ),
    "A2.1": (
        "in-vitro diagnostic", "ivd reagent",
        # Turkish
        "in vitro tanı", "ivd", "teşhis reaktifi", "laboratuvar kiti",
        "biyokimya kiti", "immünoloji kiti",
    ),
    "A2.2": (
        "ivd self-test", "self-testing diagnostic",
        # Turkish
        "kendi kendine test", "hızlı test", "ev tipi test",
        "antijen testi", "hamilelik testi", "glikoz ölçüm",
    ),
    "A2.3": (
        "ivd professional", "professional diagnostic",
        # Turkish
        "profesyonel tanı", "laboratuvar cihazı", "analizör",
        "kan sayım cihazı", "koagülasyon",
    ),
    "A2.4": (
        "companion diagnostic",
        # Turkish
        "eşlik eden tanı", "biyobelirteç testi", "hedefe yönelik tedavi testi",
    ),
}

_SECTOR_KW: dict[str, tuple[str, ...]] = {
    "Public":           ("government", "ministry", "municipality", "public authority", "state-owned", "public sector"),
    "Third sector/NGO": ("ngo", "non-profit", "nonprofit", "charity", "foundation", "association", "third sector"),
}

_ENERGY_HIGH_KW = ("chemical", "steel", "cement", "refinery", "petrochemical", "mining", "smelting")
_ENERGY_MED_KW  = ("manufacturing", "production", "industrial", "plant", "factory", "assembly")

_ISMS_TA_KW: dict[str, tuple[str, ...]] = {
    "D": (
        "data centre", "data center", "critical infrastructure", "cryptography",
        "crypto", "blockchain", "medical device", "payment processing", "fintech",
        "telecom core", "cloud provider", "managed security", "soc service",
        "industrial control", "scada", "ics",
    ),
    "C": (
        "telecom", "telecommunication", "internet service provider", "isp",
        "network operator", "mobile operator", "service provider infrastructure",
        "carrier", "broadband", "hosting provider",
    ),
    "B": (
        "industrial", "manufacturing", "factory", "production", "ot system",
        "operational technology", "automation", "plc", "plant network",
        "warehouse automation",
    ),
    "A": (
        "office", "administrative", "consulting", "software", "it service",
        "human resources", "finance", "accounting", "cloud application",
        "desktop", "server", "business system",
    ),
}


def _unique_preserve(values: list[str]) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for raw in values:
        value = str(raw or "").strip()
        if not value or value in seen:
            continue
        seen.add(value)
        out.append(value)
    return out


def _normalize_ea_code(raw: str | None) -> str | None:
    value = str(raw or "").strip().upper()
    if not value:
        return None
    value = value.replace("IAF", "").replace("EA", "").strip()
    try:
        return f"EA {int(value)}"
    except ValueError:
        return str(raw or "").strip()


def _split_codes(raw: str | None) -> list[str]:
    if not raw:
        return []
    parts = [p.strip() for p in re.split(r"[,;/|\n]+", str(raw))]
    return _unique_preserve([p for p in parts if p])


def _split_ea_codes(raw: str | None) -> list[str]:
    return _unique_preserve([
        code for code in (_normalize_ea_code(part) for part in _split_codes(raw))
        if code
    ])


def _as_list(value) -> list[str]:
    if value is None:
        return []
    if isinstance(value, list):
        return _unique_preserve([str(v) for v in value])
    return _split_codes(str(value))


def _infer_isms_technical_area(haystack: str) -> str | None:
    for code in ("D", "C", "B", "A"):
        if any(kw in haystack for kw in _ISMS_TA_KW[code]):
            return code
    return None


def _derive_energy_complexity(application_data: dict | None, haystack: str) -> str:
    app = application_data or {}
    try:
        annual_tj = float(app.get("enms_annual_energy_tj") or 0)
    except (TypeError, ValueError):
        annual_tj = 0
    try:
        energy_types = int(app.get("enms_num_energy_types") or 0)
    except (TypeError, ValueError):
        energy_types = 0
    try:
        seu_count = int(app.get("enms_num_seus") or 0)
    except (TypeError, ValueError):
        seu_count = 0

    if energy_types >= 4 or seu_count >= 6 or annual_tj >= 100 or any(kw in haystack for kw in _ENERGY_HIGH_KW):
        return "High"
    if energy_types >= 2 or seu_count >= 3 or annual_tj > 0 or any(kw in haystack for kw in _ENERGY_MED_KW):
        return "Medium"
    return "Low"

_RISK_STANDARDS = {"9001": "QMS", "14001": "EMS", "45001": "OHSMS"}


def _scope_risk(iso: str, codes: list[str], activity: str) -> str | None:
    standard = next((name for number, name in _RISK_STANDARDS.items() if number in iso), None)
    numbers = [int(c.split()[-1]) for c in codes if re.fullmatch(r"EA [0-9]{1,2}", c)]
    if standard and numbers:
        return category_for_standard(standard, numbers, activity)
    return None


def _derived_category_displays(required_scope: dict | None) -> tuple[str | None, str | None]:
    """Return display values for the legacy EA Category / Technical Area fields.

    `required_scope` is the authoritative machine-readable value. These strings
    are only for forms and UI cells that still expect top-level display fields.
    """
    categories: list[str] = []
    technical_areas: list[str] = []
    for iso, entry in (required_scope or {}).items():
        if not isinstance(entry, dict):
            continue
        codes = _unique_preserve([str(c) for c in (entry.get("codes") or [])])
        if not codes:
            continue
        scope_type = entry.get("type")
        value = ", ".join(codes)
        labelled = f"{iso}: {value}"
        if scope_type in ("food", "sector", "energy"):
            categories.append(labelled)
        elif scope_type in ("medical", "isms"):
            technical_areas.append(labelled)
    return (
        "; ".join(categories) if categories else None,
        "; ".join(technical_areas) if technical_areas else None,
    )


def _auto_populate_ea_fields(audit_set: AuditSet) -> None:
    """Populate `audit_set.ea_code` from required_scope when no manual code is set.
    Re-derives required_scope first if it is empty but scope + standards are
    available, so legacy audit sets created before auto-derive still benefit."""
    if (not audit_set.required_scope) and audit_set.standards and (audit_set.scope_en or audit_set.scope_tr):
        try:
            audit_set.required_scope = _initial_planning_scope(audit_set)
        except Exception as exc:                                     # pragma: no cover
            logger.warning("[AuditSet] auto-derive in _auto_populate_ea_fields failed: %s", exc)
            return
    if not audit_set.ea_code:
        inferred = ea_code_from_required_scope(audit_set.required_scope)
        if inferred:
            audit_set.ea_code = inferred
    derived_category, derived_technical_area = _derived_category_displays(audit_set.required_scope)
    if not audit_set.ea_category and derived_category:
        audit_set.ea_category = derived_category
    if not audit_set.ea_technical_area and derived_technical_area:
        audit_set.ea_technical_area = derived_technical_area


def _food_code(raw: str) -> str:
    code = raw.strip().upper()
    return "C0" if code == "CO" else code


def derive_required_scope(
    standards: list[str],
    scope_tr: str | None,
    scope_en: str | None,
    ea_code: str | None,
    application_data: dict | None = None,
) -> dict:
    """
    Derive per-standard required scope codes from the client's scope text.

    Returns a dict keyed by the ISO standard name:
      {"ISO 22000": {"type": "food", "codes": ["CI", "CIV"]}, ...}
    """
    haystack = " ".join(f"{scope_tr or ''} {scope_en or ''}".lower().split())
    ea_codes = _split_ea_codes(ea_code) if ea_code else None
    app_data = application_data or {}
    result: dict = {}

    for abbr in (standards or []):
        iso = planning_standard(_CODE_TO_ISO.get(abbr, abbr))
        norm = iso.lower().replace("iso ", "").replace(" ", "")

        if "22000" in norm or "fssc" in norm:
            explicit = _as_list(app_data.get("fsms_food_chain_categories"))
            codes = explicit or infer_food_categories(haystack)
            result[iso] = {"type": "food", "codes": _unique_preserve([_food_code(c) for c in codes])}

        elif "13485" in norm:
            codes = [c for c, kws in _MEDICAL_TA_KW.items() if any(kw in haystack for kw in kws)]
            result[iso] = {"type": "medical", "codes": codes}

        elif "37001" in norm or "37301" in norm:
            sector = "Private"
            for s, kws in _SECTOR_KW.items():
                if any(kw in haystack for kw in kws):
                    sector = s
                    break
            result[iso] = {"type": "sector", "codes": [sector]}

        elif "50001" in norm:
            complexity = _derive_energy_complexity(app_data, haystack)
            result[iso] = {"type": "energy", "codes": [complexity]}

        elif "27001" in norm:
            # New audits may require several ISMS technical areas. Preserve
            # the legacy scalar field as a fallback for existing records.
            technical_areas = _unique_preserve(
                _as_list(app_data.get("isms_technical_areas"))
            )
            if not technical_areas:
                legacy_area = app_data.get("isms_technical_area")
                inferred_area = legacy_area or _infer_isms_technical_area(haystack)
                technical_areas = [inferred_area] if inferred_area else []
            result[iso] = {
                "type": "isms",
                "codes": technical_areas,
            }

        elif any(n in norm for n in ("9001", "14001", "45001")):
            if ea_codes is None:
                ea_codes = [f"EA {code}" for code in infer_ea_codes(haystack)]
            result[iso] = {
                "type": "ea", "codes": list(ea_codes),
                "risk": _scope_risk(iso, ea_codes, haystack) or "Medium",
            }

    logger.info("[AuditSet] derive_required_scope → %s", result)
    return result


def _scope_for(audit_set: AuditSet) -> dict:
    return derive_required_scope(
        standards=audit_set.standards or [],
        scope_tr=audit_set.scope_tr,
        scope_en=audit_set.scope_en,
        ea_code=audit_set.ea_code,
        application_data=audit_set.application_data,
    )


def _in_scope_review(audit_set: AuditSet) -> bool:
    return bool(
        audit_set.submitted_via_portal
        and audit_set.workflow_status in {"pending_review", "in_planning"}
        and audit_set.status in {"draft", "planning"}
    )


def _initial_planning_scope(audit_set: AuditSet) -> dict:
    scope = _scope_for(audit_set)
    if _in_scope_review(audit_set):
        # A fee/date save or automatic calculation is not planner confirmation.
        for entry in scope.values():
            if entry["type"] == "ea" and not audit_set.ea_code:
                entry["codes"] = []
            if entry["type"] == "food" and not (audit_set.application_data or {}).get("fsms_food_chain_categories"):
                entry["codes"] = []
    return scope


def pending_scope_suggestions(audit_set: AuditSet, *, inferred_codes: list[int] | None = None) -> dict | None:
    """Propose missing EA and food-chain rows without updating the application."""
    if not _in_scope_review(audit_set):
        return None
    current = planning_scope(audit_set.required_scope)
    scope = _scope_for(audit_set)
    # Check completeness per standard, not per application. One saved QMS
    # row cannot establish the risk for EMS or OHSMS.
    needs_ea = set()
    for iso, row in scope.items():
        saved = current.get(iso) or {}
        if row["type"] == "ea" and (not saved.get("codes") or not saved.get("risk")):
            needs_ea.add(iso)
    needs_food = any(
        row["type"] == "food" and not (current.get(iso) or {}).get("codes")
        for iso, row in scope.items()
    )
    if not (needs_ea or needs_food):
        return None
    activity = f"{audit_set.scope_tr or ''} {audit_set.scope_en or ''}"
    for iso, row in scope.items():
        if iso in needs_ea:
            stored_codes = (current.get(iso) or {}).get("codes")
            if stored_codes:
                row["codes"] = _split_ea_codes(",".join(_as_list(stored_codes)))
            elif not row["codes"] and inferred_codes:
                row["codes"] = [f"EA {code}" for code in inferred_codes]
            risk = _scope_risk(iso, row["codes"], activity)
            if risk:
                row["risk"] = risk
            else:
                row.pop("risk", None)
        elif iso in current and (row["type"] != "food" or current[iso].get("codes")):
            scope[iso] = current[iso]
    return scope


def _planning_risk(iso: str, scope: dict) -> str:
    entry = scope.get(iso) or {}
    if entry.get("type") == "ea" and entry.get("codes"):
        risk = entry.get("risk")
        if risk in ("High", "Medium", "Low") or (iso == "ISO 14001" and risk == "Limited"):
            return risk
    return "Medium"


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------

def _next_plan_number(db: Session) -> int:
    """Return COALESCE(MAX(plan_number), 1599) + 1 — first call yields 1600."""
    result = db.query(func.coalesce(func.max(AuditSet.plan_number), 1599)).scalar()
    return int(result) + 1


def preview_pending_calculation(audit_set: AuditSet, scope: dict | None = None) -> dict | None:
    """Use the same engine as confirmation without changing saved days or assignments."""
    scope = scope or pending_scope_suggestions(audit_set)
    if not scope or any(
        (row["type"] == "ea" and not row.get("risk"))
        or (row["type"] == "food" and not row.get("codes"))
        for row in scope.values()
    ):
        return None
    return _run_calculation(audit_set, scope_override=scope)


def _run_calculation(audit_set: AuditSet, *, scope_override: dict | None = None) -> dict | None:
    """
    Bridge: map AuditSet fields → ExtractedFormData → calculate() → dict.
    Returns the full CalculationResult as a plain dict, or None on failure.
    """
    try:
        from calculator.engine import calculate
        from calculator.models import ExtractedFormData, SiteInfo, StandardClassification

        standards = [planning_standard(_CODE_TO_ISO.get(s, s)) for s in (audit_set.standards or [])]
        if not standards:
            return None

        # ── Personnel — IAF MD5 EPS bridge ──────────────────────────────────────
        p = audit_set.personnel or {}
        full_time      = int(p.get("full_time", 0))
        part_time      = int(p.get("part_time", 0))
        subcontractors = int(p.get("subcontractors", 0))
        seasonal       = int(p.get("seasonal", 0))
        unskilled      = int(p.get("unskilled", 0))

        # Read FTE conversion factors from application_data (defaults are IAF MD5-aligned)
        app_data = audit_set.application_data or {}
        pt_factor               = float(app_data.get("part_time_fte_factor", 0.5))
        subcontractors_in_scope = bool(app_data.get("subcontractors_in_scope", True))

        # Convert part-time to FTE equivalent; subcontractors only counted when in scope
        pt_fte             = int(math.ceil(part_time * pt_factor))
        sub_count          = subcontractors if subcontractors_in_scope else 0
        total_employees    = full_time + pt_fte + sub_count + seasonal + unskilled

        repetitive_roles     = p.get("repetitive_roles", [])
        repetitive_employees = sum(r.get("employee_count", 0) for r in repetitive_roles)
        office_employees     = max(0, total_employees - repetitive_employees)

        # ── Integration level (count YES booleans) ────────────────────────
        il = audit_set.integration_level or {}
        integration_yes_count = sum(1 for v in il.values() if v)

        # ── Sites → SiteInfo list (for the engine's multi-site logic) ─────
        sites_raw = audit_set.sites or []
        sites = [
            SiteInfo(
                name=s.get("name", ""),
                address=s.get("address", ""),
                process_description=s.get("process", ""),
                employee_count=s.get("employee_count", 0),
            )
            for s in sites_raw
            # Note: allow sites with 0 employees through — CB can see them;
            # the engine's own _lookup_for_eps call only adds time when > 0.
        ]

        # ── EnMS energy data (ISO 50001) ─────────────────────────────────────────
        # Priority 1: explicit form data in application_data (most accurate)
        # Priority 2: legacy sites[0].energy_tj (backward compat for existing audit sets)
        annual_energy_tj = num_energy_types = num_seus = None
        if app_data.get("enms_annual_energy_tj") is not None:
            annual_energy_tj = float(app_data["enms_annual_energy_tj"])
            num_energy_types = app_data.get("enms_num_energy_types")
            num_seus         = app_data.get("enms_num_seus")
        else:
            for s in sites_raw:
                if s.get("energy_tj") is not None:
                    annual_energy_tj  = float(s["energy_tj"])
                    num_energy_types  = s.get("energy_types")
                    num_seus          = s.get("seu_count")
                    break

        # Per-standard planner classifications; keep the legacy fallback for unscoped rows.
        scope = planning_scope(scope_override if scope_override is not None else audit_set.required_scope)
        classifications = [
            StandardClassification(
                standard=iso_name,
                sector_name="Unknown",
                category=_planning_risk(iso_name, scope),
            )
            for iso_name in standards
        ]

        # ── Food chain categories (ISO 22000 / FSSC 22000) ───────────────────────
        # Use the same proposed or reviewed rows as the EA risk calculation.
        # Legacy applications may only have categories in the original form.
        food_rows = [scope[iso] for iso in standards if iso in ("ISO 22000", "FSSC 22000") and iso in scope]
        food_cats = (
            [code for row in food_rows for code in _as_list(row.get("codes"))]
            if food_rows else _as_list(app_data.get("fsms_food_chain_categories"))
        )

        form_data = ExtractedFormData(
            org_name=audit_set.company_name or "",
            standards=standards,
            audit_type=audit_set.audit_type or "Initial",
            scope=audit_set.scope_en or audit_set.scope_tr or "",
            total_employees=total_employees,
            office_employees=office_employees,
            repetitive_employees=repetitive_employees,
            subcontractors=subcontractors,
            seasonal_employees=seasonal,
            sites=sites,
            integration_yes_count=integration_yes_count,
            classifications=classifications,
            annual_energy_tj=annual_energy_tj,
            num_energy_types=num_energy_types,
            num_seus=num_seus,
            scope_integration_level=getattr(audit_set, "scope_integration_level", None),
            food_chain_categories=food_cats,
            haccp_studies=int(app_data.get("fsms_haccp_studies") or 0) or None,
            fsms_offsite_storage_count=int(app_data.get("fsms_offsite_storage_count", 0)),
            fsms_separate_head_office=bool(app_data.get("fsms_separate_head_office", False)),
            fsms_fssc22000=bool(app_data.get("fsms_fssc22000", False)),
        )

        result = calculate(form_data)
        return result.model_dump()

    except Exception as exc:
        logger.warning("[AuditSet] Calculation failed for id=%s: %s", getattr(audit_set, "id", "?"), exc)
        return None


def _writeback_personnel_split(audit_set: AuditSet) -> None:
    """Merge derived office_employees + repetitive_employees back into the
    personnel JSON so downstream document generation can read them directly.
    Uses the same FTE derivation as _run_calculation (pt_factor, subcontractors_in_scope)."""
    p = dict(audit_set.personnel or {})
    app_data = audit_set.application_data or {}

    full_time      = int(p.get("full_time", 0))
    part_time      = int(p.get("part_time", 0))
    subcontractors = int(p.get("subcontractors", 0))
    seasonal       = int(p.get("seasonal", 0))
    unskilled      = int(p.get("unskilled", 0))

    pt_factor               = float(app_data.get("part_time_fte_factor", 0.5))
    subcontractors_in_scope = bool(app_data.get("subcontractors_in_scope", True))

    pt_fte    = int(math.ceil(part_time * pt_factor))
    sub_count = subcontractors if subcontractors_in_scope else 0

    total_employees      = full_time + pt_fte + sub_count + seasonal + unskilled
    repetitive_roles     = p.get("repetitive_roles", [])
    repetitive_employees = sum(r.get("employee_count", 0) for r in repetitive_roles)
    office_employees     = max(0, total_employees - repetitive_employees)

    p["office_employees"]     = office_employees
    p["repetitive_employees"] = repetitive_employees
    audit_set.personnel = p
    flag_modified(audit_set, "personnel")


def _create_auto_stages(db: Session, audit_set: AuditSet, result: dict | None) -> None:
    """Insert auto-generated AuditSetStage rows based on audit_type."""
    audit_type = (audit_set.audit_type or "initial").lower()

    if audit_type == "initial":
        stage_defs = [
            ("stage_1", 1, result.get("final_ph1") if result else None),
            ("stage_2", 2, result.get("final_ph2") if result else None),
        ]
    elif is_surveillance_like_audit_type(audit_type):
        stage_defs = [
            ("surveillance", 1, result.get("final_surv1") if result else None),
        ]
    elif audit_type == "recertification":
        stage_defs = [
            ("recertification", 1, result.get("final_recert") if result else None),
        ]
    elif audit_type == "special":  # single special-purpose visit
        stage_defs = [
            ("stage_1", 1, result.get("final_total") if result else None),
        ]
    else:
        logger.warning(
            "[AuditSet] Unknown audit_type=%r for id=%s — defaulting to stage_1 + stage_2",
            audit_type, getattr(audit_set, "id", "?"),
        )
        stage_defs = [
            ("stage_1", 1, result.get("final_ph1") if result else None),
            ("stage_2", 2, result.get("final_ph2") if result else None),
        ]

    for stage_type, order, audit_days in stage_defs:
        db.add(AuditSetStage(
            id=str(uuid.uuid4()),
            audit_set_id=audit_set.id,
            stage_type=stage_type,
            stage_order=order,
            audit_days=audit_days,
        ))


# ---------------------------------------------------------------------------
# Public CRUD functions
# ---------------------------------------------------------------------------

def create_audit_set(db: Session, data: AuditSetCreateSchema) -> AuditSet:
    """Create a new AuditSet, run the calculator, auto-create stages. Returns persisted row."""
    # Default the spoken audit language from the company's country if not supplied.
    if not data.audit_language:
        data.audit_language = COUNTRY_LANGUAGE.get(data.country, "English")

    audit_set = AuditSet(
        id=str(uuid.uuid4()),
        plan_number=_next_plan_number(db),
        client_reference=(data.client_reference or None),
        status="draft",
        company_name=data.company_name,
        company_address=data.company_address,
        country=data.country,
        city=data.city,
        phone=data.phone,
        email=data.email,
        website=data.website,
        representative=data.representative,
        standards=data.standards,
        audit_type=data.audit_type,
        is_transfer=data.is_transfer,
        cycle_number=data.cycle_number,
        accreditation_body=data.accreditation_body,
        scope_tr=data.scope_tr,
        scope_en=data.scope_en,
        non_applicable_clauses=data.non_applicable_clauses,
        personnel=data.personnel.model_dump(),
        sites=additional_sites(
            [s.model_dump() for s in data.sites],
            data.company_address,
        ),
        integration_level=data.integration_level.model_dump(),
        certification_fee=data.certification_fee,
        surveillance_fee=data.surveillance_fee,
        currency=data.currency or "USD",
        ea_code=data.ea_code,
        ea_category=data.ea_category,
        ea_technical_area=data.ea_technical_area,
        audit_language=data.audit_language,
        document_language=data.document_language or "turkish",
        application_data=data.application_data.model_dump() if data.application_data else None,
    )
    db.add(audit_set)
    db.flush()  # populate audit_set.id before child rows

    # 2A — Derive scope_integration_level from boolean fields BEFORE calculation
    # so the engine applies the correct IAF MD 11 rate on creation.
    il = audit_set.integration_level or {}
    yes_count = sum(1 for v in il.values() if v is True)
    if yes_count <= 1:
        audit_set.scope_integration_level = "Low"
    elif yes_count <= 3:
        audit_set.scope_integration_level = "Medium"
    else:
        audit_set.scope_integration_level = "High"

    # 2B — Derive required_scope BEFORE calculation so food chain categories
    # (and any other scope-driven inputs) reach the engine on the first pass.
    audit_set.required_scope = derive_required_scope(
        standards=audit_set.standards or [],
        scope_tr=audit_set.scope_tr,
        scope_en=audit_set.scope_en,
        ea_code=audit_set.ea_code,
        application_data=audit_set.application_data,
    )

    result = _run_calculation(audit_set)
    if result:
        audit_set.man_day_result = result
        audit_set.effective_employees = int(round(result.get("eps", 0)))
        audit_set.risk_category = (
            result["standard_results"][0].get("category", "").upper()
            if result.get("standard_results") else None
        )
        _writeback_personnel_split(audit_set)

    # Auto-populate top-level ea_code from the derived scope so EA/IAF Code
    # never renders "None" in FR.223/FR.224 even when the user skipped the
    # explicit "derive scope" step.
    _auto_populate_ea_fields(audit_set)

    _create_auto_stages(db, audit_set, result)
    db.commit()
    db.refresh(audit_set)
    logger.info("[AuditSet] Created id=%s plan_number=%s", audit_set.id, audit_set.plan_number)
    return audit_set


def get_audit_set(db: Session, audit_set_id: str) -> AuditSet | None:
    """Return AuditSet by ID (including archived), or None."""
    return db.query(AuditSet).filter(AuditSet.id == audit_set_id).first()


def quick_calculate(db: Session, audit_set_id: str, data: QuickCalcSchema) -> AuditSet | None:
    """
    Re-run the IAF MD 5 calculator for an audit set with updated personnel /
    integration data. Persists new man_day_result and updates existing stage
    audit_days. Returns the refreshed AuditSet, or None if not found.
    """
    audit_set = get_audit_set(db, audit_set_id)
    if not audit_set:
        return None

    # Omitted fields are not edits. A partial recalculation must not erase
    # shift details, repetitive roles or the original integration answers.
    submitted_personnel = data.personnel.model_dump(exclude_unset=True)
    total_submitted = sum(
        submitted_personnel.get(k, 0)
        for k in ("full_time", "part_time", "subcontractors", "seasonal", "unskilled")
    )
    if total_submitted > 0:
        audit_set.personnel = {**(audit_set.personnel or {}), **submitted_personnel}
    if "integration_level" in data.model_fields_set:
        audit_set.integration_level = {
            **(audit_set.integration_level or {}),
            **data.integration_level.model_dump(exclude_unset=True),
        }

    if data.ea_code is not None:
        audit_set.ea_code = data.ea_code
    if data.ea_category is not None:
        audit_set.ea_category = data.ea_category
    if data.scope_integration_level is not None:
        audit_set.scope_integration_level = data.scope_integration_level

    # Ensure required_scope is populated before calculation so food chain
    # categories (ISO 22000 / FSSC) flow into the engine on legacy records.
    if not audit_set.required_scope:
        audit_set.required_scope = _initial_planning_scope(audit_set)

    result = _recalculate_or_rollback(db, audit_set)
    db.commit()
    db.refresh(audit_set)
    logger.info("[AuditSet] quick_calculate done for id=%s final_total=%s", audit_set_id, result.get("final_total"))
    return audit_set


def _stage_recommendations(audit_set: AuditSet, result: dict) -> dict:
    audit_type = (audit_set.audit_type or "initial").lower()
    stage_day_map: dict[str, float | None] = {}
    if audit_type == "initial":
        stage_day_map = {"stage_1": result.get("final_ph1"), "stage_2": result.get("final_ph2")}
    elif is_surveillance_like_audit_type(audit_type):
        stage_day_map = {"surveillance": result.get("final_surv1")}
    elif audit_type == "recertification":
        stage_day_map = {"recertification": result.get("final_recert")}
    elif audit_type == "special":
        stage_day_map = {"stage_1": result.get("final_total")}
    else:
        stage_day_map = {"stage_1": result.get("final_ph1"), "stage_2": result.get("final_ph2")}

    return stage_day_map


def _recalculate_or_rollback(db: Session, audit_set: AuditSet) -> dict:
    """Persist inputs and their recommendations together, or neither."""
    result = _run_calculation(audit_set)
    if not result:
        missing_food = any(
            row.get("type") == "food" and not row.get("codes")
            for row in (audit_set.required_scope or {}).values() if isinstance(row, dict)
        )
        db.rollback()
        if missing_food:
            raise HTTPException(422, "Select the ISO 22000 food-chain category before recalculating. No changes were saved.")
        raise HTTPException(422, "Audit days could not be calculated. No scope changes were saved.")
    previous = _stage_recommendations(audit_set, audit_set.man_day_result or {})
    audit_set.man_day_result = result
    audit_set.effective_employees = int(round(result.get("eps", 0)))
    audit_set.risk_category = (
        result["standard_results"][0].get("category", "").upper()
        if result.get("standard_results") else None
    )
    _writeback_personnel_split(audit_set)
    stage_day_map = _stage_recommendations(audit_set, result)
    for stage in audit_set.stages:
        if stage.status != "pending" or (
            stage.audit_days is not None and stage.audit_days != previous.get(stage.stage_type)
        ):
            continue
        new_days = stage_day_map.get(stage.stage_type)
        if new_days is not None:
            stage.audit_days = new_days
    return result


def confirm_ea_scope(
    db: Session, audit_set_id: str, expected_updated_at: datetime, submitted: dict, planner_id: str,
) -> AuditSet:
    """Commit the reviewed scope and a calculation from the same snapshot, or neither."""
    audit_set = db.query(AuditSet).filter(AuditSet.id == audit_set_id).with_for_update().first()
    if not audit_set:
        raise HTTPException(404, "Application not found.")
    if not _in_scope_review(audit_set) or audit_set.updated_at != expected_updated_at:
        raise HTTPException(409, "The application has changed. Reload and review the scope again.")
    derived = _scope_for(audit_set)
    existing = planning_scope(audit_set.required_scope)
    submitted = planning_scope(submitted)
    scope = {**derived, **existing}
    ea_rows = [iso for iso, row in derived.items() if row.get("type") == "ea"]
    food_rows = [iso for iso, row in derived.items() if row.get("type") == "food"]
    if not ea_rows and not food_rows:
        raise HTTPException(422, "This application has no EA or food-chain classifications.")
    for iso in food_rows:
        # A legacy EA-only request can keep a previously saved category, but
        # must never silently confirm an inferred one that the planner did not see.
        entry = submitted.get(iso, existing.get(iso)) or {}
        raw = entry.get("codes") if isinstance(entry, dict) else None
        if not isinstance(raw, list) or not raw or any(
            not isinstance(code, str) or _food_code(code) not in ISO22000_CATEGORY_TIME for code in raw
        ):
            raise HTTPException(422, f"Select a valid food-chain category for {iso} before confirming.")
        scope[iso] = {"type": "food", "codes": _unique_preserve([_food_code(c) for c in raw])}
    for iso in ea_rows:
        entry = submitted.get(iso) or {}
        raw = entry.get("codes") if isinstance(entry, dict) else None
        if not isinstance(raw, list) or not raw or any(
            not isinstance(c, str) or not re.fullmatch(r"(?:EA|IAF)?\s*(?:0?[1-9]|[12][0-9]|3[0-9])", c.strip(), re.I)
            for c in raw
        ):
            raise HTTPException(422, f"Select valid EA codes for {iso} before confirming.")
        risk = entry.get("risk")
        if risk not in ("High", "Medium", "Low") and not (iso == "ISO 14001" and risk == "Limited"):
            raise HTTPException(422, f"Choose the risk or complexity level for {iso}.")
        scope[iso] = {"type": "ea", "codes": _split_ea_codes(",".join(raw)), "risk": risk}
    previous_category, _ = _derived_category_displays(audit_set.required_scope)
    audit_set.required_scope = scope
    if ea_rows:
        audit_set.ea_code = ea_code_from_required_scope(scope)
    if food_rows and (not audit_set.ea_category or audit_set.ea_category == previous_category):
        audit_set.ea_category, _ = _derived_category_displays(scope)
    result = _recalculate_or_rollback(db, audit_set)
    reviewed = [f"{iso}: {', '.join(scope[iso]['codes'])}" for iso in ea_rows + food_rows]
    recommendations = ", ".join(
        f"{stage.replace('_', ' ')}: {days}" for stage, days in _stage_recommendations(audit_set, result).items()
    )
    db.add(AuditSetStatusEvent(
        audit_set_id=audit_set.id, from_status=audit_set.workflow_status,
        to_status=audit_set.workflow_status, triggered_by=planner_id,
        notes=f"Scope confirmed: {'; '.join(reviewed)}; recommended audit days: {recommendations}",
    ))
    db.commit()
    db.refresh(audit_set)
    return audit_set


def list_audit_sets(db: Session, status: str | None = None) -> list[AuditSet]:
    """Return all audit sets, newest first. Optionally filter by status."""
    q = db.query(AuditSet)
    if status:
        q = q.filter(AuditSet.status == status)
    return q.order_by(AuditSet.created_at.desc()).all()


def update_planning(
    db: Session,
    audit_set_id: str,
    data: AuditSetUpdatePlanningSchema,
) -> AuditSet | None:
    """
    Update EA classification, fees, and stage assignments.
    Creates a stage row if no matching stage_type + stage_order exists.
    Advances status from "draft" to "planning" on first call.
    Returns None if audit_set_id is not found.
    """
    audit_set = get_audit_set(db, audit_set_id)
    if not audit_set:
        return None

    previous_scope = planning_scope(audit_set.required_scope)
    previous_category, _ = _derived_category_displays(audit_set.required_scope)
    previous_inputs = (audit_set.sites, audit_set.application_data, audit_set.scope_integration_level)

    # ── Stage ordering: Stage 1 end MUST be strictly before Stage 2 start ──
    s1 = next((s for s in data.stages if s.stage_type == "stage_1"), None)
    s2 = next((s for s in data.stages if s.stage_type == "stage_2"), None)
    if s1 and s2 and s1.audit_date_end and s2.audit_date_start:
        if s1.audit_date_end >= s2.audit_date_start:
            raise HTTPException(
                status_code=400,
                detail=(
                    f"Stage 1 end date ({s1.audit_date_end}) must be strictly before "
                    f"Stage 2 start date ({s2.audit_date_start})."
                ),
            )

    # Update top-level fields only when provided, so partial saves (e.g. a
    # stage-only or fees-only PUT) don't wipe previously-set values.
    if data.ea_code is not None:
        audit_set.ea_code = data.ea_code
    if data.ea_category is not None:
        audit_set.ea_category = data.ea_category
    if data.ea_technical_area is not None:
        audit_set.ea_technical_area = data.ea_technical_area
    if data.certification_fee is not None:
        audit_set.certification_fee = data.certification_fee
    if data.surveillance_fee is not None:
        audit_set.surveillance_fee = data.surveillance_fee
    if data.currency is not None:
        if data.currency not in ("USD", "EUR", "TRY"):
            raise HTTPException(400, "currency must be one of: USD, EUR, TRY")
        audit_set.currency = data.currency
    # Persist optional company fields only when provided (don't wipe on stage-only saves)
    if data.representative is not None:
        audit_set.representative = data.representative
    if data.non_applicable_clauses is not None:
        audit_set.non_applicable_clauses = data.non_applicable_clauses
    if data.client_reference is not None:
        audit_set.client_reference = data.client_reference or None
    # Persist derived scope only when the caller provides it (don't wipe on stage-only saves)
    if data.required_scope is not None:
        updated_scope = planning_scope(data.required_scope)
        if _in_scope_review(audit_set):
            # The separate "Edit other categories" action must never replace a
            # newer planner decision or silently bypass review of EA/FSMS rows.
            for iso, row in _scope_for(audit_set).items():
                if row["type"] not in ("ea", "food"):
                    continue
                if iso in updated_scope and updated_scope[iso] != previous_scope.get(iso):
                    db.rollback()
                    raise HTTPException(409, "Review codes and categories before saving this classification.")
                if iso in previous_scope:
                    updated_scope[iso] = previous_scope[iso]
        audit_set.required_scope = updated_scope
        if data.ea_category is None and audit_set.ea_category == previous_category:
            audit_set.ea_category, _ = _derived_category_displays(updated_scope)
        # required_scope is the authoritative classification edited during
        # application review. Keep the legacy document field synchronized
        # unless the caller explicitly supplied a separate ea_code.
        if data.ea_code is None:
            scoped_ea_code = ea_code_from_required_scope(updated_scope)
            if scoped_ea_code is not None:
                audit_set.ea_code = scoped_ea_code or None
    if data.scope_integration_level is not None:
        audit_set.scope_integration_level = data.scope_integration_level
    if data.audit_language is not None:
        audit_set.audit_language = data.audit_language
    if data.document_language is not None:
        audit_set.document_language = data.document_language
    if data.application_date is not None:
        audit_set.application_date = data.application_date
    if data.application_data is not None:
        # Planner edits update the standards/calculator fields but must not
        # erase server-owned application evidence metadata. In particular,
        # company_document_manifest is the recovery link between the submitted
        # application and the original uploaded objects.
        audit_set.application_data = {
            **(audit_set.application_data or {}),
            **data.application_data.model_dump(exclude_unset=True),
        }
        flag_modified(audit_set, "application_data")
    if data.sites is not None:
        audit_set.sites = additional_sites(
            [site.model_dump() for site in data.sites],
            audit_set.company_address,
        )
        flag_modified(audit_set, "sites")
    if data.transfer_reviewer_id is not None or data.transfer_reviewer_name is not None:
        _validate_transfer_reviewer_choice(audit_set, data.transfer_reviewer_id)
        audit_set.transfer_reviewer_id = data.transfer_reviewer_id or None
        audit_set.transfer_reviewer_name = data.transfer_reviewer_name or None

    # Upsert stages
    for stage_input in data.stages:
        existing = next(
            (s for s in audit_set.stages
             if s.stage_type == stage_input.stage_type
             and s.stage_order == stage_input.stage_order),
            None,
        )
        payload = dict(
            notification_date=stage_input.notification_date,
            audit_date_start=stage_input.audit_date_start,
            audit_date_end=stage_input.audit_date_end,
            lead_auditor_id=stage_input.lead_auditor_id,
            lead_auditor_name=stage_input.lead_auditor_name,
            auditors=[a.model_dump() for a in stage_input.auditors],
            technical_experts=[a.model_dump() for a in stage_input.technical_experts],
            observers=[a.model_dump() for a in stage_input.observers],
            trainees= [a.model_dump() for a in stage_input.trainees],
            ik_experts=[a.model_dump() for a in stage_input.ik_experts],
            evaluators=[a.model_dump() for a in stage_input.evaluators],
            audit_days=stage_input.audit_days,
            status=stage_input.status,
        )
        if existing:
            for k, v in payload.items():
                setattr(existing, k, v)
        else:
            db.add(AuditSetStage(
                id=str(uuid.uuid4()),
                audit_set_id=audit_set.id,
                stage_type=stage_input.stage_type,
                stage_order=stage_input.stage_order,
                **payload,
            ))

    # Portal 64 — persist committee_members snapshot when provided.
    # Validation (no-overlap, coverage) is done upstream in the router.
    # flag_modified is required for JSON columns so SQLAlchemy detects the
    # change even when replacing the entire value (not just mutating in-place).
    if data.committee_members is not None:
        audit_set.committee_members = data.committee_members
        flag_modified(audit_set, "committee_members")
        _validate_transfer_reviewer_choice(audit_set, audit_set.transfer_reviewer_id)

    _validate_transfer_reviewer_choice(audit_set, audit_set.transfer_reviewer_id)

    # Auto-populate ea_code (and required_scope on legacy records) so
    # documents stop showing "None" for EA/IAF Code. The user's manual
    # ea_code from the payload wins because that branch runs above.
    _auto_populate_ea_fields(audit_set)

    changed_inputs = previous_inputs != (audit_set.sites, audit_set.application_data, audit_set.scope_integration_level)
    changed_scope = data.required_scope is not None and previous_scope != audit_set.required_scope
    if (changed_inputs or changed_scope) and audit_set.status in {"draft", "planning"}:
        # Unconfirmed applications get a fresh preview only. Fee/date/team
        # saves never trigger the engine or change stage-day assignments.
        if audit_set.man_day_result and not pending_scope_suggestions(audit_set):
            _recalculate_or_rollback(db, audit_set)

    if audit_set.status == "draft":
        audit_set.status = "planning"

    db.commit()
    db.refresh(audit_set)
    logger.info("[AuditSet] Planning updated id=%s", audit_set.id)
    return audit_set


def derive_and_save_scope(
    db: Session,
    audit_set_id: str,
) -> AuditSet | None:
    """
    Run keyword-based scope derivation against the stored scope text and
    save the result to audit_set.required_scope.  Returns None if not found.
    """
    audit_set = get_audit_set(db, audit_set_id)
    if not audit_set:
        return None

    scoped = _initial_planning_scope(audit_set)
    if _in_scope_review(audit_set) and audit_set.required_scope:
        # A separate derivation request must not overwrite a reviewed classification.
        scoped.update(audit_set.required_scope)
    audit_set.required_scope = scoped
    db.commit()
    db.refresh(audit_set)
    logger.info("[AuditSet] Scope derived and saved id=%s → %s", audit_set.id, scoped)
    return audit_set


# ---------------------------------------------------------------------------
# Certificate management
# ---------------------------------------------------------------------------

def _add_certificate_years(issued: date, years: int = 3) -> date:
    """Return the certificate expiry date, handling leap-day issue dates."""
    try:
        return issued.replace(year=issued.year + years)
    except ValueError:
        return issued.replace(year=issued.year + years, day=28)


def _derive_certificate_issue_date(
    db: Session,
    audit_set: AuditSet,
    fallback_date: date | None = None,
) -> date:
    """Best available issue date for rows that are already certified."""
    certificate_doc = (
        db.query(AuditSetSharedDocument)
        .filter_by(audit_set_id=audit_set.id, document_type="certificate")
        .order_by(
            AuditSetSharedDocument.released_at.desc().nullslast(),
            AuditSetSharedDocument.created_at.desc(),
        )
        .first()
    )
    if certificate_doc:
        issued_at = certificate_doc.released_at or certificate_doc.created_at
        if issued_at:
            return issued_at.date()

    certified_event = (
        db.query(AuditSetStatusEvent)
        .filter_by(audit_set_id=audit_set.id, to_status="certified")
        .order_by(AuditSetStatusEvent.triggered_at.desc())
        .first()
    )
    if certified_event and certified_event.triggered_at:
        return certified_event.triggered_at.date()

    return fallback_date or date.today()


def ensure_cert_dates_for_certified(
    db: Session,
    audit_sets: list[AuditSet] | None = None,
    fallback_date: date | None = None,
) -> bool:
    """
    Certified/continued clients must have certificate dates so planner, CRM,
    and dashboard lists can show them as valid certificates.
    """
    targets = audit_sets
    if targets is None:
        targets = (
            db.query(AuditSet)
            .filter(AuditSet.status != "archived")
            .filter(AuditSet.workflow_status == "certified")
            .filter(
                or_(
                    AuditSet.cert_issued_date.is_(None),
                    AuditSet.cert_expiry_date.is_(None),
                    AuditSet.cert_status.is_(None),
                )
            )
            .all()
        )

    changed = False
    for audit_set in targets:
        if audit_set.workflow_status != "certified":
            continue
        if audit_set.cert_issued_date and audit_set.cert_expiry_date and audit_set.cert_status:
            continue

        issued = audit_set.cert_issued_date or _derive_certificate_issue_date(
            db, audit_set, fallback_date=fallback_date,
        )
        audit_set.cert_issued_date = issued
        if audit_set.cert_expiry_date is None:
            audit_set.cert_expiry_date = _add_certificate_years(issued)
        audit_set.cert_status = audit_set.compute_cert_status()
        changed = True

    return changed

def update_cert_dates(
    db: Session,
    audit_set_id: str,
    data: AuditSetCertUpdateSchema,
) -> AuditSet | None:
    """
    Update certificate issued/expiry dates and recompute cert_status.
    If cert_expiry_date is omitted but cert_issued_date is provided,
    auto-sets expiry to exactly 3 calendar years after issue.
    """
    audit_set = get_audit_set(db, audit_set_id)
    if not audit_set:
        return None

    if data.cert_issued_date is not None:
        audit_set.cert_issued_date = data.cert_issued_date

    if data.cert_expiry_date is not None:
        audit_set.cert_expiry_date = data.cert_expiry_date
    elif data.cert_issued_date is not None and audit_set.cert_expiry_date is None:
        # Auto-set to 3 calendar years from issue date
        audit_set.cert_expiry_date = _add_certificate_years(data.cert_issued_date)

    audit_set.cert_status = audit_set.compute_cert_status()
    db.commit()
    db.refresh(audit_set)
    logger.info("[AuditSet] Cert dates updated id=%s status=%s", audit_set.id, audit_set.cert_status)
    return audit_set


# ---------------------------------------------------------------------------
# Dashboard helpers
# ---------------------------------------------------------------------------

def _count_file_jobs(filename: str) -> int:
    """Count job directories containing `filename` whose state is not terminal."""
    from config.settings import get_settings
    base = Path(get_settings().storage_base_path)
    if not base.exists():
        return 0
    count = 0
    for job_dir in base.iterdir():
        if not job_dir.is_dir():
            continue
        status_file = job_dir / filename
        if not status_file.exists():
            continue
        try:
            data = json.loads(status_file.read_text(encoding="utf-8"))
            if data.get("state") not in ("COMPLETE", "FAILED"):
                count += 1
        except Exception:
            pass
    return count


def get_dashboard_stats(db: Session) -> dict:
    """Return aggregate counts for the dashboard stats cards."""
    if ensure_cert_dates_for_certified(db):
        db.commit()

    total_plans = (
        db.query(func.count(AuditSet.id))
        .filter(AuditSet.status != "archived")
        .scalar() or 0
    )
    active_certs = (
        db.query(func.count(AuditSet.id))
        .filter(AuditSet.cert_status == "active")
        .scalar() or 0
    )
    approaching = (
        db.query(func.count(AuditSet.id))
        .filter(AuditSet.cert_status == "approaching_expiry")
        .scalar() or 0
    )
    expired = (
        db.query(func.count(AuditSet.id))
        .filter(AuditSet.cert_status == "expired")
        .scalar() or 0
    )
    open_jobs       = _count_file_jobs("status.json")
    pending_reviews = _count_file_jobs("review_status.json")

    return {
        "total_plans":          total_plans,
        "active_certificates":  active_certs,
        "approaching_expiry":   approaching,
        "expired":              expired,
        "open_jobs":            open_jobs,
        "pending_reviews":      pending_reviews,
    }


def list_clients(
    db: Session,
    search: str | None = None,
    standard: str | None = None,
    cert_status: str | None = None,
    audit_type: str | None = None,
    limit: int = 50,
    offset: int = 0,
) -> list[AuditSet]:
    """
    Return audit sets with stages eagerly loaded, ordered newest-first.
    Excludes archived records. Applies AND filters for every non-None param.
    """
    if ensure_cert_dates_for_certified(db):
        db.commit()

    q = (
        db.query(AuditSet)
        .options(selectinload(AuditSet.stages))
        .filter(AuditSet.status != "archived")
    )
    if search:
        q = q.filter(or_(
            AuditSet.company_name.ilike(f"%{search}%"),
            AuditSet.client_reference.ilike(f"%{search}%"),
        ))
    if standard:
        # standards is stored as JSON text in SQLite; match the quoted value
        q = q.filter(cast(AuditSet.standards, String).like(f'%"{standard}"%'))
    if cert_status:
        q = q.filter(AuditSet.cert_status == cert_status)
    if audit_type:
        q = q.filter(AuditSet.audit_type == audit_type)
    return q.order_by(AuditSet.created_at.desc()).limit(limit).offset(offset).all()
