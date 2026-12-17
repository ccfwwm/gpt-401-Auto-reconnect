"""自动检测 sub2api 错误账号并提交重登任务（支持多分组独立配置）。"""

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
RETRY_AFTER_ACTIVE_SECONDS = 60.0


def configured_groups(config: dict) -> list[dict]:
    groups = config.get("groups") or []
    if groups:
        return [dict(group) for group in groups]
    return [
        {
            "group_id": int(config.get("group_id") or 0),
            "name": "",
            "import_concurrency": int(config.get("import_concurrency") or 3),
            "auto_relogin_enabled": bool(
                config.get("auto_relogin_enabled", True)
            ),
            "auto_relogin_interval_minutes": int(
                config.get("auto_relogin_interval_minutes") or 30
            ),
        }
    ]


def _default_runtime() -> dict:
    return {
        "last_check_at": 0.0,
        "last_check_text": "",
        "last_check_ok": True,
        "last_job_id": "",
        "last_job_total": 0,
        "next_run_at": 0.0,
        "prev_enabled": None,
        "prev_interval": None,
    }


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
        self._runtime: dict[int, dict] = {}
        self._wake: asyncio.Event | None = None
        self._task: asyncio.Task | None = None
        self._last_skipped_active = False
        self._status = {
            "last_check_at": 0.0,
            "last_check_text": "",
            "last_check_ok": True,
            "last_job_id": "",
            "last_job_total": 0,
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

    def _update_group(self, group_id: int, **fields) -> None:
        with self._lock:
            runtime = self._runtime.setdefault(
                int(group_id),
                _default_runtime(),
            )
            runtime.update(fields)

    def _sync_schedule(
        self,
        group_id: int,
        enabled: bool,
        interval: int,
        now: float,
    ) -> float:
        with self._lock:
            runtime = self._runtime.setdefault(
                int(group_id),
                _default_runtime(),
            )
            if not enabled:
                runtime["next_run_at"] = 0.0
                runtime["prev_enabled"] = False
                runtime["prev_interval"] = interval
                return 0.0
            if (
                float(runtime.get("next_run_at") or 0.0) <= 0
                or runtime.get("prev_enabled") is False
                or (
                    runtime.get("prev_interval") is not None
                    and runtime.get("prev_interval") != interval
                )
            ):
                runtime["next_run_at"] = now + interval
            runtime["prev_enabled"] = True
            runtime["prev_interval"] = interval
            return float(runtime.get("next_run_at") or 0.0)

    def _job_info(self, job_id: str) -> dict | None:
        if not job_id:
            return None
        job = self.manager.get(job_id)
        if job is None:
            return None
        snap = job.snapshot()
        return {
            "job_id": snap["job_id"],
            "finished": snap["finished"],
            "elapsed": snap["elapsed"],
            "total": snap["total"],
            "done": snap["done"],
            "ok": snap["ok"],
            "failed": snap["failed"],
        }

    def status(self) -> dict:
        config = self.store.get()
        groups = configured_groups(config)
        with self._lock:
            runtime = {
                int(key): dict(value)
                for key, value in self._runtime.items()
            }
            data = dict(self._status)
        groups_status: list[dict] = []
        for group in groups:
            group_id = int(group.get("group_id") or 0)
            state = runtime.get(group_id) or {}
            job_id = str(state.get("last_job_id") or "")
            groups_status.append(
                {
                    "group_id": group_id,
                    "name": str(group.get("name") or ""),
                    "enabled": bool(group.get("auto_relogin_enabled", True)),
                    "interval_minutes": int(
                        group.get("auto_relogin_interval_minutes") or 30
                    ),
                    "last_check_at": float(state.get("last_check_at") or 0.0),
                    "last_check_text": str(state.get("last_check_text") or ""),
                    "last_check_ok": bool(state.get("last_check_ok", True)),
                    "last_job_id": job_id,
                    "last_job_total": int(state.get("last_job_total") or 0),
                    "next_run_at": float(state.get("next_run_at") or 0.0),
                    "last_job": self._job_info(job_id),
                }
            )
        data["last_job"] = self._job_info(str(data.get("last_job_id") or ""))
        next_values = [
            item["next_run_at"]
            for item in groups_status
            if item["enabled"] and item["next_run_at"] > 0
        ]
        data["next_run_at"] = min(next_values) if next_values else 0.0
        data["groups"] = groups_status
        return data

    @staticmethod
    def _group_label(group: dict) -> str:
        group_id = int(group.get("group_id") or 0)
        name = str(group.get("name") or "").strip()
        if name:
            return name
        return f"分组 #{group_id}" if group_id else "全部授权分组"

    @staticmethod
    def _group_text(result: dict) -> str:
        if result["error"]:
            return f"检测失败：{result['error']}"
        skipped = len(result["errors"])
        if result["items"]:
            text = f"发现 {len(result['items'])} 个错误账号，已提交自动重登"
            if skipped:
                text += f"；跳过 {skipped} 个备注无效账号"
            return text
        text = "未发现需要自动重登的错误账号"
        if skipped:
            text += f"（跳过 {skipped} 个备注无效的账号）"
        return text

    def run_check(
        self,
        group_id: int | None = None,
        *,
        due_ids: list[int] | None = None,
    ) -> dict:
        now = time.time()
        self._last_skipped_active = False
        config = self.store.get()
        groups_cfg = configured_groups(config)
        if due_ids is not None:
            wanted = {int(item) for item in due_ids}
            targets = [
                group
                for group in groups_cfg
                if int(group.get("group_id") or 0) in wanted
            ]
        elif group_id is not None and int(group_id or 0) > 0:
            wanted_id = int(group_id)
            targets = [
                group
                for group in groups_cfg
                if int(group.get("group_id") or 0) == wanted_id
            ]
            if not targets:
                targets = [
                    {
                        "group_id": wanted_id,
                        "name": "",
                        "import_concurrency": config["import_concurrency"],
                        "auto_relogin_enabled": config[
                            "auto_relogin_enabled"
                        ],
                        "auto_relogin_interval_minutes": config[
                            "auto_relogin_interval_minutes"
                        ],
                    }
                ]
        else:
            targets = groups_cfg
        if not targets:
            return self.status()

        try:
            if not config["base_url"] or not config["admin_key"]:
                text = "未配置 sub2api 地址或 Key，跳过检测"
                for group in targets:
                    self._update_group(
                        int(group.get("group_id") or 0),
                        last_check_at=now,
                        last_check_text=text,
                        last_check_ok=False,
                        last_job_id="",
                        last_job_total=0,
                    )
                self._update(
                    last_check_at=now,
                    last_check_text=text,
                    last_check_ok=False,
                    last_job_id="",
                    last_job_total=0,
                )
                return self.status()
            if self.manager.has_active_jobs(SUB2_ACTIVE_MODES):
                text = "已有 Sub2 任务在运行，本次跳过"
                self._last_skipped_active = True
                for group in targets:
                    self._update_group(
                        int(group.get("group_id") or 0),
                        last_check_at=now,
                        last_check_text=text,
                        last_check_ok=True,
                    )
                self._update(
                    last_check_at=now,
                    last_check_text=text,
                    last_check_ok=True,
                )
                return self.status()
            client = self.client_factory(config)
            results: list[dict] = []
            seen_accounts: set[str] = set()
            for group in targets:
                group_id = int(group.get("group_id") or 0)
                label = self._group_label(group)
                result = {
                    "group_id": group_id,
                    "label": label,
                    "error": "",
                    "items": [],
                    "errors": [],
                }
                try:
                    accounts = client.list_accounts(group_id=group_id)
                except Sub2Error as exc:
                    result["error"] = str(exc)
                    results.append(result)
                    continue
                for account in accounts:
                    if str(account.get("status") or "") != "error":
                        continue
                    item = relogin_item(account)
                    if item["line"] is None:
                        result["errors"].append(
                            f"{item['email']}：{item['error']}"
                        )
                        continue
                    dedupe_key = (
                        f"id:{item['account_id']}"
                        if item.get("account_id")
                        else f"email:{str(item.get('email') or '').lower()}"
                    )
                    if dedupe_key in seen_accounts:
                        result["errors"].append(
                            f"{item['email']}：已在其他分组处理，已跳过"
                        )
                        continue
                    seen_accounts.add(dedupe_key)
                    result["items"].append(item)
                results.append(result)

            all_items = [
                item for result in results for item in result["items"]
            ]
            failed = [result for result in results if result["error"]]
            multi = len(results) > 1
            job_errors: list[str] = []
            for result in results:
                for text in result["errors"]:
                    job_errors.append(
                        f"[{result['label']}] {text}" if multi else text
                    )
            if all_items:
                job = self.manager.create_sub2_job(
                    all_items,
                    client=client,
                    owner_ip="auto-relogin",
                    errors=job_errors,
                )
                for result in results:
                    if result["error"]:
                        ok = False
                        job_id = ""
                        job_total = 0
                    elif result["items"]:
                        ok = True
                        job_id = job.job_id
                        job_total = len(result["items"])
                    else:
                        ok = True
                        job_id = ""
                        job_total = 0
                    self._update_group(
                        result["group_id"],
                        last_check_at=now,
                        last_check_text=self._group_text(result),
                        last_check_ok=ok,
                        last_job_id=job_id,
                        last_job_total=job_total,
                    )
                if not multi:
                    result = results[0]
                    global_text = self._group_text(result)
                    ok = not result["error"]
                else:
                    parts = []
                    for result in results:
                        if result["error"]:
                            parts.append(f"{result['label']} 检测失败")
                        elif result["items"]:
                            parts.append(
                                f"{result['label']} {len(result['items'])} 个"
                            )
                        else:
                            parts.append(f"{result['label']} 无错误")
                    global_text = (
                        f"发现 {len(all_items)} 个错误账号，已提交自动重登（"
                        + "，".join(parts)
                        + "）"
                    )
                    skipped = sum(
                        len(result["errors"]) for result in results
                    )
                    if skipped:
                        global_text += f"；跳过 {skipped} 个备注无效账号"
                    ok = not failed
                self._update(
                    last_check_at=now,
                    last_check_text=global_text,
                    last_check_ok=ok,
                    last_job_id=job.job_id,
                    last_job_total=len(all_items),
                )
                return self.status()

            for result in results:
                self._update_group(
                    result["group_id"],
                    last_check_at=now,
                    last_check_text=self._group_text(result),
                    last_check_ok=not bool(result["error"]),
                    last_job_id="",
                    last_job_total=0,
                )
            if not multi:
                result = results[0]
                global_text = self._group_text(result)
                ok = not result["error"]
            else:
                skipped = sum(len(result["errors"]) for result in results)
                if failed:
                    first = failed[0]
                    global_text = f"检测失败：{first['label']}：{first['error']}"
                    if len(failed) > 1:
                        global_text += f" 等 {len(failed)} 个分组检测失败"
                    ok = False
                else:
                    global_text = (
                        f"未发现需要自动重登的错误账号（{len(results)} 个分组）"
                    )
                    if skipped:
                        global_text += f"；跳过 {skipped} 个备注无效账号"
                    ok = True
            self._update(
                last_check_at=now,
                last_check_text=global_text,
                last_check_ok=ok,
                last_job_id="",
                last_job_total=0,
            )
            return self.status()
        except Sub2Error as exc:
            text = f"检测失败：{exc}"
            for group in targets:
                self._update_group(
                    int(group.get("group_id") or 0),
                    last_check_at=now,
                    last_check_text=text,
                    last_check_ok=False,
                )
            self._update(
                last_check_at=now,
                last_check_text=text,
                last_check_ok=False,
            )
            return self.status()
        except Exception as exc:  # noqa: BLE001 - 后台任务不崩溃
            text = f"内部错误：{type(exc).__name__}"
            for group in targets:
                self._update_group(
                    int(group.get("group_id") or 0),
                    last_check_at=now,
                    last_check_text=text,
                    last_check_ok=False,
                )
            self._update(
                last_check_at=now,
                last_check_text=text,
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
        while True:
            config = self.store.get()
            groups = configured_groups(config)
            now = time.time()
            current_ids = {int(group.get("group_id") or 0) for group in groups}
            with self._lock:
                for key in list(self._runtime):
                    if int(key) not in current_ids:
                        self._runtime.pop(key, None)
            due_ids: list[int] = []
            earliest: float | None = None
            for group in groups:
                group_id = int(group.get("group_id") or 0)
                enabled = bool(group.get("auto_relogin_enabled", True))
                interval = (
                    max(
                        1,
                        int(
                            group.get(
                                "auto_relogin_interval_minutes"
                            )
                            or 30,
                        ),
                    )
                    * 60
                )
                next_run = self._sync_schedule(
                    group_id,
                    enabled,
                    interval,
                    now,
                )
                if not enabled:
                    continue
                if next_run <= time.time():
                    due_ids.append(group_id)
                elif earliest is None or next_run < earliest:
                    earliest = next_run
            if due_ids:
                await asyncio.to_thread(self.run_check, due_ids=due_ids)
                skipped_active = self._last_skipped_active
                after = time.time()
                groups_by_id = {
                    int(group.get("group_id") or 0): group
                    for group in configured_groups(self.store.get())
                }
                for group_id in due_ids:
                    group = groups_by_id.get(group_id) or {}
                    enabled = bool(group.get("auto_relogin_enabled", True))
                    interval = (
                        max(
                            1,
                            int(
                                group.get(
                                    "auto_relogin_interval_minutes"
                                )
                                or 30,
                            ),
                        )
                        * 60
                    )
                    with self._lock:
                        runtime = self._runtime.setdefault(
                            group_id,
                            _default_runtime(),
                        )
                        if not enabled:
                            runtime["next_run_at"] = 0.0
                        elif skipped_active:
                            runtime["next_run_at"] = after + min(
                                RETRY_AFTER_ACTIVE_SECONDS,
                                float(interval),
                            )
                        else:
                            runtime["next_run_at"] = after + interval
                continue
            if earliest is None:
                await self._wait(None)
                continue
            wait_for = earliest - time.time()
            if wait_for > 0:
                woke = await self._wait(wait_for)
                if woke:
                    continue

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
