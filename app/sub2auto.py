"""自动检测 sub2api 错误账号并提交重登任务。"""

from __future__ import annotations

import asyncio
import threading
import time

from .config import Settings
from .jobs import MODE_SUB2, MODE_SUB2_EXPORT, MODE_SUB2_IMPORT
from .sub2api import Sub2Client, Sub2Error
from .sub2notes import relogin_item
from .sub2store import Sub2ConfigStore

SUB2_ACTIVE_MODES = {MODE_SUB2, MODE_SUB2_IMPORT, MODE_SUB2_EXPORT}


class AutoReloginScheduler:
    def __init__(
        self,
        store: Sub2ConfigStore,
        settings: Settings,
        manager,
        *,
        client_factory=None,
    ):
        self.store = store
        self.settings = settings
        self.manager = manager
        self.client_factory = client_factory or self._default_client
        self._lock = threading.Lock()
        self._wake: asyncio.Event | None = None
        self._task: asyncio.Task | None = None
        self._status = {
            "last_check_at": 0.0,
            "last_check_text": "",
            "last_check_ok": True,
            "last_job_id": "",
            "last_job_total": 0,
            "next_run_at": 0.0,
        }

    def _default_client(self, config: dict) -> Sub2Client:
        return Sub2Client(
            config["base_url"],
            config["admin_key"],
            timeout=self.settings.sub2_timeout_seconds,
        )

    def _update(self, **fields) -> None:
        with self._lock:
            self._status.update(fields)

    def status(self) -> dict:
        with self._lock:
            data = dict(self._status)
        job_info = None
        job_id = str(data.get("last_job_id") or "")
        if job_id:
            job = self.manager.get(job_id)
            if job is not None:
                snap = job.snapshot()
                job_info = {
                    "job_id": snap["job_id"],
                    "finished": snap["finished"],
                    "elapsed": snap["elapsed"],
                    "total": snap["total"],
                    "done": snap["done"],
                    "ok": snap["ok"],
                    "failed": snap["failed"],
                }
        data["last_job"] = job_info
        return data

    def run_check(self) -> dict:
        now = time.time()
        config = self.store.get()
        try:
            if not config["base_url"] or not config["admin_key"]:
                self._update(
                    last_check_at=now,
                    last_check_text="未配置 sub2api 地址或 Key，跳过检测",
                    last_check_ok=False,
                    last_job_id="",
                    last_job_total=0,
                )
                return self.status()
            if self.manager.has_active_jobs(SUB2_ACTIVE_MODES):
                self._update(
                    last_check_at=now,
                    last_check_text="已有 Sub2 任务在运行，本次跳过",
                    last_check_ok=True,
                )
                return self.status()
            client = self.client_factory(config)
            accounts = client.list_accounts(
                group_id=int(config.get("group_id") or 0)
            )
            items: list[dict] = []
            errors: list[str] = []
            for account in accounts:
                if str(account.get("status") or "") != "error":
                    continue
                item = relogin_item(account)
                if item["line"] is None:
                    errors.append(f"{item['email']}：{item['error']}")
                    continue
                items.append(item)
            if not items:
                text = "未发现需要自动重登的错误账号"
                if errors:
                    text += f"（跳过 {len(errors)} 个备注无效的账号）"
                self._update(
                    last_check_at=now,
                    last_check_text=text,
                    last_check_ok=True,
                    last_job_id="",
                    last_job_total=0,
                )
                return self.status()
            job = self.manager.create_sub2_job(
                items,
                client=client,
                owner_ip="auto-relogin",
                errors=errors,
            )
            text = f"发现 {len(items)} 个错误账号，已提交自动重登"
            if errors:
                text += f"；跳过 {len(errors)} 个备注无效账号"
            self._update(
                last_check_at=now,
                last_check_text=text,
                last_check_ok=True,
                last_job_id=job.job_id,
                last_job_total=len(items),
            )
        except Sub2Error as exc:
            self._update(
                last_check_at=now,
                last_check_text=f"检测失败：{exc}",
                last_check_ok=False,
            )
        except Exception as exc:  # noqa: BLE001 - 后台任务不崩溃
            self._update(
                last_check_at=now,
                last_check_text=f"内部错误：{type(exc).__name__}",
                last_check_ok=False,
            )
        return self.status()

    def notify(self) -> None:
        event = self._wake
        if event is not None:
            try:
                event.set()
            except RuntimeError:
                pass

    def _event(self) -> asyncio.Event:
        if self._wake is None:
            self._wake = asyncio.Event()
        return self._wake

    async def _wait(self, timeout: float | None) -> bool:
        event = self._event()
        event.clear()
        try:
            if timeout is None:
                await event.wait()
                return True
            await asyncio.wait_for(event.wait(), timeout=max(0.0, timeout))
            return True
        except asyncio.TimeoutError:
            return False

    async def _loop(self) -> None:
        next_run = 0.0
        prev_enabled: bool | None = None
        prev_interval: int | None = None
        while True:
            config = self.store.get()
            now = time.time()
            enabled = bool(config["auto_relogin_enabled"])
            interval = max(1, int(config["auto_relogin_interval_minutes"])) * 60
            if not enabled:
                next_run = 0.0
                prev_enabled = False
                prev_interval = interval
                self._update(next_run_at=0.0)
                await self._wait(None)
                continue
            if (
                next_run <= 0
                or prev_enabled is False
                or (prev_interval is not None and prev_interval != interval)
            ):
                next_run = now + interval
            prev_enabled = True
            prev_interval = interval
            self._update(next_run_at=next_run)
            wait_for = next_run - time.time()
            if wait_for > 0:
                woke = await self._wait(wait_for)
                if woke:
                    continue
            await asyncio.to_thread(self.run_check)
            config = self.store.get()
            interval = max(1, int(config["auto_relogin_interval_minutes"])) * 60
            next_run = time.time() + interval
            self._update(next_run_at=next_run)

    def start(self) -> None:
        if self._task is None or self._task.done():
            self._wake = asyncio.Event()
            self._task = asyncio.create_task(self._loop())

    async def stop(self) -> None:
        task = self._task
        self._task = None
        if task is not None:
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
