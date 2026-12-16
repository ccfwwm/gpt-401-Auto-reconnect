"""sub2api 对接配置：页面保存到 data_dir/sub2_config.json，环境变量作为兜底。"""

from __future__ import annotations

import json
import os
import threading
from pathlib import Path


def mask_key(key: str) -> str:
    text = str(key or "").strip()
    if not text:
        return ""
    if len(text) <= 12:
        return "••••••"
    return f"{text[:8]}…{text[-4:]}"


class Sub2ConfigStore:
    def __init__(
        self,
        path: Path,
        *,
        env_base_url: str = "",
        env_admin_key: str = "",
        env_group_id: int = 0,
    ):
        self.path = Path(path)
        self.lock = threading.Lock()
        self.defaults = {
            "base_url": str(env_base_url or "").strip().rstrip("/"),
            "admin_key": str(env_admin_key or "").strip(),
            "group_id": int(env_group_id or 0),
        }

    def _read_file(self) -> dict:
        try:
            raw = self.path.read_text(encoding="utf-8")
        except OSError:
            return {}
        try:
            data = json.loads(raw)
        except ValueError:
            return {}
        return data if isinstance(data, dict) else {}

    @staticmethod
    def _normalize(data: dict, defaults: dict) -> dict:
        base_url = str(data.get("base_url") or defaults.get("base_url") or "").strip().rstrip("/")
        if "admin_key" in data and data.get("admin_key") is not None:
            admin_key = str(data.get("admin_key") or "").strip()
        else:
            admin_key = str(defaults.get("admin_key") or "").strip()
        raw_group = data.get("group_id")
        if raw_group is None or raw_group == "":
            raw_group = defaults.get("group_id") or 0
        try:
            group_id = max(0, int(raw_group or 0))
        except (TypeError, ValueError):
            group_id = 0
        return {"base_url": base_url, "admin_key": admin_key, "group_id": group_id}

    def get(self) -> dict:
        with self.lock:
            stored = self._read_file()
            return self._normalize(stored, self.defaults)

    def public(self) -> dict:
        config = self.get()
        return {
            "base_url": config["base_url"],
            "group_id": config["group_id"],
            "key_configured": bool(config["admin_key"]),
            "key_masked": mask_key(config["admin_key"]),
        }

    def save(
        self,
        *,
        base_url: str | None = None,
        admin_key: str | None = None,
        group_id: int | None = None,
        clear_key: bool = False,
    ) -> dict:
        with self.lock:
            current = self._normalize(self._read_file(), self.defaults)
            if base_url is not None:
                current["base_url"] = str(base_url).strip().rstrip("/")
            if clear_key:
                current["admin_key"] = ""
            elif admin_key:
                current["admin_key"] = str(admin_key).strip()
            if group_id is not None:
                current["group_id"] = max(0, int(group_id or 0))
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_suffix(self.path.suffix + ".tmp")
            tmp.write_text(
                json.dumps(current, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
            try:
                os.chmod(tmp, 0o600)
            except OSError:
                pass
            os.replace(tmp, self.path)
            return current
