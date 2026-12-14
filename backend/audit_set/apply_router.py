"""
BATUHAN — Public client application form router.
POST /apply — no authentication required.
"""
from __future__ import annotations
from dataclasses import dataclass
import logging
import mimetypes
from pathlib import Path
import re
import secrets
import string
import uuid

from fastapi import APIRouter, Depends, File, Form, HTTPException, UploadFile
from pydantic import BaseModel, ValidationError
from typing import Optional
from sqlalchemy.orm import Session
from sqlalchemy import func
from sqlalchemy.exc import DBAPIError, OperationalError
from passlib.context import CryptContext

from audit_set.db_models import (
    AuditSet,
    AuditSetCompanyDocument,
    AuditSetStage,
    AuditSetStatusEvent,
    get_db as get_audit_db,
)
from audit_set.workflow_policy import FR218_BEFORE_COMMERCIAL_VERSION
from audit_set.audit_types import SCOPE_EXTENSION, SURVEILLANCE_1_SCOPE_EXTENSION
from audit_set.service import _create_auto_stages
from auth.db_models import PlatformUser, get_db as get_auth_db
from auth.policy import CLIENT_EMAIL_VERIFICATION, policy_enabled
from auth.otp import generate_otp
from email_service import send_client_welcome, send_otp_code
from storage.document_store import delete as store_delete, upload as store_upload
from site_addresses import additional_sites

router = APIRouter(prefix="/apply", tags=["application"])
logger = logging.getLogger(__name__)
pwd_ctx = CryptContext(schemes=["bcrypt"], deprecated="auto")

ALLOWED_STANDARDS = {"QMS", "EMS", "OHSMS", "FSMS", "ISMS", "MDQMS", "ABMS", "ENMS"}
ALLOWED_AUDIT_TYPES = {
    "initial",
    "surveillance_1",
    "surveillance_2",
    SCOPE_EXTENSION,
    SURVEILLANCE_1_SCOPE_EXTENSION,
    "recertification",
}
ALLOWED_COMPANY_DOCUMENT_EXTENSIONS = {
    ".pdf",
    ".doc",
    ".docx",
    ".xls",
    ".xlsx",
    ".ppt",
    ".pptx",
    ".png",
    ".jpg",
    ".jpeg",
    ".txt",
    ".csv",
}
MAX_COMPANY_DOCUMENTS = 20
MAX_COMPANY_DOCUMENT_BYTES = 25 * 1024 * 1024
MAX_COMPANY_DOCUMENT_TOTAL_BYTES = 100 * 1024 * 1024


@dataclass(frozen=True)
class CompanyDocumentUpload:
    file_name: str
    content_type: str
    content: bytes


class SiteDetailInput(BaseModel):
    name: str = ""
    address: str = ""
    employee_count: int = 0
    process: str = ""


class ClientApplicationSchema(BaseModel):
    # ── Company info ──────────────────────────────────────────────────────
    company_name: str
    company_address: str
    city: str = ""
    country: str = ""
    phone: str = ""
    website: str = ""

    # ── Contact person ────────────────────────────────────────────────────
    representative_name: str          # becomes representative + client account full_name
    representative_email: str         # becomes client account email

    # ── Certification request ─────────────────────────────────────────────
    standards: list[str]              # subset of ALLOWED_STANDARDS
    audit_type: str                   # includes scope_extension and surveillance_1_scope_extension
    is_transfer: bool = False

    # ── Scope ─────────────────────────────────────────────────────────────
    scope_description: str = ""

    # ── Personnel — IAF MD5 breakdown ─────────────────────────────────────
    full_time_employees: int = 0           # permanent full-time workforce
    part_time_employees: int = 0           # part-time employees (will be × 0.5 FTE)
    subcontractor_employees: int = 0       # subcontractors (in scope of certification)
    seasonal_employees: int = 0            # seasonal workforce at peak
    shift_count: int = 1                   # number of production shifts
    shift_same_process: bool = False       # same work repeated across shifts

    # Legacy field — still accepted; used if full_time_employees is 0
    total_employees: int = 0

    # ── Additional sites ──────────────────────────────────────────────────
    has_additional_sites: bool = False
    additional_site_count: int = 0
    site_details: list[SiteDetailInput] = []

    # ── ISO 50001 — EnMS energy profile ──────────────────────────────────
    enms_annual_energy_tj: Optional[float] = None
    enms_num_energy_types: Optional[int] = None
    enms_num_seus: Optional[int] = None

    # ── ISO 22000 / FSSC 22000 — FSMS ────────────────────────────────────
    fsms_food_chain_categories: list[str] = []
    fsms_haccp_studies: Optional[int] = None
    fsms_offsite_storage_count: int = 0
    fsms_separate_head_office: bool = False
    fsms_fssc22000: bool = False
    fsms_seasonal_production: bool = False

    # ── ISO 27001 — ISMS ─────────────────────────────────────────────────
    isms_technical_area: Optional[str] = None   # "A" | "B" | "C" | "D"
    isms_data_role: Optional[str] = None        # "Controller" | "Processor" | "Both"

    # ── ISO 13485 — MDQMS ────────────────────────────────────────────────
    mdqms_device_classes: list[str] = []

    # ── Consultant referral ───────────────────────────────────────────────────
    consultant_code: Optional[str] = None   # consultant's username; looked up on submit


