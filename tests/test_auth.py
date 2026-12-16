"""管理员账号密码登录：初始化、密码哈希、会话 Cookie 与访问控制。"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from fastapi.testclient import TestClient

from app import main as site
from app.admin_auth import AdminSessions, AdminStore, hash_password, verify_password

ADMIN_USER = "admin"
ADMIN_PASS = "test-admin-pass"


class PasswordHashTests(unittest.TestCase):
    def test_hash_and_verify(self):
        stored = hash_password("s3cret-pass")
        self.assertTrue(stored.startswith("pbkdf2_sha256$"))
        self.assertNotIn("s3cret-pass", stored)
        self.assertTrue(verify_password("s3cret-pass", stored))
        self.assertFalse(verify_password("wrong", stored))
        self.assertFalse(verify_password("s3cret-pass", "broken"))
        self.assertFalse(verify_password("s3cret-pass", ""))


class AdminStoreTests(unittest.TestCase):
    def test_bootstrap_with_env_password(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = AdminStore(
                Path(tmp) / "admins.json",
                bootstrap_username="boss",
                bootstrap_password="env-pass-123",
            )
            created = store.ensure_initialized()
            self.assertEqual(created["username"], "boss")
            self.assertFalse(created["generated"])
            self.assertFalse((Path(tmp) / "admin_initial_credentials.txt").exists())
            self.assertTrue(store.verify("boss", "env-pass-123"))
            self.assertFalse(store.verify("boss", "bad"))
            self.assertFalse(store.verify("nobody", "env-pass-123"))
            raw = (Path(tmp) / "admins.json").read_text(encoding="utf-8")
            self.assertNotIn("env-pass-123", raw)
            self.assertIsNone(store.ensure_initialized())

    def test_generated_password_and_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = AdminStore(Path(tmp) / "admins.json", bootstrap_username="admin")
            created = store.ensure_initialized()
            self.assertTrue(created["generated"])
            self.assertGreaterEqual(len(created["password"]), 12)
            self.assertTrue(store.verify("admin", created["password"]))
            cred_file = Path(tmp) / "admin_initial_credentials.txt"
            self.assertTrue(cred_file.exists())
            self.assertIn(created["password"], cred_file.read_text(encoding="utf-8"))
            raw = (Path(tmp) / "admins.json").read_text(encoding="utf-8")
            self.assertNotIn(created["password"], raw)

    def test_set_password(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = AdminStore(
                Path(tmp) / "admins.json",
                bootstrap_username="admin",
                bootstrap_password="first-pass",
            )
            store.ensure_initialized()
            store.set_password("admin", "second-pass")
            self.assertFalse(store.verify("admin", "first-pass"))
            self.assertTrue(store.verify("admin", "second-pass"))


class AdminSessionTests(unittest.TestCase):
    def test_issue_verify_and_expiry(self):
        sessions = AdminSessions("secret-key", ttl_seconds=600)
        token, ttl = sessions.issue("admin", now=1000)
        self.assertEqual(ttl, 600)
        self.assertEqual(sessions.verify(token, now=1100), "admin")
        self.assertIsNone(sessions.verify(token, now=1601))
        self.assertIsNone(sessions.verify(token + "x", now=1100))
        self.assertIsNone(sessions.verify("garbage", now=1100))


class LoginFlowTests(unittest.TestCase):
    def setUp(self):
        site.submit_limiter.hits.clear()
        site.api_limiter.hits.clear()
        site.login_limiter.hits.clear()
        self.tmp = tempfile.TemporaryDirectory()
        self.orig_admin_store = site.admin_store
        site.admin_store = AdminStore(
            Path(self.tmp.name) / "admins.json",
            bootstrap_username=ADMIN_USER,
            bootstrap_password=ADMIN_PASS,
        )
        site.admin_store.ensure_initialized()
        self.client = TestClient(site.app)

    def tearDown(self):
        site.admin_store = self.orig_admin_store
        self.tmp.cleanup()

    def test_unauthenticated_requests_are_blocked(self):
        page = self.client.get("/", follow_redirects=False)
        self.assertEqual(page.status_code, 302)
        self.assertEqual(page.headers["location"], "/login")
        api = self.client.get("/api/session")
        self.assertEqual(api.status_code, 401)
        login = self.client.get("/login")
        self.assertEqual(login.status_code, 200)
        self.assertIn("管理员登录", login.text)
        health = self.client.get("/api/health")
        self.assertEqual(health.status_code, 200)
        me = self.client.get("/api/auth/me")
        self.assertEqual(me.json(), {"authenticated": False, "username": ""})

    def test_login_logout_flow(self):
        bad = self.client.post(
            "/api/auth/login",
            json={"username": ADMIN_USER, "password": "wrong"},
        )
        self.assertEqual(bad.status_code, 401)

        ok = self.client.post(
            "/api/auth/login",
            json={"username": ADMIN_USER, "password": ADMIN_PASS},
        )
        self.assertEqual(ok.status_code, 200, ok.text)
        self.assertEqual(ok.json()["username"], ADMIN_USER)
        self.assertIn("HttpOnly", ok.headers.get("set-cookie", ""))
        self.assertIn("reauth_admin=", ok.headers.get("set-cookie", ""))

        me = self.client.get("/api/auth/me")
        self.assertEqual(me.json()["authenticated"], True)
        self.assertEqual(me.json()["username"], ADMIN_USER)

        page = self.client.get("/", follow_redirects=False)
        self.assertEqual(page.status_code, 200)
        self.assertIn("退出登录", page.text)
        self.assertEqual(self.client.get("/api/session").status_code, 200)
        # 已登录访问 /login 会被送回首页
        again = self.client.get("/login", follow_redirects=False)
        self.assertEqual(again.status_code, 302)
        self.assertEqual(again.headers["location"], "/")

        logout = self.client.post("/api/auth/logout")
        self.assertEqual(logout.status_code, 200)
        self.assertEqual(self.client.get("/api/session").status_code, 401)
        self.assertEqual(
            self.client.get("/api/auth/me").json()["authenticated"],
            False,
        )

    def test_secure_cookie_behind_https_proxy(self):
        ok = self.client.post(
            "/api/auth/login",
            json={"username": ADMIN_USER, "password": ADMIN_PASS},
            headers={"X-Forwarded-Proto": "https"},
        )
        self.assertEqual(ok.status_code, 200)
        self.assertIn("Secure", ok.headers.get("set-cookie", ""))

    def test_login_rate_limited(self):
        site.login_limiter.hits.clear()
        site.login_limiter.limit = 3
        try:
            for _ in range(3):
                resp = self.client.post(
                    "/api/auth/login",
                    json={"username": ADMIN_USER, "password": "wrong"},
                )
                self.assertEqual(resp.status_code, 401)
            blocked = self.client.post(
                "/api/auth/login",
                json={"username": ADMIN_USER, "password": ADMIN_PASS},
            )
            self.assertEqual(blocked.status_code, 429)
        finally:
            site.login_limiter.limit = 20
            site.login_limiter.hits.clear()


if __name__ == "__main__":
    unittest.main()
