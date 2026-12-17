"""Sub2 管理接口：配置、账号列表、备注同步、导出与一键重登写回（假客户端）。"""

from __future__ import annotations

import tempfile
import time
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

from fastapi.testclient import TestClient

from app import main as site
from app.admin_auth import AdminStore
from app.sub2auto import AutoReloginScheduler
from app.sub2store import Sub2ConfigStore

SECRET = "ABCDEFGHIJKLMNOPQRSTUVWXYZ234567"
URL = "http://23.148.180.244:28017/api/plus/v4/getcode?id={email}"
LINE = "err@b.com----SuperSecret123----{secret}----{url}"


def note_line(email="a@b.com", password="pw-A", secret=SECRET, url=URL):
    return f"{email}----{password}----{secret}----{url.format(email=email)}"


def fake_reauth_result(email="err@b.com"):
    return {
        "email": email,
        "plan_type": "plus",
        "account_id": "acct-1",
        "expires_at": "2026-12-17T00:00:00Z",
        "payloads": {
            "sub2api": {
                "exported_at": "2026-12-16T00:00:00Z",
                "proxies": [],
                "accounts": [
                    {
                        "name": email,
                        "platform": "openai",
                        "type": "oauth",
                        "credentials": {
                            "access_token": "new-access",
                            "refresh_token": "new-refresh",
                            "id_token": "new-id",
                            "chatgpt_account_id": "acct-1",
                            "chatgpt_user_id": "user-1",
                            "email": email,
                            "plan_type": "plus",
                            "expires_at": "2026-12-17T00:00:00Z",
                            "expires_in": 3600,
                        },
                    }
                ],
            }
        },
    }


class FakeSub2Client:
    def __init__(self, accounts):
        self.accounts = accounts
        self.updated_notes = []
        self.updated_credentials = []
        self.created = []
        self.deleted = []
        self.cleared = []

    def list_accounts(self, *, group_id=0, status="", search="", page_size=100):
        result = list(self.accounts)
        if status:
            result = [item for item in result if item.get("status") == status]
        return result

    def update_notes(self, account_id, notes):
        self.updated_notes.append((account_id, notes))
        for item in self.accounts:
            if item["id"] == account_id:
                item["notes"] = notes
        return {"id": account_id}

    def get_account(self, account_id):
        for item in self.accounts:
            if item["id"] == int(account_id):
                return dict(item)
        raise site.Sub2Error("账户不存在", status=404)

    def delete_account(self, account_id):
        self.deleted.append(int(account_id))
        self.accounts = [
            item for item in self.accounts if item["id"] != int(account_id)
        ]
        return {"id": int(account_id), "status": "deleted"}

    def update_credentials(self, account_id, credentials):
        self.updated_credentials.append((account_id, credentials))
        return {"id": account_id}

    def create_account(self, *, group_id, name, notes, credentials, concurrency=3):
        self.created.append(
            {
                "group_id": group_id,
                "name": name,
                "notes": notes,
                "credentials": credentials,
                "concurrency": concurrency,
            }
        )
        new_id = 900 + len(self.created)
        self.accounts.append(
            {
                "id": new_id,
                "name": name,
                "status": "active",
                "schedulable": True,
                "group_ids": [group_id],
                "credentials": credentials,
                "notes": notes,
            }
        )
        return {"id": new_id, "status": "active"}

    def clear_error(self, account_id):
        self.cleared.append(account_id)
        for item in self.accounts:
            if item["id"] == account_id:
                item["status"] = "active"
        return {"id": account_id}

    def test_connection(self, group_id=0):
        return {
            "ok": True,
            "groups": [{"id": 75, "name": "codex-高智分组", "platform": "openai", "status": "active"}],
            "groups_allowed": True,
            "total": len(self.accounts),
            "group_id": group_id,
            "warnings": [],
        }


