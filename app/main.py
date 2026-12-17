"""gpttosub2api：协议重登 / 卡密兑换 / Sub2 管理。"""

from __future__ import annotations

import asyncio
import time
from contextlib import asynccontextmanager
from pathlib import Path
from urllib.parse import quote

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse, Response
from pydantic import BaseModel, Field

from . import __version__
from .admin_auth import COOKIE_NAME, AdminSessions, AdminStore
from .config import load_settings
from .convert import ConvertError
from .formats import OUTPUT_KINDS, output_bundle
from .engine import (
    STEPS_CONVERT,
    STEPS_LOGIN,
    STEPS_REDEEM,
    STEPS_SUB2,
    STEPS_SUB2_EXPORT,
    STEPS_SUB2_IMPORT,
)
from .jobs import MODE_REDEEM, JobManager
from .parsing import AccountLineError, parse_account_lines
from .security import RateLimiter, SessionTokens
from .sub2api import Sub2Client, Sub2Error, normalize_base_url
from .sub2auto import AutoReloginScheduler
from .sub2notes import (
    build_account_index,
    build_notes_text,
    describe_account,
    match_accounts,
    normalize_email,
    parse_notes_line,
    relogin_item,
)
from .sub2store import (
    MAX_AUTO_INTERVAL_MINUTES,
    MAX_IMPORT_CONCURRENCY,
    Sub2ConfigStore,
)
from .upstream import UpstreamError
from .visits import VisitTracker

settings = load_settings()
settings.data_dir.mkdir(parents=True, exist_ok=True)
manager = JobManager(settings)
visits = VisitTracker(settings.data_dir)
tokens = SessionTokens(settings.data_dir, settings.signing_secret)
api_limiter = RateLimiter(settings.rate_limit_per_minute)
submit_limiter = RateLimiter(settings.submit_limit_per_minute)
login_limiter = RateLimiter(settings.login_limit_per_minute)
admin_store = AdminStore(
    settings.data_dir / "admins.json",
    bootstrap_username=settings.admin_username,
    bootstrap_password=settings.admin_password,
)
admin_sessions = AdminSessions(tokens.secret, settings.admin_session_ttl_seconds)
initial_admin = admin_store.ensure_initialized()
if initial_admin:
    if initial_admin.get("generated"):
        print(
            f"[admin] 已初始化管理员 {initial_admin['username']}，"
            f"初始密码保存在 {initial_admin.get('credentials_path') or 'admins.json'}",
            flush=True,
        )
    else:
        print(f"[admin] 已初始化管理员 {initial_admin['username']}", flush=True)
sub2_store = Sub2ConfigStore(
    settings.data_dir / "sub2_config.json",
    env_base_url=settings.sub2_base_url,
    env_admin_key=settings.sub2_admin_key,
    env_group_id=settings.sub2_group_id,
    env_import_concurrency=settings.sub2_import_concurrency,
    env_auto_relogin_enabled=settings.auto_relogin_enabled,
    env_auto_relogin_interval_minutes=settings.auto_relogin_interval_minutes,
)
scheduler = AutoReloginScheduler(sub2_store, settings, manager)
STATIC_DIR = Path(__file__).resolve().parent.parent / "static"

SECURITY_HEADERS = {
    "Cache-Control": "no-store",
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "no-referrer",
    "Permissions-Policy": "camera=(), microphone=(), geolocation=()",
    "Cross-Origin-Opener-Policy": "same-origin",
    "Content-Security-Policy": (
        "default-src 'self'; img-src 'self' data:; style-src 'self' 'unsafe-inline'; "
        "script-src 'self' 'unsafe-inline'; connect-src 'self'; frame-ancestors 'none'; "
        "base-uri 'none'; form-action 'self'"
    ),
}

TOKEN_HEADER = "X-REAUTH-TOKEN"


@asynccontextmanager
async def lifespan(_app: FastAPI):
    async def sweeper() -> None:
        while True:
            await asyncio.sleep(600)
            manager.cleanup()

    sweep_task = asyncio.create_task(sweeper())
    scheduler.start()
    try:
        yield
    finally:
        sweep_task.cancel()
        await scheduler.stop()


app = FastAPI(
    title="gpttosub2api",
    docs_url=None,
    redoc_url=None,
    openapi_url=None,
    lifespan=lifespan,
)

TOKEN_FREE_PATHS = {
    "/",
    "/robots.txt",
    "/api/health",
    "/api/meta",
    "/api/session",
    "/api/visit",
}

