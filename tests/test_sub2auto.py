"""自动错误重登调度器测试（临时配置 + 假客户端 / 假任务管理器）。"""

from __future__ import annotations

import asyncio
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from app.jobs import MODE_SUB2
from app.sub2auto import AutoReloginScheduler
from app.sub2api import Sub2Error
from app.sub2store import Sub2ConfigStore

SECRET = "ABCDEFGHIJKLMNOPQRSTUVWXYZ234567"
NOTE = f"err@b.com----pw----{SECRET}"
SETTINGS = SimpleNamespace(sub2_timeout_seconds=30)


class FakeClient:
    def __init__(self, accounts, error=None):
        self.accounts = accounts
        self.error = error
        self.calls = []

    def list_accounts(self, *, group_id=0, status="", search="", page_size=100):
        self.calls.append({"group_id": group_id})
        if self.error:
            raise self.error
        return list(self.accounts)


class FakeJob:
    def __init__(self, job_id, total):
        self.job_id = job_id
        self.total = total
        self.finished = False

    def snapshot(self):
        return {
            "job_id": self.job_id,
            "finished": self.finished,
            "elapsed": 1.2,
            "total": self.total,
            "done": self.total if self.finished else 0,
            "ok": self.total if self.finished else 0,
            "failed": 0,
        }


class FakeManager:
    def __init__(self, active=False):
        self.active = active
        self.created = []
        self.jobs = {}

    def has_active_jobs(self, modes=None):
        return self.active

    def create_sub2_job(self, items, *, client, owner_ip="", errors=None):
        job = FakeJob(f"job-{len(self.created) + 1}", len(items))
        self.jobs[job.job_id] = job
        self.created.append(
            {
                "items": list(items),
                "client": client,
                "owner_ip": owner_ip,
                "errors": list(errors or []),
                "job": job,
            }
        )
        return job

    def get(self, job_id):
        return self.jobs.get(job_id)


def account(account_id, email, status="error", notes=NOTE):
    return {
        "id": account_id,
        "name": email,
        "status": status,
        "schedulable": True,
        "group_ids": [75],
        "credentials": {"email": email},
        "extra": {"email": email},
        "notes": notes,
    }


class SchedulerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = Sub2ConfigStore(Path(self.tmp.name) / "sub2_config.json")

    def tearDown(self):
        self.tmp.cleanup()

    def test_missing_config_skips_without_client(self):
        called = []
        scheduler = AutoReloginScheduler(
            self.store,
            SETTINGS,
            FakeManager(),
            client_factory=lambda cfg: called.append(cfg),
        )
        status = scheduler.run_check()
        self.assertFalse(status["last_check_ok"])
        self.assertIn("未配置", status["last_check_text"])
        self.assertEqual(called, [])

    def test_skips_when_sub2_job_active(self):
        self.store.save(base_url="https://sub2.example.com", admin_key="adm_sc_x")
        manager = FakeManager(active=True)
        scheduler = AutoReloginScheduler(
            self.store,
            SETTINGS,
            manager,
            client_factory=lambda cfg: FakeClient([]),
        )
        status = scheduler.run_check()
        self.assertTrue(status["last_check_ok"])
        self.assertIn("已有 Sub2 任务", status["last_check_text"])
        self.assertEqual(manager.created, [])

    def test_submits_only_reloginable_error_accounts(self):
        self.store.save(
            base_url="https://sub2.example.com",
            admin_key="adm_sc_x",
            group_id=75,
        )
        accounts = [
            account(1, "active@b.com", status="active"),
            account(2, "err@b.com", status="error", notes=NOTE),
            account(3, "nonotes@b.com", status="error", notes=""),
            account(4, "bad@b.com", status="error", notes="纯文字备注"),
        ]
        client = FakeClient(accounts)
        manager = FakeManager()
        scheduler = AutoReloginScheduler(
            self.store,
            SETTINGS,
            manager,
            client_factory=lambda cfg: client,
        )
        status = scheduler.run_check()
        self.assertTrue(status["last_check_ok"])
        self.assertIn("1 个错误账号", status["last_check_text"])
        self.assertEqual(client.calls, [{"group_id": 75}])
        self.assertEqual(len(manager.created), 1)
        created = manager.created[0]
        self.assertEqual(created["owner_ip"], "auto-relogin")
        self.assertEqual([item["email"] for item in created["items"]], ["err@b.com"])
        self.assertEqual(created["items"][0]["account_id"], 2)
        self.assertEqual(len(created["errors"]), 2)
        self.assertEqual(status["last_job_id"], created["job"].job_id)
        self.assertEqual(status["last_job_total"], 1)
        self.assertEqual(status["last_job"]["total"], 1)

    def test_no_error_accounts_does_not_submit_job(self):
        self.store.save(base_url="https://sub2.example.com", admin_key="adm_sc_x")
        manager = FakeManager()
        scheduler = AutoReloginScheduler(
            self.store,
            SETTINGS,
            manager,
            client_factory=lambda cfg: FakeClient(
                [account(1, "ok@b.com", status="active")]
            ),
        )
        status = scheduler.run_check()
        self.assertTrue(status["last_check_ok"])
        self.assertIn("未发现", status["last_check_text"])
        self.assertEqual(manager.created, [])
        self.assertEqual(status["last_job_id"], "")

    def test_sub2_error_reported(self):
        self.store.save(base_url="https://sub2.example.com", admin_key="adm_sc_x")
        scheduler = AutoReloginScheduler(
            self.store,
            SETTINGS,
            FakeManager(),
            client_factory=lambda cfg: FakeClient(
                [],
                error=Sub2Error("连接 sub2api 失败", status=502),
            ),
        )
        status = scheduler.run_check()
        self.assertFalse(status["last_check_ok"])
        self.assertIn("检测失败", status["last_check_text"])


class SchedulerLoopTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = Sub2ConfigStore(Path(self.tmp.name) / "sub2_config.json")
        self.store.save(base_url="https://sub2.example.com", admin_key="adm_sc_x")

    async def asyncTearDown(self):
        self.tmp.cleanup()

    async def test_schedule_respects_interval_toggle_and_disable(self):
        scheduler = AutoReloginScheduler(
            self.store,
            SETTINGS,
            FakeManager(),
            client_factory=lambda cfg: FakeClient([]),
        )
        scheduler.start()
        try:
            await asyncio.sleep(0.05)
            first = scheduler.status()["next_run_at"]
            self.assertGreater(first, time.time() + 1700)

            self.store.save(auto_relogin_interval_minutes=15)
            scheduler.notify()
            await asyncio.sleep(0.05)
            second = scheduler.status()["next_run_at"]
            self.assertGreater(second, time.time() + 850)
            self.assertLess(second, time.time() + 950)

            self.store.save(auto_relogin_enabled=False)
            scheduler.notify()
            await asyncio.sleep(0.05)
            self.assertEqual(scheduler.status()["next_run_at"], 0.0)
        finally:
            await scheduler.stop()


if __name__ == "__main__":
    unittest.main()
