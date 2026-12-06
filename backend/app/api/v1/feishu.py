"""
飞书相关API路由
提供OAuth授权、用户信息获取、webhook事件处理等接口
"""
import hashlib
import hmac
import json
import logging

from fastapi import APIRouter, Body, HTTPException, Query, Request, Depends
from fastapi.responses import HTMLResponse
from pydantic import BaseModel
from typing import Optional, Dict, Any, List
from sqlalchemy.orm import Session, object_session
from app.config import Config
from app.services.feishu_service import feishu_service
from app.services.feishu_app_service import FeishuAppService
from app.services.feishu_app_service import get_feishu_service_for_user
from app.bots.feishu import feishu_bot
from app.core.database import get_db, SessionLocal


router = APIRouter(
    prefix="/feishu",
    tags=["飞书集成"],
)


def _start_card_background_task(name: str, target, *args) -> None:
    """卡片回调必须 3 秒内响应；所有慢操作统一放后台线程。"""
    import threading

    def runner() -> None:
        try:
            target(*args)
        except Exception:
            logging.getLogger(__name__).exception("飞书卡片后台任务失败: %s", name)

    threading.Thread(target=runner, name=name, daemon=True).start()


def _feishu_service_for_user_object(user):
    """在无请求 db 参数的通知函数中，按用户归属飞书应用获取服务实例。"""
    db = SessionLocal()
    try:
        return FeishuAppService(db).get_service(app_id=getattr(user, "feishu_app_id", None))
    finally:
        db.close()


def _start_async_card_background_task(name: str, coro_func, *args) -> None:
    """后台线程中运行既有 async 卡片处理函数。"""
    import asyncio

    def runner() -> None:
        result = asyncio.run(coro_func(*args))
        toast = result.get("toast", {}) if isinstance(result, dict) else {}
        if toast.get("type") == "error":
            logging.getLogger(__name__).warning(
                "飞书卡片后台任务返回错误: %s %s",
                name,
                toast.get("content"),
            )

    _start_card_background_task(name, runner)


def _extract_url_verification_challenge(body: Dict[str, Any]) -> Optional[str]:
    """兼容飞书 URL 验证的 1.0/2.0 事件格式，提取 challenge。"""
    if body.get("type") == "url_verification" and body.get("challenge"):
        return body.get("challenge")
    if body.get("header", {}).get("event_type") == "url_verification":
        event = body.get("event") or {}
        return event.get("challenge") or body.get("challenge")
    if body.get("challenge") and not body.get("event"):
        return body.get("challenge")
    return None

# ── 已知 section 列表 ──────────────────────────────────────
SECTIONS_WITH_BITABLE = {
    "vercel":           {"label": "Vercel 域名解析",     "request_type": "dns_record"},
    "clerk":            {"label": "Clerk 域名解析",      "request_type": "dns_record"},
    "cf_redirect":      {"label": "CF 域名跳转解析",     "request_type": "dns_record"},
    "gsc":              {"label": "GSC 网站认证解析",    "request_type": "dns_record"},
    "api_domain":       {"label": "接口域名解析",         "request_type": "dns_record"},
    "email":            {"label": "网站邮箱支持解析",    "request_type": "dns_record"},
}
SECTIONS_NO_BITABLE = {
    "domain_register":  {"label": "域名注册",            "request_type": "domain_register"},
}

DOC_BUTTON_ACTIONS = {
    "domain_purchase": {"label": "购买域名", "request_type": "domain_register"},
    "clerk_dns": {"label": "Clerk 域名解析", "request_type": "dns_record"},
    "backend_dns": {"label": "后端接口服务域名解析", "request_type": "dns_record"},
    "vercel_dns": {"label": "Vercel 域名解析", "request_type": "dns_record"},
    "cf_dns": {"label": "CF 域名解析", "request_type": "dns_record"},
    "gsc_dns": {"label": "GSC 网站认证解析", "request_type": "dns_record"},
    "all_dns_except_gsc": {"label": "一键解析 Clerk + 后端 + Vercel + CF", "request_type": "dns_record"},
}


def _format_card_time(value) -> str:
    if not value:
        return "—"
    try:
        from datetime import timedelta, timezone
        if value.tzinfo is None:
            value = value.replace(tzinfo=timezone.utc)
        value = value.astimezone(timezone(timedelta(hours=8)))
        return value.strftime("%Y-%m-%d %H:%M:%S")
    except Exception:
        return str(value)


class FeishuUserInfo(BaseModel):
    """飞书用户信息响应模型"""
    user_id: str
    name: str
    en_name: Optional[str] = None
    email: Optional[str] = None
    mobile: Optional[str] = None
    avatar_url: Optional[str] = None
    union_id: Optional[str] = None
    open_id: Optional[str] = None
    department_name: Optional[str] = None


@router.get("/apps")
async def list_feishu_apps(db: Session = Depends(get_db)):
    """列出可用飞书应用（公开字段，用于登录和扫码添加选择主体）。"""
    try:
        apps = FeishuAppService(db).get_active_apps()
        return {"success": True, "apps": [app.to_public_dict() for app in apps]}
    except Exception:
        logger.warning("读取飞书应用列表失败，回退到 .env 默认应用", exc_info=True)
        fallback = []
        if Config.FEISHU_APP_ID:
            fallback.append({
                "id": None,
                "code": "default",
                "name": "默认飞书应用",
                "app_id": Config.FEISHU_APP_ID,
                "is_default": True,
                "is_active": True,
            })
        return {"success": True, "apps": fallback}


@router.get("/oauth-url")
async def get_feishu_oauth_url(
    redirect_uri: str = Query(..., description="回调地址"),
    feishu_app_id: Optional[int] = Query(None, description="飞书应用ID"),
    db: Session = Depends(get_db),
):
    """
    获取飞书OAuth授权URL
    前端用这个URL生成二维码，用户扫码后会跳转到redirect_uri
    """
    try:
        service = FeishuAppService(db).get_service(app_id=feishu_app_id)
        oauth_url = service.get_oauth_url(redirect_uri, state=str(feishu_app_id or ""))
        return {
            "success": True,
            "oauth_url": oauth_url
        }
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"生成OAuth URL失败: {str(e)}")


@router.get("/user-info", response_model=FeishuUserInfo)
async def get_feishu_user_info(
    code: str = Query(..., description="OAuth授权码"),
    feishu_app_id: Optional[int] = Query(None, description="飞书应用ID"),
    db: Session = Depends(get_db),
):
    """
    通过OAuth code获取用户信息
    用户扫码后，前端拿到code，调用此接口获取用户详情
    """
    try:
        service = FeishuAppService(db).get_service(app_id=feishu_app_id)
        user_data = service.get_user_info_by_code(code)
        
        # 格式化返回数据
        return FeishuUserInfo(
            user_id=user_data.get("user_id", ""),
            name=user_data.get("name", ""),
            en_name=user_data.get("en_name"),
            email=user_data.get("email"),
            mobile=user_data.get("mobile"),
            avatar_url=user_data.get("avatar_url"),
            union_id=user_data.get("union_id"),
            open_id=user_data.get("open_id"),
            department_name=user_data.get("department_name")
        )
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"获取用户信息失败: {str(e)}")


@router.get("/search-users")
async def search_feishu_users(
    keyword: str = Query(..., min_length=1, description="搜索关键词（姓名）"),
    feishu_app_id: Optional[int] = Query(None, description="飞书应用ID"),
    db: Session = Depends(get_db),
):
    """
    按姓名搜索飞书用户
    用于新增用户时快速查找飞书用户ID
    """
    try:
        service = FeishuAppService(db).get_service(app_id=feishu_app_id)
        users = service.search_users_by_name(keyword)
        return {
            "success": True,
            "users": users
        }
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"搜索用户失败: {str(e)}")


@router.get("/user/{user_id}")
async def get_user_by_id(
    user_id: str,
    feishu_app_id: Optional[int] = Query(None),
    db: Session = Depends(get_db),
):
    """
    通过飞书用户ID获取用户详情
    用于已知道用户ID时获取信息
    """
    try:
        service = FeishuAppService(db).get_service(app_id=feishu_app_id)
        user_data = service.get_user_by_user_id(user_id)
        
        if not user_data:
            raise HTTPException(status_code=404, detail="用户不存在")
        
        return {
            "success": True,
            "user": user_data
        }
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"获取用户信息失败: {str(e)}")


@router.post("/webhook")
@router.post("/apps/{app_code}/webhook")
async def feishu_webhook(request: Request, app_code: Optional[str] = None, db: Session = Depends(get_db)):
    """
    飞书事件回调处理接口
    处理URL验证、消息接收、卡片按钮回调等事件
    """
    import logging
    _log = logging.getLogger("feishu.webhook")
    try:
        raw_body = await request.body()
        request_body = json.loads(raw_body.decode("utf-8") or "{}")
        app = FeishuAppService(db).get_app(app_code=app_code) if app_code else None
        current_feishu_service = FeishuAppService(db).get_service(app_code=app_code) if app_code else feishu_service
        is_encrypted_body = bool(request_body.get("encrypt"))
        if request_body.get("encrypt"):
            request_body = current_feishu_service.decrypt_event_body(request_body.get("encrypt"))
        if app:
            request_body["_feishu_app_id"] = app.id

        _log.info("feishu webhook body keys=%s type=%s",
                  list(request_body.keys()),
                  request_body.get("type") or request_body.get("header", {}).get("event_type"))

        # 签名验证：兼容 schema 1.0（token 在根节点）和 2.0（token 在 header）
        challenge = _extract_url_verification_challenge(request_body)
        if challenge:
            return {"challenge": challenge}

        token_in_body = (
            request_body.get("token")
            or request_body.get("header", {}).get("token")
        )
        event_type = request_body.get("header", {}).get("event_type")
        is_card_action = _is_card_action_callback(request_body, event_type)
        if not _verify_feishu_callback_security(
            current_feishu_service,
            token_in_body,
            request.headers,
            raw_body,
            is_card_action=is_card_action,
            is_encrypted_body=is_encrypted_body,
        ):
            _log.warning("feishu webhook 签名验证失败 token=%s", token_in_body)
            raise HTTPException(status_code=403, detail="签名验证失败")

        # 处理URL验证请求
        if request_body.get("type") == "url_verification":
            return current_feishu_service.handle_url_verification(request_body)

        # 处理其他事件
        if event_type == "im.message.receive_v1":
            event = request_body.get("event", {})
            await feishu_bot.handle_message(event, current_feishu_service)
            return {"success": True, "message": "消息已接收"}

        if event_type == "application.bot.menu_v6":
            return await _handle_bot_menu_event(request_body)

        # 处理卡片按钮回调（超管点击授权/拒绝账号操作）
        if is_card_action:
            _log.info("feishu card action received")
            return await _handle_card_action(request_body)

        # 默认响应
        return {"success": True, "message": "事件已接收"}

    except HTTPException:
        raise
    except Exception as e:
        import logging as _l
        _l.getLogger("feishu.webhook").exception("处理webhook失败")
        raise HTTPException(status_code=500, detail=f"处理webhook失败: {str(e)}")


def _verify_feishu_callback_security(
    service,
    token_in_body: Optional[str],
    headers,
    raw_body: bytes,
    *,
    is_card_action: bool,
    is_encrypted_body: bool,
) -> bool:
    if service.verify_webhook_signature_token(token_in_body):
        return True

    secrets: List[str] = []
    # 飞书新版事件/回调签名使用 Encrypt Key；旧版卡片回调可能仍使用 Verification Token。
    if getattr(service, "encrypt_key", None):
        secrets.append(service.encrypt_key)
    if getattr(service, "verification_token", None) and service.verification_token not in secrets:
        secrets.append(service.verification_token)

    return any(_verify_lark_signature(headers, raw_body, secret) for secret in secrets)


def _verify_lark_signature(headers, raw_body: bytes, secret: str) -> bool:
    timestamp = headers.get("x-lark-request-timestamp") or headers.get("X-Lark-Request-Timestamp")
    nonce = headers.get("x-lark-request-nonce") or headers.get("X-Lark-Request-Nonce")
    signature = headers.get("x-lark-signature") or headers.get("X-Lark-Signature")
    if not timestamp or not nonce or not signature or not secret:
        return False
    base = f"{timestamp}{nonce}{secret}".encode("utf-8") + raw_body
    expected = hashlib.sha256(base).hexdigest()
    return hmac.compare_digest(expected, str(signature).lower())


class SendMessageRequest(BaseModel):
    """发送消息请求模型"""
    receive_id: str
    content: str
    receive_id_type: str = "open_id"
    feishu_app_id: Optional[int] = None


@router.post("/send-message")
async def send_message(request: SendMessageRequest, db: Session = Depends(get_db)):
    """
    发送飞书消息接口
    """
    try:
        service = FeishuAppService(db).get_service(app_id=request.feishu_app_id)
        result = service.send_text_message(
            receive_id=request.receive_id,
            content=request.content,
            receive_id_type=request.receive_id_type
        )
        
        if result.get("code") != 0:
            raise HTTPException(status_code=400, detail=f"发送消息失败: {result}")
        
        return {
            "success": True,
            "data": result
        }
    
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"发送消息失败: {str(e)}")