PUBLIC_PATHS = {
    "/login",
    "/api/auth/login",
    "/api/auth/logout",
    "/api/auth/me",
    "/api/health",
    "/robots.txt",
    "/favicon.ico",
}


def _client_ip(request: Request) -> str:
    """取真实访客 IP。

    本站只在 Cloudflare -> Caddy 后面，CF 会写 CF-Connecting-IP（真实访客 IP，
    稳定）；X-Forwarded-For 的第一段同理。直接扫源站已被 Caddy 白名单拦掉，
    所以这里信任这两个头是安全的。
    """
    connecting = str(request.headers.get("CF-Connecting-IP") or "").strip()
    if connecting:
        return connecting
    forwarded = str(request.headers.get("X-Forwarded-For") or "")
    if forwarded:
        first = forwarded.split(",")[0].strip()
        if first:
            return first
    return str(getattr(request.client, "host", "") or "")


def _is_https(request: Request) -> bool:
    proto = str(request.headers.get("X-Forwarded-Proto") or "")
    first = proto.split(",")[0].strip().lower()
    return request.url.scheme == "https" or first == "https"


def _admin_user(request: Request) -> str:
    return admin_sessions.verify(str(request.cookies.get(COOKIE_NAME) or "")) or ""


@app.middleware("http")
async def guard(request: Request, call_next):
    path = request.url.path
    ip = _client_ip(request)
    user_agent = str(request.headers.get("User-Agent") or "")

    if path == "/login" and request.method == "GET":
        if _admin_user(request):
            return RedirectResponse("/", status_code=302, headers=SECURITY_HEADERS)
    elif path not in PUBLIC_PATHS:
        if not _admin_user(request):
            if path.startswith("/api/"):
                return JSONResponse(
                    status_code=401,
                    content={"detail": "请先登录管理员账号"},
                    headers=SECURITY_HEADERS,
                )
            if request.method in {"GET", "HEAD"}:
                return RedirectResponse("/login", status_code=302, headers=SECURITY_HEADERS)
            return JSONResponse(
                status_code=401,
                content={"detail": "请先登录管理员账号"},
                headers=SECURITY_HEADERS,
            )

    if path.startswith("/api/"):
        allowed, retry_after = api_limiter.allow(f"api:{ip}")
        if not allowed:
            return JSONResponse(
                status_code=429,
                content={"detail": "请求过于频繁，请稍后再试"},
                headers={
                    **SECURITY_HEADERS,
                    "Retry-After": str(retry_after),
                },
            )
    if path in {"/api/submit", "/api/convert"} or path.startswith("/api/sub2/"):
        supplied = str(request.headers.get(TOKEN_HEADER) or "")
        if not tokens.verify(supplied, ip=ip, user_agent=user_agent):
            return JSONResponse(
                status_code=403,
                content={"detail": "会话校验失败，请刷新页面后重试"},
                headers=SECURITY_HEADERS,
            )
        limited = path in {
            "/api/submit",
            "/api/convert",
            "/api/sub2/notes/sync",
            "/api/sub2/relogin",
            "/api/sub2/import",
            "/api/sub2/accounts/delete",
            "/api/sub2/export/sub2api",
            "/api/sub2/auto/run",
        }
        limited = limited or (path == "/api/sub2/settings" and request.method == "POST")
        if limited:
            allowed, retry_after = submit_limiter.allow(f"submit:{ip}")
            if not allowed:
                return JSONResponse(
                    status_code=429,
                    content={"detail": "提交太频繁，请歇一会再来"},
                    headers={
                        **SECURITY_HEADERS,
                        "Retry-After": str(retry_after),
                    },
                )

    response = await call_next(request)
    for key, value in SECURITY_HEADERS.items():
        response.headers.setdefault(key, value)
    return response


class SubmitRequest(BaseModel):
    text: str = Field(default="", max_length=200000)
    mode: str = Field(default="reauth", max_length=32)


class ConvertRequest(BaseModel):
    text: str = Field(default="", max_length=2000000)


class VisitRequest(BaseModel):
    visitor_id: str = Field(default="", max_length=128)


class Sub2GroupConfigRequest(BaseModel):
    group_id: int = Field(ge=1)
    name: str = Field(default="", max_length=120)
    import_concurrency: int = Field(
        default=3,
        ge=1,
        le=MAX_IMPORT_CONCURRENCY,
    )
    auto_relogin_enabled: bool = True
    auto_relogin_interval_minutes: int = Field(
        default=30,
        ge=1,
        le=MAX_AUTO_INTERVAL_MINUTES,
    )