def _generate_password(length: int = 12) -> str:
    alphabet = string.ascii_letters + string.digits
    return ''.join(secrets.choice(alphabet) for _ in range(length))


def _safe_storage_name(file_name: str) -> str:
    base_name = Path(file_name).name.strip()
    clean_name = re.sub(r"[^A-Za-z0-9._ -]", "_", base_name)
    return clean_name[:180] or "document"


async def _read_company_documents(
    uploads: list[UploadFile],
) -> list[CompanyDocumentUpload]:
    if len(uploads) > MAX_COMPANY_DOCUMENTS:
        raise HTTPException(
            400,
            f"A maximum of {MAX_COMPANY_DOCUMENTS} company documents can be uploaded.",
        )

    documents: list[CompanyDocumentUpload] = []
    total_bytes = 0
    for upload in uploads:
        file_name = Path((upload.filename or "").replace("\\", "/")).name.strip()
        if not file_name:
            raise HTTPException(400, "Every company document must have a file name.")
        extension = Path(file_name).suffix.lower()
        if extension not in ALLOWED_COMPANY_DOCUMENT_EXTENSIONS:
            raise HTTPException(
                400,
                f"Unsupported company document type for '{file_name}'.",
            )

        content = await upload.read(MAX_COMPANY_DOCUMENT_BYTES + 1)
        if not content:
            raise HTTPException(400, f"Company document '{file_name}' is empty.")
        if len(content) > MAX_COMPANY_DOCUMENT_BYTES:
            raise HTTPException(
                413,
                f"Company document '{file_name}' exceeds the 25 MB limit.",
            )
        total_bytes += len(content)
        if total_bytes > MAX_COMPANY_DOCUMENT_TOTAL_BYTES:
            raise HTTPException(
                413,
                "The combined company document upload exceeds the 100 MB limit.",
            )
        documents.append(
            CompanyDocumentUpload(
                file_name=file_name,
                # Derive the served type from the allowed extension instead of
                # trusting the caller-provided multipart Content-Type header.
                content_type=(
                    mimetypes.guess_type(file_name)[0]
                    or "application/octet-stream"
                ),
                content=content,
            )
        )
    return documents


def _read_submission_inputs(payload: ClientApplicationSchema, db: Session):
    """Resolve all preflight data without writing, so it can be retried safely."""
    # Check email not already registered
    existing = db.query(PlatformUser).filter_by(
        email=payload.representative_email
    ).first()
    if existing:
        # Only obsolete client accounts may be replaced by a public application.
        if existing.role != "client" or (
            existing.audit_set_id and db.get(AuditSet, existing.audit_set_id) is not None
        ):
            raise HTTPException(
                409,
                "An account with this email already exists. "
                "Please log in to your client portal, or contact IFC Global if you need help.",
            )

    # Resolve consultant by username (case-insensitive) if a code was supplied
    consultant_id: str | None = None
    if payload.consultant_code:
        consultant_user = (
            db.query(PlatformUser)
            .filter(
                PlatformUser.role == "consultant",
                PlatformUser.is_active == True,
                PlatformUser.username == payload.consultant_code.strip(),
            )
            .first()
        )
        if not consultant_user:
            raise HTTPException(400, f"Consultant code '{payload.consultant_code}' not recognised.")
        consultant_id = consultant_user.id

    # Compute next plan_number (matches service-layer convention: COALESCE(MAX, 1599) + 1)
    max_plan = db.query(func.max(AuditSet.plan_number)).scalar() or 1599
    requires_activation = policy_enabled(db, CLIENT_EMAIL_VERIFICATION, initialize=False)
    return existing, consultant_id, max_plan + 1, requires_activation