class Sub2EndpointTests(unittest.TestCase):
    def setUp(self):
        site.submit_limiter.hits.clear()
        site.api_limiter.hits.clear()
        site.login_limiter.hits.clear()
        self.tmp = tempfile.TemporaryDirectory()
        self.orig_store = site.sub2_store
        self.orig_scheduler = site.scheduler
        self.orig_admin_store = site.admin_store
        self.orig_interval = site.manager.settings.auth_min_interval_seconds
        site.manager.settings.auth_min_interval_seconds = 0
        site.manager._last_auth_at = 0.0
        site.admin_store = AdminStore(
            Path(self.tmp.name) / "admins.json",
            bootstrap_username="admin",
            bootstrap_password="test-admin-pass",
        )
        site.admin_store.ensure_initialized()
        site.sub2_store = Sub2ConfigStore(Path(self.tmp.name) / "sub2_config.json")
        site.sub2_store.save(
            base_url="https://sub2.example.com",
            admin_key="adm_sc_test_secret_key_123456",
            group_id=75,
        )
        self.fake = FakeSub2Client(
            [                {
                    "id": 101,
                    "name": "a@b.com",
                    "status": "active",
                    "schedulable": True,
                    "group_ids": [75],
                    "credentials": {"email": "a@b.com"},
                    "extra": {"email": "a@b.com"},
                    "notes": note_line("a@b.com"),
                },
                {
                    "id": 102,
                    "name": "err@b.com",
                    "status": "error",
                    "schedulable": True,
                    "group_ids": [75],
                    "credentials": {"email": "err@b.com"},
                    "extra": {"email": "err@b.com"},
                    "notes": "",
                },
                {
                    "id": 103,
                    "name": "err2@b.com",
                    "status": "error",
                    "schedulable": True,
                    "group_ids": [75],
                    "credentials": {"email": "err2@b.com"},
                    "extra": {"email": "err2@b.com"},
                    "notes": note_line("err2@b.com"),
                },
                {
                    "id": 104,
                    "name": "nonotes@b.com",
                    "status": "active",
                    "schedulable": True,
                    "group_ids": [75],
                    "credentials": {"email": "nonotes@b.com"},
                    "extra": {"email": "nonotes@b.com"},
                    "notes": "",
                },
            ]
        )
        def fake_sub2_client():
            config = site.sub2_store.get()
            return (
                self.fake,
                {
                    **config,
                    "base_url": "https://sub2.example.com",
                    "admin_key": "adm_sc_test_secret_key_123456",
                },
            )

        self.patcher = mock.patch.object(
            site,
            "_sub2_client",
            side_effect=fake_sub2_client,
        )
        self.patcher.start()
        site.scheduler = AutoReloginScheduler(
            site.sub2_store,
            site.manager.settings,
            site.manager,
            client_factory=lambda cfg: self.fake,
        )
        self.client = TestClient(site.app)
        login = self.client.post(
            "/api/auth/login",
            json={"username": "admin", "password": "test-admin-pass"},
        )
        self.assertEqual(login.status_code, 200, login.text)
        self.token = self.client.get("/api/session").json()["token"]
        self.headers = {"X-REAUTH-TOKEN": self.token}

    def tearDown(self):
        self.patcher.stop()
        site.sub2_store = self.orig_store
        site.scheduler = self.orig_scheduler
        site.admin_store = self.orig_admin_store
        site.manager.settings.auth_min_interval_seconds = self.orig_interval
        self.tmp.cleanup()

    def wait_job(self, job_id, timeout=5.0):
        deadline = time.time() + timeout
        snapshot = {}
        while time.time() < deadline:
            snapshot = self.client.get(f"/api/job/{job_id}").json()
            if snapshot.get("finished"):
                return snapshot
            time.sleep(0.05)
        self.fail(f"job did not finish: {snapshot}")

    def test_sub2_endpoints_require_session_token(self):
        resp = self.client.get("/api/sub2/settings")
        self.assertEqual(resp.status_code, 403)
        resp = self.client.post("/api/sub2/accounts", json={"group_id": 75})
        self.assertEqual(resp.status_code, 403)

    def test_settings_mask_and_save(self):
        resp = self.client.get("/api/sub2/settings", headers=self.headers)
        self.assertEqual(resp.status_code, 200)
        body = resp.json()
        self.assertTrue(body["key_configured"])
        self.assertNotIn("adm_sc_test_secret_key_123456", resp.text)
        self.assertEqual(body["group_id"], 75)

        resp = self.client.post(
            "/api/sub2/settings",
            json={
                "base_url": "https://code.aicodeme.xyz/",
                "admin_key": "adm_sc_brand_new_secret_987654",
                "group_id": 75,
            },
            headers=self.headers,
        )
        self.assertEqual(resp.status_code, 200, resp.text)
        data = resp.json()
        self.assertEqual(data["base_url"], "https://code.aicodeme.xyz")
        self.assertNotIn("adm_sc_brand_new_secret_987654", resp.text)
        self.assertEqual(site.sub2_store.get()["admin_key"], "adm_sc_brand_new_secret_987654")

    def test_settings_reject_bad_base_url(self):
        resp = self.client.post(
            "/api/sub2/settings",
            json={"base_url": "not-a-url", "admin_key": "adm_sc_x", "group_id": 0},
            headers=self.headers,
        )
        self.assertEqual(resp.status_code, 422)

    def test_settings_import_concurrency_save_and_validation(self):
        resp = self.client.post(
            "/api/sub2/settings",
            json={
                "base_url": "https://sub2.example.com",
                "admin_key": "",
                "group_id": 75,
                "import_concurrency": 5,
            },
            headers=self.headers,
        )
        self.assertEqual(resp.status_code, 200, resp.text)
        self.assertEqual(resp.json()["import_concurrency"], 5)
        self.assertEqual(site.sub2_store.get()["import_concurrency"], 5)

        resp = self.client.post(
            "/api/sub2/settings",
            json={
                "base_url": "https://sub2.example.com",
                "group_id": 75,
                "import_concurrency": 0,
            },
            headers=self.headers,
        )
        self.assertEqual(resp.status_code, 422)
        self.assertEqual(site.sub2_store.get()["import_concurrency"], 5)

    def test_settings_groups_save_and_per_group_import_concurrency(self):
        resp = self.client.post(
            "/api/sub2/settings",
            json={
                "base_url": "https://sub2.example.com",
                "admin_key": "",
                "groups": [
                    {
                        "group_id": 75,
                        "name": "高智分组",
                        "import_concurrency": 5,
                        "auto_relogin_enabled": True,
                        "auto_relogin_interval_minutes": 45,
                    },
                    {
                        "group_id": 76,
                        "name": "备用分组",
                        "import_concurrency": 2,
                        "auto_relogin_enabled": False,
                        "auto_relogin_interval_minutes": 15,
                    },
                ],
            },
            headers=self.headers,
        )
        self.assertEqual(resp.status_code, 200, resp.text)
        body = resp.json()
        self.assertEqual([g["group_id"] for g in body["groups"]], [75, 76])
        self.assertEqual(body["groups"][0]["import_concurrency"], 5)
        self.assertEqual(body["groups"][1]["import_concurrency"], 2)
        config = site.sub2_store.get()
        self.assertEqual(config["groups"][1]["name"], "备用分组")
        self.assertFalse(config["groups"][1]["auto_relogin_enabled"])

        new_line = note_line("fresh76@b.com")
        with mock.patch("app.jobs.reauth_account", side_effect=lambda line, settings, on_step=None: fake_reauth_result(line.email)):
            resp = self.client.post(
                "/api/sub2/import",
                json={"text": new_line, "group_id": 76},
                headers=self.headers,
            )
            self.assertEqual(resp.status_code, 200, resp.text)
            finished = self.wait_job(resp.json()["job_id"])
        self.assertEqual(finished["ok"], 1)
        self.assertEqual(self.fake.created[-1]["group_id"], 76)
        self.assertEqual(self.fake.created[-1]["concurrency"], 2)

        # 重复分组拒绝保存
        resp = self.client.post(
            "/api/sub2/settings",
            json={
                "base_url": "https://sub2.example.com",
                "groups": [
                    {"group_id": 75, "name": "A"},
                    {"group_id": 75, "name": "B"},
                ],
            },
            headers=self.headers,
        )
        self.assertEqual(resp.status_code, 422)

        # 清除 Key 不应丢失分组配置
        resp = self.client.post(
            "/api/sub2/settings",
            json={"base_url": "https://sub2.example.com", "clear_key": True},
            headers=self.headers,
        )
        self.assertEqual(resp.status_code, 200, resp.text)
        data = resp.json()
        self.assertFalse(data["key_configured"])
        self.assertEqual([g["group_id"] for g in data["groups"]], [75, 76])

    def test_import_uses_configured_concurrency_and_request_override(self):
        with mock.patch(
            "app.jobs.reauth_account",
            return_value=fake_reauth_result("fresh1@b.com"),
        ):
            site.sub2_store.save(import_concurrency=6)
            resp = self.client.post(
                "/api/sub2/import",
                json={"text": note_line("fresh1@b.com"), "group_id": 75},
                headers=self.headers,
            )
            self.assertEqual(resp.status_code, 200, resp.text)
            self.wait_job(resp.json()["job_id"])
            self.assertEqual(self.fake.created[-1]["concurrency"], 6)
        with mock.patch(
            "app.jobs.reauth_account",
            return_value=fake_reauth_result("fresh2@b.com"),
        ):
            resp = self.client.post(
                "/api/sub2/import",
                json={
                    "text": note_line("fresh2@b.com"),
                    "group_id": 75,
                    "concurrency": 2,
                },
                headers=self.headers,
            )
            self.assertEqual(resp.status_code, 200, resp.text)
            self.wait_job(resp.json()["job_id"])
            self.assertEqual(self.fake.created[-1]["concurrency"], 2)

    def test_accounts_summary_and_masking(self):
        resp = self.client.post(
            "/api/sub2/accounts",
            json={"group_id": 75},
            headers=self.headers,
        )
        self.assertEqual(resp.status_code, 200, resp.text)
        data = resp.json()
        self.assertEqual(data["summary"]["total"], 4)
        self.assertEqual(data["summary"]["error"], 2)
        self.assertEqual(data["summary"]["missing_notes"], 2)
        self.assertEqual(data["summary"]["can_relogin"], 2)
        by_id = {item["id"]: item for item in data["accounts"]}
        self.assertTrue(by_id[101]["can_relogin"])
        self.assertFalse(by_id[102]["can_relogin"])
        self.assertEqual(by_id[102]["notes_state"], "empty")
        self.assertNotIn("pw-A", resp.text)
        self.assertNotIn(SECRET, resp.text)

    def test_sync_notes_updates_by_email_and_reports(self):
        line_101 = note_line("a@b.com")
        line_102 = note_line("err@b.com", password="new-pass")
        unknown = note_line("unknown@b.com")
        text = "\n".join([line_101, line_102, unknown, "坏行"])
        resp = self.client.post(
            "/api/sub2/notes/sync",
            json={"text": text, "group_id": 75},
            headers=self.headers,
        )
        self.assertEqual(resp.status_code, 200, resp.text)
        data = resp.json()
        self.assertEqual(data["summary"]["updated"], 1)
        self.assertEqual(data["summary"]["unchanged"], 1)
        self.assertEqual(data["summary"]["no_match"], 1)
        self.assertEqual(data["summary"]["failed"], 0)
        self.assertEqual(len(data["errors"]), 1)
        self.assertEqual(self.fake.updated_notes, [(102, line_102)])
        self.assertEqual(self.fake.accounts[1]["notes"], line_102)
        actions = {item["email"]: item["action"] for item in data["items"]}
        self.assertEqual(actions["a@b.com"], "unchanged")
        self.assertEqual(actions["err@b.com"], "updated")
        self.assertEqual(actions["unknown@b.com"], "no_match")

    def test_sync_notes_preserves_existing_note_text(self):
        self.fake.accounts[0]["notes"] = "原有管理员备注"
        resp = self.client.post(
            "/api/sub2/notes/sync",
            json={"text": note_line("a@b.com"), "group_id": 75},
            headers=self.headers,
        )
        self.assertEqual(resp.status_code, 200, resp.text)
        updated = self.fake.accounts[0]["notes"]
        self.assertTrue(updated.startswith("原有管理员备注"))
        self.assertIn("===GPT401-ACCOUNT===", updated)

    def test_export_notes_lines(self):
        resp = self.client.post(
            "/api/sub2/notes/export",
            json={"group_id": 75},
            headers=self.headers,
        )
        self.assertEqual(resp.status_code, 200, resp.text)
        data = resp.json()
        self.assertEqual(data["count"], 2)
        self.assertIn(note_line("a@b.com"), data["text"])
        self.assertIn(note_line("err2@b.com"), data["text"])
        self.assertEqual(data["without_notes"], 2)
        self.assertEqual(data["total_accounts"], 4)

    def test_relogin_writes_credentials_and_clears_error(self):
        expected_epoch = int(
            datetime(2026, 12, 17, tzinfo=timezone.utc).timestamp()
        )
        with mock.patch(
            "app.jobs.reauth_account",
            return_value=fake_reauth_result("err2@b.com"),
        ) as reauth:
            resp = self.client.post(
                "/api/sub2/relogin",
                json={"account_ids": [103], "group_id": 75, "only_error": False},
                headers=self.headers,
            )
            self.assertEqual(resp.status_code, 200, resp.text)
            snap = resp.json()
            self.assertEqual(snap["mode"], "sub2")
            self.assertEqual(snap["total"], 1)
            finished = self.wait_job(snap["job_id"])
        self.assertTrue(finished["finished"])
        self.assertEqual(finished["ok"], 1)
        self.assertEqual(finished["failed"], 0)
        steps = finished["accounts"][0]["steps"]
        self.assertTrue(all(step["status"] == "done" for step in steps))
        labels = [step["label"] for step in steps]
        self.assertIn("写回 Sub2", labels)
        self.assertIn("恢复调度状态", labels)
        reauth.assert_called_once()
        self.assertEqual(len(self.fake.updated_credentials), 1)
        account_id, credentials = self.fake.updated_credentials[0]
        self.assertEqual(account_id, 103)
        self.assertEqual(credentials["access_token"], "new-access")
        self.assertEqual(credentials["refresh_token"], "new-refresh")
        self.assertEqual(credentials["expires_at"], expected_epoch)
        self.assertNotIn("expires_in", credentials)
        self.assertEqual(self.fake.cleared, [103])

    def test_relogin_blocks_missing_notes_without_calling_network(self):
        with mock.patch(
            "app.jobs.reauth_account",
            return_value=fake_reauth_result("err2@b.com"),
        ) as reauth:
            resp = self.client.post(
                "/api/sub2/relogin",
                json={"group_id": 75, "only_error": True},
                headers=self.headers,
            )
            self.assertEqual(resp.status_code, 200, resp.text)
            snap = resp.json()
            self.assertEqual(snap["total"], 2)
            finished = self.wait_job(snap["job_id"])
        self.assertEqual(finished["ok"], 1)
        self.assertEqual(finished["failed"], 1)
        by_id = {item["account_id"]: item for item in finished["accounts"]}
        self.assertEqual(by_id[102]["status"], "error")
        self.assertIn("缺少账号备注", by_id[102]["message"])
        self.assertEqual(by_id[103]["status"], "done")
        self.assertEqual(reauth.call_count, 1)
        self.assertEqual(self.fake.cleared, [103])

    def test_relogin_writeback_failure_does_not_clear_error(self):
        with mock.patch(
            "app.jobs.reauth_account",
            return_value=fake_reauth_result("err2@b.com"),
        ), mock.patch.object(
            self.fake,
            "update_credentials",
            side_effect=site.Sub2Error("HTTP 403：账户字段未授权", status=403),
        ):
            resp = self.client.post(
                "/api/sub2/relogin",
                json={"account_ids": [103], "group_id": 75},
                headers=self.headers,
            )
            snap = resp.json()
            finished = self.wait_job(snap["job_id"])
        self.assertEqual(finished["failed"], 1)
        self.assertIn("写回 sub2api 失败", finished["accounts"][0]["message"])
        self.assertEqual(self.fake.cleared, [])

    def test_import_three_column_line_creates_account(self):
        three_col = "sud-new+tag@icloud.com----#Pw95E7*R8kg----DNRPXDRRIQW7CNHKJSNV7J5JZSAZWX47"
        with mock.patch(
            "app.jobs.reauth_account",
            return_value=fake_reauth_result("sud-new+tag@icloud.com"),
        ) as reauth:
            resp = self.client.post(
                "/api/sub2/import",
                json={"text": three_col, "group_id": 75},
                headers=self.headers,
            )
            self.assertEqual(resp.status_code, 200, resp.text)
            snap = resp.json()
            self.assertEqual(snap["mode"], "sub2-import")
            self.assertEqual(snap["total"], 1)
            finished = self.wait_job(snap["job_id"])
        self.assertTrue(finished["finished"])
        self.assertEqual(finished["ok"], 1)
        self.assertEqual(finished["failed"], 0)
        account = finished["accounts"][0]
        self.assertEqual(account["email"], "sud-new+tag@icloud.com")
        self.assertEqual(account["account_id"], 901)
        labels = [step["label"] for step in account["steps"]]
        self.assertIn("导入 Sub2", labels)
        self.assertTrue(all(step["status"] == "done" for step in account["steps"]))
        reauth.assert_called_once()
        self.assertEqual(len(self.fake.created), 1)
        created = self.fake.created[0]
        self.assertEqual(created["group_id"], 75)
        self.assertEqual(created["name"], "sud-new+tag@icloud.com")
        self.assertEqual(created["notes"], three_col)
        self.assertEqual(created["concurrency"], 3)
        self.assertEqual(created["credentials"]["access_token"], "new-access")
        self.assertNotIn("expires_in", created["credentials"])
        self.assertIsInstance(created["credentials"]["expires_at"], int)

    def test_import_skips_existing_and_imports_only_new(self):
        existing = note_line("a@b.com")
        alias = note_line("a+alias@b.com")
        new_line = note_line("fresh@b.com")
        with mock.patch(
            "app.jobs.reauth_account",
            return_value=fake_reauth_result("fresh@b.com"),
        ) as reauth:
            resp = self.client.post(
                "/api/sub2/import",
                json={"text": "\n".join([existing, alias, new_line]), "group_id": 75},
                headers=self.headers,
            )
            self.assertEqual(resp.status_code, 200, resp.text)
            snap = resp.json()
            self.assertEqual(snap["total"], 1)
            self.assertEqual(len(snap["errors"]), 2)
            finished = self.wait_job(snap["job_id"])
        self.assertEqual(finished["ok"], 1)
        self.assertEqual(reauth.call_count, 1)
        self.assertEqual([c["name"] for c in self.fake.created], ["fresh@b.com"])

    def test_import_without_new_accounts_rejected(self):
        resp = self.client.post(
            "/api/sub2/import",
            json={"text": note_line("a@b.com"), "group_id": 75},
            headers=self.headers,
        )
        self.assertEqual(resp.status_code, 422)
        self.assertIn("没有需要导入的新账号", resp.json()["detail"])

    def test_import_failure_reports_permission_hint(self):
        new_line = note_line("fresh@b.com")
        with mock.patch(
            "app.jobs.reauth_account",
            return_value=fake_reauth_result("fresh@b.com"),
        ), mock.patch.object(
            self.fake,
            "create_account",
            side_effect=site.Sub2Error("操作未授权（请确认受限 Key 已授予 accounts.create）", status=403),
        ):
            resp = self.client.post(
                "/api/sub2/import",
                json={"text": new_line, "group_id": 75},
                headers=self.headers,
            )
            snap = resp.json()
            finished = self.wait_job(snap["job_id"])
        self.assertEqual(finished["failed"], 1)
        self.assertIn("导入 sub2api 失败", finished["accounts"][0]["message"])
        self.assertIn("accounts.create", finished["accounts"][0]["message"])

    def test_sync_matches_plus_alias_by_base_email(self):
        resp = self.client.post(
            "/api/sub2/notes/sync",
            json={"text": note_line("a+newtag@b.com"), "group_id": 75},
            headers=self.headers,
        )
        self.assertEqual(resp.status_code, 200, resp.text)
        data = resp.json()
        self.assertEqual(data["summary"]["updated"], 1)
        self.assertEqual(self.fake.updated_notes[0][0], 101)
        self.assertIn("基础邮箱", data["items"][0]["message"])

    def test_export_notes_supports_account_ids_subset(self):
        resp = self.client.post(
            "/api/sub2/notes/export",
            json={"group_id": 75, "account_ids": [101]},
            headers=self.headers,
        )
        self.assertEqual(resp.status_code, 200, resp.text)
        data = resp.json()
        self.assertEqual(data["count"], 1)
        self.assertIn(note_line("a@b.com"), data["text"])
        self.assertNotIn("err2@b.com", data["text"])

    def test_delete_error_account(self):
        resp = self.client.post(
            "/api/sub2/accounts/delete",
            json={"account_id": 103, "group_id": 75},
            headers=self.headers,
        )
        self.assertEqual(resp.status_code, 200, resp.text)
        data = resp.json()
        self.assertTrue(data["ok"])
        self.assertEqual(data["deleted_id"], 103)
        self.assertEqual(data["email"], "err2@b.com")
        self.assertEqual(self.fake.deleted, [103])
        self.assertFalse(any(item["id"] == 103 for item in self.fake.accounts))

    def test_delete_active_account_rejected(self):
        resp = self.client.post(
            "/api/sub2/accounts/delete",
            json={"account_id": 101, "group_id": 75},
            headers=self.headers,
        )
        self.assertEqual(resp.status_code, 422)
        self.assertIn("只允许删除状态为 error", resp.json()["detail"])
        self.assertEqual(self.fake.deleted, [])

    def test_delete_account_outside_group_rejected(self):
        self.fake.accounts[2]["group_ids"] = [99]
        resp = self.client.post(
            "/api/sub2/accounts/delete",
            json={"account_id": 103, "group_id": 75},
            headers=self.headers,
        )
        self.assertEqual(resp.status_code, 422)
        self.assertIn("不在当前所选分组", resp.json()["detail"])
        self.assertEqual(self.fake.deleted, [])

    def test_export_sub2api_relogins_and_provides_downloads(self):
        def fake_reauth(line, settings, on_step=None):
            return fake_reauth_result(line.email)

        with mock.patch("app.jobs.reauth_account", side_effect=fake_reauth) as reauth:
            resp = self.client.post(
                "/api/sub2/export/sub2api",
                json={"group_id": 75},
                headers=self.headers,
            )
            self.assertEqual(resp.status_code, 200, resp.text)
            snap = resp.json()
            self.assertEqual(snap["mode"], "sub2-export")
            self.assertEqual(snap["total"], 2)
            self.assertEqual(len(snap["errors"]), 2)
            finished = self.wait_job(snap["job_id"])
        self.assertTrue(finished["finished"])
        self.assertEqual(finished["ok"], 2)
        self.assertEqual(finished["failed"], 0)
        self.assertEqual(reauth.call_count, 2)
        labels = [step["label"] for step in finished["accounts"][0]["steps"]]
        self.assertIn("生成导出文件", labels)
        self.assertTrue(
            all(step["status"] == "done" for step in finished["accounts"][0]["steps"])
        )
        self.assertEqual(
            sorted(account_id for account_id, _ in self.fake.updated_credentials),
            [101, 103],
        )
        self.assertEqual(self.fake.cleared, [103])
        download = self.client.get(
            f"/api/job/{snap['job_id']}/download/sub2-merged",
            headers=self.headers,
        )
        self.assertEqual(download.status_code, 200, download.text)
        payload = download.json()
        self.assertEqual(len(payload["accounts"]), 2)
        emails = {item["credentials"]["email"] for item in payload["accounts"]}
        self.assertEqual(emails, {"a@b.com", "err2@b.com"})
        for kind in ("sub2-single", "cpa", "cockpit"):
            bundle = self.client.get(
                f"/api/job/{snap['job_id']}/download/{kind}",
                headers=self.headers,
            )
            self.assertEqual(bundle.status_code, 200, kind)

    def test_export_sub2api_selected_only(self):
        def fake_reauth(line, settings, on_step=None):
            return fake_reauth_result(line.email)

        with mock.patch("app.jobs.reauth_account", side_effect=fake_reauth):
            resp = self.client.post(
                "/api/sub2/export/sub2api",
                json={"group_id": 75, "account_ids": [103]},
                headers=self.headers,
            )
            self.assertEqual(resp.status_code, 200, resp.text)
            snap = resp.json()
            self.assertEqual(snap["total"], 1)
            finished = self.wait_job(snap["job_id"])
        self.assertEqual(finished["accounts"][0]["account_id"], 103)
        download = self.client.get(
            f"/api/job/{snap['job_id']}/download/sub2-merged",
            headers=self.headers,
        )
        payload = download.json()
        self.assertEqual(len(payload["accounts"]), 1)
        self.assertEqual(payload["accounts"][0]["credentials"]["email"], "err2@b.com")

    def test_export_sub2api_without_usable_accounts_rejected(self):
        resp = self.client.post(
            "/api/sub2/export/sub2api",
            json={"group_id": 75, "account_ids": [102]},
            headers=self.headers,
        )
        self.assertEqual(resp.status_code, 422)
        self.assertIn("没有可重登导出的账号", resp.json()["detail"])

    def test_auto_relogin_status_and_settings(self):
        resp = self.client.get("/api/sub2/auto/status", headers=self.headers)
        self.assertEqual(resp.status_code, 200, resp.text)
        data = resp.json()
        self.assertTrue(data["enabled"])
        self.assertEqual(data["interval_minutes"], 30)
        self.assertIn("last_check_at", data["status"])

        resp = self.client.post(
            "/api/sub2/auto/settings",
            json={"enabled": False, "interval_minutes": 15},
            headers=self.headers,
        )
        self.assertEqual(resp.status_code, 200, resp.text)
        data = resp.json()
        self.assertFalse(data["enabled"])
        self.assertEqual(data["interval_minutes"], 15)
        config = site.sub2_store.get()
        self.assertFalse(config["auto_relogin_enabled"])
        self.assertEqual(config["auto_relogin_interval_minutes"], 15)

        resp = self.client.post(
            "/api/sub2/auto/settings",
            json={"enabled": True, "interval_minutes": 0},
            headers=self.headers,
        )
        self.assertEqual(resp.status_code, 422)
        self.assertEqual(site.sub2_store.get()["auto_relogin_interval_minutes"], 15)

    def test_auto_relogin_run_submits_error_accounts(self):
        def fake_reauth(line, settings, on_step=None):
            return fake_reauth_result(line.email)

        with mock.patch("app.jobs.reauth_account", side_effect=fake_reauth) as reauth:
            resp = self.client.post("/api/sub2/auto/run", json={}, headers=self.headers)
            self.assertEqual(resp.status_code, 200, resp.text)
            data = resp.json()
            status = data["status"]
            self.assertIn("1 个错误账号", status["last_check_text"])
            job_id = status["last_job_id"]
            self.assertTrue(job_id)
            self.assertEqual(status["last_job_total"], 1)
            finished = self.wait_job(job_id)
        self.assertEqual(finished["mode"], "sub2")
        self.assertEqual(finished["ok"], 1)
        self.assertEqual(reauth.call_count, 1)
        self.assertEqual(self.fake.updated_credentials[0][0], 103)
        self.assertEqual(self.fake.cleared, [103])


if __name__ == "__main__":
    unittest.main()