class Sub2SettingsRequest(BaseModel):
    base_url: str = Field(default="", max_length=500)
    admin_key: str = Field(default="", max_length=500)
    group_id: int = 0
    clear_key: bool = False
    import_concurrency: int | None = Field(
        default=None,
        ge=1,
        le=MAX_IMPORT_CONCURRENCY,
    )
    groups: list[Sub2GroupConfigRequest] | None = None


class AutoReloginSettingsRequest(BaseModel):
    enabled: bool = True
    interval_minutes: int = Field(
        default=30,
        ge=1,
        le=MAX_AUTO_INTERVAL_MINUTES,
    )


class AutoReloginRunRequest(BaseModel):
    group_id: int = 0


class Sub2TestRequest(BaseModel):
    group_id: int = 0
    base_url: str = Field(default="", max_length=500)
    admin_key: str = Field(default="", max_length=500)


class Sub2AccountsRequest(BaseModel):
    group_id: int = 0
    status: str = Field(default="", max_length=32)
    search: str = Field(default="", max_length=200)


class Sub2SyncRequest(BaseModel):
    text: str = Field(default="", max_length=200000)
    group_id: int = 0


class Sub2ExportRequest(BaseModel):
    group_id: int = 0
    account_ids: list[int] = Field(default_factory=list)


class Sub2ReloginRequest(BaseModel):
    account_ids: list[int] = Field(default_factory=list)
    group_id: int = 0
    only_error: bool = True


class Sub2ImportRequest(BaseModel):
    text: str = Field(default="", max_length=200000)
    group_id: int = 0
    concurrency: int | None = Field(
        default=None,
        ge=1,
        le=MAX_IMPORT_CONCURRENCY,
    )


class Sub2DeleteRequest(BaseModel):
    account_id: int = 0
    group_id: int = 0


class Sub2ApiExportRequest(BaseModel):
    account_ids: list[int] = Field(default_factory=list)
    group_id: int = 0


class LoginRequest(BaseModel):
    username: str = Field(default="", max_length=128)
    password: str = Field(default="", max_length=256)


def _job_or_404(job_id: str):
    job = manager.get(job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="任务不存在或已过期")
    return job


@app.get("/api/health")
async def health() -> dict:
    return {
        "ok": True,
        "version": __version__,
        "concurrency": settings.concurrency,
        "proxy_configured": bool(settings.proxy),
        "timestamp": int(time.time()),
    }


@app.get("/login")
async def login_page() -> Response:
    page = STATIC_DIR / "login.html"
    if not page.is_file():
        return JSONResponse({"detail": "登录页面文件缺失"}, status_code=500)
    return FileResponse(page, media_type="text/html; charset=utf-8")


@app.post("/api/auth/login")
async def admin_login(payload: LoginRequest, request: Request) -> Response:
    ip = _client_ip(request)
    allowed, retry_after = login_limiter.allow(f"login:{ip}")
    if not allowed:
        return JSONResponse(
            status_code=429,
            content={"detail": "登录尝试太频繁，请稍后再试"},
            headers={**SECURITY_HEADERS, "Retry-After": str(retry_after)},
        )
    username = payload.username.strip()
    password = payload.password
    if not username or not password or not admin_store.verify(username, password):
        return JSONResponse(
            status_code=401,
            content={"detail": "用户名或密码错误"},
            headers=SECURITY_HEADERS,
        )
    token, ttl = admin_sessions.issue(username)
    response = JSONResponse(
        {"ok": True, "username": username, "expires_in": ttl},
        headers=SECURITY_HEADERS,
    )
    response.set_cookie(
        COOKIE_NAME,
        token,
        max_age=ttl,
        httponly=True,
        samesite="lax",
        secure=_is_https(request),
        path="/",
    )
    return response


@app.post("/api/auth/logout")
async def admin_logout() -> Response:
    response = JSONResponse({"ok": True}, headers=SECURITY_HEADERS)
    response.delete_cookie(COOKIE_NAME, path="/")
    return response


@app.get("/api/auth/me")
async def admin_me(request: Request) -> dict:
    username = _admin_user(request)
    return {"authenticated": bool(username), "username": username or ""}


@app.get("/api/session")
async def session_token(request: Request) -> dict:
    """下发短时会话令牌（绑定 IP + UA），页面提交时自动带上。"""
    token, ttl = tokens.issue(
        ip=_client_ip(request),
        user_agent=str(request.headers.get("User-Agent") or ""),
    )
    return {"ok": True, "token": token, "expires_in": ttl}


@app.get("/robots.txt")
async def robots() -> Response:
    return Response(
        content="User-agent: *\nDisallow: /\n",
        media_type="text/plain",
        headers={"Cache-Control": "no-store"},
    )


