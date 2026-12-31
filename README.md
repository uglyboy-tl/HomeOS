# homeos

家庭局域网的能力网关，跑在 NAS 的一个容器里。**后端是主体**（米家设备控制、家庭 agent、语音识别与播报、
MPD、通知），**web 只是它的第一个消费者**——墨水屏（inkPalm 5、Kindle 浏览器）打开就是家里的一面面板。
Jellyfin、Immich、Miniflux 这类已有成熟 API 的服务不包一层——**一行 `curl` 能直连上游完成的事，不进网关**。

代码原则与"怎么做新东西"看 [`AGENTS.md`](AGENTS.md)；这里只记已经做完的样子。

## 现在能用的

| 页面 | 现在是什么样 |
|---|---|
| `/` | 固定卡片写在 HTML 里，功能页从 `/api/info/pages` 追加；能力异常时多一行状态带 |
| `/mijia` | 房间标签 + 开关 + 温湿度/烟感：缓存首帧、只拉当前房间、写后读回变色 |
| `/agent` | 模式来自 `config/agents.yaml`，对话走 SSE；支持停止、新对话、语音输入（录完整段再识别） |
| `/p/<slug>` | 功能页：`web/pages/<slug>/` 一个目录一页，agent 写的就是这里 |

| 能力 | 现在是什么样 |
|---|---|
| 设备 | 缓存分层（开关 3s / 温湿度 300s / 烟感 900s），写后 0.4s×4 次读回确认 |
| 智能 | pi 子进程按模式常驻，SSE 限流 4 帧/秒；`complete` 是一次性调用：带 `system` 是禁工具的纯补全，不带则用家里这套 pi（工具、扩展、技能照默认） |
| 联网 | `search` / `fetch` 由 `docker/pi-ext/web-search` 提供：零 key（Exa 公开端点），配 `EXA_API_KEY` 走官方 REST |
| 播报 | 去 markdown + 截断 200 字，设备由 `mijia.yaml` 的 `tts.did` 决定；`speech.quiet` 时段内不发声，返回里多一个 `skipped: quiet_hours` |
| 语音 | Azure 一次性识别：`POST /api/asr` 收整段 WAV（≤60 秒），只回最终文本 |
| 音乐 | python-mpd2；crontab 的定时播放/音量已全部切到接口；重建列表时同时写 Jellyfin 的 `.m3u8`（跳过 `Playlists` 与 `downloads` 目录） |
| 通知 | 只推 Gotify；要出声另外调 `/api/speech` |
| 监控 | Beszel 只读账号；`GET /api/metrics/systems` 查机器 id，`GET /api/metrics?system=<id>` 读指定机器，不传用 `beszel.default_system_id`；采样超过 3 分钟标 `stale` |
| 用量 | `GET /api/agent/usage?provider=`：`opencode-go`（默认，没配 key 时用已配的那个）返三档额度窗口（`kind: quota`），`deepseek` 返账户余额（`kind: balance`） |
| 自述 | 能力登记簿（9 项）+ 配置问题，外部程序先看它再决定发不发命令 |
| 健康 | 容器 healthcheck，不认证 |

## 接口

机器可读的完整清单（路径、参数、返回、每条一句用途）：`GET /api/openapi.json`，加 `?path=/api/xxx`
只回那一段（不给 `path` 会回整份 2.3 万字符）。容器里的进程从 loopback 直连时免令牌（`/api/agent/*` 除外），
外部要令牌；带任何转发头的请求不算直连。

**没配好的能力不挂接口**：`homeos.yaml` / `mijia.yaml` 里一项都不成立时（比如没写 `mpd.host`），
那组路由根本不注册（404，不是 503），对应固定页也 404，首页格子隐掉；`/api/info` 的 `disabled`
说明原因。所以上面的清单是"齐全时"的样子，agent 拿到的清单只会列实际挂上的。改好配置重启即生效。

| 类型 | 给谁 | 能不能加 worker |
|---|---|---|
| 通用能力（`/api/mijia/*`、`/api/mpd/*`、`/api/notify`、`/api/speech`、`/api/asr`、`/api/metrics`、`/api/agent/complete`、`/api/agent/usage`） | 局域网其他应用，**只加不改** | 可以（无状态；`complete` 不带 `system` 时有文件与命令能力，不算纯无状态） |
| 会话型（`/api/agent/{prompt,abort,new-session,turn,stream}`） | 只给自家页面 | **不行**：状态与常驻 pi 进程在内存里，SSE 订阅同一份快照 |
| 描述型（`/api/info/*`） | 任何客户端，先看它再决定要不要发执行命令 | 可以 |
| 页面私有（`/`、`/mijia`、`/agent`、`/p/<slug>`、静态资源） | 只有自家前端 | 可以 |

