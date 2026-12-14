import asyncio
from io import BytesIO
from types import SimpleNamespace

import pytest
from fastapi import FastAPI, HTTPException, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, event
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from audit_set import apply_router
from audit_set.application_documents_router import (
    _require_document_access,
    get_company_document_file,
    list_company_documents,
)
from audit_set.apply_router import (
    ClientApplicationSchema,
    CompanyDocumentUpload,
    _read_company_documents,
    _submit_application,
    submit_application_with_documents,
)
from audit_set.db_models import (
    AuditSet,
    AuditSetCompanyDocument,
    Base as AuditBase,
    get_db as get_audit_db,
)
from audit_set.schemas import ApplicationDataSchema, AuditSetUpdatePlanningSchema
from audit_set.service import update_planning
from auth.db_models import Base as AuthBase, PlatformPolicy, PlatformUser


@pytest.fixture
def application_db(tmp_path):
    engine_options = {
        "connect_args": {"check_same_thread": False},
        "poolclass": StaticPool,
    }
    engine = create_engine(f"sqlite:///{tmp_path / 'application.db'}", **engine_options)
    AuditBase.metadata.create_all(engine)
    AuthBase.metadata.create_all(engine)
    session = sessionmaker(bind=engine)()
    try:
        yield session
    finally:
        session.close()
        engine.dispose()


def _payload(email: str = "client@example.com") -> ClientApplicationSchema:
    return ClientApplicationSchema(
        company_name="Example Manufacturing",
        company_address="1 Example Road",
        representative_name="Client User",
        representative_email=email,
        standards=["QMS"],
        audit_type="initial",
        scope_description="Manufacturing",
    )


def _application_client(db):
    app = FastAPI()
    app.add_middleware(
        CORSMiddleware, allow_origins=["https://ifc.example.test"], allow_methods=["POST"],
    )
    app.include_router(apply_router.router)
    app.dependency_overrides[get_audit_db] = lambda: db
    return TestClient(app)


@pytest.mark.parametrize("disconnects", [1, 2])
@pytest.mark.parametrize("query_marker", ["from platform_users", "max(audit_sets.plan_number)"])
def test_application_recovers_only_from_a_read_only_database_disconnect(
    application_db, monkeypatch, disconnects, query_marker,
):
    emails = []
    monkeypatch.setattr(apply_router, "send_client_welcome", lambda **kw: emails.append(kw))
    monkeypatch.setattr(apply_router, "send_otp_code", lambda **_: False)
    remaining = disconnects

    def drop_connection(conn, _cursor, statement, *_):
        nonlocal remaining
        if remaining and query_marker in statement.lower():
            # Lose the connection on either of the queries seen in production,
            # and let the driver/SQLAlchemy detect the loss.
            remaining -= 1
            conn.connection.driver_connection.close()

    engine = application_db.get_bind()
    event.listen(engine, "before_cursor_execute", drop_connection)
    try:
        response = _application_client(application_db).post(
            "/apply", json=_payload().model_dump(), headers={"Origin": "https://ifc.example.test"},
        )
    finally:
        event.remove(engine, "before_cursor_execute", drop_connection)

    assert remaining == 0
    assert response.headers["access-control-allow-origin"] == "https://ifc.example.test"
    # Falling back to the default activation policy must not commit during preflight.
    assert application_db.query(PlatformPolicy).count() == 0
    if disconnects == 1:
        assert response.status_code == 200, response.text
        audit_set = application_db.query(AuditSet).one()
        assert application_db.query(PlatformUser).one().audit_set_id == audit_set.id
        assert len(emails) == 1
    else:
        assert response.status_code == 503
        assert "couldn't confirm" in response.json()["detail"]
        assert application_db.query(AuditSet).count() == 0
        assert application_db.query(PlatformUser).count() == 0
        assert emails == []


@pytest.mark.parametrize("server_committed", [False, True])
def test_lost_commit_response_does_not_replay_or_remove_possible_documents(
    application_db, monkeypatch, server_committed,
):
    uploads, deletes, emails, commits = [], [], [], []
    monkeypatch.setattr(apply_router, "store_upload", lambda path, *_a, **_kw: uploads.append(path) or path)
    monkeypatch.setattr(apply_router, "store_delete", deletes.append)
    monkeypatch.setattr(apply_router, "send_client_welcome", lambda **kw: emails.append(kw))
    original_commit = application_db.commit

    def disconnect_on_commit():
        commits.append(True)
        if server_committed:
            original_commit()
        raise OperationalError(None, None, OSError("test connection loss"), connection_invalidated=True)

    monkeypatch.setattr(application_db, "commit", disconnect_on_commit)
    client = _application_client(application_db)
    response = client.post(
        "/apply/with-documents", data={"application": _payload().model_dump_json()},
        files=[("company_documents", ("Registration.pdf", b"evidence", "application/pdf"))],
    )

    assert response.status_code == 503
    assert len(commits) == len(uploads) == 1
    assert deletes == emails == []
    assert application_db.query(AuditSet).count() == int(server_committed)
    assert application_db.query(PlatformUser).count() == int(server_committed)
    assert application_db.query(AuditSetCompanyDocument).count() == int(server_committed)
    if server_committed:
        assert client.post("/apply", json=_payload().model_dump()).status_code == 409
        assert application_db.query(AuditSet).count() == 1