class SendCardRequest(BaseModel):
    """发送卡片消息请求模型"""
    receive_id: str
    card_content: Dict[str, Any]
    receive_id_type: str = "open_id"
    feishu_app_id: Optional[int] = None


@router.post("/send-card")
async def send_card(request: SendCardRequest, db: Session = Depends(get_db)):
    """
    发送飞书交互式卡片接口
    """
    try:
        service = FeishuAppService(db).get_service(app_id=request.feishu_app_id)
        result = service.send_card_message(
            receive_id=request.receive_id,
            card_content=request.card_content,
            receive_id_type=request.receive_id_type
        )
        
        if result.get("code") != 0:
            raise HTTPException(status_code=400, detail=f"发送卡片失败: {result}")
        
        return {
            "success": True,
            "data": result
        }
    
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"发送卡片失败: {str(e)}")


# ════════════════════════════════════════════════════════════
# 飞书文档按钮申请
# 权限：调用方需传入 applicant_feishu_id，后端校验申请人存在、启用且已归属域名专员。
# 超管确认：该业务申请先进入域名专员审批卡片；审批通过后才执行注册或解析。
# 返回格式：对象 {success, request_id, action, domain, records_count}。
# ════════════════════════════════════════════════════════════


class DocButtonSubmitBody(BaseModel):
    action: str
    doc_url: Optional[str] = None
    doc_format: str = "standard_v1"
    applicant_feishu_id: str
    source: str = "feishu_doc_button"
    verification_token: Optional[str] = None
    register_domain: Optional[str] = None
    gsc_verification: Optional[str] = None
    domain_name: Optional[str] = None


def _resolve_register_domain_override(action: str, register_domain: Optional[str]) -> Optional[str]:
    action_meta = DOC_BUTTON_ACTIONS.get(action)
    if not action_meta or action_meta.get("request_type") != "domain_register":
        return None
    if not str(register_domain or "").strip():
        return None
    domain = _normalize_domain_name(register_domain)
    if not domain:
        raise ValueError("register_domain 格式不正确，请传入完整域名，例如 example.com")
    return domain


def _resolve_doc_button_domain(domain_name: Optional[str]) -> Optional[str]:
    if not str(domain_name or "").strip():
        return None
    domain = _normalize_domain_name(domain_name)
    if not domain:
        raise ValueError("domain_name 格式不正确，请传入完整域名，例如 example.com")
    return domain


def _requires_doc_url_for_doc_button(
    action: str, register_domain: Optional[str],
    domain_name: Optional[str] = None, gsc_verification: Optional[str] = None,
) -> bool:
    domain = _resolve_doc_button_domain(domain_name)
    if _resolve_register_domain_override(action, domain or register_domain):
        return False
    if action == "gsc_dns" and domain and _normalize_gsc_verification(gsc_verification):
        return False
    return True


def _normalize_gsc_verification(gsc_verification: Optional[str]) -> Optional[str]:
    text = str(gsc_verification or "").strip()
    if not text:
        return None
    text = text.strip("`\"'")
    if text.upper().startswith("TXT "):
        text = text[4:].strip().strip("`\"'")
    if not text.startswith("google-site-verification="):
        raise ValueError("gsc_verification 格式不正确，请传入 google-site-verification=xxxx")
    return text


def _build_gsc_verification_record(gsc_verification: str) -> Dict[str, Any]:
    return {
        "hostname": "@",
        "type": "TXT",
        "target": gsc_verification,
        "provider_section": "gsc",
        "ttl": 300,
    }


def _format_source_doc_line(data: Dict[str, Any]) -> str:
    doc_url = data.get("doc_url")
    doc_title = data.get("doc_title") or "飞书文档"
    if doc_url:
        return f"**来源文档**：[{doc_title}]({doc_url})"
    return "**来源文档**：未提供"


@router.post("/doc-button/submit")
def submit_doc_button_request(
    body: Optional[DocButtonSubmitBody] = Body(default=None),
    action: Optional[str] = Query(default=None),
    doc_url: Optional[str] = Query(default=None),
    doc_format: str = Query(default="standard_v1"),
    applicant_feishu_id: Optional[str] = Query(default=None),
    source: str = Query(default="feishu_doc_button"),
    verification_token: Optional[str] = Query(default=None),
    register_domain: Optional[str] = Query(default=None),
    gsc_verification: Optional[str] = Query(default=None),
    domain_name: Optional[str] = Query(default=None),
    db: Session = Depends(get_db),
):
    """飞书文档/多维表格按钮触发：读取文档内容，创建待审批申请，发送审批卡片。"""
    from app.services.user_service import UserService
    from app.services.request_service import RequestService
    from app.services.feishu_doc_parser import FeishuDocParser
    from app.services.backend_dns_profile import resolve_backend_dns_profile
    from app.schemas.request import RequestCreate

    if body is None:
        if not action or not applicant_feishu_id:
            raise HTTPException(status_code=422, detail="缺少必要参数: action、applicant_feishu_id")
        body = DocButtonSubmitBody(
            action=action,
            doc_url=doc_url,
            doc_format=doc_format,
            applicant_feishu_id=applicant_feishu_id,
            source=source,
            verification_token=verification_token,
            register_domain=register_domain,
            gsc_verification=gsc_verification,
            domain_name=domain_name,
        )

    if Config.FEISHU_VERIFICATION_TOKEN and body.verification_token:
        if body.verification_token != Config.FEISHU_VERIFICATION_TOKEN:
            raise HTTPException(status_code=403, detail="verification_token 不正确")

    action_meta = DOC_BUTTON_ACTIONS.get(body.action)
    if not action_meta:
        raise HTTPException(status_code=400, detail=f"未知 action: {body.action}")

    try:
        domain_override = _resolve_doc_button_domain(body.domain_name)
        doc_url_required = _requires_doc_url_for_doc_button(
            body.action, body.register_domain, body.domain_name, body.gsc_verification,
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    if doc_url_required and not str(body.doc_url or "").strip():
        raise HTTPException(
            status_code=422,
            detail="缺少必要参数: doc_url；gsc_dns 同时传 domain_name 和 gsc_verification 时可省略；"
                   "domain_purchase 传 domain_name 或 register_domain 时可省略",
        )

    user_svc = UserService(db)
    applicant = user_svc.get_user_by_name_or_feishu_id(body.applicant_feishu_id)
    if not applicant or not applicant.is_active:
        raise HTTPException(status_code=403, detail="申请人不存在或已禁用")
    if not getattr(applicant, "assigned_specialist_id", None):
        raise HTTPException(status_code=403, detail="申请人尚未分配归属专员，无法提交申请")

    specialist = user_svc.get_user(applicant.assigned_specialist_id)
    if not specialist or specialist.role not in ("domain_spec", "super_admin"):
        raise HTTPException(status_code=400, detail="未找到可审批的归属域名专员")

    try:
        register_domain_override = _resolve_register_domain_override(
            body.action, domain_override or body.register_domain,
        )
        gsc_verification_override = None
        if body.action == "gsc_dns":
            gsc_verification_override = _normalize_gsc_verification(body.gsc_verification)
        if register_domain_override or (domain_override and gsc_verification_override):
            from app.services.feishu_doc_parser import ParsedDocRequest

            parsed = ParsedDocRequest(
                doc_token="",
                doc_url=body.doc_url or "",
                title=register_domain_override or domain_override,
                domain=register_domain_override or domain_override,
                action=body.action,
                request_type=action_meta["request_type"],
                records=[_build_gsc_verification_record(gsc_verification_override)]
                        if gsc_verification_override else [],
                raw_sections={"domain_source": "request_param"},
            )
        else:
            parser = FeishuDocParser(service=get_feishu_service_for_user(db, applicant))
            if gsc_verification_override:
                parsed = parser.parse_metadata(body.doc_url, body.action, body.doc_format)
                parsed.records = [_build_gsc_verification_record(gsc_verification_override)]
                parsed.raw_sections = {"gsc_source": "request_param"}
            else:
                parsed = parser.parse(
                    body.doc_url,
                    body.action,
                    body.doc_format,
                    backend_profile=resolve_backend_dns_profile(applicant),
                    domain_override=domain_override,
                )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))

    request_data = {
        "action": body.action,
        "action_label": action_meta["label"],
        "doc_url": body.doc_url,
        "doc_token": parsed.doc_token,
        "doc_title": parsed.title,
        "doc_format": body.doc_format,
        "records": parsed.records,
    }
    if domain_override:
        request_data["domain_name"] = domain_override
        request_data["domain_source"] = "request_param"
    if parsed.request_type == "domain_register":
        request_data["domain"] = parsed.domain
        if register_domain_override:
            request_data["register_domain"] = parsed.domain
            request_data["domain_source"] = "request_param"
        else:
            request_data["domain_source"] = "feishu_doc"
    else:
        request_data["dns_provider"] = body.action
        request_data["domain"] = parsed.domain
        if body.action == "gsc_dns" and gsc_verification_override:
            request_data["gsc_verification"] = gsc_verification_override
            request_data["gsc_source"] = "request_param"

    if parsed.request_type == "domain_register":
        accounts = _get_reviewable_reg_accounts(db, specialist)
        if not accounts:
            raise HTTPException(status_code=400, detail="归属域名专员没有可用注册账号")
        request_data["price_quotes"] = _quote_reg_account_prices(db, parsed.domain, accounts)
        default_account = _pick_default_reg_account(db, specialist, accounts)
        if default_account:
            request_data["default_reg_account_id"] = default_account.id
            request_data["default_registrar_code"] = default_account.registrar_code
    else:
        accounts = _get_reviewable_dns_accounts(db, specialist)
        if not accounts:
            raise HTTPException(status_code=400, detail="归属域名专员没有可用 DNS 账号")
        default_account = _pick_default_dns_account(db, specialist, parsed.domain, accounts)
        if default_account:
            request_data["default_dns_account_id"] = default_account.id
            request_data["default_dns_provider_code"] = default_account.provider_code

    req_svc = RequestService(db)
    if parsed.request_type == "domain_register":
        existing = req_svc.get_active_domain_register_request(parsed.domain)
        if existing:
            if existing.status != "pending":
                return {
                    "success": True,
                    "already_processed": True,
                    "request_id": existing.id,
                    "status": existing.status,
                    "action": body.action,
                    "domain": parsed.domain,
                    "records_count": 0,
                    "message": "该域名购买申请已处理，不会重复提交或重复购买",
                }
            existing_data = dict(existing.request_data or {})
            existing_data.update({
                "action": body.action,
                "action_label": action_meta["label"],
                "doc_url": body.doc_url,
                "doc_token": parsed.doc_token,
                "doc_title": parsed.title,
                "doc_format": body.doc_format,
                "domain": parsed.domain,
                "price_quotes": request_data.get("price_quotes"),
                "default_reg_account_id": request_data.get("default_reg_account_id"),
                "default_registrar_code": request_data.get("default_registrar_code"),
            })
            existing.request_data = existing_data
            db.commit()
            db.refresh(existing)
            send_result = _send_doc_request_approval_card(existing, applicant, specialist, accounts, db)
            return {
                "success": True,
                "resent": True,
                "request_id": existing.id,
                "action": body.action,
                "domain": parsed.domain,
                "records_count": len((existing.request_data or {}).get("records") or []),
                "message": "该域名已有待审批申请，已重新发送审批卡片",
                "feishu_code": send_result.get("code"),
                "feishu_message_id": (send_result.get("data") or {}).get("message_id"),
            }

    req = req_svc.create_request(
        data=RequestCreate(
            type=parsed.request_type,
            domain_name=parsed.domain,
            request_data=request_data,
            source=body.source,
        ),
        requester_id=applicant.id,
        requester_name=applicant.name,
    )

    result = _send_doc_request_approval_card(req, applicant, specialist, accounts, db)

    return {
        "success": True,
        "request_id": req.id,
        "action": body.action,
        "domain": parsed.domain,
        "records_count": len(parsed.records),
    }


def _send_doc_request_approval_card(req, applicant, specialist, accounts: List[Any], db: Session) -> Dict[str, Any]:
    if req.type == "domain_register":
        card = _build_domain_purchase_approval_card(req, applicant, specialist, accounts)
    else:
        card = _build_dns_doc_approval_card(req, applicant, specialist, accounts)

    receive_id = getattr(specialist, "feishu_open_id", None) or getattr(specialist, "feishu_user_id", None)
    receive_type = "open_id" if getattr(specialist, "feishu_open_id", None) else "user_id"
    if not receive_id:
        raise HTTPException(status_code=400, detail="归属域名专员未配置飞书 ID，无法发送审批卡片")
    result = get_feishu_service_for_user(db, specialist).send_card_message(receive_id, card, receive_type)
    if result.get("code") != 0:
        raise HTTPException(status_code=502, detail=f"发送审批卡片失败: {result}")
    msg_id = (result.get("data") or {}).get("message_id")
    if msg_id:
        req.feishu_message_id = msg_id
        db.commit()
        db.refresh(req)
    _send_request_submitted_card(req, applicant, specialist, db)
    return result


