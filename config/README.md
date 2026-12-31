# 配置目录（挂载进容器的 `/app/config`）

仓库里这些都是**空白模板**，真值在各自的配置目录：

| 场景 | 目录 |
|---|---|
| 本机开发 | `.devdata/config/`（`scripts/dev.sh` 首次从模板复制） |
| 容器 | 宿主机 `./config/`（compose 挂载） |

挂载目录为空时，`docker/prepare.py` 从镜像的 `/app/defaults/` 复制模板过去（已有文件不覆）。

| 文件 | 改完什么时候生效 |
|---|---|
| `mijia.yaml` | 下一次请求（按 mtime 重读） |
| `agents.yaml` `APPEND_SYSTEM.md` | 下一次请求就生效；**已起着的会话在下一轮开始时**用新 prompt 重建进程（同一会话 id，上下文不丢），日志有一行 |
| `pi-models.json` `pi-settings.json` | 同上；软链到 `/data/pi/`，不用重启容器 |
| `homeos.yaml` | 重启容器（服务接入信息只在启动时读一次） |
| `server.token` | 重启容器 |

从 `v0.3.4` 及更早升级上来时，`config/` 里可能还留着 `agents.md`：它已经改名 `APPEND_SYSTEM.md`，
旧文件不会被读取，手动删掉即可。

`cc-safety-net-policy.json` 是**源文件**：构建期被拷进镜像的只读层
（`/app/web/.cc-safety-net/policy.json`），改它要重建镜像——运行时不读 `config/` 里的这份。

## `homeos.yaml` — 外部服务

```yaml
gotify:
  url: "http://gotify"
  token: ""
beszel:
  url: "http://beszel:8090"
  user: "" # 只读账号
  password: ""
  default_system_id: "" # 不传 ?system= 时读这台
mpd:
  host: "192.168.0.100"
  port: 6600
azure_asr:
  endpoint: "eastasia.stt.speech.microsoft.com"
  api_key: ""
  lang: "zh-CN"
speech:
  quiet: "20:00-07:00"
```

| 键 | 说明 |
|---|---|
| `gotify.url` / `token` | 播报通知用；缺任一项该功能不可用 |
| `beszel.url` / `user` / `password` | 本机指标用；缺任一项该功能不可用 |
| `beszel.default_system_id` | 不传 `?system=` 时读的机器（id 可从 `/api/metrics/systems` 查）；留空则调用方必须显式指定 |
| `mpd.host` / `port` | 无密码；`port` 留空 = 6600 |
| `azure_asr.endpoint` / `api_key` / `lang` | `endpoint` 只写区域域名（不带 `https://` 与路径）；`lang` 必须是完整 locale（裸 `zh` 会 400） |
| `speech.quiet` | 不播报的时段，`"20:00-07:00"` 这种写法（跨零点照写，起止相等算写错）；留空 = 全天可播 |

- **只有 `mpd.port`、`azure_asr.endpoint`、`azure_asr.lang` 有内置默认值**，删掉或留空回落到
  `app/config.py` 的 `DEFAULTS`；服务地址、账号、密码都必须写在文件里。
- **token 类凭据可用环境变量覆盖**（`GOTIFY_TOKEN`、`AZURE_SPEECH_KEY`），密码类不行。

## `server.token`

对外令牌（0600 的纯文本），容器首次启动由 `prepare.py` 生成，也可手写。留空 = 生产全关。
换令牌后所有客户端要重新取一次。

## 能力开关：配置存在就有，不存在就没有

没有单独的“启用”列表：装配时把每个能力的静态检查跑一遍，通不过的那组接口根本不挂（404，不是 503），
对应固定页也 404，首页格子隐掉；`/api/info` 的 `disabled` 里写原因。改好要重启（装配只在启动时算一次）。

表里第一列就是 `/api/info` 里 `disabled` / `capabilities` 的键：