@app.get("/api/meta")
async def meta() -> dict:
    return {
        "site_name": settings.site_name,
        "notice": settings.site_notice,
        "max_accounts": settings.max_accounts_per_submit,
        "concurrency": settings.concurrency,
        "outputs": list(OUTPUT_KINDS),
        "github_url": settings.github_url,
        "cache_ttl_seconds": settings.session_cache_ttl_seconds,
        "steps": {
            "reauth": [label for _key, label in STEPS_LOGIN],
            "redeem": [label for _key, label in STEPS_REDEEM],
            "convert": [label for _key, label in STEPS_CONVERT],
            "sub2": [label for _key, label in STEPS_SUB2],
            "sub2-import": [label for _key, label in STEPS_SUB2_IMPORT],
            "sub2-export": [label for _key, label in STEPS_SUB2_EXPORT],
        },
        "redeem_source": (
            "upstream" if manager.upstream.configured else "unconfigured"
        ),
    }


@app.post("/api/visit")
async def visit(payload: VisitRequest, request: Request) -> dict:
    """匿名访客统计：右下角小挂件用，不写 cookie、不存 IP。"""
    visitor_id = str(payload.visitor_id or "").strip()
    if not visitor_id:
        visitor_id = f"anon-{_client_ip(request) or 'unknown'}"
    return await asyncio.to_thread(visits.record, visitor_id)


@app.get("/api/visit")
async def visit_snapshot() -> dict:
    return await asyncio.to_thread(visits.snapshot)


def _sub2_client() -> tuple[Sub2Client, dict]:
    config = sub2_store.get()
    if not config["base_url"] or not config["admin_key"]:
        raise HTTPException(
            status_code=400,
            detail="请先在 Sub2 管理页配置 sub2api 地址和 Key",
        )
    try:
        client = Sub2Client(
            config["base_url"],
            config["admin_key"],
            timeout=settings.sub2_timeout_seconds,
        )
    except Sub2Error as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return client, config


def _sub2_group_id(requested: int, config: dict) -> int:
    value = int(requested or 0)
    if value > 0:
        return value
    return int(config.get("group_id") or 0)


def _sub2_group_config(config: dict, group_id: int) -> dict:
    wanted = int(group_id or 0)
    for group in config.get("groups") or []:
        if int(group.get("group_id") or 0) == wanted:
            return dict(group)
    return {
        "group_id": wanted,
        "name": "",
        "import_concurrency": int(config.get("import_concurrency") or 3),
        "auto_relogin_enabled": bool(
            config.get("auto_relogin_enabled", True)
        ),
        "auto_relogin_interval_minutes": int(
            config.get("auto_relogin_interval_minutes") or 30
        ),
    }


def _sub2_auto_flags(config: dict) -> tuple[bool, int]:
    groups = config.get("groups") or []
    if groups:
        enabled = any(
            bool(group.get("auto_relogin_enabled", True))
            for group in groups
        )
        interval = int(
            groups[0].get("auto_relogin_interval_minutes") or 30
        )
        return enabled, interval
    return (
        bool(config.get("auto_relogin_enabled", True)),
        int(config.get("auto_relogin_interval_minutes") or 30),
    )


def _sub2_http_error(exc: Sub2Error) -> HTTPException:
    status = 502 if (not exc.status or exc.status >= 500) else 400
    return HTTPException(status_code=status, detail=str(exc))


@app.get("/api/sub2/settings")
async def sub2_settings() -> dict:
    config = await asyncio.to_thread(sub2_store.public)
    return {"ok": True, **config}


@app.post("/api/sub2/settings")
async def sub2_settings_save(payload: Sub2SettingsRequest) -> dict:
    base_url = payload.base_url.strip()
    if base_url:
        try:
            normalize_base_url(base_url)
        except Sub2Error as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        base_url = base_url.rstrip("/")
    groups_payload = None
    if payload.groups is not None:
        groups_payload = []
        seen: set[int] = set()
        for item in payload.groups:
            if item.group_id in seen:
                raise HTTPException(
                    status_code=422,
                    detail=f"分组 #{item.group_id} 重复配置",
                )
            seen.add(item.group_id)
            groups_payload.append(
                {
                    "group_id": int(item.group_id),
                    "name": item.name.strip(),
                    "import_concurrency": int(item.import_concurrency),
                    "auto_relogin_enabled": bool(item.auto_relogin_enabled),
                    "auto_relogin_interval_minutes": int(
                        item.auto_relogin_interval_minutes
                    ),
                }
            )
    try:
        await asyncio.to_thread(
            sub2_store.save,
            base_url=base_url or None,
            admin_key=payload.admin_key.strip() or None,
            group_id=None if groups_payload is not None else (
                max(0, int(payload.group_id or 0))
                if "group_id" in payload.model_fields_set
                else None
            ),
            groups=groups_payload,
            clear_key=bool(payload.clear_key),
            import_concurrency=payload.import_concurrency,
        )
    except OSError as exc:
        raise HTTPException(status_code=500, detail="保存配置失败") from exc
    scheduler.notify()
    config = await asyncio.to_thread(sub2_store.public)
    return {"ok": True, **config}


