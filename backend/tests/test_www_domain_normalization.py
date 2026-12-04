import json
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.core.database import Base
from app.models.domain import Domain
from app.models.request import Request
from app.models.user import User
from app.schemas.request import RequestCreate
from app.services.execution_service import ExecutionService
from app.services.feishu_doc_parser import FeishuDocParser
from app.services.request_service import RequestService


DOMAIN = "adventmyfriends.net"
TARGET = "www.target.example.com."


@pytest.fixture
def db():
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    session = sessionmaker(bind=engine)()
    session.add(User(id=1, name="申请人", role="business"))
    session.commit()
    yield session
    session.close()
    engine.dispose()


@pytest.mark.parametrize("source", ["field", "heading", "title"])
@pytest.mark.parametrize("metadata_only", [False, True])
def test_document_www_domain_preserves_record_hosts_and_targets(monkeypatch, source, metadata_only):
    parser = FeishuDocParser()
    prefix = {
        "field": [f"域名：WWW.{DOMAIN}"],
        "heading": ["### 2、域名", f"https://www.{DOMAIN}/"],
        "title": [],
    }[source]
    content = "\n".join(prefix + ["Vercel Dns解析", json.dumps([
        {"host": DOMAIN, "type": "CNAME", "value": TARGET},
        {"host": f"www.{DOMAIN}", "type": "CNAME", "value": TARGET},
    ], indent=2)])
    monkeypatch.setattr(parser, "get_document_title", lambda _: f"www.{DOMAIN}")
    monkeypatch.setattr(parser, "get_raw_content", lambda _: content)

    if metadata_only:
        parsed = parser.parse_metadata("https://example.feishu.cn/docx/example", "gsc_dns")
    else:
        parsed = parser.parse("https://example.feishu.cn/docx/example", "vercel_dns")

    assert parsed.domain == DOMAIN
    if not metadata_only:
        assert [r["hostname"] for r in parsed.records] == ["@", "www"]
        assert [r["target"] for r in parsed.records] == [TARGET, TARGET]


@pytest.mark.parametrize("supplied,expected", [
    (f"www.{DOMAIN}", DOMAIN),
    (f" WWW.{DOMAIN.upper()}. ", DOMAIN),
    (DOMAIN, DOMAIN),
    (f"api.{DOMAIN}", f"api.{DOMAIN}"),
    ("www.example.co.uk", "example.co.uk"),
    ("www2.example.com", "www2.example.com"),
])
def test_new_dns_request_stores_normalized_main_domain(db, supplied, expected):
    data = {"records": [{"hostname": "www", "type": "CNAME", "target": TARGET}]}
    request = RequestService(db).create_request(
        RequestCreate(type="dns_record", domain_name=supplied, request_data=data), 1, "申请人",
    )
    db.expire_all()
    assert request.domain_name == expected
    assert request.request_data == data


@pytest.mark.parametrize("existing_www", [False, True])
def test_legacy_www_request_queries_root_zone_and_writes_correct_names(db, monkeypatch, existing_www):
    request = Request(
        id="legacy-www", type="dns_record", domain_name=f"www.{DOMAIN}",
        requester_id=1, requester_name="申请人", status="approved",
        selected_dns_account_id=1, selected_dns_provider_code="cloudflare",
        request_data={"records": [
            {"hostname": host, "type": "CNAME", "target": TARGET}
            for host in ["@", "www"]
        ]},
    )
    db.add(request)
    db.commit()
    service = ExecutionService(db)
    account = SimpleNamespace(id=1, name="test", provider_code="cloudflare", owner_id=1,
                              api_key="test-token", api_secret=None)
    monkeypatch.setattr(service.domain_service, "get_dns_account_decrypted", lambda _: account)
    monkeypatch.setattr(service, "_safe_audit", lambda *_: None)
    monkeypatch.setattr(service, "_notify", lambda *_: None)
    queried_domains, written_records = [], []

    def response(result):
        return SimpleNamespace(json=lambda: {"success": True, "result": result})

    def get(url, **kwargs):
        if url.endswith("/zones"):
            name = kwargs["params"]["name"]
            queried_domains.append(name)
            return response([{"id": "root-zone"}] if name == DOMAIN else [])
        assert url.endswith("/zones/root-zone/dns_records")
        return response([{
            "id": "existing-www", "name": f"www.{DOMAIN}", "type": "CNAME",
            "content": "old.target.example.com.", "ttl": 300,
        }] if existing_www else [])

    def write(url, **kwargs):
        assert "/zones/root-zone/dns_records" in url
        written_records.append(kwargs["json"])
        return response({"id": "record-id"})

    monkeypatch.setattr("app.adapters.cloudflare.requests.get", get)
    monkeypatch.setattr("app.adapters.cloudflare.requests.post", write)
    monkeypatch.setattr("app.adapters.cloudflare.requests.put", write)

    result = service.execute_and_notify(request)

    assert result["success"] is True
    assert result["success_count"] == 2
    assert queried_domains and set(queried_domains) == {DOMAIN}
    assert [r["name"] for r in written_records] == [DOMAIN, f"www.{DOMAIN}"]
    assert [r["content"] for r in written_records] == [TARGET, TARGET]
    assert [r["operation"] for r in result["records"]] == ["create", "update" if existing_www else "create"]
    db.expire_all()
    assert request.domain_name == DOMAIN
    assert request.status == "completed"
    assert db.query(Domain).filter(Domain.name == DOMAIN).one().dns_account_id == 1
