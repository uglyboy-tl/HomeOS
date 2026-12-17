# HomeOS

家庭局域网的能力网关：一台 NAS 上的 FastAPI 容器，只包"别处做不了或做起来贵"的三样——
设备与执行（米家）、智能（agent/ASR/播报）、聚合。web 页面是它的第一个消费者，
目标屏只有墨水屏。自用项目：优先"跑得稳、改得动"，不为扩展性设计。

三条分界线：

1. **固定页**（`web/*.html`）只有人能改，路由写死在 `app/routes/pages.py` 的 `FIXED`。
2. **功能页**（`web/pages/<slug>/`）是 agent 唯一能写的地方；写边界靠挂载，密钥靠 cc-safety-net 的 deny_paths。
3. agent 的工作目录是 `web/`；模式（prompt、工具白名单、思考档位）全在 `config/agents.yaml`。

## 接口设计原则

先分类，再设计；完整清单在 `GET /api/openapi.json`（description 就是 docstring，先写清用途），
改了要同步 README 的接口段与 `tests/test_contract.py` 的路由快照。

- **按“承诺给谁”分类**：通用能力（无状态，其他程序可直接调）、会话型（内存态 + 常驻 SSE，
  只给自家页面，因此单 worker）、页面私有（只发文件）、健康检查（`/api/ready`）。
  新能力先在功能页里用起来，出现第二个客户端才升格通用；缓存是加速不是状态。
- **描述与执行分开**：`/api/info/*` 只报事实、不挂健康依赖（上游挂了也要能回答）；
  执行类挂 `health.deps(...)`，每请求先看缓存状态，冷却期内直接 503 而不是等超时。
- **路由只做四件事**：校验入参 → 调一个 service 方法 → 把领域异常翻成错误码 → 返回原始数据。
  格式化、排序、拼文案、算展示用的"正常/故障"都不在路由里。
- **成功返回资源本体，不包 `ok`**；失败一律 `{"error":{"code","message"}}`。
  `code` 是稳定枚举（见 `tests/test_contract.py` 的 `ERROR_CODES`），`message` 给人看，状态码说类别。
- **语义优先于便捷**：一个端点一件事，不用 `?action=` 做复合动作；设备 id 带斜杠就放 body 不放路径；
  写操作返回**读回后的真值**而不是 ack。
- **能力按配置装配**：`health.reason` 在装配时（`create_app`）跑静态检查，没配好的能力整组不挂接口与页面（404），
  而不是让每个请求去碰 503；`/api/info` 的 `disabled` 说明原因。运行期失败（登录态、上游挂了）仍然是 503。
- **默认 sync def**：`mijiaAPI` 一次读回约 1s，`async def` 会堵住整个事件循环。
  async 只给真长连接（SSE、WS、子进程读循环）。

## 认证两档

这层挡误用与扫描，不是定向攻击：能打开页面的人都拿得到合法 cookie，主边界在网络层。

- 自家前端：页面响应种 `homeos` cookie（`HttpOnly; SameSite=Strict`，https 才 `Secure`），
  里面是令牌的派生值——页面响应不认证就发，写原文等于公开钥匙。
- 其他程序：`X-HomeOS-Token: <config/server.token>`（或 `Authorization: Bearer`）。
- 容器内的 agent：loopback 直连的 `GET` 免令牌（它只能读家里状态）；写请求与自己的
  `/api/agent/*`、`/api/info/agent*` 仍要令牌。带任何转发头就不算直连。
- 没挂的能力回 404、挂了没令牌回 401：扫一遍路径就知道哪些能力配好了。这在主边界
  位于网络层的前提下接受；不拿它当秘密。
- 未配令牌时只有 `HOMEOS_DEV=1` 放行，生产一律 401；容器首次启动会自动生成一个。

## 代码原则