@app.get("/api/sub2/auto/status")
async def sub2_auto_status() -> dict:
    config = await asyncio.to_thread(sub2_store.public)
    enabled, interval = _sub2_auto_flags(config)
    return {
        "ok": True,
        "enabled": enabled,
        "interval_minutes": interval,
        "status": scheduler.status(),
    }


@app.post("/api/sub2/auto/settings")
async def sub2_auto_settings_save(payload: AutoReloginSettingsRequest) -> dict:
    try:
        await asyncio.to_thread(
            sub2_store.save,
            auto_relogin_enabled=payload.enabled,
            auto_relogin_interval_minutes=payload.interval_minutes,
        )
    except OSError as exc:
        raise HTTPException(status_code=500, detail="保存配置失败") from exc
    scheduler.notify()
    config = await asyncio.to_thread(sub2_store.public)
    enabled, interval = _sub2_auto_flags(config)
    return {
        "ok": True,
        "enabled": enabled,
        "interval_minutes": interval,
        "status": scheduler.status(),
    }


@app.post("/api/sub2/auto/run")
async def sub2_auto_run(
    payload: AutoReloginRunRequest | None = None,
) -> dict:
    group_id = int(payload.group_id or 0) if payload is not None else 0
    result = await asyncio.to_thread(
        scheduler.run_check,
        group_id or None,
    )
    config = await asyncio.to_thread(sub2_store.public)
    enabled, interval = _sub2_auto_flags(config)
    return {
        "ok": True,
        "enabled": enabled,
        "interval_minutes": interval,
        "status": result,
    }


@app.post("/api/sub2/test")
async def sub2_test(payload: Sub2TestRequest) -> dict:
    config = sub2_store.get()
    base_url = payload.base_url.strip() or config["base_url"]
    admin_key = payload.admin_key.strip() or config["admin_key"]
    if not base_url or not admin_key:
        raise HTTPException(
            status_code=400,
            detail="请先填写 sub2api 地址和管理 Key",
        )
    if payload.base_url.strip():
        try:
            normalize_base_url(base_url)
        except Sub2Error as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
    try:
        client = Sub2Client(
            base_url,
            admin_key,
            timeout=settings.sub2_timeout_seconds,
        )
    except Sub2Error as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    group_id = int(payload.group_id or 0)
    if group_id <= 0:
        group_id = int(config.get("group_id") or 0)
    try:
        result = await asyncio.to_thread(client.test_connection, group_id)
    except Sub2Error as exc:
        raise _sub2_http_error(exc) from exc
    return {**result, "settings": await asyncio.to_thread(sub2_store.public)}


@app.post("/api/sub2/accounts")
async def sub2_accounts(payload: Sub2AccountsRequest) -> dict:
    client, config = _sub2_client()
    group_id = _sub2_group_id(payload.group_id, config)
    try:
        accounts = await asyncio.to_thread(
            client.list_accounts,
            group_id=group_id,
            status=payload.status.strip(),
            search=payload.search.strip(),
        )
    except Sub2Error as exc:
        raise _sub2_http_error(exc) from exc
    items = [describe_account(account) for account in accounts]
    summary = {
        "total": len(items),
        "active": sum(1 for item in items if item["status"] == "active"),
        "error": sum(1 for item in items if item["status"] == "error"),
        "with_notes": sum(1 for item in items if item["has_notes"]),
        "can_relogin": sum(1 for item in items if item["can_relogin"]),
        "missing_notes": sum(1 for item in items if item["notes_state"] == "empty"),
    }
    return {
        "ok": True,
        "group_id": group_id,
        "accounts": items,
        "summary": summary,
    }