def test_public_submission_does_not_replace_an_internal_account(application_db):
    application_db.add(PlatformUser(
        email="client@example.com", role="planner", full_name="Planner", password_hash="test",
    ))
    application_db.commit()

    response = _application_client(application_db).post("/apply", json=_payload().model_dump())

    assert response.status_code == 409
    assert application_db.query(PlatformUser).one().role == "planner"
    assert application_db.query(AuditSet).count() == 0


def test_submission_persists_document_and_uploader_metadata(
    application_db,
    monkeypatch,
):
    audit_db = application_db
    uploaded = {}
    monkeypatch.setattr(apply_router, "policy_enabled", lambda *_, **__: False)
    monkeypatch.setattr(apply_router, "send_client_welcome", lambda **_: None)
    monkeypatch.setattr(
        apply_router,
        "store_upload",
        lambda path, content, content_type: uploaded.update(
            path=path,
            content=content,
            content_type=content_type,
        ) or path,
    )

    result = _submit_application(
        _payload(),
        audit_db,
        [
            CompanyDocumentUpload(
                file_name="Company Registration.pdf",
                content_type="application/pdf",
                content=b"%PDF-company-evidence",
            ),
        ],
    )

    audit_set = audit_db.query(AuditSet).one()
    document = audit_db.query(AuditSetCompanyDocument).one()
    user = audit_db.query(PlatformUser).one()
    assert result["success"] is True
    assert result["company_documents_received"] == 1
    assert audit_set.workflow_status == "pending_review"
    assert audit_set.workflow_version == 2
    assert document.audit_set_id == audit_set.id
    assert document.file_name == "Company Registration.pdf"
    assert document.file_type == "application/pdf"
    assert document.file_size == len(b"%PDF-company-evidence")
    assert document.uploader_user_id == user.id
    assert document.uploader_name == "Client User"
    assert uploaded["path"].startswith(f"company_documents/{audit_set.id}/")


def test_all_selected_documents_are_persisted_and_visible_to_planner(
    application_db,
    monkeypatch,
):
    audit_db = application_db
    uploaded_paths = []
    monkeypatch.setattr(apply_router, "policy_enabled", lambda *_, **__: False)
    monkeypatch.setattr(apply_router, "send_client_welcome", lambda **_: None)
    monkeypatch.setattr(
        apply_router,
        "store_upload",
        lambda path, _content, content_type: uploaded_paths.append((path, content_type)) or path,
    )

    result = _submit_application(
        _payload(),
        audit_db,
        [
            CompanyDocumentUpload("Registration.pdf", "application/pdf", b"registration"),
            CompanyDocumentUpload(
                "Tax Certificate.docx",
                "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
                b"tax-certificate",
            ),
        ],
    )

    audit_set = audit_db.query(AuditSet).one()
    planner = SimpleNamespace(role="planner", audit_set_id=None, auditor_id=None)
    planner_documents = list_company_documents(audit_set.id, audit_db, planner)

    assert result["company_documents_received"] == 2
    assert {
        (document["file_name"], document["file_size"])
        for document in result["company_documents"]
    } == {
        ("Registration.pdf", len(b"registration")),
        ("Tax Certificate.docx", len(b"tax-certificate")),
    }
    assert len(uploaded_paths) == 2
    assert {document["file_name"] for document in planner_documents} == {
        "Registration.pdf",
        "Tax Certificate.docx",
    }


def test_multipart_manifest_mismatch_is_rejected_before_application_creation(
    application_db,
):
    audit_db = application_db
    upload = UploadFile(filename="Registration.pdf", file=BytesIO(b"registration"))

    with pytest.raises(HTTPException, match="Not all selected"):
        asyncio.run(submit_application_with_documents(
            application=_payload().model_dump_json(),
            company_documents=[upload],
            company_document_count=2,
            db=audit_db,
        ))

    assert audit_db.query(AuditSet).count() == 0
    assert audit_db.query(PlatformUser).count() == 0


def test_multipart_endpoint_receives_every_repeated_file_field(
    application_db,
    monkeypatch,
):
    audit_db = application_db
    monkeypatch.setattr(apply_router, "policy_enabled", lambda *_, **__: False)
    monkeypatch.setattr(apply_router, "send_client_welcome", lambda **_: None)
    monkeypatch.setattr(
        apply_router,
        "store_upload",
        lambda path, _content, content_type: path,
    )

    app = FastAPI()
    app.include_router(apply_router.router)
    app.dependency_overrides[get_audit_db] = lambda: audit_db

    response = TestClient(app).post(
        "/apply/with-documents",
        data={
            "application": _payload().model_dump_json(),
            "company_document_count": "2",
        },
        files=[
            ("company_documents", ("Registration.pdf", b"registration", "application/pdf")),
            ("company_documents", ("Tax Certificate.pdf", b"tax", "application/pdf")),
        ],
    )

    assert response.status_code == 200
    assert response.json()["company_documents_received"] == 2
    assert audit_db.query(AuditSetCompanyDocument).count() == 2


