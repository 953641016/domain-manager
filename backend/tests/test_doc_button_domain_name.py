"""Domain override API regression tests; database and all external I/O are local fakes."""
import json
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from app.main import app
from app.api.v1 import feishu
from app.config import Config
from app.core.database import Base, get_db
from app.models.request import Request
from app.models.user import User
from app.services.feishu_doc_parser import FeishuDocParser


PATH = "/api/v1/feishu/doc-button/submit"
TXT = "google-site-verification=direct-test-value"
DOC = "https://example.feishu.cn/docx/test-document"


@pytest.fixture
def api(monkeypatch):
    def forbidden(*args, **kwargs):
        raise AssertionError("Unexpected external request or document access")

    monkeypatch.setattr("requests.sessions.Session.request", forbidden)
    monkeypatch.setattr(Config, "FEISHU_VERIFICATION_TOKEN", "test-automation-token")
    monkeypatch.setattr(feishu, "get_feishu_service_for_user", forbidden)
    account = SimpleNamespace(id=1, provider_code="cloudflare", registrar_code="cloudflare")
    monkeypatch.setattr(feishu, "_get_reviewable_dns_accounts", lambda *_: [account])
    monkeypatch.setattr(feishu, "_pick_default_dns_account", lambda *_: account)
    monkeypatch.setattr(feishu, "_get_reviewable_reg_accounts", lambda *_: [account])
    monkeypatch.setattr(feishu, "_pick_default_reg_account", lambda *_: account)
    monkeypatch.setattr(feishu, "_quote_reg_account_prices", lambda *_: [])
    cards = []

    def send_card(req, *args):
        cards.append(req.id)
        return {"code": 0}

    monkeypatch.setattr(feishu, "_send_doc_request_approval_card", send_card)
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    with Session(engine) as db:
        db.add_all([
            User(id=1, name="specialist", role="domain_spec", is_active=True),
            User(id=2, name="applicant", role="business", is_active=True,
                 feishu_user_id="test-user", assigned_specialist_id=1),
        ])
        db.commit()
        app.dependency_overrides[get_db] = lambda: db
        client = TestClient(app)
        try:
            yield client, db, cards
        finally:
            client.close()
            app.dependency_overrides.pop(get_db, None)
    engine.dispose()


def submit(api, transport="json", **fields):
    payload = {"action": "gsc_dns", "applicant_feishu_id": "test-user",
               "verification_token": "test-automation-token", **fields}
    return api[0].post(PATH, **{transport: payload})


def document(monkeypatch, content, title="old.example.com"):
    calls = []
    monkeypatch.setattr(feishu, "get_feishu_service_for_user",
                        lambda *_: SimpleNamespace(app_id="test", app_secret="test"))
    monkeypatch.setattr(FeishuDocParser, "get_document_title", lambda *_: title)

    def read(self, token):
        calls.append(token)
        return content

    monkeypatch.setattr(FeishuDocParser, "get_raw_content", read)
    return calls


@pytest.mark.parametrize("transport", ["json", "params"])
@pytest.mark.parametrize("extra", [{}, {"doc_url": ""}, {"doc_url": DOC}])
def test_gsc_direct_domain_and_value_skip_document_and_create_pending(api, transport, extra):
    response = submit(api, transport, domain_name=" WWW.Example.com. ", gsc_verification=TXT, **extra)
    assert response.status_code == 200, response.text
    assert response.json()["domain"] == "example.com"
    req = api[1].query(Request).one()
    assert req.domain_name == "example.com"
    assert req.status == "pending"
    assert req.execution_result is None
    assert api[2] == [req.id]
    assert req.request_data["domain_source"] == "request_param"
    assert req.request_data["gsc_source"] == "request_param"
    assert req.request_data["doc_token"] == ""
    assert req.request_data["records"] == [feishu._build_gsc_verification_record(TXT)]


@pytest.mark.parametrize("transport", ["json", "params"])
@pytest.mark.parametrize("fields", [
    {"gsc_verification": TXT}, {"domain_name": "example.com"},
    {"domain_name": " ", "gsc_verification": TXT},
    {"domain_name": "example.com", "gsc_verification": " "},
    {"action": "vercel_dns", "domain_name": "example.com", "gsc_verification": TXT},
])
def test_incomplete_direct_input_requires_document_without_creating_request(api, transport, fields):
    response = submit(api, transport, **fields)
    assert response.status_code == 422
    assert "doc_url" in response.json()["detail"]
    assert api[1].query(Request).count() == 0
    assert api[2] == []


@pytest.mark.parametrize("transport", ["json", "params"])
@pytest.mark.parametrize("fields,error", [
    ({"domain_name": "not-a-domain", "gsc_verification": TXT}, "domain_name"),
    ({"domain_name": "example.com", "gsc_verification": "invalid"}, "gsc_verification"),
])
def test_invalid_direct_input_does_not_silently_fall_back(api, transport, fields, error):
    response = submit(api, transport, doc_url=DOC, **fields)
    assert response.status_code == 400
    assert error in response.json()["detail"]
    assert api[1].query(Request).count() == 0


@pytest.mark.parametrize("extra", [{}, {"domain_name": " "}])
def test_missing_or_blank_domain_uses_document_metadata(api, monkeypatch, extra):
    calls = document(monkeypatch, "域名：www.old.example.com")
    response = submit(api, doc_url=DOC, gsc_verification=TXT, **extra)
    assert response.status_code == 200, response.text
    assert response.json()["domain"] == "old.example.com"
    assert len(calls) == 1


@pytest.mark.parametrize("gsc", [None, ""])
def test_domain_override_with_document_value_does_not_require_document_domain(api, monkeypatch, gsc):
    document(monkeypatch, "GSC网站认证解析\nTXT google-site-verification=from-document", title="需求文档")
    response = submit(api, doc_url=DOC, domain_name="new.example.com", gsc_verification=gsc)
    assert response.status_code == 200, response.text
    assert response.json()["domain"] == "new.example.com"
    assert api[1].query(Request).one().request_data["records"][0]["target"] == "google-site-verification=from-document"


def test_no_overrides_keeps_original_gsc_document_flow(api, monkeypatch):
    document(monkeypatch, "域名：old.example.com\nGSC网站认证解析\nTXT google-site-verification=from-document")
    response = submit(api, doc_url=DOC)
    assert response.status_code == 200, response.text
    assert response.json()["domain"] == "old.example.com"


def test_domain_override_is_used_before_relative_record_names_are_parsed(api, monkeypatch):
    document(monkeypatch, '域名：old.example.com\nVercel Dns解析\n' + json.dumps([
        {"host": host, "type": "CNAME", "value": "www.target.example.com."}
        for host in ["new.example.com", "www.new.example.com"]
    ], indent=2))
    response = submit(api, action="vercel_dns", domain_name="www.new.example.com", doc_url=DOC)
    assert response.status_code == 200, response.text
    req = api[1].query(Request).one()
    assert req.domain_name == "new.example.com"
    assert [r["hostname"] for r in req.request_data["records"]] == ["@", "www"]
    assert all(r["target"] == "www.target.example.com." for r in req.request_data["records"])


@pytest.mark.parametrize("extra,expected", [
    ({"domain_name": "new.example.com", "register_domain": "old.example.com"}, "new.example.com"),
    ({"domain_name": " ", "register_domain": "old.example.com"}, "old.example.com"),
])
def test_purchase_domain_priority_and_legacy_register_domain(api, extra, expected):
    response = submit(api, action="domain_purchase", **extra)
    assert response.status_code == 200, response.text
    assert response.json()["domain"] == expected
    assert api[1].query(Request).one().status == "pending"