@app.post("/api/sub2/notes/sync")
async def sub2_notes_sync(payload: Sub2SyncRequest) -> dict:
    client, config = _sub2_client()
    group_id = _sub2_group_id(payload.group_id, config)
    try:
        lines, parse_errors = parse_account_lines(
            payload.text,
            max_accounts=settings.max_accounts_per_submit,
        )
    except AccountLineError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    try:
        accounts = await asyncio.to_thread(client.list_accounts, group_id=group_id)
    except Sub2Error as exc:
        raise _sub2_http_error(exc) from exc
    index = build_account_index(accounts)
    results: list[dict] = []
    counts = {"updated": 0, "unchanged": 0, "no_match": 0, "failed": 0}
    for line in lines:
        matches, match_hint = match_accounts(index, line.email)
        if not matches:
            counts["no_match"] += 1
            results.append(
                {
                    "email": line.email,
                    "account_id": 0,
                    "name": "",
                    "action": "no_match",
                    "message": match_hint or "分组内没有匹配该邮箱的账号",
                }
            )
            continue
        account = matches[0]
        account_id = int(account.get("id") or 0)
        name = str(account.get("name") or "")
        message = match_hint
        if len(matches) > 1:
            message = (message + "；" if message else "") + "匹配到多个账号，已更新第一个"
        existing = str(account.get("notes") or "")
        try:
            new_notes = build_notes_text(existing, line)
        except Exception as exc:  # noqa: BLE001
            counts["failed"] += 1
            results.append(
                {
                    "email": line.email,
                    "account_id": account_id,
                    "name": name,
                    "action": "failed",
                    "message": f"生成备注失败：{type(exc).__name__}",
                }
            )
            continue
        if new_notes == existing:
            counts["unchanged"] += 1
            results.append(
                {
                    "email": line.email,
                    "account_id": account_id,
                    "name": name,
                    "action": "unchanged",
                    "message": message or "备注已是最新",
                }
            )
            continue
        try:
            await asyncio.to_thread(client.update_notes, account_id, new_notes)
        except Sub2Error as exc:
            counts["failed"] += 1
            results.append(
                {
                    "email": line.email,
                    "account_id": account_id,
                    "name": name,
                    "action": "failed",
                    "message": str(exc),
                }
            )
            continue
        counts["updated"] += 1
        results.append(
            {
                "email": line.email,
                "account_id": account_id,
                "name": name,
                "action": "updated",
                "message": message or "备注已写入",
            }
        )
    return {
        "ok": counts["failed"] == 0,
        "group_id": group_id,
        "items": results,
        "summary": {**counts, "total": len(lines)},
        "errors": parse_errors,
    }


@app.post("/api/sub2/import")
async def sub2_import(payload: Sub2ImportRequest, request: Request) -> dict:
    client, config = _sub2_client()
    ip = _client_ip(request)
    if manager.active_jobs_for_ip(ip) >= settings.max_jobs_per_ip:
        raise HTTPException(
            status_code=429,
            detail="你还有任务在跑，等它跑完再提交",
        )
    group_id = _sub2_group_id(payload.group_id, config)
    if group_id <= 0:
        raise HTTPException(status_code=400, detail="请先选择要导入的默认分组")
    try:
        lines, parse_errors = parse_account_lines(
            payload.text,
            max_accounts=settings.max_accounts_per_submit,
        )
    except AccountLineError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    try:
        accounts = await asyncio.to_thread(client.list_accounts, group_id=group_id)
    except Sub2Error as exc:
        raise _sub2_http_error(exc) from exc
    index = build_account_index(accounts)
    group_config = _sub2_group_config(config, group_id)
    config_concurrency = int(
        group_config.get("import_concurrency")
        or config.get("import_concurrency")
        or settings.sub2_import_concurrency
        or 3
    )
    concurrency = (
        int(payload.concurrency)
        if payload.concurrency is not None
        else config_concurrency
    )
    items: list[dict] = []
    job_errors = list(parse_errors)
    seen: set[str] = set()
    for line in lines:
        key = normalize_email(line.email)
        if key in seen:
            job_errors.append(f"{line.email} 重复出现，已跳过")
            continue
        seen.add(key)
        matches, _match_hint = match_accounts(index, line.email)
        if matches:
            account_id = int(matches[0].get("id") or 0)
            job_errors.append(
                f"{line.email} 已存在于分组（账号 #{account_id}），已跳过；如需更新备注请使用「同步备注」"
            )
            continue
        items.append(
            {
                "email": line.email,
                "line": line,
                "group_id": group_id,
                "concurrency": concurrency,
            }
        )
    if not items:
        detail = "没有需要导入的新账号"
        if job_errors:
            detail += f"：{job_errors[0]}"
        raise HTTPException(status_code=422, detail=detail)
    job = manager.create_sub2_import_job(
        items,
        client=client,
        owner_ip=ip,
        errors=job_errors,
    )
    return job.snapshot()


