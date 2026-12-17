"""sub2api 受限管理员 Key 客户端：只访问授权分组内的账户接口。"""

from __future__ import annotations

import time
from datetime import datetime, timezone
from urllib.parse import urlparse

import requests

from vendor.lib.http_client import USER_AGENT

CREDENTIAL_FIELDS = (
    "access_token",
    "refresh_token",
    "id_token",
    "chatgpt_account_id",
    "chatgpt_user_id",
    "email",
    "plan_type",
)


class Sub2Error(RuntimeError):
    def __init__(self, message: str, *, status: int = 0, code: str = ""):
        super().__init__(message)
        self.status = int(status or 0)
        self.code = str(code or "")


def normalize_base_url(value: str) -> str:
    text = str(value or "").strip().rstrip("/")
    if not text:
        raise Sub2Error("请先配置 sub2api 地址")
    parsed = urlparse(text)
    if parsed.scheme.lower() not in {"http", "https"} or not parsed.netloc:
        raise Sub2Error("sub2api 地址必须以 http:// 或 https:// 开头")
    if not text.endswith("/api/v1"):
        text = f"{text}/api/v1"
    return text


def _epoch_seconds(value) -> int:
    if isinstance(value, bool):
        return 0
    if isinstance(value, (int, float)):
        return int(value) if value > 0 else 0
    text = str(value or "").strip()
    if not text:
        return 0
    if text.isdigit():
        return int(text)
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return 0
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return int(parsed.timestamp())


def credentials_from_reauth(result: dict) -> dict:
    """从重登结果提取 sub2api 受限写入允许的凭证字段。"""
    payloads = result.get("payloads") or {}
    doc = payloads.get("sub2api") or {}
    accounts = doc.get("accounts") if isinstance(doc, dict) else None
    if not accounts and isinstance(doc, dict) and doc.get("credentials"):
        accounts = [doc]
    account = accounts[0] if isinstance(accounts, list) and accounts else {}
    credentials = account.get("credentials") if isinstance(account, dict) else {}
    credentials = credentials if isinstance(credentials, dict) else {}
    out: dict = {}
    for key in CREDENTIAL_FIELDS:
        value = credentials.get(key)
        if isinstance(value, str) and value.strip():
            out[key] = value.strip()
    if not out.get("access_token"):
        raise Sub2Error("重登结果缺少 access_token")
    expires_at = _epoch_seconds(
        credentials.get("expires_at") or result.get("expires_at")
    )
    if expires_at > 0:
        out["expires_at"] = expires_at
    return out