- **去冗余**：同一件事只在一个地方说；重复判断、只包装一行的函数、复述代码的注释都算冗余。
- **合理抽象**：重复两次以上且语义一致才抽，抽完要减少阅读量而不是把逻辑藏远。
- **语意性**：命名、结构、数据流自己说清做了什么。
- **注释要有预算**：模块 docstring ≤3 行，函数/类 ≤1 行，行内 `#` ≤1 行且贴着那一行。
  只留三种——非显然的约束（外部协议、并发、平台差异）、反直觉的取舍、不这样写就会错的地方。
  写完自问：删掉它会不会有人写错？不会就不是注释。
- **Python**：ruff line-length 100、py312、`E F I UP B BLE SIM`；宽泛捕获写 `# noqa: BLE001` 并说明原因。

## 前端

只一条：**动 `web/` 之前先读 [`web/DESIGN.md`](web/DESIGN.md)**，原则、数值来源、验收判据都在那里。
这里只留三条不进那篇的硬约束：不引构建步骤与 CDN、不引前端框架（固定页可用 `assets/vendor/` 的
Alpine 本地副本，功能页不得引）、页面只写 `rem`。

## 工作流

- 改 `app/` 或 `web/`：`dev.sh` 验页面与 `/api/*`，`pytest` 验逻辑；推到 NAS 后热重载即生效。
- 镜像层（`docker/`、`docker/pi-ext/`）只能重建镜像验；`sync.sh` 送不到那里。
- NAS 上的 `config/`、`.env` 是真值，脚本不推。

## 不要做

- 不加数据层：没有 sqlite、没有页面后端；状态只留在浏览器或 `/data` 里。
- 不做登录体系（没有用户、没有会话管理）。
- 不写死密钥：token/key 进 `config/homeos.yaml`，`app/` 里不出现密钥字面量。
- 环境变量只当"可轮换 token"的覆盖（`GOTIFY_TOKEN`、`AZURE_SPEECH_KEY`、`OPENCODE_GO_API_KEY`、`DEEPSEEK_API_KEY`、`AGNES_API_KEY`、`EXA_API_KEY`）；
  密码与运行参数走 `app/config.py`。路径类例外：`HOMEOS_PI_BIN/AGENT_DIR/EXTENSIONS/SESSION_DIR/CONFIG_DIR/LOG_LEVEL/DEV`。
- 一次性操作当场用命令行做，不往 `docker/entrypoint.sh` 里加分支（本机的放 `scripts/dev.sh`）。
- 不自动 `git commit` / `git push`。

## 已知的坑

- **uvicorn 只能单 worker**：会话型接口的状态与常驻 pi 进程都在内存里，SSE 订阅同一份快照，
  多 worker 会各自失联。别为了"网关"加 `--workers`。
- **米家写后必须读回**：`set()` 只回 ack，云接口约 1s 延迟；间隔 0.4s 重读最多 4 次，等于目标值才算成功。
- **米家缓存分层**：开关 3s 内存、温湿度 300s、烟感 900s，后两者落盘 `/data/mijia/state.json`；
  读失败退回旧值并标 `stale`。落盘是为了同一次运行内多房间共享一次云读取。
- **`get_devices_list` 只调一次**（约 0.8s，缓存成常量）：新增设备要重启服务。
- **前端语音入口已移除**（2026-12，Azure 实时识别按音频时长计费）：`/api/asr/stream`、`/api/speech`
  与 `services/asr.py`、`services/speech.py` 都在，只是页面不再调；恢复前端看 git 历史。
  原先的约定仍然成立：播报由调用方发起（页面已不调），去 markdown、截断 200 字、静音判定都在 `services/speech.py`；
  一轮音频必须共用同一个 `X-RequestId`，每帧换 id 云端只回 `turn.start`；语音只在桌面/常规浏览器可用
  （inkPalm 的 EinkBro 交付音频会丢块）。
- **pi 的 RPC 是行列协议**：按 `\n` 切 JSON，`response` 按键 id 对，其余是事件；
  `--extension` 路径按 cwd 解析，必须传绝对路径。
- **米家重新登录必须人扫码**；登录态与对话会话都在 `/data` 的卷里，重启不丢。
