"""
申请执行服务
打通「审批通过 → 自动执行（注册/DNS配置）→ 差异化通知」主线。

设计原则：
- 防御式：任何一步出错都不会抛到调用方，统一落到 failed 状态并通知。
- 差异化通知：业务同事只收到简化结果；域名专员/审批人收到完整信息（含失败原因）。
"""
import json
import logging
import socket
import threading
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional

from sqlalchemy.orm import Session

from app.config import Config
from app.core.database import SessionLocal
from app.core.domain_names import normalize_request_domain
from app.models.request import Request
from app.models.domain import Domain
from app.models.user import User
from app.services.domain_service import DomainService
from app.services.audit_service import AuditService
from app.services.backend_dns_profile import resolve_backend_dns_profile
from app.services.feishu_service import FeishuService
from app.services.feishu_app_service import get_feishu_service_for_user, FeishuAppService
from app.adapters.registrar_factory import RegistrarFactory

logger = logging.getLogger(__name__)

TYPE_LABELS = {
    "domain_register": "域名注册",
    "dns_record": "DNS解析",
}
BACKEND_DNS_PROVIDER_KEYS = {"backend_dns", "api_domain"}


class ExecutionService:
    """申请执行与通知服务"""

    def __init__(self, db: Session):
        self.db = db
        self.domain_service = DomainService(db)
        self.audit_service = AuditService(db)

    # ==================== 对外主入口 ====================

    def execute_and_notify(self, request: Request) -> Dict[str, Any]:
        """
        执行已审批通过的申请，并发送差异化通知。
        返回执行结果字典。
        """
        try:
            if request.type == "dns_record":
                result = self._execute_dns(request)
            elif request.type == "domain_register":
                result = self._execute_register(request)
            else:
                result = {"success": False, "error": f"未知的申请类型: {request.type}"}
        except Exception as e:  # 兜底，绝不让执行异常冒泡到审批接口
            logger.exception("执行申请异常")
            result = {"success": False, "error": f"执行异常: {str(e)}"}

        # 更新申请状态
        success = bool(result.get("success"))
        error_message = None if success else self._summarize_failure(result)
        if error_message and not result.get("error"):
            result["error"] = error_message
        is_async_register = (
            request.type == "domain_register"
            and success
            and bool(result.get("registration_pending"))
        )
        request.status = "approved" if is_async_register else ("completed" if success else "failed")
        request.execution_result = result
        request.error_message = error_message
        try:
            self.db.commit()
            self.db.refresh(request)
        except Exception:
            self.db.rollback()
            logger.exception("更新申请执行结果失败")

        # 审计 + 通知（均不影响主流程）
        self._safe_audit(request, result)
        self._notify(request, result)
        if is_async_register:
            self._start_registration_finalizer(request.id, result)
        elif request.type == "domain_register" and success:
            self._maybe_create_backend_dns_request_after_registration(request, result)
        return result

    # ==================== DNS 解析执行 ====================

    def _execute_dns(self, request: Request) -> Dict[str, Any]:
        # 兼容已保存的 www 主域名；查询 Zone、记录拼接和结果回写使用同一个名称。
        request.domain_name = normalize_request_domain(request.domain_name)
        account = (
            self.domain_service.get_dns_account_decrypted(request.selected_dns_account_id)
            if request.selected_dns_account_id else None
        )
        provider_code = request.selected_dns_provider_code or (account.provider_code if account else None)
        if not account or not provider_code:
            return {"success": False, "error": "未配置DNS解析账号或解析商", "records": []}

        try:
            adapter = RegistrarFactory.create_dns_provider(
                provider_code, account.api_key, account.api_secret
            )
        except Exception as e:
            return {"success": False, "error": f"创建解析适配器失败: {str(e)}", "records": []}

        records = self._normalize_records(request.request_data)
        if not records:
            return {"success": False, "error": "申请数据中未找到有效的解析记录", "records": []}

        # 一次性拉取该域名现有记录，用于幂等判断
        try:
            existing_records = adapter.get_records(request.domain_name)
        except Exception:
            existing_records = []

        def _find_existing(host: str, rtype: str):
            for er in existing_records:
                er_host = str(er.get("host") or er.get("name") or er.get("hostname") or "").lower().rstrip(".")
                er_type = str(er.get("type") or er.get("record_type") or "").upper()
                if er_host == host.lower() and er_type == rtype.upper():
                    return er
            return None

        results: List[Dict[str, Any]] = []
        supported_types = {"A", "AAAA", "CNAME", "MX", "TXT", "NS", "SRV"}
        redirect_types = {"REDIRECT_301": 301, "REDIRECT_302": 302}
        for rec in records:
            rtype = str(rec.get("record_type") or rec.get("type") or "").upper()
            host  = str(rec.get("host") or rec.get("name") or rec.get("hostname") or "@")
            value = str(rec.get("value") or rec.get("content") or rec.get("target") or "")
            ttl      = self._to_int(rec.get("ttl"), 300)
            priority = self._to_int(rec.get("priority"), None)

            label = {"domain": request.domain_name, "type": rtype, "host": host, "value": value}

            if not rtype or not value:
                results.append({"record": label, "status": "failed", "message": "记录类型或记录值缺失"})
                continue
            if rtype in redirect_types:
                if provider_code != "cloudflare" or not hasattr(adapter, "create_redirect_rule"):
                    results.append({"record": label, "status": "failed", "message": f"{provider_code} 暂不支持自动创建重定向规则"})
                    continue
                try:
                    r = adapter.create_redirect_rule(
                        request.domain_name,
                        host,
                        value,
                        status_code=redirect_types[rtype],
                    )
                except Exception as e:
                    r = {"success": False, "message": f"创建重定向规则异常: {str(e)}"}
                results.append({
                    "record": label,
                    "operation": "redirect_rule",
                    "status": "success" if r.get("success") else "failed",
                    "message": r.get("message", ""),
                    "record_id": r.get("record_id"),
                })
                continue
            if rtype not in supported_types:
                results.append({"record": label, "status": "failed", "message": f"暂不支持的 DNS 记录类型: {rtype}"})
                continue

            existing = _find_existing(host, rtype)

            if existing:
                ex_value = str(existing.get("value") or existing.get("content") or existing.get("target") or "")
                if ex_value == value:
                    results.append({"record": label, "status": "skipped", "message": "记录已存在且值一致，跳过"})
                    continue
                # 值不同 → 修改
                record_id = str(existing.get("record_id") or existing.get("id") or "")
                try:
                    r = adapter.update_record(request.domain_name, record_id, rtype, host, value, ttl, priority)
                except Exception as e:
                    r = {"success": False, "message": f"修改记录异常: {str(e)}"}
                results.append({
                    "record": label, "operation": "update",
                    "status": "success" if r.get("success") else "failed",
                    "message": r.get("message", ""),
                })
            else:
                # 不存在 → 新增
                try:
                    r = adapter.create_record(request.domain_name, rtype, host, value, ttl, priority)
                except Exception as e:
                    r = {"success": False, "message": f"新增记录异常: {str(e)}"}
                results.append({
                    "record": label, "operation": "create",
                    "status": "success" if r.get("success") else "failed",
                    "message": r.get("message", ""),
                    "record_id": r.get("record_id"),
                })

        ok = sum(1 for x in results if x["status"] in ("success", "skipped"))
        total = len(results)
        success = ok == total and total > 0
        site_deployment = None
        if self._is_backend_dns_request(request):
            site_deployment = self._maybe_deploy_site_after_backend_dns(request, results)
        if success:
            self._upsert_domain_dns_mapping(request, account, provider_code)
        failure_message = None if success else self._summarize_failure({"records": results})
        response = {
            "success": success,
            "total": total,
            "success_count": ok,
            "failed_count": total - ok,
            "records": results,
            "dns_account_name": account.name,
            "provider_code": provider_code,
            **({"error": failure_message} if failure_message else {}),
        }
        if site_deployment is not None:
            response["site_deployment"] = site_deployment
        return response

    def _upsert_domain_dns_mapping(self, request: Request, account, provider_code: str) -> None:
        """DNS 执行成功后回填本地域名 → DNS账号映射，供后台审批自动匹配。"""
        try:
            from app.models.domain import Domain

            domain = self.db.query(Domain).filter(Domain.name == request.domain_name).first()
            if not domain:
                domain = Domain(
                    name=request.domain_name,
                    status="active",
                    owner_id=getattr(account, "owner_id", None) or request.requester_id,
                )
                self.db.add(domain)
            domain.dns_provider_code = provider_code
            domain.dns_account_id = account.id
            if not domain.owner_id:
                domain.owner_id = getattr(account, "owner_id", None) or request.requester_id
            self.db.commit()
        except Exception:
            import logging
            self.db.rollback()
            logging.getLogger(__name__).warning("回填域名 DNS 账号映射失败: %s", request.domain_name)

    # ==================== 域名注册执行 ====================

    def _execute_register(self, request: Request) -> Dict[str, Any]:
        account = (
            self.domain_service.get_reg_account_decrypted(request.selected_reg_account_id)
            if request.selected_reg_account_id else None
        )
        registrar_code = request.selected_registrar_code or (account.registrar_code if account else None)
        if not account or not registrar_code:
            return {"success": False, "error": "未配置注册账号或注册商"}

        try:
            adapter = RegistrarFactory.create_registrar(
                registrar_code,
                account.api_key,
                account.api_secret,
                account_id=account.api_secret if registrar_code == "cloudflare" else None,
            )
        except Exception as e:
            return {"success": False, "error": f"创建注册适配器失败: {str(e)}"}

        domain = request.domain_name

        # 1. 注册前再次校验可用性
        avail = {}
        try:
            avail = adapter.check_domain_availability(domain) or {}
        except Exception as e:
            logger.warning("注册前可用性检查异常: %s", e)
        if not avail.get("check_successful"):
            return {
                "success": False,
                "error": f"注册前可用性检查失败: {avail.get('message') or '检查失败'}",
                "reg_account_name": account.name,
            }
        if avail.get("check_successful") and avail.get("available") is False:
            reason = avail.get("message") or "不可注册"
            return {
                "success": False,
                "error": f"域名当前不可注册: {reason}",
                "price": avail.get("price"),
                "currency": avail.get("currency"),
                "reg_account_name": account.name,
            }

        # 2. 执行注册
        registrant = {}
        register_years = 1
        if isinstance(request.request_data, dict):
            registrant = request.request_data.get("registrant") or request.request_data.get("registrant_info") or {}
            try:
                register_years = int(request.request_data.get("register_years") or 1)
            except (TypeError, ValueError):
                register_years = 1
        try:
            reg = adapter.register_domain(domain, registrant, nameservers=None, years=register_years)
        except Exception as e:
            return {"success": False, "error": f"调用注册API异常: {str(e)}"}

        if not reg.get("success"):
            return {
                "success": False,
                "error": reg.get("message", "注册失败"),
                "price": avail.get("price"),
                "currency": avail.get("currency"),
                "reg_account_name": account.name,
            }

        # 3. 落库域名记录（失败不影响注册成功结论）
        try:
            self._create_domain_record(request, account, reg)
        except Exception:
            logger.exception("注册成功但写入域名表失败")

        return {
            "success": True,
            "domain": domain,
            "order_id": reg.get("order_id"),
            "registration_date": reg.get("registration_date"),
            "expiration_date": reg.get("expiration_date"),
            "registration_pending": bool(reg.get("registration_pending")),
            "registration_unknown": bool(reg.get("registration_unknown")),
            "message": reg.get("message"),
            "workflow_state": reg.get("workflow_state"),
            "price": avail.get("price"),
            "currency": avail.get("currency"),
            "registrar_code": registrar_code,
            "reg_account_name": account.name,
        }

    def _create_domain_record(self, request: Request, account, reg: Dict[str, Any]) -> None:
        existing = self.db.query(Domain).filter(Domain.name == request.domain_name).first()
        domain_status = "pending" if reg.get("registration_pending") else "active"
        if existing:
            existing.registrar_code = account.registrar_code
            existing.reg_account_id = account.id
            existing.status = domain_status
            existing.registration_date = self._parse_date(reg.get("registration_date")) or existing.registration_date
            existing.expiration_date = self._parse_date(reg.get("expiration_date")) or existing.expiration_date
            existing.owner_id = account.owner_id or existing.owner_id
        else:
            self.db.add(Domain(
                name=request.domain_name,
                registrar_code=account.registrar_code,
                reg_account_id=account.id,
                dns_provider_code=request.selected_dns_provider_code,
                dns_account_id=request.selected_dns_account_id,
                status=domain_status,
                registration_date=self._parse_date(reg.get("registration_date")),
                expiration_date=self._parse_date(reg.get("expiration_date")),
                owner_id=account.owner_id,
            ))
        self.db.commit()

    def _start_registration_finalizer(self, request_id: str, initial_result: Dict[str, Any]) -> None:
        """后台轮询注册最终结果，避免飞书卡片交互或审批执行线程长时间等待。"""
        worker = threading.Thread(
            target=self._finalize_registration_async,
            args=(request_id, dict(initial_result or {})),
            daemon=True,
        )
        worker.start()

    @classmethod
    def _finalize_registration_async(cls, request_id: str, initial_result: Dict[str, Any]) -> None:
        db = SessionLocal()
        service = cls(db)
        try:
            request = db.query(Request).filter(Request.id == request_id).first()
            if not request or request.type != "domain_register":
                return
            if request.status not in ("approved", "completed"):
                return

            account = (
                service.domain_service.get_reg_account_decrypted(request.selected_reg_account_id)
                if request.selected_reg_account_id else None
            )
            registrar_code = request.selected_registrar_code or (account.registrar_code if account else None)
            if not account or not registrar_code:
                final_result = {
                    **initial_result,
                    "success": False,
                    "registration_pending": False,
                    "error": "未配置注册账号或注册商，无法查询最终注册结果",
                }
            else:
                try:
                    adapter = RegistrarFactory.create_registrar(
                        registrar_code,
                        account.api_key,
                        account.api_secret,
                        account_id=account.api_secret if registrar_code == "cloudflare" else None,
                    )
                    if hasattr(adapter, "wait_for_registration_result"):
                        final_reg = adapter.wait_for_registration_result(
                            request.domain_name,
                            initial_result,
                            timeout=600,
                        )
                    else:
                        final_reg = {"success": False, "message": f"{registrar_code} 不支持异步注册结果查询"}
                except Exception as e:
                    final_reg = {"success": False, "message": f"查询最终注册结果异常: {str(e)}"}

                final_result = service._merge_register_final_result(request, account, registrar_code, initial_result, final_reg)

            final_success = bool(final_result.get("success")) and not final_result.get("registration_pending")
            if final_success:
                request.status = "completed"
                request.error_message = None
            elif final_result.get("registration_pending"):
                request.status = "approved"
                request.error_message = None
            else:
                request.status = "failed"
                request.error_message = service._summarize_failure(final_result)
                if request.error_message and not final_result.get("error"):
                    final_result["error"] = request.error_message

            request.execution_result = final_result
            db.commit()
            db.refresh(request)
            service._safe_audit(request, final_result)
            service._notify(request, final_result)
            if final_success:
                service._maybe_create_backend_dns_request_after_registration(request, final_result)
        except Exception:
            db.rollback()
            logger.exception("后台查询域名注册最终结果失败: %s", request_id)
        finally:
            db.close()

    def _merge_register_final_result(
        self,
        request: Request,
        account,
        registrar_code: str,
        initial_result: Dict[str, Any],
        final_reg: Dict[str, Any],
    ) -> Dict[str, Any]:
        final_result = {
            **(initial_result or {}),
            "success": bool(final_reg.get("success")),
            "domain": request.domain_name,
            "order_id": final_reg.get("order_id") or (initial_result or {}).get("order_id"),
            "registration_date": final_reg.get("registration_date") or (initial_result or {}).get("registration_date"),
            "expiration_date": final_reg.get("expiration_date") or (initial_result or {}).get("expiration_date"),
            "registration_pending": bool(final_reg.get("registration_pending")),
            "registration_unknown": bool(final_reg.get("registration_unknown")),
            "message": final_reg.get("message") or (initial_result or {}).get("message"),
            "workflow_state": final_reg.get("workflow_state") or (initial_result or {}).get("workflow_state"),
            "registrar_code": registrar_code,
            "reg_account_name": account.name if account else (initial_result or {}).get("reg_account_name"),
        }
        if not final_result["success"]:
            final_result["error"] = final_reg.get("message") or final_reg.get("error") or "注册失败"

        if final_result["success"] and not final_result["registration_pending"]:
            try:
                self._create_domain_record(request, account, final_result)
            except Exception:
                logger.exception("注册最终成功但写入域名表失败")

        return final_result

    # ==================== 注册成功后的后端解析申请 ====================

    @staticmethod
    def _build_auto_backend_dns_request_data(request: Request, target: Optional[str] = None) -> Dict[str, Any]:
        original_data = request.request_data or {}
        profile = resolve_backend_dns_profile(getattr(request, "requester", None))
        target_value = target or profile.target
        return {
            "action": "backend_dns",
            "action_label": "后端接口服务域名解析",
            "doc_url": original_data.get("doc_url"),
            "doc_token": original_data.get("doc_token"),
            "doc_title": original_data.get("doc_title") or request.domain_name,
            "doc_format": original_data.get("doc_format") or "standard_v1",
            "domain": request.domain_name,
            "dns_provider": "backend_dns",
            "backend_dns_profile": profile.name,
            "auto_created": True,
            "auto_created_reason": "domain_register_completed",
            "source_request_id": request.id,
            "records": [
                {
                    "hostname": profile.hostname,
                    "type": "A",
                    "target": target_value,
                    "provider_section": "backend",
                    "ttl": 300,
                }
            ],
        }

    @staticmethod
    def _is_backend_dns_request(request: Request) -> bool:
        data = request.request_data or {}
        if str(data.get("action") or "").strip() in BACKEND_DNS_PROVIDER_KEYS:
            return True
        if str(data.get("dns_provider") or "").strip() in BACKEND_DNS_PROVIDER_KEYS:
            return True
        for record in data.get("records") or []:
            if record.get("provider_section") == "backend":
                return True
        return False

    @staticmethod
    def _execution_record_matches(source_record: Dict[str, Any], result_item: Dict[str, Any]) -> bool:
        rec = result_item.get("record") or {}
        source_host = str(source_record.get("hostname") or source_record.get("host") or source_record.get("name") or "").strip().lower().rstrip(".")
        source_type = str(source_record.get("type") or source_record.get("record_type") or "").strip().upper()
        source_target = str(source_record.get("target") or source_record.get("value") or source_record.get("content") or "").strip()
        result_host = str(rec.get("host") or rec.get("hostname") or rec.get("name") or "").strip().lower().rstrip(".")
        result_type = str(rec.get("type") or rec.get("record_type") or "").strip().upper()
        result_target = str(rec.get("value") or rec.get("target") or rec.get("content") or "").strip()
        return source_host == result_host and source_type == result_type and source_target == result_target

    @classmethod
    def _backend_dns_record_executed(cls, record: Dict[str, Any], execution_results: Optional[List[Dict[str, Any]]]) -> bool:
        if execution_results is None:
            return True
        for item in execution_results:
            if not cls._execution_record_matches(record, item):
                continue
            return item.get("status") in ("success", "skipped")
        return False

    @classmethod
    def _backend_dns_deploy_record(
        cls,
        request: Request,
        execution_results: Optional[List[Dict[str, Any]]] = None,
    ) -> Optional[Dict[str, str]]:
        data = request.request_data or {}
        is_backend_provider = (
            str(data.get("action") or "").strip() in BACKEND_DNS_PROVIDER_KEYS
            or str(data.get("dns_provider") or "").strip() in BACKEND_DNS_PROVIDER_KEYS
        )
        for record in data.get("records") or []:
            if record.get("provider_section") != "backend" and not is_backend_provider:
                continue
            rtype = str(record.get("type") or record.get("record_type") or "").strip().upper()
            if rtype != "A":
                continue
            if not cls._backend_dns_record_executed(record, execution_results):
                continue
            hostname = str(record.get("hostname") or record.get("host") or record.get("name") or "").strip().lower().rstrip(".")
            target = str(record.get("target") or record.get("value") or record.get("content") or "").strip()
            if not hostname or not target:
                continue
            if hostname == "@":
                service_domain = request.domain_name
            elif hostname.endswith(f".{request.domain_name}"):
                service_domain = hostname
            else:
                service_domain = f"{hostname}.{request.domain_name}"
            return {
                "service_domain": service_domain,
                "hostname": hostname,
                "target": target,
            }
        if (
            str(data.get("action") or "").strip() in BACKEND_DNS_PROVIDER_KEYS
            or str(data.get("dns_provider") or "").strip() in BACKEND_DNS_PROVIDER_KEYS
        ):
            if execution_results is not None:
                return None
            profile = resolve_backend_dns_profile(getattr(request, "requester", None))
            return {
                "service_domain": f"{profile.hostname}.{request.domain_name}",
                "hostname": profile.hostname,
                "target": profile.target,
            }
        return None

    @staticmethod
    def _resolve_ipv4_records(domain: str) -> List[str]:
        records = socket.getaddrinfo(domain, 80, family=socket.AF_INET, type=socket.SOCK_STREAM)
        return sorted({item[4][0] for item in records if item and item[4]})

    def _wait_for_backend_dns_resolution(self, service_domain: str, target: str) -> Dict[str, Any]:
        timeout_seconds = max(0, int(Config.SITE_DEPLOY_DNS_CHECK_TIMEOUT_SECONDS))
        interval_seconds = max(1.0, float(Config.SITE_DEPLOY_DNS_CHECK_INTERVAL_SECONDS))
        deadline = time.monotonic() + timeout_seconds
        last_records: List[str] = []
        last_error = ""

        while True:
            try:
                last_records = self._resolve_ipv4_records(service_domain)
                last_error = ""
                if target in last_records:
                    return {
                        "success": True,
                        "service_domain": service_domain,
                        "expected_target": target,
                        "resolved_records": last_records,
                    }
            except Exception as exc:
                last_records = []
                last_error = str(exc)

            if time.monotonic() >= deadline:
                return {
                    "success": False,
                    "service_domain": service_domain,
                    "expected_target": target,
                    "resolved_records": last_records,
                    "error": last_error or f"DNS did not resolve to {target} within {timeout_seconds} seconds",
                    "timeout_seconds": timeout_seconds,
                }
            time.sleep(interval_seconds)

    def _maybe_deploy_site_after_backend_dns(self, request: Request, records: List[Dict[str, Any]]) -> Dict[str, Any]:
        if not self._is_backend_dns_request(request):
            return {"triggered": False, "reason": "not a backend DNS request"}
        record = self._backend_dns_deploy_record(request, records)
        if not record:
            return {"triggered": False, "reason": "backend DNS record not found or not executed successfully"}

        service_domain = record["service_domain"]
        target = record["target"]
        dns_check = self._wait_for_backend_dns_resolution(service_domain, target)
        if not dns_check.get("success"):
            return {
                "triggered": False,
                "reason": "DNS resolution check failed",
                "dns_check": dns_check,
            }

        try:
            from app.services.site_deployment_service import SiteDeploymentService

            deployment = SiteDeploymentService().deploy_and_notify(
                domain=service_domain,
                doc_url=(request.request_data or {}).get("doc_url"),
                operator_name=request.requester_name or "system",
                applicant=getattr(request, "requester", None),
                feishu_service=(
                    get_feishu_service_for_user(self.db, request.requester)
                    if getattr(request, "requester", None)
                    else None
                ),
            )
            return {
                "triggered": True,
                "success": bool(deployment.get("success")),
                "dns_check": dns_check,
                "result": deployment,
            }
        except Exception as exc:
            logger.exception("后端接口服务域名解析成功后自动部署站点失败: request_id=%s", request.id)
            return {
                "triggered": True,
                "success": False,
                "dns_check": dns_check,
                "error": str(exc),
            }

    def _has_active_backend_dns_request(self, domain_name: str) -> bool:
        candidates = self.db.query(Request).filter(
            Request.type == "dns_record",
            Request.domain_name == domain_name,
            Request.status.in_(["pending", "approved", "completed"]),
        ).all()
        return any(self._is_backend_dns_request(item) for item in candidates)

    def _maybe_create_backend_dns_request_after_registration(self, request: Request, result: Dict[str, Any]) -> None:
        if (
            request.type != "domain_register"
            or not result.get("success")
            or result.get("registration_pending")
            or not request.domain_name
        ):
            return
        if self._has_active_backend_dns_request(request.domain_name):
            return

        requester = request.requester
        reviewer = request.approver
        if not requester or not reviewer or reviewer.role not in ("domain_spec", "super_admin"):
            logger.warning(
                "注册成功后自动发起后端解析申请失败：缺少申请人或有效域名专员 request_id=%s domain=%s",
                request.id,
                request.domain_name,
            )
            return

        try:
            from app.api.v1.feishu import (
                _get_reviewable_dns_accounts,
                _pick_default_dns_account,
                _send_doc_request_approval_card,
            )
            from app.schemas.request import RequestCreate
            from app.services.request_service import RequestService

            accounts = _get_reviewable_dns_accounts(self.db, reviewer)
            request_data = self._build_auto_backend_dns_request_data(request)
            default_account = (
                _pick_default_dns_account(self.db, reviewer, request.domain_name, accounts)
                if accounts else None
            )
            if default_account:
                request_data["default_dns_account_id"] = default_account.id
                request_data["default_dns_provider_code"] = default_account.provider_code

            dns_request = RequestService(self.db).create_request(
                data=RequestCreate(
                    type="dns_record",
                    domain_name=request.domain_name,
                    request_data=request_data,
                    source="auto_backend_dns",
                ),
                requester_id=requester.id,
                requester_name=requester.name,
            )
            if not accounts:
                logger.warning(
                    "注册成功后已创建后端解析申请，但域名专员无可用 DNS 账号，未发送飞书审批卡 reviewer_id=%s domain=%s dns_request_id=%s",
                    reviewer.id,
                    request.domain_name,
                    dns_request.id,
                )
                return
            _send_doc_request_approval_card(dns_request, requester, reviewer, accounts, self.db)
        except Exception:
            logger.exception(
                "注册成功后自动发起后端解析申请异常: source_request_id=%s domain=%s",
                request.id,
                request.domain_name,
            )

    # ==================== 差异化通知 ====================

    def _notify(self, request: Request, result: Dict[str, Any]) -> None:
        type_label = TYPE_LABELS.get(request.type, request.type)
        success = bool(result.get("success"))
        requester = request.requester
        approver = request.approver
        processed_time = self._format_notify_time(getattr(request, "approved_at", None))

        self._update_original_request_card(request, result, type_label, success)

        # 业务同事：简化通知（不含技术细节）
        if requester:
            if success:
                is_register_pending = request.type == "domain_register" and result.get("registration_pending")
                title = (
                    f"⏳ 您的{type_label}申请已提交"
                    if is_register_pending else
                    f"✅ 您的{type_label}申请已完成"
                )
                color = "orange" if is_register_pending else "green"
                body = (
                    f"**域名**：{request.domain_name}\n"
                    f"**处理时间**：{processed_time}"
                )
                if is_register_pending and result.get("message"):
                    body += f"\n**状态**：{result['message']}"
            else:
                failure_reason = self._summarize_failure(result)
                title = f"❌ 您的{type_label}申请未能完成"
                color = "red"
                body = (
                    f"**域名**：{request.domain_name}\n"
                    f"**处理时间**：{processed_time}\n"
                    f"**失败原因**：{failure_reason}\n"
                    "请联系域名专员了解详情并重新提交。"
                )
            self._send_card(requester, title, color, body)

        # 域名专员/审批人：完整信息（含失败原因）
        if approver and (not requester or approver.id != requester.id):
            title, color, detail = self._build_specialist_card(request, result, type_label, success)
            self._send_card(approver, title, color, detail)

    def _build_specialist_card(self, request: Request, result: Dict[str, Any],
                               type_label: str, success: bool) -> tuple[str, str, str]:
        # DNS 可能部分成功，单独标注
        if request.type != "domain_register":
            total = result.get("total")
            sc = result.get("success_count", 0)
            is_partial = total is not None and sc is not None and 0 < sc < total
        else:
            is_partial = False
        if is_partial:
            icon, label, color = "⚠️", "部分成功", "orange"
        elif request.type == "domain_register" and success and result.get("registration_pending"):
            icon, label, color = "⏳", "已提交", "orange"
        elif success:
            icon, label, color = "✅", "成功", "green"
        else:
            icon, label, color = "❌", "失败", "red"
        head = f"{icon} {type_label}{label}"
        lines = [f"**域名**：{request.domain_name}",
                 f"**申请人**：{request.requester_name}",
                 f"**处理时间**：{self._format_notify_time(getattr(request, 'approved_at', None))}"]

        if request.type == "domain_register":
            if result.get("reg_account_name"):
                lines.append(f"**注册账号**：{result['reg_account_name']}")
            if result.get("price") is not None:
                lines.append(f"**价格**：{result.get('price')} {result.get('currency', '')}".strip())
            if success:
                if result.get("message"):
                    lines.append(f"**状态**：{result['message']}")
                if result.get("workflow_state"):
                    lines.append(f"**工作流状态**：{result['workflow_state']}")
                if result.get("expiration_date"):
                    lines.append(f"**到期时间**：{result['expiration_date']}")
                if result.get("order_id"):
                    lines.append(f"**订单号**：{result['order_id']}")
            else:
                lines.append(f"**失败原因**：{self._summarize_failure(result)}")
        else:  # dns_record
            if result.get("dns_account_name"):
                lines.append(f"**解析账号**：{result['dns_account_name']}")
            total = result.get("total")
            if total is not None:
                lines.append(f"**记录数**：成功 {result.get('success_count', 0)} / 共 {total}")
            for item in (result.get("records") or []):
                rec = item.get("record", {})
                flag = "✓" if item.get("status") in ("success", "skipped") else "✗"
                line = f"  {flag} {rec.get('type','')} {rec.get('host','')} → {rec.get('value','')}"
                if item.get("status") != "success" and item.get("message"):
                    line += f"（{item['message']}）"
                lines.append(line)
            site_deployment = result.get("site_deployment")
            if site_deployment:
                dns_check = site_deployment.get("dns_check") or {}
                service_domain = dns_check.get("service_domain") or (
                    (site_deployment.get("result") or {}).get("service_domain")
                )
                if site_deployment.get("triggered") and site_deployment.get("success"):
                    deploy_status = "已完成"
                elif site_deployment.get("triggered"):
                    deploy_status = f"失败：{site_deployment.get('error') or '部署接口返回失败'}"
                else:
                    deploy_status = f"未触发：{site_deployment.get('reason') or 'DNS 检查未通过'}"
                lines.append(f"**站点部署**：{deploy_status}")
                if service_domain:
                    lines.append(f"**站点域名**：{service_domain}")
            if not success and result.get("error"):
                lines.append(f"**失败原因**：{result['error']}")

        return head, color, "\n".join(lines)

    def _send_card(self, user, title: str, color: str, content: str) -> None:
        receive_id = None
        receive_type = "open_id"
        if getattr(user, "feishu_open_id", None):
            receive_id, receive_type = user.feishu_open_id, "open_id"
        elif getattr(user, "feishu_user_id", None):
            receive_id, receive_type = user.feishu_user_id, "user_id"
        if not receive_id:
            logger.info("用户 %s 无飞书ID，跳过通知", getattr(user, "name", "?"))
            return
        card = {
            "config": {"wide_screen_mode": True},
            "header": {
                "title": {"tag": "plain_text", "content": title},
                "template": color,
            },
            "elements": [
                {"tag": "div", "text": {"tag": "lark_md", "content": content}},
            ],
        }
        try:
            get_feishu_service_for_user(self.db, user).send_card_message(receive_id, card, receive_type)
        except Exception:
            logger.exception("发送飞书卡片通知失败")

    def _update_original_request_card(
        self,
        request: Request,
        result: Dict[str, Any],
        type_label: str,
        success: bool,
    ) -> None:
        message_id = getattr(request, "feishu_message_id", None)
        if not message_id:
            return

        title, color, detail = self._build_specialist_card(request, result, type_label, success)
        status = self._request_card_status(request, result, success)
        content = f"**状态**：{status}\n{detail}"
        card = {
            "config": {"wide_screen_mode": True, "update_multi": True},
            "header": {
                "title": {"tag": "plain_text", "content": title},
                "template": color,
            },
            "elements": [
                {"tag": "div", "text": {"tag": "lark_md", "content": content}},
                {
                    "tag": "note",
                    "elements": [{"tag": "plain_text", "content": "原审批按钮已移除，重复点击不会再次执行"}],
                },
            ],
        }
        try:
            reviewer = self.db.query(User).filter(User.id == request.approver_id).first() if getattr(request, "approver_id", None) else None
            app_id = getattr(reviewer, "feishu_app_id", None)
            update_result = FeishuAppService(self.db).get_service(app_id=app_id).update_card_message(message_id, card)
            if update_result.get("code") != 0:
                logger.warning(
                    "更新原业务审批卡片失败: request_id=%s result=%s",
                    request.id,
                    update_result,
                )
        except Exception:
            logger.warning("更新原业务审批卡片异常: request_id=%s", request.id, exc_info=True)

    @staticmethod
    def _request_card_status(request: Request, result: Dict[str, Any], success: bool) -> str:
        if request.type == "domain_register" and success and result.get("registration_pending"):
            return "已提交，待确认"
        if success:
            total = result.get("total")
            success_count = result.get("success_count", 0)
            if total is not None and 0 < success_count < total:
                return "部分成功"
            return "已完成"
        return "执行失败"

    def _send(self, user, content: str) -> None:
        """向用户发送飞书文本消息，失败不影响主流程"""
        receive_id = None
        receive_type = "open_id"
        if getattr(user, "feishu_open_id", None):
            receive_id, receive_type = user.feishu_open_id, "open_id"
        elif getattr(user, "feishu_user_id", None):
            receive_id, receive_type = user.feishu_user_id, "user_id"
        if not receive_id:
            logger.info("用户 %s 无飞书ID，跳过通知", getattr(user, "name", "?"))
            return
        try:
            get_feishu_service_for_user(self.db, user).send_text_message(receive_id, content, receive_type)
        except Exception:
            logger.exception("发送飞书通知失败")

    @staticmethod
    def _format_notify_time(value) -> str:
        if not value:
            value = datetime.now(timezone.utc)
        try:
            if value.tzinfo is None:
                value = value.replace(tzinfo=timezone.utc)
            value = value.astimezone(timezone(timedelta(hours=8)))
            return value.strftime("%Y-%m-%d %H:%M:%S")
        except Exception:
            return str(value)

    # ==================== 工具方法 ====================

    def _safe_audit(self, request: Request, result: Dict[str, Any]) -> None:
        try:
            self.audit_service.log(
                action=f"execute_{request.type}",
                resource_type="request",
                resource_id=request.id,
                resource_name=request.domain_name,
                user_id=request.approver_id,
                user_name=request.approver_name,
                after_state=result if isinstance(result, dict) else None,
                status="success" if result.get("success") else "failed",
                error_message=None if result.get("success") else self._summarize_failure(result),
            )
        except Exception:
            logger.exception("写入执行审计日志失败")

    @staticmethod
    def _summarize_failure(result: Dict[str, Any]) -> str:
        """从执行结果中提取适合列表/详情页展示的失败摘要。"""
        if result.get("error"):
            return str(result["error"])
        if result.get("message"):
            return str(result["message"])

        failed_records = []
        for item in result.get("records") or []:
            if item.get("status") not in ("failed", "error"):
                continue
            rec = item.get("record") or {}
            record_type = rec.get("type") or rec.get("record_type") or ""
            host = rec.get("host") or rec.get("name") or rec.get("hostname") or "@"
            message = item.get("message") or "执行失败"
            failed_records.append(f"{record_type} {host}: {message}".strip())

        if failed_records:
            summary = "；".join(failed_records[:3])
            if len(failed_records) > 3:
                summary += f"；另有 {len(failed_records) - 3} 条失败"
            return summary

        return "执行失败"

    @staticmethod
    def _normalize_records(request_data: Any) -> List[Dict[str, Any]]:
        """从松散的 request_data 中提取解析记录列表"""
        data = request_data
        if isinstance(data, str):
            try:
                data = json.loads(data)
            except Exception:
                return []
        if isinstance(data, list):
            return [r for r in data if isinstance(r, dict)]
        if isinstance(data, dict):
            for key in ("records", "dns_records", "items"):
                if isinstance(data.get(key), list):
                    return [r for r in data[key] if isinstance(r, dict)]
            # 单条记录形式
            if data.get("record_type") or data.get("type"):
                return [data]
        return []

    @staticmethod
    def _to_int(value: Any, default: Optional[int]) -> Optional[int]:
        try:
            if value is None or value == "":
                return default
            return int(value)
        except (ValueError, TypeError):
            return default

    @staticmethod
    def _parse_date(value: Any) -> Optional[datetime]:
        if not value or not isinstance(value, str):
            return None
        for fmt in (None, "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d", "%Y-%m-%dT%H:%M:%SZ"):
            try:
                if fmt is None:
                    return datetime.fromisoformat(value.replace("Z", "+00:00"))
                return datetime.strptime(value, fmt)
            except (ValueError, TypeError):
                continue
        return None