def _send_request_submitted_card(req, applicant, reviewer=None, db: Optional[Session] = None) -> None:
    """给申请人发送只读申请卡片：无按钮、不保存 message_id、不影响主流程。"""
    receive_id = getattr(applicant, "feishu_open_id", None) or getattr(applicant, "feishu_user_id", None)
    if not receive_id:
        return
    receive_type = "open_id" if getattr(applicant, "feishu_open_id", None) else "user_id"
    card = _build_request_submitted_card(req, applicant, reviewer)
    try:
        service = get_feishu_service_for_user(db, applicant) if db else feishu_service
        service.send_card_message(receive_id, card, receive_type)
    except Exception:
        logger.warning("发送申请人只读申请卡片失败: request_id=%s", getattr(req, "id", ""), exc_info=True)


def _build_request_submitted_card(req, applicant, reviewer=None) -> Dict[str, Any]:
    data = req.request_data or {}
    is_domain_register = req.type == "domain_register"
    title = "🛒 域名购买申请已提交" if is_domain_register else "🌐 DNS 解析申请已提交"
    template = "orange" if is_domain_register else "blue"
    lines = [
        "**状态**：待审批",
        f"**域名**：{req.domain_name}",
        f"**申请人**：{getattr(applicant, 'name', req.requester_name)}",
        f"**申请时间**：{_format_card_time(req.created_at)}",
    ]
    if not is_domain_register:
        lines.insert(1, f"**申请类型**：{data.get('action_label', req.type)}")
        records = data.get("records") or []
        lines.append(f"**记录数**：{len(records)}")
    doc_url = data.get("doc_url")
    doc_title = data.get("doc_title") or "飞书文档"
    if doc_url:
        lines.append(f"**来源文档**：[{doc_title}]({doc_url})")
    if reviewer:
        lines.append(f"**审核人**：{getattr(reviewer, 'name', '未知')}")
    lines.append("已发送给审核人处理；此卡片仅供查看，不能操作。")

    elements: List[Dict[str, Any]] = [
        {"tag": "div", "text": {"tag": "lark_md", "content": "\n".join(lines)}},
    ]
    if not is_domain_register:
        records = data.get("records") or []
        preview = "\n".join(
            f"• `{r.get('hostname')}` {r.get('type')} → {r.get('target') or '待配置'}"
            for r in records[:8]
        )
        if len(records) > 8:
            preview += f"\n... 另有 {len(records) - 8} 条"
        if preview:
            elements.extend([
                {"tag": "hr"},
                {"tag": "div", "text": {"tag": "lark_md", "content": preview}},
            ])
    return {
        "config": {"wide_screen_mode": True, "update_multi": True},
        "header": {"title": {"tag": "plain_text", "content": title}, "template": template},
        "elements": elements,
    }


def _get_reviewable_reg_accounts(db: Session, reviewer) -> List[Any]:
    from app.models.domain import RegAccount
    query = db.query(RegAccount).filter(RegAccount.is_active == True)  # noqa: E712
    if reviewer.role != "super_admin":
        query = query.filter(RegAccount.owner_id == reviewer.id)
    return query.order_by(RegAccount.name.asc()).all()


def _get_reviewable_dns_accounts(db: Session, reviewer) -> List[Any]:
    from app.models.domain import DnsAccount
    query = db.query(DnsAccount).filter(DnsAccount.is_active == True)  # noqa: E712
    if reviewer.role != "super_admin":
        query = query.filter(DnsAccount.owner_id == reviewer.id)
    return query.order_by(DnsAccount.name.asc()).all()


def _pick_default_reg_account(db: Session, reviewer, accounts: List[Any]):
    from app.models.system import SystemDefaults

    account_map = {account.id: account for account in accounts}
    defaults = db.query(SystemDefaults).filter(SystemDefaults.user_id == reviewer.id).first()
    if defaults and defaults.default_reg_account_id in account_map:
        return account_map[defaults.default_reg_account_id]
    return accounts[0] if accounts else None


def _pick_default_dns_account(db: Session, reviewer, domain_name: str, accounts: List[Any]):
    from app.models.domain import Domain
    from app.models.request import Request
    from app.models.system import SystemDefaults

    account_map = {account.id: account for account in accounts}

    domain = db.query(Domain).filter(Domain.name == domain_name).first()
    if domain and domain.dns_account_id in account_map:
        return account_map[domain.dns_account_id]

    previous = db.query(Request).filter(
        Request.type == "dns_record",
        Request.domain_name == domain_name,
        Request.selected_dns_account_id.isnot(None),
        Request.status.in_(["approved", "completed"]),
    ).order_by(Request.updated_at.desc(), Request.created_at.desc()).first()
    if previous and previous.selected_dns_account_id in account_map:
        return account_map[previous.selected_dns_account_id]

    defaults = db.query(SystemDefaults).filter(SystemDefaults.user_id == reviewer.id).first()
    if defaults and defaults.default_dns_account_id in account_map:
        return account_map[defaults.default_dns_account_id]

    return accounts[0] if accounts else None


def _select_options(accounts: List[Any], code_attr: str) -> List[Dict[str, Any]]:
    return [
        {
            "text": {"tag": "plain_text", "content": f"{account.name}（{getattr(account, code_attr)}）"},
            "value": str(account.id),
        }
        for account in accounts
    ]


def _format_price_quote(quote: Optional[Dict[str, Any]]) -> str:
    if not quote:
        return "价格获取失败"
    if not quote.get("check_successful"):
        message = quote.get("message") or ""
        return message or "价格获取失败"
    if quote.get("available") is False:
        message = quote.get("message")
        return f"不可注册（{message}）" if message else "不可注册"
    price = quote.get("price")
    currency = quote.get("currency") or "USD"
    if price is None:
        return "可注册，价格未返回"
    return f"{price} {currency}"


def _registrar_display_name(code: Optional[str]) -> str:
    mapping = {
        "cloudflare": "Cloudflare",
        "godaddy": "GoDaddy",
    }
    return mapping.get((code or "").lower(), code or "未知注册商")


def _short_account_name(name: Optional[str]) -> str:
    value = (name or "").strip()
    if not value:
        return "未命名账号"
    if "@" in value:
        value = value.split("@", 1)[0]
    return value if len(value) <= 18 else f"{value[:15]}..."


def _reg_account_label(account: Any) -> str:
    return f"{_registrar_display_name(account.registrar_code)} | {_short_account_name(account.name)}"


def _quote_reg_account_prices(db: Session, domain: str, accounts: List[Any]) -> Dict[str, Dict[str, Any]]:
    from app.services.domain_service import DomainService
    from app.adapters.registrar_factory import RegistrarFactory

    domain_svc = DomainService(db)
    quotes: Dict[str, Dict[str, Any]] = {}
    for account in accounts:
        try:
            decrypted = domain_svc.get_reg_account_decrypted(account.id)
            if not decrypted or not decrypted.api_key:
                raise ValueError("账号未配置 API 凭据")
            account_id = decrypted.api_secret if decrypted.registrar_code == "cloudflare" else None
            adapter = RegistrarFactory.create_registrar(
                decrypted.registrar_code,
                decrypted.api_key,
                decrypted.api_secret,
                account_id=account_id,
            )
            quote = adapter.check_domain_availability(domain) or {}
            quotes[str(account.id)] = {
                "account_id": account.id,
                "account_name": account.name,
                "registrar_code": account.registrar_code,
                "available": quote.get("available"),
                "price": quote.get("price"),
                "currency": quote.get("currency"),
                "message": quote.get("message"),
                "tier": quote.get("tier"),
                "check_successful": bool(quote.get("check_successful")),
            }
        except Exception as e:
            quotes[str(account.id)] = {
                "account_id": account.id,
                "account_name": account.name,
                "registrar_code": account.registrar_code,
                "available": None,
                "price": None,
                "currency": None,
                "message": f"价格获取失败: {str(e)}",
                "check_successful": False,
            }
    return quotes


def _reg_account_options_with_prices(accounts: List[Any], quotes: Dict[str, Dict[str, Any]]) -> List[Dict[str, Any]]:
    options = []
    for account in accounts:
        quote = quotes.get(str(account.id))
        price_text = _format_price_quote(quote)
        options.append({
            "text": {"tag": "plain_text", "content": f"{_reg_account_label(account)} | {price_text}"},
            "value": str(account.id),
        })
    return options


def _reg_account_options(accounts: List[Any]) -> List[Dict[str, Any]]:
    return [
        {
            "text": {"tag": "plain_text", "content": _reg_account_label(account)},
            "value": str(account.id),
        }
        for account in accounts
    ]


def _reg_price_quote_lines(accounts: List[Any], quotes: Dict[str, Dict[str, Any]]) -> str:
    lines = []
    for account in accounts:
        quote = quotes.get(str(account.id))
        price_text = _format_price_quote(quote)
        lines.append(f"- **{_registrar_display_name(account.registrar_code)} | {_short_account_name(account.name)}**：{price_text}")
    return "\n".join(lines) or "暂无可用注册服务商报价"


def _is_direct_register_menu_key(event_key: str) -> bool:
    return (event_key or "").strip() in {
        "direct_domain_register",
        "domain_direct_register",
        "domain_register_direct",
        "register_domain_direct",
    }


def _extract_operator_ids(operator: Dict[str, Any]) -> Dict[str, str]:
    operator_id = operator.get("operator_id") if isinstance(operator.get("operator_id"), dict) else {}
    sender_id = operator.get("sender_id") if isinstance(operator.get("sender_id"), dict) else {}
    return {
        "open_id": (
            operator.get("open_id")
            or operator_id.get("open_id")
            or sender_id.get("open_id")
            or ""
        ),
        "user_id": (
            operator.get("user_id")
            or operator_id.get("user_id")
            or sender_id.get("user_id")
            or ""
        ),
        "union_id": (
            operator.get("union_id")
            or operator_id.get("union_id")
            or sender_id.get("union_id")
            or ""
        ),
    }


def _extract_menu_context(body: Dict[str, Any]) -> Dict[str, Any]:
    event = body.get("event") or {}
    operator = event.get("operator") or event.get("sender") or body.get("operator") or {}
    operator_ids = _extract_operator_ids(operator)
    return {
        "event_key": (
            event.get("event_key")
            or (event.get("menu") or {}).get("event_key")
            or (event.get("menu_item") or {}).get("event_key")
            or ""
        ),
        "open_id": operator_ids.get("open_id") or "",
        "user_id": operator_ids.get("user_id") or "",
        "chat_id": (
            event.get("open_chat_id")
            or event.get("chat_id")
            or (event.get("context") or {}).get("open_chat_id")
            or ""
        ),
    }


def _message_target_from_menu_context(context: Dict[str, Any]) -> tuple[str, str]:
    if context.get("open_id"):
        return context["open_id"], "open_id"
    if context.get("user_id"):
        return context["user_id"], "user_id"
    if context.get("chat_id"):
        return context["chat_id"], "chat_id"
    return "", "open_id"


def _build_permission_denied_card(user_name: str = "") -> Dict[str, Any]:
    name = user_name or "当前用户"
    return {
        "config": {"wide_screen_mode": True, "update_multi": True},
        "header": {
            "title": {"tag": "plain_text", "content": "⛔ 无权自主注册域名"},
            "template": "red",
        },
        "elements": [
            {
                "tag": "div",
                "text": {
                    "tag": "lark_md",
                    "content": (
                        f"**用户**：{name}\n"
                        "**原因**：仅域名专员和超级管理员可以直接注册域名。\n"
                        "如需注册，请通过飞书申请流程提交。"
                    ),
                },
            }
        ],
    }


