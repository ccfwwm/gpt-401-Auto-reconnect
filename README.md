# GPT-401 自动重连

粘贴 `邮箱----密码----2fa`，完成 ChatGPT / OpenAI 协议登录，并生成 Sub2 / CPA / Cockpit 文件。

> 本项目只负责「协议重登」和「本地格式转换」：不注册账号、不接手机号，不包含接码池、支付或订单系统。

## 功能

| 选项卡 | 用途 | 输出 |
| --- | --- | --- |
| 协议重登 | 旧文件 401，重新登录获取新 token | Sub2 合并 JSON、Sub2 单独 ZIP |
| 卡密兑换 | 兑换上游成品，或将 Sub2 文件转换为其他格式 | CPA、Sub2 合并 JSON、Sub2 单独 ZIP、Cockpit |

其他能力：

- 支持 `邮箱----密码----2fa`，兼容 `|` 分隔、`otpauth://` 密钥和带额外列的行
- 自动识别 free / plus / pro / team 套餐
- 每个账号显示分步骤进度
- 多账号自动打包：单账号输出 `<邮箱>.json`，多账号输出 ZIP
- 匿名访客统计：今日访客、今日访问、近 10 分钟和 7 天趋势，不保存 IP / UA
- 结果仅保存在内存中，任务过期后自动销毁

## 协议流程

1. 本地生成 PKCE + state，拼接 `auth.openai.com/oauth/authorize` 授权链接
2. 使用账号密码和本地生成的 2FA 动态码（RFC 6238）完成登录与授权
3. 使用 code_verifier 换取 access / refresh / id token
4. 组装 CPA / Sub2 / Cockpit 三种结构

`vendor/lib/` 仅保留登录、授权和换取 token 所需代码。

## 快速开始

```bash
export REAUTH_PROXY="host:port:user:pass"
docker compose up -d --build
open http://127.0.0.1:8899/
```

本地开发：

```bash
pip install -r requirements.txt
pytest tests -q
uvicorn app.main:app --host 0.0.0.0 --port 8080
```

## 配置

| 变量 | 默认值 | 说明 |
| --- | --- | --- |
| `REAUTH_PROXY` | 空（必填） | OpenAI 出口代理，支持 `host:port:user:pass` 或 `socks5://...` |
| `REAUTH_CONCURRENCY` | `2` | 同时重登的账号数 |
| `REAUTH_MAX_ACCOUNTS` | `200` | 单次最多提交账号数 |
| `REAUTH_MAX_JOBS_PER_IP` | `3` | 同 IP 同时运行的任务数 |
| `REAUTH_MIN_INTERVAL_SECONDS` | `3` | 两次登录之间的最小间隔 |
| `REAUTH_JOB_TTL_SECONDS` | `21600` | 任务结果保留时间 |
| `REAUTH_SESSION_CACHE_TTL_SECONDS` | `21600` | 会话缓存时间 |
| `REAUTH_SIGNING_SECRET` | 自动生成 | 会话令牌签名密钥 |
| `REAUTH_RATE_LIMIT_PER_MINUTE` | `120` | 每 IP 每分钟接口调用上限 |
| `REAUTH_SUBMIT_LIMIT_PER_MINUTE` | `6` | 每 IP 每分钟提交上限 |
| `REAUTH_UPSTREAM_BASE` / `REAUTH_UPSTREAM_KEY` | 空 | 卡密兑换上游，不填则关闭 |
| `REAUTH_GITHUB_URL` | 空 | 右下角 GitHub 入口 |
| `REAUTH_DOMAIN` | `gpt401.example.com` | Caddy 反代域名 |
| `REAUTH_TRUSTED_IPS` | `127.0.0.1` | Caddy 回源白名单 |
| `REAUTH_SITE_NAME` | `GPT-401 自动重连` | 页面显示名称 |

## 安全设计

- Caddy 仅允许白名单 IP 回源
- 源站端口仅绑定 `127.0.0.1:8899`
- `/api/submit` 和 `/api/convert` 需要 `X-REAUTH-TOKEN`，令牌通过 HMAC 绑定 IP + UA
- 双层限流，超限返回 `429` 和 `Retry-After`
- 关闭 `/docs` 和 `/openapi.json`
- 去除 `Server` 头，并启用 `noindex`、CSP 和 `X-Frame-Options`

## 测试

```bash
pytest tests -q
```

## 免责声明

仅用于处理自己的账号会话刷新。请遵守 OpenAI 服务条款和当地法律。

## 许可证

本项目基于 MIT 许可证发布。原始版权声明保留在 `LICENSE` 中；二次开发与品牌化：`played104`。
