"""sub2api 客户端与配置存储测试（全部使用假 HTTP / 临时目录）。"""

from __future__ import annotations

import json
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

from app.sub2api import (
    Sub2Client,
    Sub2Error,
    credentials_from_reauth,
    normalize_base_url,
)
from app.sub2store import Sub2ConfigStore, mask_key


class FakeResponse:
    def __init__(self, status_code=200, payload=None, text=None):
        self.status_code = status_code
        self._payload = payload
        self.text = text if text is not None else json.dumps(payload or {})

    def json(self):
        if self._payload is None:
            raise ValueError("not json")
        return self._payload


class FakeSession:
    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []
        self.headers = {}

    def request(self, method, url, params=None, json=None, timeout=None):
        self.calls.append(
            {
                "method": method,
                "url": url,
                "params": params,
                "json": json,
                "timeout": timeout,
            }
        )
        response = self.responses.pop(0)
        if isinstance(response, Exception):
            raise response
        return response


def make_client(responses, base="https://sub2.example.com", key="adm_sc_test"):
    client = Sub2Client(base, key)
    client.session = FakeSession(responses)
    return client


class NormalizeTests(unittest.TestCase):
    def test_base_url_appends_api_v1(self):
        self.assertEqual(
            normalize_base_url("https://code.aicodeme.xyz/"),
            "https://code.aicodeme.xyz/api/v1",
        )
        self.assertEqual(
            normalize_base_url("https://code.aicodeme.xyz/api/v1/"),
            "https://code.aicodeme.xyz/api/v1",
        )

    def test_base_url_rejects_invalid(self):
        for value in ("", "code.aicodeme.xyz", "ftp://x", "javascript:alert(1)"):
            with self.assertRaises(Sub2Error):
                normalize_base_url(value)


class CredentialsTests(unittest.TestCase):
    def test_extracts_allowed_fields_and_epoch_expiry(self):
        result = {
            "expires_at": "2026-12-17T00:00:00Z",
            "payloads": {
                "sub2api": {
                    "accounts": [
                        {
                            "credentials": {
                                "access_token": "new-access",
                                "refresh_token": "new-refresh",
                                "id_token": "new-id",
                                "chatgpt_account_id": "acct-1",
                                "chatgpt_user_id": "user-1",
                                "email": "a@b.com",
                                "plan_type": "plus",
                                "expires_at": "2026-12-17T00:00:00Z",
                                "expires_in": 3600,
                                "unknown": "skip-me",
                            }
                        }
                    ]
                }
            },
        }
        creds = credentials_from_reauth(result)
        expected_epoch = int(
            datetime(2026, 12, 17, tzinfo=timezone.utc).timestamp()
        )
        self.assertEqual(creds["access_token"], "new-access")
        self.assertEqual(creds["refresh_token"], "new-refresh")
        self.assertEqual(creds["expires_at"], expected_epoch)
        self.assertIsInstance(creds["expires_at"], int)
        self.assertNotIn("expires_in", creds)
        self.assertNotIn("unknown", creds)

    def test_missing_access_token_raises(self):
        with self.assertRaises(Sub2Error):
            credentials_from_reauth({"payloads": {"sub2api": {"accounts": []}}})


