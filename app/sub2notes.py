"""账号在 sub2api 备注里的固定格式、解析与邮箱匹配。"""

from __future__ import annotations

import re

from .parsing import AccountLine, AccountLineError, parse_account_line

BLOCK_START = "===GPT401-ACCOUNT==="
BLOCK_END = "===/GPT401-ACCOUNT==="
BLOCK_RE = re.compile(
    r"===GPT401-ACCOUNT===[ \t]*\r?\n(.*?)\r?\n===/GPT401-ACCOUNT===",
    re.S,
)
RELOGIN_STATUSES = {"active", "error"}


def normalize_email(value: str) -> str:
    return str(value or "").strip().lower()


def parse_notes_line(notes: str) -> AccountLine | None:
    """从备注中解析账号行：优先标记块，其次整段备注里的任意合法行（取最后一行）。"""
    text = str(notes or "").strip()
    if not text:
        return None
    lines: list[str] = []
    for block in BLOCK_RE.findall(text):
        lines.extend(part.strip() for part in block.splitlines() if part.strip())
    lines.extend(part.strip() for part in text.splitlines() if part.strip())
    parsed: list[AccountLine] = []
    seen: set[str] = set()
    for line in lines:
        if line in {BLOCK_START, BLOCK_END} or line in seen:
            continue
        seen.add(line)
        try:
            parsed.append(parse_account_line(line))
        except AccountLineError:
            continue
    return parsed[-1] if parsed else None


def build_notes_text(existing: str | None, line: AccountLine) -> str:
    """把账号行写入备注，保留其它说明文字；内容相同时原样返回。"""
    canonical = line.canonical
    original = str(existing or "")
    stripped = original.strip()
    if not stripped:
        return canonical
    existing_lines = {item.strip() for item in stripped.splitlines()}
    if canonical in existing_lines:
        return original
    # 整段备注就是一行账号信息：直接替换成最新行
    if not BLOCK_RE.search(stripped):
        try:
            parse_account_line(stripped)
        except AccountLineError:
            pass
        else:
            return canonical
    match = list(BLOCK_RE.finditer(original))
    if match:
        last = match[-1]
        block = f"{BLOCK_START}\n{canonical}\n{BLOCK_END}"
        updated = original[: last.start()] + block + original[last.end() :]
        return updated.strip()
    block = f"{BLOCK_START}\n{canonical}\n{BLOCK_END}"
    return f"{original.rstrip()}\n\n{block}"


def primary_email(account: dict) -> str:
    credentials = account.get("credentials")
    credentials = credentials if isinstance(credentials, dict) else {}
    extra = account.get("extra")
    extra = extra if isinstance(extra, dict) else {}
    for value in (credentials.get("email"), extra.get("email")):
        email = normalize_email(value)
        if email and "@" in email:
            return email
    name = normalize_email(account.get("name"))
    if "@" in name:
        return name
    return ""


def account_email(account: dict) -> str:
    email = primary_email(account)
    if email:
        return email
    parsed = parse_notes_line(account.get("notes") or "")
    return parsed.email if parsed else ""


def mask_line(line: AccountLine) -> str:
    password = line.password or ""
    masked_password = (password[:2] + "***") if len(password) > 2 else "***"
    secret = line.totp_secret or ""
    masked_secret = (secret[:4] + "***") if len(secret) > 4 else "***"
    parts = [line.email, masked_password, masked_secret]
    if line.code_url:
        parts.append(line.code_url)
    return "----".join(parts)


def base_email(value: str) -> str:
    text = normalize_email(value)
    if "@" not in text:
        return text
    local, domain = text.split("@", 1)
    return f"{local.split('+', 1)[0]}@{domain}"


def build_account_index(
    accounts: list[dict],
) -> tuple[dict[str, list[dict]], dict[str, list[dict]]]:
    exact: dict[str, list[dict]] = {}
    base: dict[str, list[dict]] = {}
    for account in accounts:
        email = account_email(account)
        if not email:
            continue
        key = normalize_email(email)
        exact.setdefault(key, []).append(account)
        base.setdefault(base_email(key), []).append(account)
    return exact, base


def match_accounts(
    index: tuple[dict[str, list[dict]], dict[str, list[dict]]],
    email: str,
) -> tuple[list[dict], str]:
    """先精确匹配邮箱；未命中时按去掉 + 后缀的基础邮箱匹配（仅唯一命中）。"""
    exact_index, base_index = index
    key = normalize_email(email)
    matches = exact_index.get(key) or []
    if matches:
        return list(matches), ""
    candidates = base_index.get(base_email(key)) or []
    if not candidates:
        return [], ""
    if len(candidates) == 1:
        return list(candidates), "按基础邮箱匹配（忽略 + 后缀）"
    return [], "基础邮箱匹配到多个账号，无法自动确定"


def describe_account(account: dict) -> dict:
    notes = str(account.get("notes") or "")
    parsed = parse_notes_line(notes)
    email = primary_email(account)
    status = str(account.get("status") or "")
    notes_line_email = parsed.email if parsed else ""
    if not notes.strip():
        notes_state = "empty"
    elif parsed is None:
        notes_state = "unparsed"
    elif email and base_email(email) != base_email(notes_line_email):
        notes_state = "email_mismatch"
    else:
        notes_state = "ok"
    can_relogin = (
        notes_state == "ok"
        and status in RELOGIN_STATUSES
        and parsed is not None
    )
    return {
        "id": int(account.get("id") or 0),
        "name": str(account.get("name") or ""),
        "email": email or notes_line_email,
        "status": status,
        "schedulable": bool(account.get("schedulable", True)),
        "group_ids": [int(g) for g in (account.get("group_ids") or []) if str(g).isdigit()],
        "platform": str(account.get("platform") or ""),
        "type": str(account.get("type") or ""),
        "has_notes": bool(notes.strip()),
        "notes_state": notes_state,
        "notes_line_email": notes_line_email,
        "notes_has_code_url": bool(parsed and parsed.code_url),
        "notes_preview": mask_line(parsed) if parsed else "",
        "can_relogin": can_relogin,
    }


def relogin_item(account: dict) -> dict:
    info = describe_account(account)
    parsed = parse_notes_line(account.get("notes") or "")
    account_id = int(account.get("id") or 0)
    status = str(account.get("status") or "")
    email = info["email"] or f"account-{account_id}"
    error = ""
    line = None
    if status not in RELOGIN_STATUSES:
        error = f"账号状态为 {status or '未知'}，不自动重登"
    elif info["notes_state"] == "email_mismatch":
        error = "备注邮箱与账号邮箱不一致，已跳过"
    elif info["notes_state"] == "empty":
        error = "缺少账号备注，请先同步备注"
    elif parsed is None:
        error = "备注中没有可解析的账号行，请先同步备注"
    elif not info["email"]:
        error = "账号缺少邮箱，无法匹配"
    else:
        line = parsed
    return {
        "email": email,
        "account_id": account_id,
        "account_status": status,
        "line": line,
        "error": error,
    }
