"""通过第四列 getcode 链接轮询邮箱验证码，供 oauth_client 的 mail_client 调用。"""

from __future__ import annotations

import json
import re
import time
from typing import Any

import requests

from vendor.lib.http_client import USER_AGENT, normalize_proxy_url

CODE_RE = re.compile(r"(?<!\d)(\d{6})(?!\d)")
PRIORITY_KEYS = {
    "code",
    "otp",
    "otp_code",
    "email_code",
    "verify_code",
    "verification_code",
    "vcode",
    "auth_code",
    "captcha",
    "verificationcode",
    "emailcode",
}
SKIP_KEYS = {
    "id",
    "uid",
    "user_id",
    "msg_id",
    "message_id",
    "timestamp",
    "time",
    "date",
    "created_at",
    "updated_at",
    "phone",
    "mobile",
}


def _code_from_value(value: Any) -> str:
    if isinstance(value, bool):
        return ""
    if isinstance(value, int):
        text = str(value)
    elif isinstance(value, str):
        text = value.strip()
    else:
        return ""
    return text if CODE_RE.fullmatch(text) else ""


def _collect(value: Any, *, priority: bool, out: list[str], depth: int = 0) -> None:
    if depth > 8 or len(out) > 50:
        return
    if isinstance(value, dict):
        if priority:
            for key, item in value.items():
                if str(key).lower() in PRIORITY_KEYS:
                    code = _code_from_value(item)
                    if code:
                        out.append(code)
        for key, item in value.items():
            lower = str(key).lower()
            if lower in PRIORITY_KEYS or lower in SKIP_KEYS:
                continue
            _collect(item, priority=priority, out=out, depth=depth + 1)
        return
    if isinstance(value, list):
        for item in value:
            _collect(item, priority=priority, out=out, depth=depth + 1)
        return
    if isinstance(value, str):
        if priority:
            code = _code_from_value(value)
            if code:
                out.append(code)
            return
        for match in CODE_RE.findall(value):
            out.append(match)


def _dedupe(values: list[str]) -> list[str]:
    seen: set[str] = set()
    result: list[str] = []
    for item in values:
        if item not in seen:
            seen.add(item)
            result.append(item)
    return result


def extract_verification_codes(payload: Any) -> list[str]:
    """从 JSON 对象/文本响应里提取 6 位验证码候选，优先专门的 code 字段。"""
    if isinstance(payload, (bytes, bytearray)):
        payload = payload.decode("utf-8", errors="replace")
    if isinstance(payload, str):
        text = payload.strip()
        if not text:
            return []
        try:
            parsed = json.loads(text)
        except ValueError:
            return _dedupe(CODE_RE.findall(text))
        return extract_verification_codes(parsed)
    ordered: list[str] = []
    _collect(payload, priority=True, out=ordered)
    _collect(payload, priority=False, out=ordered)
    return _dedupe(ordered)


class UrlMailClient:
    """轮询 URL 取最新 6 位验证码。

    实现 vendor/lib/oauth_client.py 约定的 mail_client 接口；不发送任何邮件，
    只读取用户提供的取码链接。
    """

    def __init__(
        self,
        code_url: str,
        *,
        proxy: str = "",
        timeout: int = 20,
        poll_interval: float = 2.0,
    ):
        self.code_url = str(code_url or "").strip()
        self.timeout = max(5, int(timeout or 20))
        self.poll_interval = max(0.05, float(poll_interval or 2.0))
        self.session = requests.Session()
        self.session.trust_env = False
        self.session.headers.update(
            {
                "User-Agent": USER_AGENT,
                "Accept": "application/json, text/plain, */*",
                "Cache-Control": "no-cache",
            }
        )
        normalized = normalize_proxy_url(proxy)
        if normalized:
            self.session.proxies = {"http": normalized, "https": normalized}
        self.manual_resend_error = ""
        self.manual_resend_provider = None
        self.manual_code_provider = None
        self.manual_prompt_reason = ""
        self.progress = None
        self._used_codes: set[str] = set()
        self._baseline_codes: set[str] = set()
        self.last_error = ""

    def fetch_codes(self) -> list[str]:
        if not self.code_url:
            self.last_error = "未配置取码链接"
            return []
        try:
            response = self.session.get(self.code_url, timeout=self.timeout)
        except Exception as exc:  # noqa: BLE001 - 调用方按暂时无码继续重试
            self.last_error = f"取码链接请求异常：{type(exc).__name__}"
            raise
        if response.status_code != 200:
            self.last_error = f"取码接口返回 HTTP {response.status_code}"
            return []
        text = response.text or ""
        codes = extract_verification_codes(text)
        if codes:
            self.last_error = ""
            return codes
        message = ""
        try:
            payload = json.loads(text)
        except ValueError:
            payload = None
        if isinstance(payload, dict):
            message = str(payload.get("message") or "").strip()
            if not message:
                code_field = payload.get("code")
                if isinstance(code_field, str) and not code_field.isdigit():
                    message = code_field.strip()
        self.last_error = message or "取码接口暂未返回验证码"
        return []

    def _pick(self, codes: list[str], excluded: set[str]) -> str:
        for code in codes:
            if code in excluded:
                continue
            return code
        return ""

    def snapshot_openai_message_ids(self, email: str = "") -> set[str]:
        try:
            codes = self.fetch_codes()
        except Exception:  # noqa: BLE001 - 取码失败按没有基线处理
            codes = []
        self._baseline_codes = set(codes)
        return {f"code:{code}" for code in codes}

    def capture_openai_baseline(self, email: str = "", quiet: bool = True) -> set[str]:
        return self.snapshot_openai_message_ids(email)

    def wait_for_new_verification_code(
        self,
        email: str = "",
        *,
        timeout: int = 120,
        exclude_codes: set[str] | None = None,
        exclude_message_ids: set[str] | None = None,
    ) -> str:
        excluded = set(exclude_codes or ())
        excluded |= set(self._used_codes)
        excluded |= set(self._baseline_codes)
        for item in exclude_message_ids or ():
            text = str(item or "")
            if text.startswith("code:"):
                excluded.add(text[5:])
        deadline = time.time() + max(0.0, float(timeout or 0))
        while True:
            try:
                codes = self.fetch_codes()
            except Exception:  # noqa: BLE001 - 轮询期间网络抖动继续重试
                codes = []
            code = self._pick(codes, excluded)
            if code:
                return code
            remaining = deadline - time.time()
            if remaining <= 0:
                return ""
            time.sleep(min(self.poll_interval, remaining))

    def wait_for_verification_code(
        self,
        email: str = "",
        *,
        timeout: int = 120,
        exclude_codes: set[str] | None = None,
    ) -> str:
        return self.wait_for_new_verification_code(
            email,
            timeout=timeout,
            exclude_codes=exclude_codes,
        )

    def get_latest_verification_code_fallback(
        self,
        email: str = "",
        *,
        exclude_codes: set[str] | None = None,
        exclude_message_ids: set[str] | None = None,
    ) -> str:
        excluded = set(exclude_codes or ())
        excluded |= set(self._used_codes)
        excluded |= set(self._baseline_codes)
        for item in exclude_message_ids or ():
            text = str(item or "")
            if text.startswith("code:"):
                excluded.add(text[5:])
        try:
            codes = self.fetch_codes()
        except Exception:  # noqa: BLE001
            return ""
        return self._pick(codes, excluded)