class ClientTests(unittest.TestCase):
    def test_list_accounts_paginates_with_group_filter(self):
        client = make_client(
            [
                FakeResponse(
                    payload={
                        "code": 0,
                        "data": {"items": [{"id": 1}, {"id": 2}], "total": 3, "pages": 2},
                    }
                ),
                FakeResponse(
                    payload={
                        "code": 0,
                        "data": {"items": [{"id": 3}], "total": 3, "pages": 2},
                    }
                ),
            ]
        )
        client.session.headers["x-api-key"] = client.admin_key
        accounts = client.list_accounts(group_id=75, status="error")
        self.assertEqual([item["id"] for item in accounts], [1, 2, 3])
        self.assertEqual(len(client.session.calls), 2)
        first = client.session.calls[0]
        self.assertEqual(first["method"], "GET")
        self.assertTrue(first["url"].endswith("/api/v1/admin/accounts"))
        self.assertEqual(first["params"]["group"], 75)
        self.assertEqual(first["params"]["status"], "error")
        self.assertEqual(client.session.calls[1]["params"]["page"], 2)
        self.assertEqual(client.admin_key, "adm_sc_test")

    def test_list_groups_reads_items_envelope(self):
        client = make_client(
            [
                FakeResponse(
                    payload={
                        "code": 0,
                        "data": {
                            "items": [
                                {"id": 75, "name": "g", "platform": "openai", "status": "active", "extra": 1}
                            ],
                            "total": 1,
                            "pages": 1,
                        },
                    }
                )
            ]
        )
        groups = client.list_groups()
        self.assertEqual(
            groups,
            [{"id": 75, "name": "g", "platform": "openai", "status": "active"}],
        )

    def test_update_notes_and_credentials_payloads(self):
        client = make_client(
            [
                FakeResponse(payload={"code": 0, "data": {"id": 5, "status": "active"}}),
                FakeResponse(payload={"code": 0, "data": {"id": 5, "status": "active"}}),
                FakeResponse(payload={"code": 0, "data": {"id": 5}}),
            ]
        )
        client.update_notes(5, "line")
        client.update_credentials(5, {"access_token": "a", "expires_at": 123})
        client.clear_error(5)
        calls = client.session.calls
        self.assertEqual(calls[0]["method"], "PUT")
        self.assertEqual(calls[0]["url"], "https://sub2.example.com/api/v1/admin/accounts/5")
        self.assertEqual(calls[0]["json"], {"notes": "line"})
        self.assertEqual(calls[1]["json"], {"credentials": {"access_token": "a", "expires_at": 123}})
        self.assertEqual(calls[2]["method"], "POST")
        self.assertTrue(calls[2]["url"].endswith("/accounts/5/clear-error"))

    def test_create_account_payload_and_forbidden_hint(self):
        client = make_client(
            [
                FakeResponse(payload={"code": 0, "data": {"id": 9001, "status": "active"}}),
                FakeResponse(403, payload={"code": 403, "message": "操作未授权"}),
            ]
        )
        created = client.create_account(
            group_id=75,
            name="new@b.com",
            notes="new@b.com----pw----SECRET",
            credentials={"access_token": "a", "refresh_token": "r"},
        )
        self.assertEqual(created["id"], 9001)
        call = client.session.calls[0]
        self.assertEqual(call["method"], "POST")
        self.assertTrue(call["url"].endswith("/api/v1/admin/accounts"))
        self.assertEqual(
            call["json"],
            {
                "name": "new@b.com",
                "notes": "new@b.com----pw----SECRET",
                "platform": "openai",
                "type": "oauth",
                "credentials": {"access_token": "a", "refresh_token": "r"},
                "group_ids": [75],
                "concurrency": 3,
            },
        )
        client2 = make_client(
            [FakeResponse(payload={"code": 0, "data": {"id": 9002, "status": "active"}})]
        )
        client2.create_account(
            group_id=75,
            name="x@b.com",
            notes="",
            credentials={"access_token": "a"},
            concurrency=6,
        )
        self.assertEqual(client2.session.calls[0]["json"]["concurrency"], 6)
        with self.assertRaises(Sub2Error) as ctx:
            client.create_account(
                group_id=75,
                name="x@b.com",
                notes="",
                credentials={"access_token": "a"},
            )
        self.assertEqual(ctx.exception.status, 403)
        self.assertIn("accounts.create", str(ctx.exception))

    def test_create_account_requires_group(self):
        client = make_client([])
        with self.assertRaises(Sub2Error):
            client.create_account(group_id=0, name="x@b.com", notes="", credentials={})

    def test_delete_account_request_and_forbidden_hint(self):
        client = make_client(
            [
                FakeResponse(payload={"code": 0, "data": {"id": 5, "status": "error"}}),
                FakeResponse(403, payload={"code": 403, "message": "操作未授权"}),
            ]
        )
        client.delete_account(5)
        call = client.session.calls[0]
        self.assertEqual(call["method"], "DELETE")
        self.assertTrue(call["url"].endswith("/api/v1/admin/accounts/5"))
        with self.assertRaises(Sub2Error) as ctx:
            client.delete_account(5)
        self.assertEqual(ctx.exception.status, 403)
        self.assertIn("accounts.delete", str(ctx.exception))

    def test_http_error_message_from_envelope(self):
        client = make_client(
            [FakeResponse(403, payload={"code": 403, "message": "账户字段未授权"})]
        )
        with self.assertRaises(Sub2Error) as ctx:
            client.update_notes(5, "x")
        self.assertEqual(ctx.exception.status, 403)
        self.assertIn("账户字段未授权", str(ctx.exception))

    def test_network_error_wrapped(self):
        import requests

        client = make_client([requests.ConnectionError("boom")])
        with self.assertRaises(Sub2Error) as ctx:
            client.list_accounts()
        self.assertIn("连接 sub2api 失败", str(ctx.exception))