def test_application_manifest_recovers_planner_list_and_file(
    application_db,
    monkeypatch,
    tmp_path,
):
    audit_db = application_db
    monkeypatch.setattr(apply_router, "policy_enabled", lambda *_, **__: False)
    monkeypatch.setattr(apply_router, "send_client_welcome", lambda **_: None)

    stored_file = tmp_path / "registration.pdf"

    def store_for_test(_path, content, content_type):
        stored_file.write_bytes(content)
        return str(stored_file)

    monkeypatch.setattr(apply_router, "store_upload", store_for_test)
    result = _submit_application(
        _payload(),
        audit_db,
        [CompanyDocumentUpload("Registration.pdf", "application/pdf", b"registration")],
    )
    audit_set = audit_db.query(AuditSet).one()
    document_id = result["company_documents"][0]["id"]

    # Simulate the regression: application + object remain, but the auxiliary
    # document row is missing. The application-owned manifest must still make
    # the evidence visible and downloadable to the planner.
    audit_db.query(AuditSetCompanyDocument).delete()
    audit_db.commit()

    planner = SimpleNamespace(role="planner", audit_set_id=None, auditor_id=None)
    documents = list_company_documents(audit_set.id, audit_db, planner)
    response = get_company_document_file(
        audit_set.id,
        document_id,
        False,
        audit_db,
        planner,
    )

    assert [document["file_name"] for document in documents] == ["Registration.pdf"]
    assert response.path == str(stored_file)


def test_planner_application_data_update_preserves_document_manifest(
    application_db,
    monkeypatch,
):
    audit_db = application_db
    monkeypatch.setattr(apply_router, "policy_enabled", lambda *_, **__: False)
    monkeypatch.setattr(apply_router, "send_client_welcome", lambda **_: None)
    monkeypatch.setattr(
        apply_router,
        "store_upload",
        lambda path, _content, content_type: path,
    )
    _submit_application(
        _payload(),
        audit_db,
        [CompanyDocumentUpload("Registration.pdf", "application/pdf", b"registration")],
    )
    audit_set = audit_db.query(AuditSet).one()
    manifest = audit_set.application_data["company_document_manifest"]

    update_planning(
        audit_db,
        audit_set.id,
        AuditSetUpdatePlanningSchema(
            application_data=ApplicationDataSchema(enms_num_seus=4),
        ),
    )

    audit_db.refresh(audit_set)
    assert audit_set.application_data["company_document_manifest"] == manifest
    assert audit_set.application_data["enms_num_seus"] == 4


def test_document_storage_failure_does_not_submit_application(
    application_db,
    monkeypatch,
):
    audit_db = application_db
    monkeypatch.setattr(apply_router, "policy_enabled", lambda *_, **__: False)
    monkeypatch.setattr(
        apply_router,
        "store_upload",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(OSError("storage down")),
    )

    with pytest.raises(HTTPException, match="documents could not be stored"):
        _submit_application(
            _payload(),
            audit_db,
            [
                CompanyDocumentUpload(
                    file_name="Registration.pdf",
                    content_type="application/pdf",
                    content=b"%PDF-evidence",
                ),
            ],
        )

    assert audit_db.query(AuditSet).count() == 0
    assert audit_db.query(PlatformUser).count() == 0


def test_company_document_validation_rejects_unsafe_and_oversized_files(monkeypatch):
    unsafe = UploadFile(filename="malware.exe", file=BytesIO(b"payload"))
    with pytest.raises(HTTPException, match="Unsupported"):
        asyncio.run(_read_company_documents([unsafe]))

    monkeypatch.setattr(apply_router, "MAX_COMPANY_DOCUMENT_BYTES", 3)
    oversized = UploadFile(filename="evidence.pdf", file=BytesIO(b"1234"))
    with pytest.raises(HTTPException, match="25 MB"):
        asyncio.run(_read_company_documents([oversized]))


def test_company_document_type_is_derived_from_allowed_extension():
    upload = UploadFile(
        filename=r"C:\fakepath\company-registration.pdf",
        file=BytesIO(b"%PDF-evidence"),
    )
    documents = asyncio.run(_read_company_documents([upload]))

    assert documents[0].file_name == "company-registration.pdf"
    assert documents[0].content_type == "application/pdf"


def test_access_is_status_independent_and_scoped_to_application_owner():
    audit_set = SimpleNamespace(id="application-1", workflow_status="pending_review")
    planner = SimpleNamespace(role="planner", audit_set_id=None, auditor_id=None)
    owner = SimpleNamespace(role="client", audit_set_id="application-1", auditor_id=None)
    other_client = SimpleNamespace(role="client", audit_set_id="application-2", auditor_id=None)

    _require_document_access(audit_set, planner, None)
    _require_document_access(audit_set, owner, None)
    with pytest.raises(HTTPException, match="Not authorized"):
        _require_document_access(audit_set, other_client, None)

    audit_set.workflow_status = "certified"
    _require_document_access(audit_set, planner, None)