@app.post("/api/sub2/notes/export")
async def sub2_notes_export(payload: Sub2ExportRequest) -> dict:
    client, config = _sub2_client()
    group_id = _sub2_group_id(payload.group_id, config)
    try:
        accounts = await asyncio.to_thread(client.list_accounts, group_id=group_id)
    except Sub2Error as exc:
        raise _sub2_http_error(exc) from exc
    lines: list[str] = []
    seen: set[str] = set()
    wanted = {int(item) for item in payload.account_ids if int(item) > 0}
    without_notes = 0
    for account in accounts:
        if wanted and int(account.get("id") or 0) not in wanted:
            continue
        info = describe_account(account)
        if info["notes_state"] != "ok":
            if info["notes_state"] == "empty":
                without_notes += 1
            continue
        parsed = parse_notes_line(account.get("notes") or "")
        if parsed is None or parsed.email in seen:
            continue
        seen.add(parsed.email)
        lines.append(parsed.canonical)
    return {
        "ok": True,
        "group_id": group_id,
        "count": len(lines),
        "total_accounts": len(accounts),
        "without_notes": without_notes,
        "text": "\n".join(lines),
    }


@app.post("/api/sub2/accounts/delete")
async def sub2_account_delete(payload: Sub2DeleteRequest) -> dict:
    client, config = _sub2_client()
    group_id = _sub2_group_id(payload.group_id, config)
    account_id = int(payload.account_id or 0)
    if account_id <= 0:
        raise HTTPException(status_code=422, detail="账号 ID 无效")
    try:
        account = await asyncio.to_thread(client.get_account, account_id)
    except Sub2Error as exc:
        raise _sub2_http_error(exc) from exc
    if not account:
        raise HTTPException(status_code=404, detail="账号不存在")
    status = str(account.get("status") or "")
    if status != "error":
        raise HTTPException(
            status_code=422,
            detail=f"只允许删除状态为 error 的账号（当前状态：{status or '未知'}）",
        )
    if group_id > 0:
        groups = [
            int(item)
            for item in (account.get("group_ids") or [])
            if str(item).isdigit()
        ]
        if group_id not in groups:
            raise HTTPException(status_code=422, detail="该账号不在当前所选分组内")
    info = describe_account(account)
    try:
        await asyncio.to_thread(client.delete_account, account_id)
    except Sub2Error as exc:
        raise _sub2_http_error(exc) from exc
    return {
        "ok": True,
        "deleted_id": account_id,
        "email": info["email"],
        "group_id": group_id,
    }


@app.post("/api/sub2/export/sub2api")
async def sub2_export_sub2api(
    payload: Sub2ApiExportRequest,
    request: Request,
) -> dict:
    client, config = _sub2_client()
    ip = _client_ip(request)
    if manager.active_jobs_for_ip(ip) >= settings.max_jobs_per_ip:
        raise HTTPException(
            status_code=429,
            detail="你还有任务在跑，等它跑完再提交",
        )
    group_id = _sub2_group_id(payload.group_id, config)
    try:
        accounts = await asyncio.to_thread(client.list_accounts, group_id=group_id)
    except Sub2Error as exc:
        raise _sub2_http_error(exc) from exc
    by_id = {int(account.get("id") or 0): account for account in accounts}
    if payload.account_ids:
        selected: list[dict] = []
        job_errors: list[str] = []
        for account_id in payload.account_ids:
            account = by_id.get(int(account_id))
            if account is None:
                job_errors.append(f"账号 {account_id} 不在当前分组的可见范围内，已跳过")
                continue
            if account not in selected:
                selected.append(account)
    else:
        selected = list(accounts)
        job_errors = []
    items: list[dict] = []
    for account in selected:
        item = relogin_item(account)
        if item["line"] is None:
            job_errors.append(f"{item['email']}：{item['error']}")
            continue
        items.append(item)
    if not items:
        detail = "没有可重登导出的账号（需要有效备注且状态为 active/error）"
        if job_errors:
            detail += f"：{job_errors[0]}"
        raise HTTPException(status_code=422, detail=detail)
    if len(items) > settings.max_accounts_per_submit:
        raise HTTPException(
            status_code=422,
            detail=f"单次最多导出 {settings.max_accounts_per_submit} 个账号",
        )
    job = manager.create_sub2_export_job(
        items,
        client=client,
        owner_ip=ip,
        errors=job_errors,
    )
    return job.snapshot()