class StoreTests(unittest.TestCase):
    def test_save_public_mask_and_clear(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "sub2_config.json"
            store = Sub2ConfigStore(
                path,
                env_base_url="https://env.example.com",
                env_admin_key="adm_sc_env_secret_key_123456",
                env_group_id=9,
            )
            self.assertEqual(store.get()["base_url"], "https://env.example.com")
            self.assertEqual(store.public()["group_id"], 9)
            self.assertTrue(store.public()["key_configured"])
            self.assertNotIn("adm_sc_env_secret_key_123456", store.public()["key_masked"])

            store.save(
                base_url="https://code.aicodeme.xyz/",
                admin_key="adm_sc_saved_secret_key_abcdef",
                group_id=75,
            )
            config = store.get()
            self.assertEqual(config["base_url"], "https://code.aicodeme.xyz")
            self.assertEqual(config["group_id"], 75)
            self.assertEqual(config["admin_key"], "adm_sc_saved_secret_key_abcdef")

            # 留空 key 不清除已有 key
            store.save(base_url="https://code.aicodeme.xyz", admin_key=None, group_id=75)
            self.assertEqual(store.get()["admin_key"], "adm_sc_saved_secret_key_abcdef")

            store.save(clear_key=True)
            self.assertEqual(store.get()["admin_key"], "")
            self.assertFalse(store.public()["key_configured"])

    def test_import_concurrency_and_auto_relogin_defaults_and_save(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "sub2_config.json"
            store = Sub2ConfigStore(path)
            config = store.get()
            self.assertEqual(config["import_concurrency"], 3)
            self.assertTrue(config["auto_relogin_enabled"])
            self.assertEqual(config["auto_relogin_interval_minutes"], 30)

            store.save(import_concurrency=5)
            self.assertEqual(store.get()["import_concurrency"], 5)
            store.save(auto_relogin_enabled=False, auto_relogin_interval_minutes=15)
            config = store.get()
            self.assertFalse(config["auto_relogin_enabled"])
            self.assertEqual(config["auto_relogin_interval_minutes"], 15)
            self.assertEqual(config["import_concurrency"], 5)

            public = store.public()
            self.assertEqual(public["import_concurrency"], 5)
            self.assertFalse(public["auto_relogin_enabled"])
            self.assertEqual(public["auto_relogin_interval_minutes"], 15)

            # 不传参数时保持已保存值
            store.save(base_url="https://code.aicodeme.xyz")
            config = store.get()
            self.assertEqual(config["import_concurrency"], 5)
            self.assertFalse(config["auto_relogin_enabled"])
            self.assertEqual(config["base_url"], "https://code.aicodeme.xyz")

    def test_groups_save_migration_and_clear_key_preserves_groups(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "sub2_config.json"
            path.write_text(
                json.dumps(
                    {
                        "base_url": "https://code.aicodeme.xyz",
                        "admin_key": "adm_sc_legacy_secret_key_123456",
                        "group_id": 75,
                        "import_concurrency": 4,
                        "auto_relogin_enabled": False,
                        "auto_relogin_interval_minutes": 20,
                    }
                ),
                encoding="utf-8",
            )
            store = Sub2ConfigStore(path)
            config = store.get()
            self.assertEqual(len(config["groups"]), 1)
            self.assertEqual(config["groups"][0]["group_id"], 75)
            self.assertEqual(config["groups"][0]["import_concurrency"], 4)
            self.assertFalse(config["groups"][0]["auto_relogin_enabled"])
            self.assertEqual(
                config["groups"][0]["auto_relogin_interval_minutes"], 20
            )

            store.save(
                groups=[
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
                ]
            )
            config = store.get()
            self.assertEqual(
                [group["group_id"] for group in config["groups"]], [75, 76]
            )
            self.assertEqual(config["group_id"], 75)
            self.assertEqual(config["import_concurrency"], 5)
            self.assertTrue(config["auto_relogin_enabled"])
            self.assertEqual(config["auto_relogin_interval_minutes"], 45)
            self.assertEqual(config["groups"][1]["name"], "备用分组")
            self.assertEqual(config["groups"][1]["import_concurrency"], 2)
            self.assertFalse(config["groups"][1]["auto_relogin_enabled"])

            # 旧版全局并发参数只更新当前主分组
            store.save(import_concurrency=7)
            config = store.get()
            self.assertEqual(config["groups"][0]["import_concurrency"], 7)
            self.assertEqual(config["groups"][1]["import_concurrency"], 2)

            # 旧版自动重登参数同步到全部分组
            store.save(
                auto_relogin_enabled=True,
                auto_relogin_interval_minutes=60,
            )
            config = store.get()
            self.assertTrue(
                all(group["auto_relogin_enabled"] for group in config["groups"])
            )
            self.assertTrue(
                all(
                    group["auto_relogin_interval_minutes"] == 60
                    for group in config["groups"]
                )
            )

            store.save(clear_key=True)
            public = store.public()
            self.assertFalse(public["key_configured"])
            self.assertEqual(
                [group["group_id"] for group in public["groups"]], [75, 76]
            )

    def test_mask_key(self):
        self.assertEqual(mask_key(""), "")
        masked = mask_key("adm_sc_abcdefghijklmnopqrstuvwxyz")
        self.assertTrue(masked.startswith("adm_sc_a"))
        self.assertTrue(masked.endswith("wxyz"))
        self.assertNotIn("efghijklmnopqrstuv", masked)


if __name__ == "__main__":
    unittest.main()