def _build_direct_register_form_card(operator, accounts: List[Any]) -> Dict[str, Any]:
    from datetime import datetime, timedelta, timezone

    account_options = _reg_account_options(accounts)
    default_option = account_options[0].get("text", {}).get("content") if account_options else ""
    default_account_id = account_options[0].get("value") if account_options else ""
    input_expires_at = (
        datetime.now(timezone.utc) + timedelta(hours=1)
    ).replace(microsecond=0).isoformat().replace("+00:00", "Z")
    return {
        "config": {"wide_screen_mode": True, "update_multi": True},
        "header": {
            "title": {"tag": "plain_text", "content": "🛒 自主注册域名"},
            "template": "orange",
        },
        "elements": [
            {
                "tag": "div",
                "text": {
                    "tag": "lark_md",
                    "content": (
                        f"**操作人**：{operator.name}\n"
                        "**说明**：提交后将立即查价、校验可注册状态并执行注册，不再走审批流程。\n"
                        "**日志**：提交和执行结果都会写入操作日志。"
                    ),
                },
            },
            {"tag": "hr"},
            {
                "tag": "form",
                "name": "direct_domain_register_form",
                "elements": [
                    {
                        "tag": "input",
                        "name": "domain_name",
                        "placeholder": {"tag": "plain_text", "content": "要注册的域名，例如 example.com"},
                        "required": True,
                    },
                    {
                        "tag": "select_static",
                        "placeholder": {"tag": "plain_text", "content": "选择注册服务商账号"},
                        "initial_option": default_option,
                        "options": account_options,
                        "name": "selected_reg_account_id",
                        "required": True,
                    },
                    {
                        "tag": "select_static",
                        "placeholder": {"tag": "plain_text", "content": "选择注册年限"},
                        "initial_option": "1 年",
                        "options": [
                            {"text": {"tag": "plain_text", "content": "1 年"}, "value": "1"},
                            {"text": {"tag": "plain_text", "content": "2 年"}, "value": "2"},
                            {"text": {"tag": "plain_text", "content": "3 年"}, "value": "3"},
                        ],
                        "name": "register_years",
                        "required": True,
                    },
                    {
                        "tag": "input",
                        "name": "registrant_json",
                        "placeholder": {"tag": "plain_text", "content": "注册联系人 JSON（可选，默认使用服务商账号默认信息）"},
                    },
                    {
                        "tag": "button",
                        "name": "submit_direct_domain_register",
                        "action_type": "form_submit",
                        "text": {"tag": "plain_text", "content": "✅ 提交并注册"},
                        "type": "primary",
                        "value": {
                            "action": "submit_direct_domain_register",
                            "default_reg_account_id": default_account_id,
                            "default_register_years": "1",
                            "input_expires_at": input_expires_at,
                        },
                    },
                ],
            },
            {"tag": "note", "elements": [{"tag": "plain_text", "content": "自主注册仅限域名专员/超级管理员；输入框有效期 1 小时，请确认域名拼写无误。"}]},
        ],
    }


def _build_domain_purchase_approval_card(req, applicant, reviewer, accounts: List[Any]) -> Dict[str, Any]:
    data = req.request_data or {}
    quotes = data.get("price_quotes") or {}
    account_options = _reg_account_options_with_prices(accounts, quotes)
    price_quote_lines = _reg_price_quote_lines(accounts, quotes)
    default_account_id = str(data.get("default_reg_account_id") or (accounts[0].id if accounts else ""))
    initial_option = next((opt for opt in account_options if opt.get("value") == default_account_id), account_options[0])
    initial_option_text = initial_option.get("text", {}).get("content") or ""
    return {
        "config": {"wide_screen_mode": True, "update_multi": True},
        "header": {
            "title": {"tag": "plain_text", "content": "🛒 域名购买申请"},
            "template": "orange",
        },
        "elements": [
            {
                "tag": "div",
                "text": {
                    "tag": "lark_md",
                    "content": (
                        f"**域名**：{req.domain_name}\n"
                        f"**申请人**：{applicant.name}\n"
                        f"**申请时间**：{_format_card_time(req.created_at)}\n"
                        f"{_format_source_doc_line(data)}\n"
                        f"**注册服务商**：请在下方选择\n"
                        f"**预估价格**：见下方服务商报价，最终以审批执行时重新查价为准"
                    ),
                },
            },
            {"tag": "hr"},
            {
                "tag": "div",
                "text": {
                    "tag": "lark_md",
                    "content": f"**服务商报价**\n{price_quote_lines}",
                },
            },
            {
                "tag": "form",
                "name": "domain_register_approval_form",
                "elements": [
                    {
                        "tag": "select_static",
                        "placeholder": {"tag": "plain_text", "content": "选择注册服务商"},
                        "initial_option": initial_option_text,
                        "options": account_options,
                        "name": "selected_reg_account_id",
                        "required": True,
                    },
                    {
                        "tag": "select_static",
                        "placeholder": {"tag": "plain_text", "content": "选择注册年限"},
                        "initial_option": "1 年",
                        "options": [
                            {"text": {"tag": "plain_text", "content": "1 年"}, "value": "1"},
                            {"text": {"tag": "plain_text", "content": "2 年"}, "value": "2"},
                            {"text": {"tag": "plain_text", "content": "3 年"}, "value": "3"},
                        ],
                        "name": "register_years",
                        "required": True,
                    },
                    {
                        "tag": "button",
                        "name": "approve_domain_register",
                        "action_type": "form_submit",
                        "text": {"tag": "plain_text", "content": "✅ 批准并执行"},
                        "type": "primary",
                        "value": {"action": "approve_doc_request", "request_id": req.id},
                    },
                    {
                        "tag": "column_set",
                        "flex_mode": "none",
                        "background_style": "default",
                        "columns": [
                            {
                                "tag": "column",
                                "width": "auto",
                                "vertical_align": "top",
                                "elements": [
                                    {
                                        "tag": "button",
                                        "name": "reject_domain_register",
                                        "action_type": "form_submit",
                                        "text": {"tag": "plain_text", "content": "❌ 拒绝"},
                                        "type": "danger",
                                        "value": {"action": "reject_doc_request", "request_id": req.id},
                                    },
                                ],
                            },
                            {
                                "tag": "column",
                                "width": "weighted",
                                "weight": 1,
                                "vertical_align": "top",
                                "elements": [
                                    {
                                        "tag": "input",
                                        "name": "reject_reason",
                                        "placeholder": {"tag": "plain_text", "content": "拒绝理由（可选）"},
                                    },
                                ],
                            },
                        ],
                    },
                ],
            },
            {"tag": "note", "elements": [{"tag": "plain_text", "content": f"审批人：{reviewer.name}；申请编号：#{req.id[:8]}"}]},
        ],
    }


def _build_dns_doc_approval_card(req, applicant, reviewer, accounts: List[Any]) -> Dict[str, Any]:
    data = req.request_data or {}
    records = data.get("records") or []
    preview = "\n".join(
        f"• `{r.get('hostname')}` {r.get('type')} → {r.get('target') or '待配置'}"
        for r in records[:12]
    )
    if len(records) > 12:
        preview += f"\n... 另有 {len(records) - 12} 条"
    account_options = _select_options(accounts, "provider_code")
    default_account_id = str(data.get("default_dns_account_id") or (accounts[0].id if accounts else ""))
    initial_option = next(
        (opt for opt in account_options if opt.get("value") == default_account_id),
        account_options[0] if account_options else {},
    )
    initial_option_text = initial_option.get("text", {}).get("content") or ""
    return {
        "config": {"wide_screen_mode": True, "update_multi": True},
        "header": {
            "title": {"tag": "plain_text", "content": "🌐 DNS 解析申请"},
            "template": "blue",
        },
        "elements": [
            {
                "tag": "div",
                "text": {
                    "tag": "lark_md",
                    "content": (
                        f"**申请类型**：{data.get('action_label', req.type)}\n"
                        f"**主域名**：{req.domain_name}\n"
                        f"**申请人**：{applicant.name}\n"
                        f"**申请时间**：{_format_card_time(req.created_at)}\n"
                        f"**记录数**：{len(records)}\n"
                        f"{_format_source_doc_line(data)}"
                    ),
                },
            },
            {"tag": "hr"},
            {"tag": "div", "text": {"tag": "lark_md", "content": preview or "无记录"}},
            {
                "tag": "form",
                "name": "dns_doc_approval_form",
                "elements": [
                    {
                        "tag": "select_static",
                        "placeholder": {"tag": "plain_text", "content": "选择 DNS 账号"},
                        "initial_option": initial_option_text,
                        "options": account_options,
                        "name": "selected_dns_account_id",
                        "required": True,
                    },
                    {
                        "tag": "input",
                        "name": "approval_comment",
                        "placeholder": {"tag": "plain_text", "content": "审核备注（可选）"},
                    },
                    {
                        "tag": "button",
                        "name": "approve_dns_doc",
                        "action_type": "form_submit",
                        "text": {"tag": "plain_text", "content": "✅ 批准并执行"},
                        "type": "primary",
                        "value": {"action": "approve_doc_request", "request_id": req.id},
                    },
                    {
                        "tag": "column_set",
                        "flex_mode": "none",
                        "background_style": "default",
                        "columns": [
                            {
                                "tag": "column",
                                "width": "auto",
                                "vertical_align": "top",
                                "elements": [
                                    {
                                        "tag": "button",
                                        "name": "reject_dns_doc",
                                        "action_type": "form_submit",
                                        "text": {"tag": "plain_text", "content": "❌ 拒绝"},
                                        "type": "danger",
                                        "value": {"action": "reject_doc_request", "request_id": req.id},
                                    },
                                ],
                            },
                            {
                                "tag": "column",
                                "width": "weighted",
                                "weight": 1,
                                "vertical_align": "top",
                                "elements": [
                                    {
                                        "tag": "input",
                                        "name": "reject_reason",
                                        "placeholder": {"tag": "plain_text", "content": "拒绝理由（可选）"},
                                    },
                                ],
                            },
                        ],
                    },
                ],
            },
            {"tag": "note", "elements": [{"tag": "plain_text", "content": f"审批人：{reviewer.name}；申请编号：#{req.id[:8]}"}]},
        ],
    }


# ════════════════════════════════════════════════════════════
# 移动端 HTML 模板工具
# ════════════════════════════════════════════════════════════