class Sub2Client:
    def __init__(
        self,
        base_url: str,
        admin_key: str,
        *,
        timeout: int = 30,
    ):
        self.base_url = normalize_base_url(base_url)
        self.admin_key = str(admin_key or "").strip()
        if not self.admin_key:
            raise Sub2Error("请先配置 sub2api 管理 Key")
        self.timeout = max(5, int(timeout or 30))
        self.session = requests.Session()
        self.session.trust_env = False
        self.session.headers.update(
            {
                "x-api-key": self.admin_key,
                "User-Agent": USER_AGENT,
                "Accept": "application/json",
            }
        )

    def _request(
        self,
        method: str,
        path: str,
        *,
        params: dict | None = None,
        payload: dict | None = None,
    ):
        url = f"{self.base_url}{path}"
        try:
            response = self.session.request(
                method,
                url,
                params=params,
                json=payload,
                timeout=self.timeout,
            )
        except requests.RequestException as exc:
            raise Sub2Error(f"连接 sub2api 失败：{type(exc).__name__}") from exc
        try:
            body = response.json()
        except ValueError:
            body = None
        if response.status_code >= 400:
            message = ""
            if isinstance(body, dict):
                message = str(
                    body.get("message")
                    or body.get("detail")
                    or body.get("reason")
                    or ""
                )
            text = f"sub2api 返回 HTTP {response.status_code}"
            if message:
                text += f"：{message}"
            raise Sub2Error(text, status=response.status_code)
        if isinstance(body, dict) and "code" in body:
            code = body.get("code")
            if code not in (0, "0", None):
                raise Sub2Error(
                    str(body.get("message") or f"sub2api 业务错误 {code}"),
                    status=response.status_code,
                    code=str(code),
                )
            return body.get("data")
        return body

    # ---------------- 分组 ----------------
    def list_groups(self) -> list[dict]:
        groups: list[dict] = []
        page = 1
        while page <= 100:
            data = self._request(
                "GET",
                "/admin/groups",
                params={"page": page, "page_size": 100},
            )
            if isinstance(data, dict):
                items = data.get("items") or []
                total = int(data.get("total") or 0)
                pages = int(data.get("pages") or 0)
            elif isinstance(data, list):
                items = data
                total = len(items)
                pages = 1
            else:
                break
            for item in items:
                if not isinstance(item, dict):
                    continue
                groups.append(
                    {
                        "id": int(item.get("id") or 0),
                        "name": str(item.get("name") or ""),
                        "platform": str(item.get("platform") or ""),
                        "status": str(item.get("status") or ""),
                    }
                )
            if not items:
                break
            if pages:
                if page >= pages:
                    break
            elif total:
                if len(groups) >= total:
                    break
            elif len(items) < 100:
                break
            page += 1
        return groups

    # ---------------- 账户 ----------------
    def list_accounts(
        self,
        *,
        group_id: int = 0,
        status: str = "",
        search: str = "",
        page_size: int = 100,
    ) -> list[dict]:
        accounts: list[dict] = []
        page = 1
        size = min(max(1, int(page_size or 100)), 100)
        while page <= 200:
            params: dict = {"page": page, "page_size": size}
            if group_id and int(group_id) > 0:
                params["group"] = int(group_id)
            if status:
                params["status"] = status
            if search:
                params["search"] = search
            data = self._request("GET", "/admin/accounts", params=params)
            if isinstance(data, dict):
                items = data.get("items") or []
                total = int(data.get("total") or 0)
                pages = int(data.get("pages") or 0)
            elif isinstance(data, list):
                items = data
                total = len(items)
                pages = 1
            else:
                break
            accounts.extend(item for item in items if isinstance(item, dict))
            if not items:
                break
            if pages:
                if page >= pages:
                    break
            elif total:
                if len(accounts) >= total:
                    break
            elif len(items) < size:
                break
            page += 1
        return accounts

    def get_account(self, account_id: int) -> dict:
        data = self._request("GET", f"/admin/accounts/{int(account_id)}")
        return data if isinstance(data, dict) else {}

    def update_account(self, account_id: int, payload: dict) -> dict:
        data = self._request(
            "PUT",
            f"/admin/accounts/{int(account_id)}",
            payload=payload,
        )
        return data if isinstance(data, dict) else {}

    def update_notes(self, account_id: int, notes: str) -> dict:
        return self.update_account(account_id, {"notes": str(notes or "")})

    def update_credentials(self, account_id: int, credentials: dict) -> dict:
        return self.update_account(account_id, {"credentials": credentials})

    def create_account(
        self,
        *,
        group_id: int,
        name: str,
        notes: str,
        credentials: dict,
        concurrency: int = 3,
    ) -> dict:
        target_group = int(group_id or 0)
        if target_group <= 0:
            raise Sub2Error("创建账号必须指定目标分组")
        try:
            concurrency_value = max(1, min(200, int(concurrency or 3)))
        except (TypeError, ValueError):
            concurrency_value = 3
        payload = {
            "name": str(name or "").strip(),
            "notes": str(notes or ""),
            "platform": "openai",
            "type": "oauth",
            "credentials": credentials,
            "group_ids": [target_group],
            "concurrency": concurrency_value,
        }
        try:
            data = self._request("POST", "/admin/accounts", payload=payload)
        except Sub2Error as exc:
            if exc.status == 403:
                raise Sub2Error(
                    f"{exc}（请确认受限 Key 已授予 accounts.create、accounts.credentials 权限并授权目标分组）",
                    status=exc.status,
                    code=exc.code,
                ) from exc
            raise
        return data if isinstance(data, dict) else {}

    def clear_error(self, account_id: int) -> dict:
        data = self._request(
            "POST",
            f"/admin/accounts/{int(account_id)}/clear-error",
            payload={},
        )
        return data if isinstance(data, dict) else {}

    def delete_account(self, account_id: int) -> dict:
        try:
            data = self._request(
                "DELETE",
                f"/admin/accounts/{int(account_id)}",
            )
        except Sub2Error as exc:
            if exc.status == 403:
                raise Sub2Error(
                    f"{exc}（请确认受限 Key 已授予 accounts.delete 权限并授权目标分组）",
                    status=exc.status,
                    code=exc.code,
                ) from exc
            raise
        return data if isinstance(data, dict) else {}

    def test_connection(self, group_id: int = 0) -> dict:
        result: dict = {
            "ok": True,
            "groups": [],
            "groups_allowed": True,
            "total": 0,
            "group_id": int(group_id or 0),
            "warnings": [],
        }
        try:
            result["groups"] = self.list_groups()
        except Sub2Error as exc:
            if exc.status == 403:
                result["groups_allowed"] = False
                result["warnings"].append("当前 Key 没有分组列表权限")
            else:
                raise
        params: dict = {"page": 1, "page_size": 1}
        if group_id and int(group_id) > 0:
            params["group"] = int(group_id)
        data = self._request("GET", "/admin/accounts", params=params)
        if isinstance(data, dict):
            result["total"] = int(data.get("total") or 0)
        result["checked_at"] = int(time.time())
        return result
