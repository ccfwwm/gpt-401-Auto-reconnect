"""管理员账号密码登录：PBKDF2 密码哈希 + HMAC 签名 Cookie 会话。"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import secrets
import threading
import time
from pathlib import Path

COOKIE_NAME = "reauth_admin"
PBKDF2_ITERATIONS = 240_000


def _b64e(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _b64d(text: str) -> bytes:
    return base64.urlsafe_b64decode((text + "=" * (-len(text) % 4)).encode("ascii"))


def hash_password(
    password: str,
    *,
    salt: bytes | None = None,
    iterations: int = PBKDF2_ITERATIONS,
) -> str:
    salt = salt or secrets.token_bytes(16)
    digest = hashlib.pbkdf2_hmac(
        "sha256",
        str(password).encode("utf-8"),
        salt,
        iterations,
    )
    return f"pbkdf2_sha256${iterations}${_b64e(salt)}${_b64e(digest)}"


def verify_password(password: str, stored: str) -> bool:
    try:
        algo, iterations_text, salt_text, digest_text = str(stored or "").split("$", 3)
        if algo != "pbkdf2_sha256":
            return False
        iterations = max(1_000, int(iterations_text))
        expected = _b64d(digest_text)
        actual = hashlib.pbkdf2_hmac(
            "sha256",
            str(password).encode("utf-8"),
            _b64d(salt_text),
            iterations,
        )
        return hmac.compare_digest(actual, expected)
    except (ValueError, TypeError):
        return False


_DUMMY_HASH = hash_password(secrets.token_hex(8))


class AdminStore:
    """管理员账号保存在 admins.json，只存 PBKDF2 哈希，不保存明文密码。"""

    def __init__(
        self,
        path: Path,
        *,
        bootstrap_username: str = "admin",
        bootstrap_password: str = "",
    ):
        self.path = Path(path)
        self.lock = threading.Lock()
        self.bootstrap_username = (
            str(bootstrap_username or "admin").strip() or "admin"
        )
        self.bootstrap_password = str(bootstrap_password or "")
        self.initial_credentials_path = (
            self.path.parent / "admin_initial_credentials.txt"
        )

    def _load(self) -> dict:
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        return data if isinstance(data, dict) else {}

    def _save(self, data: dict) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(self.path.suffix + ".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        try:
            os.chmod(tmp, 0o600)
        except OSError:
            pass
        os.replace(tmp, self.path)

    def _users(self, data: dict | None = None) -> dict:
        source = self._load() if data is None else data
        users = source.get("users")
        return users if isinstance(users, dict) else {}

    def ensure_initialized(self) -> dict | None:
        """首次启动创建初始管理员；返回新生成的凭据信息，已存在则返回 None。"""
        with self.lock:
            data = self._load()
            users = self._users(data)
            if users:
                return None
            password = self.bootstrap_password.strip()
            generated = not bool(password)
            if generated:
                password = secrets.token_urlsafe(15)
            username = self.bootstrap_username
            users = {
                username: {
                    "password_hash": hash_password(password),
                    "updated_at": int(time.time()),
                }
            }
            self._save({"users": users})
            credentials_path = ""
            if generated:
                credentials_path = str(self.initial_credentials_path)
                try:
                    self.initial_credentials_path.write_text(
                        f"username={username}\npassword={password}\n",
                        encoding="utf-8",
                    )
                    try:
                        os.chmod(self.initial_credentials_path, 0o600)
                    except OSError:
                        pass
                except OSError:
                    credentials_path = ""
            return {
                "username": username,
                "password": password,
                "generated": generated,
                "credentials_path": credentials_path,
            }

    def verify(self, username: str, password: str) -> bool:
        entry = self._users().get(str(username or "").strip())
        stored = entry.get("password_hash") if isinstance(entry, dict) else ""
        if not isinstance(stored, str) or not stored:
            # 用户不存在时也做一次哈希校验，避免明显的响应耗时差异
            verify_password(str(password or ""), _DUMMY_HASH)
            return False
        return verify_password(str(password or ""), stored)

    def set_password(self, username: str, password: str) -> None:
        name = str(username or "").strip()
        if not name:
            raise ValueError("用户名不能为空")
        if not str(password or "").strip():
            raise ValueError("密码不能为空")
        with self.lock:
            data = self._load()
            users = self._users(data)
            users[name] = {
                "password_hash": hash_password(password),
                "updated_at": int(time.time()),
            }
            self._save({"users": users})


class AdminSessions:
    """无状态 HMAC 会话 Cookie，登出时清 Cookie。"""

    def __init__(self, secret: str, ttl_seconds: int = 604800):
        self.secret = str(secret or "")
        if not self.secret:
            raise ValueError("admin session secret required")
        self.ttl = max(300, int(ttl_seconds or 604800))

    def _sign(self, payload: str) -> str:
        return hmac.new(
            self.secret.encode("utf-8"),
            f"admin-session:{payload}".encode("ascii"),
            hashlib.sha256,
        ).hexdigest()

    def issue(
        self,
        username: str,
        *,
        now: float | None = None,
        ttl: int | None = None,
    ) -> tuple[str, int]:
        issued = int(now if now is not None else time.time())
        lifetime = max(300, int(ttl or self.ttl))
        body = {"u": str(username), "iat": issued, "exp": issued + lifetime}
        raw = _b64e(json.dumps(body, separators=(",", ":")).encode("utf-8"))
        return f"{raw}.{self._sign(raw)}", lifetime

    def verify(self, token: str, *, now: float | None = None) -> str | None:
        raw, _, signature = str(token or "").strip().partition(".")
        if not raw or not signature:
            return None
        if not hmac.compare_digest(signature, self._sign(raw)):
            return None
        try:
            body = json.loads(_b64d(raw).decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            return None
        if not isinstance(body, dict):
            return None
        try:
            expires = int(body.get("exp") or 0)
        except (TypeError, ValueError):
            return None
        if expires <= int(now if now is not None else time.time()):
            return None
        username = str(body.get("u") or "").strip()
        return username or None