def _html_page(
    title: str,
    icon: str,
    heading: str,
    body: str,
    auto_close_ms: int = 0,
) -> str:
    """
    生成移动端友好的结果页 HTML。
    所有扫码回调页统一使用此模板，确保在飞书 App 内置浏览器中正常显示。
    """
    close_script = (
        f'<script>setTimeout(function(){{window.close();}},{auto_close_ms});</script>'
        if auto_close_ms else ""
    )
    return f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
  <meta charset="UTF-8">
  <meta name="viewport" content="width=device-width, initial-scale=1.0">
  <title>{title}</title>
  <style>
    *{{box-sizing:border-box;margin:0;padding:0}}
    body{{font-family:-apple-system,BlinkMacSystemFont,'PingFang SC','Helvetica Neue',sans-serif;
         background:#f5f6fa;display:flex;align-items:center;justify-content:center;
         min-height:100vh;padding:24px 16px}}
    .card{{background:#fff;border-radius:16px;padding:44px 28px 36px;
           max-width:400px;width:100%;text-align:center;
           box-shadow:0 4px 24px rgba(0,0,0,.09)}}
    .icon{{font-size:52px;margin-bottom:18px;line-height:1}}
    h2{{font-size:20px;font-weight:600;color:#1a1a1a;margin-bottom:14px}}
    p{{font-size:15px;color:#666;line-height:1.75;margin-top:6px}}
  </style>
</head>
<body>
  <div class="card">
    <div class="icon">{icon}</div>
    <h2>{heading}</h2>
    {body}
  </div>
  {close_script}
</body>
</html>"""


@router.get("/add-user-callback")
async def add_user_callback(
    code: str = Query(..., description="飞书授权码"),
    state: Optional[str] = Query(None, description="飞书应用ID"),
    db: Session = Depends(get_db),
):
    """
    扫码添加用户回调（经超管飞书确认后才真正创建）
    用户扫码 → 获取飞书信息 → 发超管确认卡片 → 超管批准 → 创建用户
    """
    try:
        from app.services.user_service import UserService
        from app.services.user_confirmation_service import UserOperationConfirmationService
        from app.models.user_confirmation import ConfirmationOperationType

        feishu_app_id = int(state) if state and state.isdigit() else None
        app_svc = FeishuAppService(db)
        feishu_app = app_svc.get_app(app_id=feishu_app_id)
        scoped_feishu_service = app_svc.get_service(app_id=feishu_app_id)

        user_info = scoped_feishu_service.get_user_info_by_code(code)
        if not user_info:
            raise HTTPException(status_code=400, detail="获取用户信息失败")

        user_service = UserService(db)
        feishu_user_id = user_info.get("user_id") or user_info.get("open_id", "")
        if not feishu_user_id:
            raise HTTPException(status_code=400, detail="未获取到用户ID")

        existing_user = user_service.get_user_by_feishu_userid(feishu_user_id, feishu_app_id=feishu_app.id if feishu_app else None)
        if existing_user:
            return HTMLResponse(content=_html_page(
                title="已在系统中",
                icon="✅",
                heading=f"{existing_user.name} 已在系统中",
                body="<p>无需重复添加，您已可以正常登录使用。</p>",
                auto_close_ms=2500,
            ))

        # 发超管确认卡片，由超管审批后才创建用户
        conf_svc = UserOperationConfirmationService(db)
        super_admin = conf_svc.get_super_admin()
        if not super_admin:
            # 系统尚未配置超管，临时直接创建（冷启动场景）
            from app.schemas.user import UserCreate
            user_create = UserCreate(
                name=user_info.get("name", "未知用户"),
                feishu_app_id=feishu_app.id if feishu_app else None,
                feishu_user_id=feishu_user_id,
                feishu_union_id=user_info.get("union_id"),
                feishu_open_id=user_info.get("open_id"),
                role="business",
                email=user_info.get("email"),
                phone=user_info.get("mobile"),
                department=user_info.get("department_name"),
            )
            user_service.create_user(user_create)
            return HTMLResponse(content=_html_page(
                title="添加成功",
                icon="🎉",
                heading="账号已创建",
                body="<p>系统初始化模式，已直接创建账号，现在可以登录使用。</p>",
                auto_close_ms=3000,
            ))

        # 幂等拦截：同一飞书用户若已有待审批的申请，不再重复创建
        from app.models.user_confirmation import UserOperationConfirmation, ConfirmationStatus
        pending = db.query(UserOperationConfirmation).filter(
            UserOperationConfirmation.initiator_feishu_userid == feishu_user_id,
            UserOperationConfirmation.status == ConfirmationStatus.PENDING,
        ).first()
        if pending:
            name = user_info.get("name", "您")
            return HTMLResponse(content=_html_page(
                title="申请待审批",
                icon="⏳",
                heading="申请正在审批中",
                body=f"<p>{name}，您的加入申请已提交，正在等待超级管理员审批。</p><p>请耐心等候飞书通知，无需重复扫码。</p>",
                auto_close_ms=4000,
            ))

        # 使用超管 ID 作为发起人（扫码人尚无系统账号）
        conf = conf_svc.create_confirmation(
            operation_type=ConfirmationOperationType.ADD_DOMAIN_SPEC,
            initiator_user_id=super_admin.id,
            initiator_name=user_info.get("name", "未知用户"),
            initiator_feishu_userid=feishu_user_id,
            target_user_data={
                "name": user_info.get("name"),
                "feishu_userid": feishu_user_id,
                "feishu_app_id": feishu_app.id if feishu_app else None,
                "feishu_app_name": feishu_app.name if feishu_app else None,
            },
            operation_details={
                "action": "create_user",
                "source": "qr_scan",
                "user_data": {
                    "name": user_info.get("name", "未知用户"),
                    "role": "business",
                    "feishu_app_id": feishu_app.id if feishu_app else None,
                    "feishu_user_id": feishu_user_id,
                    "feishu_union_id": user_info.get("union_id"),
                    "feishu_open_id": user_info.get("open_id"),
                    "email": user_info.get("email"),
                    "department": user_info.get("department_name"),
                },
            },
            requires_super_admin=True,
            remark="qr_scan",
        )
        conf_svc.send_account_op_card_to_super_admin(conf)

        name = user_info.get("name", "您")
        return HTMLResponse(content=_html_page(
            title="申请已提交",
            icon="📬",
            heading="申请已提交",
            body=f"<p>{name}，您的加入申请已发送给超级管理员审批。</p><p>审批通过后您将收到飞书通知，届时即可使用系统。</p>",
            auto_close_ms=4000,
        ))
    except HTTPException:
        raise
    except Exception as e:
        return HTMLResponse(content=_html_page(
            title="提交失败",
            icon="❌",
            heading="提交失败",
            body="<p>系统发生错误，请稍后重试或联系管理员。</p>",
        ))


# ════════════════════════════════════════════════════════════
# 确认页主入口
# ════════════════════════════════════════════════════════════

@router.get("/confirm-request")
def confirm_request_page(
    section: str = Query(..., description="申请类型，如 vercel/domain_register"),
    current_user=Depends(lambda: None),   # OAuth 由前端处理，后端只验 token
    db: Session = Depends(get_db),
):
    """
    返回确认页所需数据：
    - 该 section 是否已绑定 Bitable
    - 若已绑定，返回 Bitable 记录摘要（供前端展示）
    - 若未绑定，告知前端需要先绑定
    """
    # 实际调用时 current_user 由 get_current_active_user 注入，
    # 这里写成独立端点方便前端 OAuth 回调后携 JWT 访问
    raise HTTPException(status_code=501, detail="请通过前端页面访问")


class ConfirmPageData(BaseModel):
    section: str
    label: str
    needs_binding: bool
    records: List[Dict[str, Any]] = []


@router.get("/confirm-data", response_model=ConfirmPageData)
def get_confirm_data(
    section: str = Query(...),
    db: Session = Depends(get_db),
    current_user=Depends(__import__("app.api.dependencies", fromlist=["get_current_active_user"]).get_current_active_user),
):
    """
    前端确认页加载时调用（需 JWT）。
    返回：section 标签、是否已绑定、已绑定时的 Bitable 记录列表。
    """
    from app.models.feishu_bitable import FeishuBitableConfig

    all_sections = {**SECTIONS_WITH_BITABLE, **SECTIONS_NO_BITABLE}
    meta = all_sections.get(section)
    if not meta:
        raise HTTPException(status_code=400, detail=f"未知的 section: {section}")

    # 无 Bitable 的申请类型（域名注册）
    if section in SECTIONS_NO_BITABLE:
        return ConfirmPageData(section=section, label=meta["label"], needs_binding=False)

    # 查绑定记录
    cfg = db.query(FeishuBitableConfig).filter_by(
        section=section, user_id=current_user.id
    ).first()

    if not cfg:
        return ConfirmPageData(section=section, label=meta["label"], needs_binding=True)

    # 读取 Bitable 记录
    try:
        raw_rows = get_feishu_service_for_user(db, current_user).read_bitable_records(
            cfg.app_token,
            cfg.table_id,
        )
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"读取多维表格失败：{e}")

    records = []
    for row in raw_rows:
        fields = row.get("fields", {})
        hostname = str(fields.get("Hostname") or fields.get("hostname") or "").strip()
        rtype    = str(fields.get("Type")     or fields.get("type")     or "").strip()
        target   = str(fields.get("Target")   or fields.get("target")   or "").strip()
        if hostname and hostname not in ("—", "-") and rtype and target:
            records.append({"hostname": hostname, "type": rtype.upper(), "target": target})

    return ConfirmPageData(
        section=section,
        label=meta["label"],
        needs_binding=False,
        records=records,
    )


class BindBitableBody(BaseModel):
    section: str
    bitable_url: str   # 用户粘贴的飞书 Bitable URL


@router.post("/bind-bitable")
def bind_bitable(
    body: BindBitableBody,
    db: Session = Depends(get_db),
    current_user=Depends(__import__("app.api.dependencies", fromlist=["get_current_active_user"]).get_current_active_user),
):
    """
    用户首次使用时绑定 Bitable：解析 URL 提取 app_token + table_id，存库。
    """
    import re
    from app.models.feishu_bitable import FeishuBitableConfig

    if body.section not in SECTIONS_WITH_BITABLE:
        raise HTTPException(status_code=400, detail=f"section '{body.section}' 不需要绑定 Bitable")

    # 解析飞书 Bitable URL
    # 格式：https://xxx.feishu.cn/base/{app_token}?table={table_id}&...
    m = re.search(r"/base/([A-Za-z0-9]+)", body.bitable_url)
    if not m:
        raise HTTPException(status_code=400, detail="无法解析 Bitable URL，请确认复制的是多维表格新页面的完整地址")
    app_token = m.group(1)

    t = re.search(r"[?&]table=([A-Za-z0-9]+)", body.bitable_url)
    if not t:
        raise HTTPException(status_code=400, detail="URL 中未找到 table 参数，请确认复制的是包含表格 ID 的完整地址")
    table_id = t.group(1)

    # 验证可访问性
    try:
        get_feishu_service_for_user(db, current_user).read_bitable_records(app_token, table_id)
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"无法访问该多维表格，请检查应用权限：{e}")

    # 保存或更新绑定
    cfg = db.query(FeishuBitableConfig).filter_by(
        section=body.section, user_id=current_user.id
    ).first()
    if cfg:
        cfg.app_token = app_token
        cfg.table_id  = table_id
    else:
        db.add(FeishuBitableConfig(
            section=body.section,
            user_id=current_user.id,
            app_token=app_token,
            table_id=table_id,
        ))
    db.commit()

    return {"success": True, "app_token": app_token, "table_id": table_id}


class SubmitRequestBody(BaseModel):
    section: str
    domain: str
    records: List[Dict[str, Any]] = []   # DNS 类申请传此字段；域名注册类忽略


@router.post("/submit-request")
def submit_request(
    body: SubmitRequestBody,
    db: Session = Depends(get_db),
    current_user=Depends(__import__("app.api.dependencies", fromlist=["get_current_active_user"]).get_current_active_user),
):
    """
    确认页用户点"确认提交"后调用。
    """
    from app.services.user_service import UserService
    from app.services.request_service import RequestService
    from app.schemas.request import RequestCreate

    if not getattr(current_user, "assigned_specialist_id", None):
        raise HTTPException(status_code=403, detail="您尚未分配归属专员，无法提交申请，请联系管理员配置")

    all_sections = {**SECTIONS_WITH_BITABLE, **SECTIONS_NO_BITABLE}
    meta = all_sections.get(body.section)
    if not meta:
        raise HTTPException(status_code=400, detail=f"未知的 section: {body.section}")

    req_type = meta["request_type"]
    user_svc = UserService(db)
    req_svc  = RequestService(db)

    if req_type == "domain_register":
        if not body.domain:
            raise HTTPException(status_code=400, detail="请填写要注册的域名")
        # 幂等：是否已有 pending 申请
        existing = req_svc.get_pending_domain_request(body.domain)
        if existing:
            raise HTTPException(status_code=409, detail=f"域名 {body.domain} 已有待审批申请（ID: {existing.id}）")
        request_data = {"domain": body.domain}
    else:
        if not body.records:
            raise HTTPException(status_code=400, detail="没有有效的解析记录，请先在多维表格中填写")
        request_data = {
            "dns_provider": body.section,
            "domain": body.domain,
            "records": body.records,
        }

    req = req_svc.create_request(
        data=RequestCreate(
            type=req_type,
            domain_name=body.domain,
            request_data=request_data,
            source="feishu_doc",
        ),
        requester_id=current_user.id,
        requester_name=current_user.name,
    )

    # 发审批卡片给归属专员
    specialist = user_svc.get_user(current_user.assigned_specialist_id)
    if specialist:
        receive_id = getattr(specialist, "feishu_open_id", None) or getattr(specialist, "feishu_user_id", None)
        receive_type = "open_id" if getattr(specialist, "feishu_open_id", None) else "user_id"
        if receive_id:
            if req_type == "dns_record":
                send_result = get_feishu_service_for_user(db, specialist).send_dns_approval_card(
                    receive_id=receive_id,
                    request_id=req.id,
                    requester_name=current_user.name,
                    domain=body.domain,
                    dns_provider=body.section,
                    records=body.records,
                    receive_id_type=receive_type,
                    application_time=req.created_at,
                )
                msg_id = (send_result.get("data") or {}).get("message_id")
                if msg_id:
                    req.feishu_message_id = msg_id
                    db.commit()
                    db.refresh(req)
            else:
                get_feishu_service_for_user(db, specialist).send_text_message(
                    receive_id=receive_id,
                    content=(
                        f"📋 域名注册申请\n"
                        f"申请人：{current_user.name}\n"
                        f"申请时间：{_format_card_time(req.created_at)}\n"
                        f"域名：{body.domain}\n"
                        f"请登录 Web 后台审批。"
                    ),
                    receive_id_type=receive_type,
                )
        _send_request_submitted_card(req, current_user, specialist, db)

    return {"success": True, "request_id": req.id}


class TableRequestBody(BaseModel):
    """多维表格按钮触发的申请请求体（由飞书自动化注入）"""
    feishu_user_id: str          # 点击按钮的用户飞书 user_id / open_id
    app_token: str               # 多维表格所属 Bitable 的 app_token
    table_id: str                # 具体哪张表
    dns_provider: str            # 解析平台，写死在自动化配置里，如 "vercel"
    domain: str                  # 域名，写死在自动化配置里，如 "krea2.net"
    feishu_app_id: Optional[int] = None


@router.post("/table-request")
async def feishu_table_request(body: TableRequestBody, db: Session = Depends(get_db)):
    """
    多维表格"提交全部记录"按钮触发的入口。

    飞书自动化 HTTP 节点调用此接口，后端：
    1. 验证用户身份 & 归属专员
    2. 从 Bitable 读取所有 DNS 记录
    3. 创建 dns_record 申请
    4. 向归属专员发送审批卡片
    """
    from app.services.user_service import UserService
    from app.services.request_service import RequestService
    from app.schemas.request import RequestCreate

    user_svc = UserService(db)

    # 用 feishu_user_id 或 open_id 找用户
    user = user_svc.get_user_by_feishu_userid(
        body.feishu_user_id,
        feishu_app_id=body.feishu_app_id,
    )
    if not user or not user.is_active:
        raise HTTPException(status_code=403, detail="用户不存在或已禁用，请联系管理员")

    if not getattr(user, "assigned_specialist_id", None):
        raise HTTPException(status_code=403, detail="您尚未分配归属专员，无法提交申请，请联系管理员")

    # 读取 Bitable 所有记录
    user_feishu_service = get_feishu_service_for_user(db, user)
    raw_rows = user_feishu_service.read_bitable_records(body.app_token, body.table_id)

    # 过滤：去掉空行和专用提交行（Hostname 为空或仅含"—"）
    records = []
    for row in raw_rows:
        fields = row.get("fields", {})
        hostname = str(fields.get("Hostname") or fields.get("hostname") or "").strip()
        rtype    = str(fields.get("Type")     or fields.get("type")     or "").strip()
        target   = str(fields.get("Target")   or fields.get("target")   or "").strip()
        if hostname and hostname not in ("—", "-") and rtype and target:
            records.append({"hostname": hostname, "type": rtype.upper(), "target": target})

    if not records:
        raise HTTPException(status_code=400, detail="表格中没有有效的解析记录，请先填写后再提交")

    # 创建申请记录
    req_svc = RequestService(db)
    req = req_svc.create_request(
        data=RequestCreate(
            type="dns_record",
            domain_name=body.domain,
            request_data={
                "dns_provider": body.dns_provider,
                "domain": body.domain,
                "records": records,
            },
            source="feishu_table",
        ),
        requester_id=user.id,
        requester_name=user.name,
    )

    # 找归属专员并发审批卡片
    specialist = user_svc.get_user(user.assigned_specialist_id)
    if specialist:
        receive_id = getattr(specialist, "feishu_open_id", None) or getattr(specialist, "feishu_user_id", None)
        receive_type = "open_id" if getattr(specialist, "feishu_open_id", None) else "user_id"
        if receive_id:
            send_result = get_feishu_service_for_user(db, specialist).send_dns_approval_card(
                receive_id=receive_id,
                request_id=req.id,
                requester_name=user.name,
                domain=body.domain,
                dns_provider=body.dns_provider,
                records=records,
                receive_id_type=receive_type,
                application_time=req.created_at,
            )
            msg_id = (send_result.get("data") or {}).get("message_id")
            if msg_id:
                req.feishu_message_id = msg_id
                db.commit()
                db.refresh(req)
        _send_request_submitted_card(req, user, specialist, db)

    return {"success": True, "request_id": req.id, "records_count": len(records)}


async def _handle_card_action(body: dict) -> dict:
    """
    处理飞书卡片按钮回调
    超管点击"授权执行"或"拒绝"按钮时触发
    """
    try:
        action = _extract_card_action(body)
        value = _normalize_card_action_value(action.get("value", {}))
        operator = _extract_card_operator(body)
        if body.get("_feishu_app_id"):
            operator["feishu_app_id"] = body.get("_feishu_app_id")

        card_action = value.get("action", "")
        if not card_action:
            logging.getLogger(__name__).warning(
                "飞书卡片回调缺少 action: body_keys=%s action_keys=%s",
                list(body.keys()),
                list(action.keys()),
            )

        # DNS 解析申请审批（专员操作）
        if card_action in ("approve_dns_request", "reject_dns_request"):
            form_values = _extract_card_form_values(body)
            return await _handle_dns_card_action(card_action, value, operator, form_values)

        # 新版文档按钮申请审批（域名购买 / DNS）
        if card_action in ("approve_doc_request", "reject_doc_request"):
            form_values = _extract_card_form_values(body)
            return await _handle_doc_request_card_action(card_action, value, form_values, operator)

        if card_action == "submit_direct_domain_register":
            form_values = _extract_card_form_values(body)
            return await _handle_direct_domain_register_action(value, form_values, operator)

        confirmation_id = value.get("confirmation_id")
        if not confirmation_id or card_action not in ("approve_account_op", "reject_account_op"):
            return {"success": True, "message": "非账号授权卡片，忽略"}

        try:
            confirmation_id = int(confirmation_id)
        except (TypeError, ValueError):
            return {"toast": {"type": "error", "content": "卡片数据异常，缺少有效 confirmation_id"}}
        operator_open_id = operator.get("open_id", "") or operator.get("user_id", "")
        form_values = _extract_card_form_values(body)
        _process_confirmation_in_background(
            confirmation_id,
            card_action,
            operator_open_id,
            operator.get("feishu_app_id"),
            _as_text(form_values.get("reject_reason")) or "未填写",
        )
        if card_action == "approve_account_op":
            return {"toast": {"type": "success", "content": "已受理，正在授权执行"}}
        return {"toast": {"type": "info", "content": "已受理拒绝操作"}}
    except Exception as e:
        import logging
        logging.getLogger(__name__).exception("处理卡片回调失败")
        return {"toast": {"type": "error", "content": f"处理失败: {str(e)}"}}


def _extract_card_form_values(body: dict) -> Dict[str, Any]:
    """兼容不同飞书卡片版本的表单回传结构。"""
    action = _extract_card_action(body)
    candidates = [
        action.get("form_value"),
        action.get("form_values"),
        action.get("input_values"),
        action.get("value", {}).get("form_value") if isinstance(action.get("value"), dict) else None,
    ]
    result: Dict[str, Any] = {}
    for item in candidates:
        if isinstance(item, dict):
            result.update(item)
    return result


def _is_card_action_callback(body: dict, event_type: Optional[str]) -> bool:
    """兼容新版/旧版飞书卡片回调入口。"""
    callback_type = body.get("type")
    return bool(
        callback_type in ("card", "interactive", "card.action.trigger")
        or event_type == "card.action.trigger"
        or body.get("action")
        or body.get("event", {}).get("action")
    )


def _extract_card_action(body: dict) -> Dict[str, Any]:
    action = body.get("action") or body.get("event", {}).get("action") or {}
    return action if isinstance(action, dict) else {}


def _extract_card_operator(body: dict) -> Dict[str, Any]:
    operator = body.get("operator") or body.get("event", {}).get("operator") or {}
    if isinstance(operator, dict) and operator:
        return operator
    return {
        "open_id": body.get("open_id") or body.get("event", {}).get("open_id") or "",
        "user_id": body.get("user_id") or body.get("event", {}).get("user_id") or "",
    }


def _normalize_card_action_value(value: Any) -> Dict[str, Any]:
    if isinstance(value, dict):
        return value
    if isinstance(value, str):
        import json

        try:
            parsed = json.loads(value)
            return parsed if isinstance(parsed, dict) else {}
        except Exception:
            return {}
    return {}


def _as_int(value: Any) -> Optional[int]:
    if isinstance(value, dict):
        value = value.get("value")
    if isinstance(value, list) and value:
        value = value[0]
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _resolve_dns_account_id(form_values: Dict[str, Any], req: Any) -> Optional[int]:
    """飞书 select_static 未改动时可能不回传 initial_option，使用申请默认账号兜底。"""
    request_data = dict(getattr(req, "request_data", None) or {})
    return (
        _as_int(form_values.get("selected_dns_account_id"))
        or _as_int(request_data.get("default_dns_account_id"))
        or _as_int(getattr(req, "selected_dns_account_id", None))
    )


def _resolve_reg_account_id(form_values: Dict[str, Any], req: Any) -> Optional[int]:
    """飞书 select_static 未改动时可能不回传 initial_option，使用申请默认注册账号兜底。"""
    request_data = dict(getattr(req, "request_data", None) or {})
    return (
        _as_int(form_values.get("selected_reg_account_id"))
        or _as_int(request_data.get("default_reg_account_id"))
        or _as_int(getattr(req, "selected_reg_account_id", None))
    )


def _resolve_direct_reg_account_id(form_values: Dict[str, Any], value: Dict[str, Any]) -> Optional[int]:
    """自主注册表单未改动下拉框时，使用卡片按钮携带的默认注册账号。"""
    return (
        _as_int(form_values.get("selected_reg_account_id"))
        or _as_int((value or {}).get("default_reg_account_id"))
    )


def _is_direct_register_form_expired(value: Dict[str, Any]) -> bool:
    from datetime import datetime, timezone

    raw = _as_text((value or {}).get("input_expires_at"))
    if not raw:
        return True
    try:
        expires_at = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return True
    if expires_at.tzinfo is None:
        expires_at = expires_at.replace(tzinfo=timezone.utc)
    return datetime.now(timezone.utc) > expires_at


def _as_text(value: Any) -> str:
    if isinstance(value, dict):
        value = value.get("value") or value.get("text") or ""
    if isinstance(value, list):
        value = value[0] if value else ""
    return str(value or "").strip()


def _execute_request_in_background(request_id: str, label: str) -> None:
    """飞书卡片回调需 3 秒内响应，耗时执行放到后台处理。"""
    import logging
    import threading

    def runner() -> None:
        db = SessionLocal()
        try:
            from app.services.request_service import RequestService
            from app.services.execution_service import ExecutionService

            req = RequestService(db).get_request(request_id)
            if not req:
                logging.getLogger(__name__).warning("%s 后台执行跳过：申请不存在 %s", label, request_id)
                return
            ExecutionService(db).execute_and_notify(req)
        except Exception:
            logging.getLogger(__name__).exception("%s 后台执行失败: %s", label, request_id)
        finally:
            db.close()

    threading.Thread(target=runner, name=f"feishu-{label}-{request_id[:8]}", daemon=True).start()


async def _handle_bot_menu_event(body: dict) -> dict:
    """处理机器人底部菜单事件。当前支持域名自主注册入口。"""
    import logging
    logger = logging.getLogger(__name__)

    context = _extract_menu_context(body)
    event_key = context.get("event_key") or ""
    if not _is_direct_register_menu_key(event_key):
        return {"success": True, "message": "菜单事件已接收"}

    receive_id, receive_type = _message_target_from_menu_context(context)
    if not receive_id:
        logger.warning("飞书菜单事件缺少可回复对象: %s", body)
        return {"success": False, "message": "缺少可回复对象"}

    db = SessionLocal()
    try:
        from app.services.user_service import UserService
        from app.services.audit_service import AuditService

        user_svc = UserService(db)
        feishu_app_id = body.get("_feishu_app_id")
        operator = (
            user_svc.get_user_by_any_feishu_id(context.get("open_id") or "", feishu_app_id=feishu_app_id)
            or user_svc.get_user_by_any_feishu_id(context.get("user_id") or "", feishu_app_id=feishu_app_id)
        )
        if not operator or not operator.is_active or operator.role not in ("domain_spec", "super_admin"):
            card = _build_permission_denied_card(getattr(operator, "name", "") if operator else "未绑定用户")
            (get_feishu_service_for_user(db, operator) if operator else feishu_service).send_card_message(receive_id, card, receive_type)
            return {"success": True, "message": "已发送无权限提示"}

        accounts = _get_reviewable_reg_accounts(db, operator)
        if not accounts:
            card = {
                "config": {"wide_screen_mode": True},
                "header": {
                    "title": {"tag": "plain_text", "content": "⚠️ 暂无可用注册账号"},
                    "template": "orange",
                },
                "elements": [
                    {
                        "tag": "div",
                        "text": {
                            "tag": "lark_md",
                            "content": "当前账号没有可用于自主注册的注册服务商账号，请先在后台配置并通过超管确认。",
                        },
                    }
                ],
            }
            get_feishu_service_for_user(db, operator).send_card_message(receive_id, card, receive_type)
            return {"success": True, "message": "已发送账号缺失提示"}

        result = get_feishu_service_for_user(db, operator).send_card_message(
            receive_id,
            _build_direct_register_form_card(operator, accounts),
            receive_type,
        )
        AuditService(db).log(
            action="open_direct_domain_register_form",
            resource_type="feishu_menu",
            resource_name="自主注册域名",
            user_id=operator.id,
            user_name=operator.name,
            status="success" if result.get("code") == 0 else "failed",
            error_message=None if result.get("code") == 0 else str(result),
        )
        return {
            "success": result.get("code") == 0,
            "message": "自主注册表单已发送" if result.get("code") == 0 else "发送自主注册表单失败",
            "feishu_code": result.get("code"),
        }
    except Exception as e:
        logger.exception("处理飞书菜单自主注册入口失败")
        return {"success": False, "message": str(e)}
    finally:
        db.close()


def _normalize_domain_name(value: Any) -> str:
    import re
    from urllib.parse import urlparse

    domain = str(value or "").strip().lower().strip(".")
    if not domain:
        return ""
    if "://" in domain:
        parsed = urlparse(domain)
        domain = parsed.netloc or parsed.path
    domain = domain.split("/", 1)[0].split("?", 1)[0].strip().strip(".")
    if domain.startswith("www."):
        domain = domain[4:]
    if domain.startswith("*."):
        domain = domain[2:]
    if not re.fullmatch(r"(?=.{1,253}$)(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z0-9][a-z0-9-]{1,62}", domain):
        return ""
    return domain


def _parse_registrant_json(value: str) -> Dict[str, Any]:
    import json

    text = (value or "").strip()
    if not text:
        return {}
    parsed = json.loads(text)
    if not isinstance(parsed, dict):
        raise ValueError("注册联系人 JSON 必须是对象")
    return parsed


async def _handle_direct_domain_register_action(value: dict, form_values: Dict[str, Any], operator: dict) -> dict:
    if _is_direct_register_form_expired(value):
        return {"toast": {"type": "error", "content": "域名注册表单输入已超过1小时，请重新点击底部按钮获取新表单"}}
    domain = _normalize_domain_name(form_values.get("domain_name"))
    if not domain:
        return {"toast": {"type": "error", "content": "请输入有效域名，例如 example.com"}}
    if not _resolve_direct_reg_account_id(form_values, value):
        return {"toast": {"type": "error", "content": "请选择注册服务商账号"}}
    try:
        _parse_registrant_json(_as_text(form_values.get("registrant_json")))
    except Exception as e:
        return {"toast": {"type": "error", "content": f"注册联系人 JSON 格式错误: {str(e)}"}}

    _start_async_card_background_task(
        f"feishu-direct-register-{domain}",
        _process_direct_domain_register_action,
        value,
        form_values,
        operator,
    )
    return {"toast": {"type": "success", "content": f"已受理 {domain} 自主注册，正在处理"}}


async def _process_direct_domain_register_action(value: dict, form_values: Dict[str, Any], operator: dict) -> dict:
    """处理域名专员/超管通过机器人菜单发起的自主注册表单提交。"""
    import logging
    logger = logging.getLogger(__name__)

    operator_ids = _extract_operator_ids(operator)
    operator_feishu_id = operator_ids.get("open_id") or operator_ids.get("user_id") or ""

    db = SessionLocal()
    try:
        from app.models.domain import Domain, RegAccount
        from app.schemas.request import RequestCreate
        from app.services.audit_service import AuditService
        from app.services.request_service import RequestService
        from app.services.user_service import UserService

        user_svc = UserService(db)
        req_svc = RequestService(db)
        audit_svc = AuditService(db)

        specialist = user_svc.get_user_by_any_feishu_id(operator_feishu_id, feishu_app_id=operator.get("feishu_app_id"))
        if not specialist or not specialist.is_active or specialist.role not in ("domain_spec", "super_admin"):
            return {"toast": {"type": "error", "content": "只有域名专员或超级管理员可以自主注册域名"}}
        if _is_direct_register_form_expired(value):
            return {"toast": {"type": "error", "content": "域名注册表单输入已超过1小时，请重新点击底部按钮获取新表单"}}

        domain = _normalize_domain_name(form_values.get("domain_name"))
        if not domain:
            return {"toast": {"type": "error", "content": "请输入有效域名，例如 example.com"}}

        account_id = _resolve_direct_reg_account_id(form_values, value)
        if not account_id:
            return {"toast": {"type": "error", "content": "请选择注册服务商账号"}}

        account = db.query(RegAccount).filter(RegAccount.id == account_id, RegAccount.is_active == True).first()  # noqa: E712
        if not account or (specialist.role != "super_admin" and account.owner_id != specialist.id):
            return {"toast": {"type": "error", "content": "无权使用该注册服务商账号"}}

        existing_domain = db.query(Domain).filter(Domain.name == domain).first()
        if existing_domain:
            return {"toast": {"type": "error", "content": f"{domain} 已在域名列表中，已阻止重复注册"}}

        existing_request = req_svc.get_active_domain_register_request(domain)
        if existing_request:
            return {"toast": {"type": "error", "content": f"{domain} 已存在待处理或已完成的注册申请，已阻止重复注册"}}

        try:
            register_years = int(_as_text(form_values.get("register_years")) or _as_text(value.get("default_register_years")) or "1")
        except ValueError:
            register_years = 1
        register_years = max(1, min(register_years, 10))

        try:
            registrant = _parse_registrant_json(_as_text(form_values.get("registrant_json")))
        except Exception as e:
            return {"toast": {"type": "error", "content": f"注册联系人 JSON 格式错误: {str(e)}"}}

        request_data = {
            "action": "direct_domain_register",
            "action_label": "自主注册域名",
            "domain": domain,
            "register_years": register_years,
            "registrant": registrant,
            "initiator_role": specialist.role,
        }
        req = req_svc.create_request(
            data=RequestCreate(
                type="domain_register",
                domain_name=domain,
                request_data=request_data,
                selected_registrar_code=account.registrar_code,
                selected_reg_account_id=account.id,
                source="feishu_specialist_menu",
            ),
            requester_id=specialist.id,
            requester_name=specialist.name,
        )
        req_svc.approve_request(req.id, specialist.id, specialist.name, comment="飞书菜单自主注册")
        audit_svc.log(
            action="direct_domain_register_submitted",
            resource_type="request",
            resource_id=req.id,
            resource_name=domain,
            user_id=specialist.id,
            user_name=specialist.name,
            after_state={
                "domain": domain,
                "registrar_code": account.registrar_code,
                "reg_account_id": account.id,
                "register_years": register_years,
                "source": "feishu_specialist_menu",
            },
            status="success",
        )
        _execute_request_in_background(req.id, "direct-domain-register")
        return {"toast": {"type": "success", "content": f"已提交 {domain} 自主注册，正在执行"}}
    except Exception as e:
        logger.exception("处理自主注册表单失败")
        return {"toast": {"type": "error", "content": f"处理失败: {str(e)}"}}
    finally:
        db.close()


def _process_confirmation_in_background(
    confirmation_id: int,
    card_action: str,
    approver_feishu_userid: str,
    feishu_app_id: Optional[int] = None,
    reject_reason: str = "",
) -> None:
    """超管确认涉及写库和通知，放到后台避免飞书卡片 200341 超时。"""
    def runner() -> None:
        db = SessionLocal()
        try:
            from app.services.user_confirmation_service import UserOperationConfirmationService

            conf_svc = UserOperationConfirmationService(db)
            approver = conf_svc.get_user_by_feishu_id(approver_feishu_userid, feishu_app_id=feishu_app_id)
            if not approver or approver.role != "super_admin":
                logging.getLogger(__name__).warning(
                    "超管确认后台处理拒绝：操作者无权限 confirmation_id=%s operator=%s",
                    confirmation_id,
                    approver_feishu_userid,
                )
                return
            if card_action == "approve_account_op":
                conf_svc.approve_confirmation(
                    confirmation_id=confirmation_id,
                    approver_user_id=approver.id,
                    approver_name=approver.name,
                    approver_feishu_userid=approver_feishu_userid,
                )
            else:
                conf_svc.reject_confirmation(
                    confirmation_id=confirmation_id,
                    approver_user_id=approver.id,
                    approver_name=approver.name,
                    approver_feishu_userid=approver_feishu_userid,
                    reject_reason=reject_reason or "未填写",
                )
        except Exception:
            logging.getLogger(__name__).exception("超管确认后台处理失败: %s", confirmation_id)
        finally:
            db.close()

    _start_card_background_task(f"feishu-confirm-{confirmation_id}", runner)


async def _handle_doc_request_card_action(card_action: str, value: dict, form_values: Dict[str, Any], operator: dict) -> dict:
    request_id = value.get("request_id")
    if not request_id:
        return {"toast": {"type": "error", "content": "卡片数据异常，缺少 request_id"}}

    _start_async_card_background_task(
        f"feishu-doc-request-{request_id}",
        _process_doc_request_card_action,
        card_action,
        value,
        form_values,
        operator,
    )
    if card_action == "reject_doc_request":
        return {"toast": {"type": "info", "content": "已受理拒绝操作"}}
    return {"toast": {"type": "success", "content": "已受理，正在审批执行"}}


async def _process_doc_request_card_action(card_action: str, value: dict, form_values: Dict[str, Any], operator: dict) -> dict:
    """处理新版文档按钮申请审批卡片。"""
    import logging
    logger = logging.getLogger(__name__)

    request_id = value.get("request_id")
    if not request_id:
        return {"toast": {"type": "error", "content": "卡片数据异常，缺少 request_id"}}

    operator_open_id = operator.get("open_id", "") or operator.get("user_id", "")
    db = SessionLocal()
    try:
        from app.services.user_service import UserService
        from app.services.request_service import RequestService
        from app.models.domain import Domain, RegAccount, DnsAccount

        user_svc = UserService(db)
        req_svc = RequestService(db)

        reviewer = user_svc.get_user_by_any_feishu_id(operator_open_id, feishu_app_id=operator.get("feishu_app_id"))
        if not reviewer or reviewer.role not in ("domain_spec", "super_admin"):
            return {"toast": {"type": "error", "content": "只有域名专员可以审批此申请"}}

        req = req_svc.get_request(request_id)
        if not req or req.status != "pending":
            return {"toast": {"type": "error", "content": "申请不存在或已处理"}}

        applicant = user_svc.get_user(req.requester_id)
        if reviewer.role != "super_admin":
            if not applicant or applicant.assigned_specialist_id != reviewer.id:
                return {"toast": {"type": "error", "content": "该申请不属于您负责的业务同事"}}

        expired_result = _expire_request_approval_if_needed(req_svc, req, applicant, reviewer)
        if expired_result:
            return expired_result

        if card_action == "reject_doc_request":
            reason = _as_text(form_values.get("reject_reason")) or "未填写"
            req = req_svc.reject_request(request_id, reviewer.id, reviewer.name, reason=reason) or req
            _update_request_approval_card_rejected(req, applicant, reviewer, reason)
            _notify_request_rejected(req, applicant, reviewer, reason)
            return {"toast": {"type": "info", "content": "已拒绝该申请"}}

        if req.type == "domain_register":
            existing_domain = db.query(Domain).filter(Domain.name == req.domain_name).first()
            if existing_domain:
                return _finalize_doc_request_action_failed(
                    req,
                    applicant,
                    reviewer,
                    f"{req.domain_name} 已在系统域名列表中，已阻止重复购买",
                )
            account_id = _resolve_reg_account_id(form_values, req)
            if not account_id:
                return _notify_doc_request_action_failed(req, applicant, reviewer, "请选择注册厂商账号")
            account = db.query(RegAccount).filter(RegAccount.id == account_id, RegAccount.is_active == True).first()  # noqa: E712
            if not account or (reviewer.role != "super_admin" and account.owner_id != reviewer.id):
                return _notify_doc_request_action_failed(req, applicant, reviewer, "无权使用该注册账号")
            selected_quotes = _quote_reg_account_prices(db, req.domain_name, [account])
            selected_quote = selected_quotes.get(str(account.id)) or {}
            if not selected_quote.get("check_successful"):
                return _notify_doc_request_action_failed(
                    req,
                    applicant,
                    reviewer,
                    f"所选服务商查价失败：{selected_quote.get('message') or '检查失败'}",
                )
            if selected_quote.get("check_successful") and selected_quote.get("available") is False:
                return _finalize_doc_request_action_failed(
                    req,
                    applicant,
                    reviewer,
                    f"所选服务商显示该域名不可注册：{selected_quote.get('message') or '不可注册'}，已阻止购买",
                )
            req.selected_reg_account_id = account.id
            req.selected_registrar_code = account.registrar_code
            request_data = dict(req.request_data or {})
            request_data["register_years"] = _as_text(form_values.get("register_years")) or "1"
            request_data["selected_price_quote"] = selected_quote
            req.request_data = request_data
        else:
            account_id = _resolve_dns_account_id(form_values, req)
            if not account_id:
                return _notify_doc_request_action_failed(req, applicant, reviewer, "请选择 DNS 账号")
            account = db.query(DnsAccount).filter(DnsAccount.id == account_id, DnsAccount.is_active == True).first()  # noqa: E712
            if not account or (reviewer.role != "super_admin" and account.owner_id != reviewer.id):
                return _notify_doc_request_action_failed(req, applicant, reviewer, "无权使用该 DNS 账号")
            req.selected_dns_account_id = account.id
            req.selected_dns_provider_code = account.provider_code
            comment = _as_text(form_values.get("approval_comment"))
            if comment:
                request_data = dict(req.request_data or {})
                request_data["approval_comment"] = comment
                req.request_data = request_data
        db.commit()
        db.refresh(req)

        req = req_svc.approve_request(request_id, reviewer.id, reviewer.name) or req
        _update_request_approval_card_processing(req, applicant, reviewer)
        _execute_request_in_background(request_id, "doc-request")
        return {"toast": {"type": "success", "content": "已批准，正在执行"}}
    except Exception as e:
        logger.exception("处理文档按钮审批卡片失败")
        return {"toast": {"type": "error", "content": f"处理失败: {str(e)}"}}
    finally:
        db.close()


def _notify_request_rejected(req, applicant, reviewer, reason: str) -> None:
    label = "域名购买" if req.type == "domain_register" else "DNS 解析"
    processed_time = _format_card_time(getattr(req, "approved_at", None))
    targets = []
    if applicant:
        targets.append((
            applicant,
            f"❌ {label}申请已拒绝",
            (
                f"**域名**：{req.domain_name}\n"
                f"**审核人**：{getattr(reviewer, 'name', '未知')}\n"
                f"**处理时间**：{processed_time}\n"
                f"**拒绝理由**：{reason or '未填写'}"
            ),
        ))
    if reviewer and (not applicant or reviewer.id != applicant.id):
        targets.append((
            reviewer,
            f"❌ 您已拒绝{label}申请",
            (
                f"**域名**：{req.domain_name}\n"
                f"**申请人**：{getattr(applicant, 'name', req.requester_name)}\n"
                f"**处理时间**：{processed_time}\n"
                f"**拒绝理由**：{reason or '未填写'}"
            ),
        ))
    for user, title, content in targets:
        receive_id = getattr(user, "feishu_open_id", None) or getattr(user, "feishu_user_id", None)
        if not receive_id:
            continue
        receive_type = "open_id" if getattr(user, "feishu_open_id", None) else "user_id"
        try:
            _feishu_service_for_user_object(user).send_card_message(receive_id, {
                "config": {"wide_screen_mode": True},
                "header": {
                    "title": {"tag": "plain_text", "content": title},
                    "template": "red",
                },
                "elements": [
                    {"tag": "div", "text": {"tag": "lark_md", "content": content}},
                ],
            }, receive_type)
        except Exception:
            pass


def _notify_doc_request_action_failed(req, applicant, reviewer, reason: str) -> dict:
    """后台审批校验失败时主动通知，避免回调已返回但用户看不到失败原因。"""
    label = "域名购买" if req.type == "domain_register" else "DNS 解析"
    content = (
        f"**状态**：审批未执行\n"
        f"**域名**：{req.domain_name}\n"
        f"**申请人**：{getattr(applicant, 'name', req.requester_name)}\n"
        f"**审批人**：{getattr(reviewer, 'name', '未知')}\n"
        f"**失败原因**：{reason}\n\n"
        f"原申请仍保持待审批，可修正后重新点击审批按钮。"
    )
    targets = []
    if reviewer:
        targets.append(reviewer)
    if applicant and (not reviewer or getattr(applicant, "id", None) != getattr(reviewer, "id", None)):
        targets.append(applicant)
    for user in targets:
        receive_id = getattr(user, "feishu_open_id", None) or getattr(user, "feishu_user_id", None)
        if not receive_id:
            continue
        receive_type = "open_id" if getattr(user, "feishu_open_id", None) else "user_id"
        try:
            _feishu_service_for_user_object(user).send_card_message(receive_id, {
                "config": {"wide_screen_mode": True},
                "header": {
                    "title": {"tag": "plain_text", "content": f"⚠️ {label}审批未执行"},
                    "template": "orange",
                },
                "elements": [
                    {"tag": "div", "text": {"tag": "lark_md", "content": content}},
                ],
            }, receive_type)
        except Exception:
            logging.getLogger(__name__).warning(
                "发送业务审批未执行通知失败: request_id=%s user_id=%s",
                getattr(req, "id", None),
                getattr(user, "id", None),
                exc_info=True,
            )
    logging.getLogger(__name__).warning(
        "业务审批后台校验失败: request_id=%s reason=%s",
        getattr(req, "id", None),
        reason,
    )
    return {"toast": {"type": "error", "content": reason}}


def _finalize_doc_request_action_failed(req, applicant, reviewer, reason: str) -> dict:
    """不可重试的审批失败：写入终态、移除原卡片操作按钮，并通知申请人与审批人。"""
    from datetime import datetime

    session = object_session(req)
    req.status = "failed"
    req.error_message = reason
    if reviewer:
        req.approver_id = getattr(reviewer, "id", None)
        req.approver_name = getattr(reviewer, "name", None)
    req.approved_at = datetime.now()
    if session:
        session.commit()
        session.refresh(req)

    _update_request_approval_card_failed(req, applicant, reviewer, reason)
    _notify_doc_request_terminal_failed(req, applicant, reviewer, reason)
    logging.getLogger(__name__).warning(
        "业务审批终态失败: request_id=%s reason=%s",
        getattr(req, "id", None),
        reason,
    )
    return {"toast": {"type": "error", "content": reason}}


def _expire_request_approval_if_needed(req_svc, req, applicant, reviewer) -> Optional[dict]:
    from app.services.request_service import REQUEST_APPROVAL_TIMEOUT_REASON

    if not req_svc.expire_request_if_needed(
        req,
        getattr(reviewer, "id", None),
        getattr(reviewer, "name", None),
    ):
        return None
    return {"toast": {"type": "error", "content": REQUEST_APPROVAL_TIMEOUT_REASON}}


def _update_request_approval_card_rejected(req, applicant, reviewer, reason: str) -> None:
    message_id = getattr(req, "feishu_message_id", None)
    if not message_id:
        return
    label = "域名购买申请" if req.type == "domain_register" else "DNS 解析申请"
    body = (
        f"**状态**：已拒绝\n"
        f"**域名**：{req.domain_name}\n"
        f"**申请人**：{getattr(applicant, 'name', req.requester_name)}\n"
        f"**审批人**：{getattr(reviewer, 'name', '未知')}\n"
        f"**处理时间**：{_format_card_time(getattr(req, 'approved_at', None))}\n"
        f"**拒绝理由**：{reason or '未填写'}"
    )
    card = {
        "config": {"wide_screen_mode": True, "update_multi": True},
        "header": {
            "title": {"tag": "plain_text", "content": f"❌ 已拒绝：{label}"},
            "template": "red",
        },
        "elements": [
            {"tag": "div", "text": {"tag": "lark_md", "content": body}},
            {
                "tag": "note",
                "elements": [{"tag": "plain_text", "content": "原审批按钮已移除，重复点击不会再次执行"}],
            },
        ],
    }
    try:
        session = object_session(req)
        service = get_feishu_service_for_user(session, reviewer) if session and reviewer else feishu_service
        result = service.update_card_message(message_id, card)
        if result.get("code") != 0:
            import logging
            logging.getLogger(__name__).warning("更新业务审批拒绝卡片失败: request_id=%s result=%s", req.id, result)
    except Exception:
        import logging
        logging.getLogger(__name__).warning("更新业务审批拒绝卡片异常: request_id=%s", req.id, exc_info=True)


def _update_request_approval_card_failed(req, applicant, reviewer, reason: str) -> None:
    message_id = getattr(req, "feishu_message_id", None)
    if not message_id:
        return
    label = "域名购买申请" if req.type == "domain_register" else "DNS 解析申请"
    body = (
        f"**状态**：已阻止执行\n"
        f"**域名**：{req.domain_name}\n"
        f"**申请人**：{getattr(applicant, 'name', req.requester_name)}\n"
        f"**审批人**：{getattr(reviewer, 'name', '未知')}\n"
        f"**处理时间**：{_format_card_time(getattr(req, 'approved_at', None))}\n"
        f"**失败原因**：{reason}"
    )
    card = {
        "config": {"wide_screen_mode": True, "update_multi": True},
        "header": {
            "title": {"tag": "plain_text", "content": f"⛔ 已阻止：{label}"},
            "template": "red",
        },
        "elements": [
            {"tag": "div", "text": {"tag": "lark_md", "content": body}},
            {
                "tag": "note",
                "elements": [{"tag": "plain_text", "content": "原审批按钮已移除，重复点击不会再次执行。"}],
            },
        ],
    }
    try:
        session = object_session(req)
        service = get_feishu_service_for_user(session, reviewer) if session and reviewer else feishu_service
        result = service.update_card_message(message_id, card)
        if result.get("code") != 0:
            logging.getLogger(__name__).warning(
                "更新业务审批失败卡片失败: request_id=%s result=%s",
                req.id,
                result,
            )
    except Exception:
        logging.getLogger(__name__).warning("更新业务审批失败卡片异常: request_id=%s", req.id, exc_info=True)


def _notify_doc_request_terminal_failed(req, applicant, reviewer, reason: str) -> None:
    label = "域名购买" if req.type == "domain_register" else "DNS 解析"
    content = (
        f"**状态**：已阻止执行\n"
        f"**域名**：{req.domain_name}\n"
        f"**申请人**：{getattr(applicant, 'name', req.requester_name)}\n"
        f"**审批人**：{getattr(reviewer, 'name', '未知')}\n"
        f"**失败原因**：{reason}\n\n"
        "该申请已结束，不会继续购买或执行。"
    )
    targets = []
    if reviewer:
        targets.append(reviewer)
    if applicant and (not reviewer or getattr(applicant, "id", None) != getattr(reviewer, "id", None)):
        targets.append(applicant)
    for user in targets:
        receive_id = getattr(user, "feishu_open_id", None) or getattr(user, "feishu_user_id", None)
        if not receive_id:
            continue
        receive_type = "open_id" if getattr(user, "feishu_open_id", None) else "user_id"
        try:
            _feishu_service_for_user_object(user).send_card_message(receive_id, {
                "config": {"wide_screen_mode": True},
                "header": {
                    "title": {"tag": "plain_text", "content": f"⛔ {label}已阻止执行"},
                    "template": "red",
                },
                "elements": [
                    {"tag": "div", "text": {"tag": "lark_md", "content": content}},
                ],
            }, receive_type)
        except Exception:
            logging.getLogger(__name__).warning(
                "发送业务终态失败通知失败: request_id=%s user_id=%s",
                getattr(req, "id", None),
                getattr(user, "id", None),
                exc_info=True,
            )


def _update_request_approval_card_processing(req, applicant, reviewer) -> None:
    message_id = getattr(req, "feishu_message_id", None)
    if not message_id:
        return
    label = "域名购买申请" if req.type == "domain_register" else "DNS 解析申请"
    body = (
        f"**状态**：已批准，正在执行\n"
        f"**域名**：{req.domain_name}\n"
        f"**申请人**：{getattr(applicant, 'name', req.requester_name)}\n"
        f"**审批人**：{getattr(reviewer, 'name', '未知')}\n"
        f"**处理时间**：{_format_card_time(getattr(req, 'approved_at', None))}"
    )
    card = {
        "config": {"wide_screen_mode": True, "update_multi": True},
        "header": {
            "title": {"tag": "plain_text", "content": f"⏳ 已批准，正在执行：{label}"},
            "template": "orange",
        },
        "elements": [
            {"tag": "div", "text": {"tag": "lark_md", "content": body}},
            {
                "tag": "note",
                "elements": [{"tag": "plain_text", "content": "原审批按钮已移除，最终结果稍后会自动更新到本卡片"}],
            },
        ],
    }
    try:
        session = object_session(req)
        service = get_feishu_service_for_user(session, reviewer) if session and reviewer else feishu_service
        result = service.update_card_message(message_id, card)
        if result.get("code") != 0:
            import logging
            logging.getLogger(__name__).warning("更新业务审批处理中卡片失败: request_id=%s result=%s", req.id, result)
    except Exception:
        import logging
        logging.getLogger(__name__).warning("更新业务审批处理中卡片异常: request_id=%s", req.id, exc_info=True)


async def _handle_dns_card_action(card_action: str, value: dict, operator: dict, form_values: Optional[Dict[str, Any]] = None) -> dict:
    request_id = value.get("request_id")
    if not request_id:
        return {"toast": {"type": "error", "content": "卡片数据异常，缺少 request_id"}}

    _start_async_card_background_task(
        f"feishu-dns-request-{request_id}",
        _process_dns_card_action,
        card_action,
        value,
        operator,
        form_values or {},
    )
    if card_action == "reject_dns_request":
        return {"toast": {"type": "info", "content": "已受理拒绝操作"}}
    return {"toast": {"type": "success", "content": "已受理，正在执行 DNS 配置"}}


async def _process_dns_card_action(card_action: str, value: dict, operator: dict, form_values: Optional[Dict[str, Any]] = None) -> dict:
    """专员点击 DNS 审批卡片后的处理（批准/拒绝）。"""
    import logging
    logger = logging.getLogger(__name__)

    request_id = value.get("request_id")
    if not request_id:
        return {"toast": {"type": "error", "content": "卡片数据异常，缺少 request_id"}}

    operator_open_id = operator.get("open_id", "") or operator.get("user_id", "")

    db = SessionLocal()
    try:
        from app.services.user_service import UserService
        from app.services.request_service import RequestService

        user_svc = UserService(db)
        req_svc  = RequestService(db)

        # 找操作人（open_id / user_id 均可）
        specialist = user_svc.get_user_by_any_feishu_id(operator_open_id, feishu_app_id=operator.get("feishu_app_id"))
        if not specialist or specialist.role not in ("domain_spec", "super_admin"):
            return {"toast": {"type": "error", "content": "只有域名专员可以审批此申请"}}

        request = req_svc.get_request(request_id)
        if not request:
            return {"toast": {"type": "error", "content": "申请不存在或已处理"}}

        # 校验归属：申请人的归属专员必须是当前操作人（超管除外）
        requester = user_svc.get_user(request.requester_id)
        if specialist.role != "super_admin":
            if not requester or requester.assigned_specialist_id != specialist.id:
                return {"toast": {"type": "error", "content": "该申请不属于您负责的业务同事"}}

        expired_result = _expire_request_approval_if_needed(req_svc, request, requester, specialist)
        if expired_result:
            return expired_result

        if card_action == "approve_dns_request":
            request = req_svc.approve_request(request_id, specialist.id, specialist.name) or request
            _update_request_approval_card_processing(request, requester, specialist)
            _execute_request_in_background(request_id, "dns-request")
            return {"toast": {"type": "success", "content": "已批准，正在执行 DNS 配置"}}
        else:
            reason = _as_text((form_values or {}).get("reject_reason")) or "专员拒绝"
            request = req_svc.reject_request(request_id, specialist.id, specialist.name, reason=reason) or request
            requester = user_svc.get_user(request.requester_id)
            _update_request_approval_card_rejected(request, requester, specialist, reason)
            _notify_request_rejected(request, requester, specialist, reason)
            return {"toast": {"type": "info", "content": "已拒绝该申请"}}
    except Exception as e:
        logger.exception("处理 DNS 审批卡片失败")
        return {"toast": {"type": "error", "content": f"处理失败: {str(e)}"}}
    finally:
        db.close()