def _is_database_unavailable(exc: DBAPIError) -> bool:
    return exc.connection_invalidated or isinstance(exc, OperationalError)


def _submit_application(
    payload: ClientApplicationSchema,
    db: Session,
    company_documents: list[CompanyDocumentUpload] | None = None,
):
    try:
        return _persist_application(payload, db, company_documents)
    except DBAPIError as exc:
        if not _is_database_unavailable(exc):
            raise
        db.rollback()
        # Driver errors can contain the statement and applicant data; do not log them.
        logger.warning("Client application could not be confirmed: database unavailable")
        raise HTTPException(
            503,
            "We couldn't confirm your application because the service is temporarily unavailable. "
            "Your form is still filled in. Please contact IFC Global to check whether your "
            "application was received before submitting again.",
        ) from exc


def _persist_application(
    payload: ClientApplicationSchema,
    db: Session,
    company_documents: list[CompanyDocumentUpload] | None,
):
    expected_document_count = len(company_documents or [])
    bad_standards = [s for s in payload.standards if s not in ALLOWED_STANDARDS]
    if bad_standards:
        raise HTTPException(400, f"Unknown standards: {bad_standards}")
    if payload.audit_type not in ALLOWED_AUDIT_TYPES:
        raise HTTPException(400, f"Invalid audit_type: {payload.audit_type}")
    if not payload.standards:
        raise HTTPException(400, "At least one standard is required")

    try:
        existing, consultant_id, plan_number, requires_activation = _read_submission_inputs(payload, db)
    except DBAPIError as exc:
        if not exc.connection_invalidated:
            raise
        # Pre-ping protects checkout; this handles a drop during the read-only queries.
        db.rollback()
        logger.warning("Retrying client application preflight after a database disconnect")
        existing, consultant_id, plan_number, requires_activation = _read_submission_inputs(payload, db)

    # Both tables are in the same database. Keep account replacement, the new
    # application and its new user together in one transaction, with no write replay.
    if existing is not None:
        db.delete(existing)
        db.flush()  # release the email's unique key inside the same transaction

    # Build sites list — prefer detailed entries, fall back to count-only stubs
    sites: list[dict] = []
    if payload.site_details:
        sites = [
            {
                "name":           s.name,
                "address":        s.address,
                "employee_count": s.employee_count,
                "process":        s.process,
            }
            for s in payload.site_details
        ]
    elif payload.has_additional_sites and payload.additional_site_count > 0:
        # Legacy fallback — old clients without per-site detail
        sites = [
            {"name": f"Site {i + 1}", "address": "", "employee_count": 0, "process": ""}
            for i in range(payload.additional_site_count)
        ]

    # The principal facility is already stored in company_address.  Keep the
    # sites collection strictly for genuine additional facilities, including
    # when a client accidentally repeats the main address in the form.
    sites = additional_sites(sites, payload.company_address)

    # Resolve effective full-time count (new fields take priority over legacy total_employees)
    ft = payload.full_time_employees or payload.total_employees
    pt = payload.part_time_employees
    sub = payload.subcontractor_employees
    seas = payload.seasonal_employees

    # Create AuditSet
    audit_set = AuditSet(
        plan_number=plan_number,
        company_name=payload.company_name,
        company_address=payload.company_address,
        city=payload.city,
        country=payload.country,
        phone=payload.phone,
        website=payload.website,
        representative=payload.representative_name,
        email=payload.representative_email,
        standards=payload.standards,
        audit_type=payload.audit_type,
        is_transfer=payload.is_transfer,
        scope_en=payload.scope_description,
        scope_tr="",
        accreditation_body="UAF",
        status="draft",
        workflow_status="pending_review",
        workflow_version=FR218_BEFORE_COMMERCIAL_VERSION,
        submitted_via_portal=True,
        consultant_id=consultant_id,
        personnel={
            "full_time":      ft,
            "part_time":      pt,
            "subcontractors": sub,
            "seasonal":       seas,
            "unskilled":      0,
            "shift_count":    payload.shift_count,
            "shift_same_process": payload.shift_same_process,
            "repetitive_roles": [],
        },
        sites=sites,
        application_data={
            "enms_annual_energy_tj":      payload.enms_annual_energy_tj,
            "enms_num_energy_types":      payload.enms_num_energy_types,
            "enms_num_seus":              payload.enms_num_seus,
            "fsms_food_chain_categories": payload.fsms_food_chain_categories,
            "fsms_haccp_studies":         payload.fsms_haccp_studies,
            "fsms_offsite_storage_count": payload.fsms_offsite_storage_count,
            "fsms_separate_head_office":  payload.fsms_separate_head_office,
            "fsms_fssc22000":             payload.fsms_fssc22000,
            "fsms_seasonal_production":   payload.fsms_seasonal_production,
            "isms_technical_area":        payload.isms_technical_area,
            "isms_data_role":             payload.isms_data_role,
            "mdqms_device_classes":       payload.mdqms_device_classes,
            "part_time_fte_factor":       0.5,
            "subcontractors_in_scope":    True,
        },
    )
    db.add(audit_set)
    db.flush()   # get audit_set.id
    audit_set_id = audit_set.id

    # Auto-create stages so the CB stage-planning panel renders immediately
    _create_auto_stages(db, audit_set, None)

    # Log status event
    event = AuditSetStatusEvent(
        audit_set_id=audit_set.id,
        from_status=None,
        to_status="pending_review",
        triggered_by="client_portal",
        notes="Application submitted via client portal",
    )
    db.add(event)

    # Create client PlatformUser
    temp_password = _generate_password()
    user = PlatformUser(
        email=payload.representative_email,
        username=payload.representative_email,
        password_hash=pwd_ctx.hash(temp_password),
        full_name=payload.representative_name,
        role="client",
        is_active=True,
        is_activated=not requires_activation,
        audit_set_id=audit_set_id,
    )
    db.add(user)

    # Persist application evidence before the application becomes visible to
    # planners. The metadata row and audit-set row are committed together.
    stored_refs: list[str] = []
    document_manifest: list[dict] = []
    persisted_document_count = 0
    commit_started = False
    try:
        db.flush()  # assign the client user id for uploader traceability
        for document in company_documents or []:
            document_id = str(uuid.uuid4())
            relative_path = (
                f"company_documents/{audit_set.id}/{document_id}/"
                f"{_safe_storage_name(document.file_name)}"
            )
            storage_ref = store_upload(
                relative_path,
                document.content,
                content_type=document.content_type,
            )
            stored_refs.append(storage_ref)
            document_manifest.append(
                {
                    "id": document_id,
                    "file_path": storage_ref,
                    "file_name": document.file_name,
                    "file_type": document.content_type,
                    "file_size": len(document.content),
                    "uploader_user_id": user.id,
                    "uploader_name": payload.representative_name,
                    "uploader_role": "client",
                }
            )
            db.add(
                AuditSetCompanyDocument(
                    id=document_id,
                    audit_set_id=audit_set.id,
                    file_path=storage_ref,
                    file_name=document.file_name,
                    file_type=document.content_type,
                    file_size=len(document.content),
                    uploader_user_id=user.id,
                    uploader_name=payload.representative_name,
                    uploader_role="client",
                )
            )
        # Keep an application-owned manifest alongside the normalized rows.
        # This gives the planner read path a durable recovery source if an
        # older deployment or a partial table migration loses the auxiliary
        # row while the application and stored object still exist. Storage
        # references never leave the backend.
        audit_set.application_data = {
            **(audit_set.application_data or {}),
            "company_document_manifest": document_manifest,
        }
        # Flush and verify the metadata manifest before exposing the application
        # to planners. This catches any partial multipart/persistence failure
        # while the application and uploaded objects can still be rolled back.
        db.flush()
        persisted_document_count = (
            db.query(AuditSetCompanyDocument)
            .filter_by(audit_set_id=audit_set.id)
            .count()
        )
        if persisted_document_count != expected_document_count:
            raise RuntimeError(
                "Company document manifest mismatch: "
                f"expected {expected_document_count}, persisted {persisted_document_count}"
            )
        commit_started = True
        db.commit()
    except Exception as exc:
        db.rollback()
        database_unavailable = isinstance(exc, DBAPIError) and _is_database_unavailable(exc)
        # If the connection failed during commit, PostgreSQL may have committed
        # before the acknowledgement was lost. Keep objects that may be referenced.
        if not (commit_started and database_unavailable):
            for storage_ref in stored_refs:
                try:
                    store_delete(storage_ref)
                except Exception:
                    pass
        if database_unavailable:
            raise
        if isinstance(exc, HTTPException):
            raise
        raise HTTPException(
            500,
            "The application documents could not be stored. No application was submitted.",
        ) from exc

    # Send welcome email — best-effort; a Resend outage must not fail the submission.
    try:
        send_client_welcome(
            to=payload.representative_email,
            full_name=payload.representative_name,
            temp_password=temp_password,
            audit_set_id=audit_set_id,
        )
    except Exception:
        pass

    # New verified-mode accounts receive an activation code immediately. If
    # delivery is temporarily unavailable they can request a fresh code from
    # the activation screen after logging in.
    if requires_activation:
        try:
            code, code_hash, expires_at = generate_otp()
            if send_otp_code(
                to=payload.representative_email,
                full_name=payload.representative_name,
                otp=code,
                document_label="client account activation",
            ):
                user.activation_email = payload.representative_email
                user.activation_otp_hash = code_hash
                user.activation_otp_expires_at = expires_at
                user.activation_otp_attempts = 0
                db.commit()
        except Exception:
            pass

    return {
        "success":      True,
        "message":      "Application submitted successfully.",
        "plan_number":  plan_number,
        "username":     payload.representative_email,
        "temp_password": temp_password,
        "company_documents_received": persisted_document_count,
        "company_documents": [
            {
                "id": document["id"],
                "file_name": document["file_name"],
                "file_type": document["file_type"],
                "file_size": document["file_size"],
            }
            for document in document_manifest
        ],
    }