| 键 | 靠什么存在 | 没有时 |
|---|---|---|
| `mijia.table` | `mijia.yaml` 能解析 | 米家页与 `/api/mijia/*` 都没了（`speech` 依赖同一张表，会一起没） |
| `speech` | 同上，且顶层有 `tts.did` | `/api/speech` 不存在 |
| `mpd` | `homeos.yaml` 的 `mpd.host` | 音乐接口没了 |
| `notify` | `gotify.url` + `gotify.token` | 通知接口没了 |
| `metrics` | `beszel.url` / `user` / `password` | 指标接口没了 |
| `asr` | `azure_asr.endpoint` + `api_key` | 语音识别接口没了，助手页也不画麦克风键 |
| `agent` | `agents.yaml` 有可用模式 + 两个 pi json 能解析 + 找得到 `pi` | 助手页 404 |
| `usage` | `OPENCODE_GO_API_KEY` 或 `DEEPSEEK_API_KEY` 至少一个配了 | `/api/agent/usage` 不存在 |

运行期的失败（登录态过期、上游挂了）仍然走 503 + 冷却，与“没配”区分开。

## `pi-models.json` / `pi-settings.json` — pi 自己的配置

- `pi-models.json`：provider（`baseUrl`/`api`）、模型能力（`reasoning`、`contextWindow`）、
  `compat.thinkingFormat`，以及 `apiKey`——可以写死，也可以写 `${OPENCODE_GO_API_KEY}` 从环境变量取。
  默认带 `opencode-go`（`${OPENCODE_GO_API_KEY}`）、`deepseek`（`${DEEPSEEK_API_KEY}`，只用 `deepseek-flash`）、
  `agnes`（`${AGNES_API_KEY}`，`agnes-3.0-flash`）。
- `pi-settings.json`：`defaultProvider`/`defaultModel`、`defaultProjectTrust`、遥测与界面开关。

`--provider`/`--model` 不再走命令行，全部以这两个文件为准。

## 联网检索

`search` / `fetch` 来自 `docker/pi-ext/web-search/index.js`（零依赖，只走 Exa）：
没配 key 请求公开 MCP 端点（匿名），配了 `EXA_API_KEY` 改走官方 REST。没有配置文件，要换 provider 得改扩展。

## `agents.yaml` / `APPEND_SYSTEM.md` — 页面上的模式

两段都以"追加"的方式进 system prompt（`--append-system-prompt`），顺序固定：`APPEND_SYSTEM.md` 在前、
该模式的 `prompt` 在后；不用 `--system-prompt`，那样会连带丢掉 pi 自带的工具说明与规则。

`agents.yaml` 一条一个模式：`id`、`label`、`hint`、`thinking`、`tools` 白名单、`prompt`。
`APPEND_SYSTEM.md` 是使用者身份与语气（跨模式不变）。加模式只改这两个文件，代码不认具体 id。

`tools` 里的工具名是 pi 的内置工具（`read write edit grep find ls`，`bash` 刻意不给改页面模式），
或者扩展提供的工具：`search` / `fetch` 来自 `docker/pi-ext/web-search`（仓库里的单文件扩展，只读联网）。

## `mijia.yaml` — 米家设备表

改设备不用改代码：房间、顺序、did、属性名全在这。两级结构，两级都是页面上直接显示的中文名字：

```yaml
rooms:
  客厅:
    吸顶灯: { did: "1095838227", prop: "on-3" }     # 没有 kind = 开关
    温湿度:                                          # 有 kind = 传感器
      kind: th
      did: "1095838227"
      props: { temperature: "temperature-6", humidity: "relative-humidity-6" }
# 播报用的音箱：不在房间里，它是「念出来」这个出口
tts: { did: "380188346" }
```

| 字段 | 说明 |
|---|---|
| 房间名 / 设备名 | 既是显示名也是 id。改名等于换了台设备 |
| `did` | 设备 did，不是设备名 |
| `prop` | 开关要写的属性名：`on`、`on-2`、`on-3` |
| `kind` | `th`（温度 + 湿度）或 `smoke`（状态 + 电量） |
| `props` | `th` 要 `temperature`/`humidity`；`smoke` 要 `status`/`battery` |
| 顶层 `tts.did` | 默认播报音箱；不写就必须每次显式指定 `did` |

写设备表时的四个坑：

- **所有字符串加引号**：YAML 1.1 里 `on` 是布尔、纯数字会读成整数，属性名就对不上。
- 名字里不能有 `/`（它拼 id 用）。
- 新增设备要重启服务：`get_devices_list` 只调一次（约 0.8s），缓存在进程里。
- 这个文件含真实 did（设备指纹，不是凭证），**不要随仓库外发**。