@app.post("/api/sub2/relogin")
async def sub2_relogin(payload: Sub2ReloginRequest, request: Request) -> dict:
    client, config = _sub2_client()
    ip = _client_ip(request)
    if manager.active_jobs_for_ip(ip) >= settings.max_jobs_per_ip:
        raise HTTPException(
            status_code=429,
            detail="你还有任务在跑，等它跑完再提交",
        )
    group_id = _sub2_group_id(payload.group_id, config)
    try:
        accounts = await asyncio.to_thread(client.list_accounts, group_id=group_id)
    except Sub2Error as exc:
        raise _sub2_http_error(exc) from exc
    job_errors: list[str] = []
    by_id = {int(account.get("id") or 0): account for account in accounts}
    if payload.account_ids:
        selected: list[dict] = []
        for account_id in payload.account_ids:
            account = by_id.get(int(account_id))
            if account is None:
                job_errors.append(f"账号 {account_id} 不在当前分组的可见范围内，已跳过")
                continue
            if account not in selected:
                selected.append(account)
    elif payload.only_error:
        selected = [account for account in accounts if str(account.get("status") or "") == "error"]
    else:
        selected = list(accounts)
    if not selected:
        raise HTTPException(status_code=422, detail="没有符合条件的账号")
    if len(selected) > settings.max_accounts_per_submit:
        raise HTTPException(
            status_code=422,
            detail=f"单次最多提交 {settings.max_accounts_per_submit} 个账号",
        )
    items: list[dict] = []
    for account in selected:
        items.append(relogin_item(account))
    job = manager.create_sub2_job(
        items,
        client=client,
        owner_ip=ip,
        errors=job_errors,
    )
    return job.snapshot()


@app.post("/api/convert")
async def convert(payload: ConvertRequest, request: Request) -> dict:
    """免登录快速通道：粘贴 sub2api 文件，直接转 cpa / sub2 / cockpit。"""
    ip = _client_ip(request)
    if manager.active_jobs_for_ip(ip) >= settings.max_jobs_per_ip:
        raise HTTPException(
            status_code=429,
            detail="你还有任务在跑，等它跑完再提交",
        )
    try:
        job = manager.create_convert_job(payload.text, owner_ip=ip)
    except ConvertError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return job.snapshot()


@app.post("/api/submit")
async def submit(payload: SubmitRequest, request: Request) -> dict:
    ip = _client_ip(request)
    if manager.active_jobs_for_ip(ip) >= settings.max_jobs_per_ip:
        raise HTTPException(
            status_code=429,
            detail="你还有任务在跑，等它跑完再提交",
        )
    try:
        accounts, errors = parse_account_lines(
            payload.text,
            max_accounts=settings.max_accounts_per_submit,
        )
    except AccountLineError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    job = manager.create_job(
        accounts,
        mode=payload.mode,
        owner_ip=ip,
        errors=errors,
    )
    return job.snapshot()


@app.get("/api/job/{job_id}")
async def job_status(job_id: str) -> dict:
    return _job_or_404(job_id).snapshot()


@app.get("/api/job/{job_id}/download/{kind}")
async def job_download(job_id: str, kind: str):
    job = _job_or_404(job_id)
    if not job.finished_at:
        raise HTTPException(status_code=409, detail="任务还没跑完")
    if job.mode == MODE_REDEEM:
        if not (job.outputs or {}).get("count"):
            raise HTTPException(
                status_code=404,
                detail="这一批在主站没有可兑换的成品文件",
            )
        try:
            name, body, media_type = await asyncio.to_thread(
                manager.fetch_redeem_output,
                job,
                kind,
            )
        except UpstreamError as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc
        return Response(
            content=body,
            media_type=media_type,
            headers={
                "Cache-Control": "no-store",
                "Content-Disposition": (
                    f"attachment; filename=\"{quote(name)}\"; "
                    f"filename*=UTF-8''{quote(name)}"
                ),
            },
        )
    outputs = job.outputs or {}
    try:
        name, body, media_type = output_bundle(outputs, kind)
    except KeyError as exc:
        raise HTTPException(
            status_code=404,
            detail="这一批没有可下载的成功账号",
        ) from exc
    return Response(
        content=body,
        media_type=media_type,
        headers={
            "Cache-Control": "no-store",
            # HTTP 头只能放 ASCII，中文文件名必须百分号编码
            "Content-Disposition": (
                f"attachment; filename=\"{quote(name)}\"; "
                f"filename*=UTF-8''{quote(name)}"
            ),
        },
    )


@app.get("/")
async def index() -> Response:
    page = STATIC_DIR / "index.html"
    if not page.is_file():
        return JSONResponse({"detail": "界面文件缺失"}, status_code=500)
    return FileResponse(page, media_type="text/html; charset=utf-8")