@router.post("")
def submit_application(
    payload: ClientApplicationSchema,
    db: Session = Depends(get_audit_db),
):
    """Backward-compatible JSON submission for applications without files."""
    return _submit_application(payload, db)


@router.post("/with-documents")
async def submit_application_with_documents(
    application: str = Form(...),
    company_documents: list[UploadFile] = File(default=[]),
    company_document_count: Optional[int] = Form(default=None),
    db: Session = Depends(get_audit_db),
):
    """Submit an application and its final, client-selected document set."""
    try:
        payload = ClientApplicationSchema.model_validate_json(application)
    except ValidationError as exc:
        raise HTTPException(422, detail=exc.errors()) from exc
    documents = await _read_company_documents(company_documents)
    if company_document_count is not None and company_document_count != len(documents):
        raise HTTPException(
            400,
            "Not all selected company documents reached the server. "
            f"Expected {company_document_count}, received {len(documents)}. "
            "Please select the files again and resubmit.",
        )
    return _submit_application(payload, db, documents)


@router.get("/consultants")
def list_consultants(auth_db: Session = Depends(get_auth_db)):
    """
    Public endpoint — returns active consultants so the apply form
    can populate a dropdown. Returns only id, full_name, username.
    No authentication required (apply form is public).
    """
    consultants = (
        auth_db.query(PlatformUser)
        .filter(PlatformUser.role == "consultant", PlatformUser.is_active == True)
        .order_by(PlatformUser.full_name)
        .all()
    )
    return [
        {"id": c.id, "full_name": c.full_name, "username": c.username}
        for c in consultants
    ]