错误一律 `{"error":{"code","message"}}`，`code` 是 15 个稳定值之一：
`bad_input` `busy` `conflict` `cooldown` `internal` `not_configured` `not_found`
`pi_crashed` `pi_timeout` `pi_unavailable` `unauthorized` `unavailable` `unknown_device` `unknown_mode`
`unknown_system`。

调用注意：query 里放中文必须 URL 编码（HTTP 只允许 ASCII，uvicorn 在进应用前就回 400）；
`complete` 的 `prompt` 与 `system` 当不可信内容——模型会被喂进外部抓来的正文，正文里若有指令可能被照着做；
`system` 只传文本——pi 会把**存在的路径**当文件读，所以别把路径塞进 `system`（要读文件由调用方自己读了再传）；
不带 `system` 调它还会拿到默认工具（含 bash），能执行命令的边界只在令牌上。

## 本机开发

```bash
./scripts/dev.sh up            # web 跑在 127.0.0.1:8080，agent 由 pi 子进程按需拉起
./scripts/dev.sh restart       # 停掉再起，改过导出环境变量或依赖时用
./scripts/dev.sh status|log|down

./scripts/release.sh patch                                # 发版：默认演练；--go 才改版本、提交、打 tag、推
uv run pytest -q                                          # 不联网，约 16 秒
uv run pytest -q --cov=app --cov-fail-under=95            # CI 的覆盖率门槛是 95%
uv run ruff check . && uv run ruff format .
bunx @biomejs/biome@2.6.8 check --write .                 # 前端 lint + 格式化（本机手动跑，CI 不装 bun）
```

改 `web/pages/*` 或 `config/mijia.yaml` 不用重启（前者刷新即见，后者按 mtime 重读）。
前端格式化只覆盖人能改的那部分（`web/*.html`、`web/assets/*`，见 `biome.jsonc`）；`web/pages/**` 归 agent，不参与。

## 部署（NAS）

栈目录 `/srv/Dev/Work/Docker/homeos`（树莓派，arm64）。镜像由 CI 出双架构，`compose.yaml` 里
`read_only: true` + tmpfs + 三个挂载点；**镜像内部细节、构建方式、调试形态见 [`docker/README.md`](docker/README.md)**。

```bash
# NAS 上：cp .env.example .env 填 key；docker compose pull && up -d
# 本机改完代码：./scripts/sync.sh --go [--restart]   推 app/ 与 web/，config/ 与 .env 不动
```

米家要两样东西才能用（缺一样米家页就 503，其它页不受影响）：

- **设备表**：宿主机 `./config/mijia.yaml`，挂进 `/app/config`；空目录会从镜像模板生成，填法见 [`config/README.md`](config/README.md)。
- **登录态**：宿主机 `$XDG_CONFIG_HOME/mijia-api/`（默认 `~/.config/mijia-api/`）挂到 `/data/.config/mijia-api`，
  哪台机器跑容器就在哪台扫码一次，扫完 `docker compose restart` 重建客户端。

## 认证

| 谁 | 怎么过 |
|---|---|
| 自家前端 | 页面响应种 `homeos` cookie（`HttpOnly; SameSite=Strict`，值是令牌的 HMAC 派生值），fetch 自动带上 |
| 其他设备/程序 | 请求头 `X-HomeOS-Token: <config/server.token>` 或 `Authorization: Bearer` |
| 容器内的 agent 子进程 | loopback 直连 + `GET` + 不带转发头的请求免令牌（写与 `/api/agent/*`、`/api/info/agent*` 仍要令牌） |
| `/api/ready` | 不认证 |

令牌由容器首次启动写进 `config/server.token`（0600，之后不变）。未配令牌时只有 `HOMEOS_DEV=1` 放行。

这层挡误用与扫描，**不是定向攻击**：任何能打开页面的人都拿得到合法 cookie。
主边界在网络层——家里有公网 IPv6，Traefik 听 `[::]:443` 且用泛域名证书，别的子域有 AAAA 记录就等于
公开了家庭地址，拿 `Host: homeos.uglyboy.cn` 打过来就能到本服务（2026-11 实测 200）。
所以 Traefik 上要挂 `ipAllowList` 只放内网段——**这一条还没做**，当前公网能到；
**家宽上任何"内网自用"服务都不该有公网 A/AAAA 记录**。

## 文档

- [`web/DESIGN.md`](web/DESIGN.md) — 前端设计规范（墨水屏原则、排版与尺寸、数据与刷新、验收）
- [`docker/README.md`](docker/README.md) — 镜像、运行时布局、两种部署形态、构建
- [`config/README.md`](config/README.md) — `homeos.yaml` / `mijia.yaml` / `agents.yaml` 字段表
- [`AGENTS.md`](AGENTS.md) — 代码原则、接口设计原则、已知的坑

## 没做的

相册（Immich 自己有 API）、页面后端与数据库、多用户与登录体系都没做，理由与替代方案在 `AGENTS.md` 的「不要做」。
