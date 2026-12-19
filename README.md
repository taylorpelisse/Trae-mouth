# Trae Mouth

<img src="assets/logo.svg" alt="Trae Mouth" width="88" align="right">

把 Trae CN 账号池变成标准的 OpenAI / Anthropic 接口。

```text
客户端（Codex · Claude Code · OpenAI / Anthropic SDK） → Trae Mouth → Trae CN 账号池
```

一个 Python 进程加一个 SQLite 文件，自带管理后台。[更新日志](https://github.com/taylorpelisse/Trae-mouth/releases) · [问题反馈](https://github.com/taylorpelisse/Trae-mouth/issues)

**适用场景**

- 单账号也要标准接口：给 Codex、Claude Code 或任何 OpenAI 兼容客户端用
- 多账号分摊额度：自动选号、粘性、换号、临期积分优先
- 多人多 Key：配额、IP 白名单、scope、按 Key 绑定账号，各管各的

## 管理后台

| 仪表盘 | 模型 |
| --- | --- |
| <img src="assets/dashboard.png" alt="仪表盘：账号健康、调用趋势与上游状态"> | <img src="assets/models.png" alt="模型目录：42 个模型与能力标记"> |

- **仪表盘**：账号健康与调用概览，调用趋势、Token 构成、积分收支，0.5 秒自动刷新
- **账号**：登录助手 / 手动 / 本机三种导入方式，备注、排序、单账号并发、启停、临期积分提醒
- **模型**：全部账号目录的合并视图，标注上下文、推理档位、视觉、原生工具与 1M 变体，一键复制模型 ID
- **密钥**：下游 Key 的配额、IP 白名单、scope 与账号绑定；只存哈希，明文仅创建时展示一次
- **设置 / 功能**：通道、原生工具、并发限流、维护时刻、模型别名、在线更新，改完即时生效
- **测试台**：选模型、选通道直接对话，带工具探针与 1M 探针

---

## 快速开始

```bash
# Docker（推荐）：/data 归容器内 UID 10001 所有，首次部署先建目录并授权
sudo mkdir -p /srv/trae-mouth/data && sudo chown 10001:10001 /srv/trae-mouth/data
docker run -d --name trae-mouth -p 18792:18792 \
  -v /srv/trae-mouth/data:/data --env-file .env \
  ghcr.io/taylorpelisse/trae-mouth:latest

# 或本机运行（Python 3.10+）
python -m pip install -r requirements.txt
cp .env.example .env
python run.py
```

打开 `http://127.0.0.1:18792/admin` 创建管理员，然后：

- **导入账号** — 登录助手生成导入码并下载脚本，浏览器授权后自动回传；也可以粘贴 Cloud-IDE-JWT / refreshToken，或在与 Trae 同机时直接读本机 `storage.json`
- **创建密钥** — 在「密钥」页创建下游 API Key，可限制配额、IP 和账号
- **接入客户端** — 把 `base_url` 指向本服务，见[客户端接入](#客户端接入)

模型 ID 以 `GET /v1/models` 为准，或在「模型」页复制。

<details>
<summary><strong>对外部署</strong></summary>

```dotenv
TRAE_MOUTH_HOST=0.0.0.0
TRAE_MOUTH_API_KEY=<随机长串>
TRAE_MOUTH_ADMIN_PASSWORD=<强密码>
TRAE_MOUTH_PUBLIC_BASE_URL=https://trae.example.com
TRAE_MOUTH_COOKIE_SECURE=1
TRAE_MOUTH_TRUST_PROXY=1
TRAE_MOUTH_ALLOW_LOCAL_IMPORT=0
```

未配置 `TRAE_MOUTH_API_KEY` 时只接受本机回环请求。`data/` 必须挂载为卷，数据库、主密钥和运行时锁都在里面。对外部署必须设置 `TRAE_MOUTH_ADMIN_PASSWORD`（或先在回环地址完成初始化），并确认 `TRAE_MOUTH_ALLOW_LOCAL_IMPORT=0`。

</details>

<details>
<summary><strong>反向代理</strong></summary>

流式响应需要关闭代理缓冲，并把读超时设长：

```nginx
location / {
    proxy_pass http://127.0.0.1:18792;
    proxy_http_version 1.1;
    proxy_set_header Host $host;
    proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
    proxy_set_header X-Forwarded-Proto $scheme;
    proxy_buffering off;
    proxy_read_timeout 600s;
}
```

</details>

---

## 架构

```text
 Trae Mouth（单进程）
 ├─ 协议层     /v1/chat/completions · /v1/responses · /v1/messages
 │             只做协议翻译，其余全部复用 chat 链路
 ├─ 对话链路   鉴权 → 模型解析 → 账号选择 → 通道选择 → 流式转换
 │             失败换号 · 心跳 · 用量与计费
 ├─ 账号池     导入 · 粘性 · 轮转 · 冷却 · 并发 · Key 绑定
 ├─ 维护调度   令牌续期 · 保活 · 积分 · 签到 · 模型目录（全部错峰）
 └─ 上游适配   IDE / Web 通道 · 原生工具 · 图片上传 · 附件解析

 存储 SQLite（WAL）+ master.key  ·  管理后台 /admin（React）
```

| 层 | 职责 |
| --- | --- |
| 协议层 | 三套下游协议的请求解析、响应与 SSE 事件转换；Responses 与 Messages 不自己选号、不计费 |
| 对话链路 | 鉴权、Key 配额与 scope、模型解析、账号选择、失败换号、流式心跳、用量记录 |
| 账号池 | 导入与加密存储、会话粘性、轮转、冷却、并发上限、按 Key 绑定 |
| 维护调度 | 令牌续期、保活、积分刷新、自动签到、模型目录刷新 |
| 上游适配 | IDE / Web 通道对话、原生工具通道、图片上传、附件解析、模型目录、签到 |
| 管理后台 | React 单页应用，由 FastAPI 在 `/admin` 直接提供 |

<details>
<summary><strong>一次请求的处理顺序</strong></summary>

1. **鉴权**：`Authorization: Bearer <key>` 或 `x-api-key`；校验 scope、配额、IP 白名单
2. **模型解析**：按模型名（可带通道前缀）和全局配置决定通道与是否用 1M 变体
3. **账号选择**：显式指定 → 会话粘性 → Key 绑定范围 → 临期积分优先 → 最小在途；跳过冷却中、低于闸值的账号
4. **构造上游请求**：带 `tools` 且 `tool_choice` 不为 `none`，或消息里带图片（1.0.1 起），走原生工具通道，否则走普通对话通道
5. **流式解析**：上游 SSE 转回下游协议事件；无输出期间按 `TRAE_MOUTH_STREAM_HEARTBEAT` 发心跳
6. **失败处理**：首字超时、限流、账号级错误触发换号，单次最多换 `TRAE_MOUTH_ACCOUNT_FAILOVER_LIMIT` 个账号；工具会话换号后用完整历史重建
7. **用量记录**：Token、缓存命中、首字延迟、耗时、错误落库；积分从账单接口异步回查

</details>

---

## 核心功能

### 能力总览

| 通道 | 前缀 | 工具调用 | 多模态 | 1M 上下文 |
| --- | --- | --- | --- | --- |
| **IDE** | 默认 | 支持（原生优先，失败退文本桥） | 支持 | 支持 |
| Solo | `solo-` | 支持（原生优先，失败退文本桥） | 支持 | — |
| Remote | `remote-` | 不支持（带 `tools` 直接 400） | 不支持（纯文本） | — |
| Work | `work-` | 不支持（带 `tools` 直接 400） | 不支持（纯文本） | — |

下游协议：OpenAI Chat Completions、OpenAI Responses、Anthropic Messages，均支持流式与工具调用；OpenAI Chat 的思考内容放在 `reasoning_content`，Responses API 映射为 `reasoning` 输出项，Anthropic 暂不下发 thinking 块（上游没有可回传的签名）。

<details>
<summary><strong>切换通道</strong></summary>

```dotenv
# 关闭 web 通道（默认开启）：模型 ID 直接写，所有请求走 IDE / SOLO
TRAE_MOUTH_GLOBAL_IDE=1
# 关闭后用前缀选通道：remote-<模型 ID>、work-<模型 ID>
# 也可以用请求头 X-Trae-Channel
```

</details>

<details>
<summary><strong>响应头与状态码</strong></summary>

每个响应都带排查用的头：

| 头 | 含义 |
| --- | --- |
| `X-Request-Id` | 请求 ID，用于 `GET /v1/usage/{request_id}` 回查用量与结算 |
| `X-Trae-Account-Id` | 处理本次请求的账号 |
| `X-Trae-Model` / `X-Trae-Provider-Model` | 解析到的上游配置名与模型 ID |
| `X-Trae-Max-Mode` | 是否使用了 1M 变体 |
| `X-Trae-Failover` | `1` 表示发生过换号 |
| `X-Trae-Channel` | 实际通道：`v5` / `v3` / `text` / `web` |
| `X-Trae-Conversation-Id` | 会话键，可直接用于下方会话控制接口 |
| `X-Trae-After-Compaction` | `1` 表示本轮高上下文/已压缩路径携带了 `after_compaction=true` |

`/v1/*` 错误统一为 OpenAI 结构 `{"error":{"message","type","code"}}`：

| 码 | 场景 |
| --- | --- |
| 400 | 参数校验失败；Anthropic 缺 `max_tokens`；工具参数不是合法 JSON |
| 401 / 403 | Key 无效 / scope 不足、IP 不在白名单 |
| 404 | 模型不在目录中 |
| 429 | Key 配额用尽 |
| 503 | 无可用账号；Key 绑定账号全部不可用时 `no allowed account for this api key` |
| 504 | 等待上游首字超时 |

</details>

### 会话控制 API

使用请求头 `x-conversation-id`（或 body 的 `conversation_id` / 响应头 `X-Trae-Conversation-Id`）指定会话：

| 接口 | 作用 |
| --- | --- |
| `GET /v1/sessions/{session_id}` | 查看会话保存的原生分支、协议、`context_id`、待回灌工具与历史计数 |
| `DELETE /v1/sessions/{session_id}` | 清空该会话的原生状态与历史图片引用（幂等） |
| `POST /v1/sessions/{session_id}/stop` | 对 V5 上下文发送 `{"action":"cancel"\|"finish"}`，可选 `branch_id` |
| `POST /v1/sessions/{session_id}/compact` | 手动压缩 V5 上下文，可选 `{"prompt":"...","branch_id":"..."}`，返回并保存摘要更新 |

### 工具调用

带 `tools` 且 `tool_choice` 不为 `none` 的请求走原生工具通道：模型发起调用后网关下发 `tool_calls`，客户端执行完回传结果，网关在同一任务里续轮。1.0.1 起没有 `tools` 但带图片的请求也走原生通道，以便回看历史图片。

- **工具在调用方执行** — 网关只做协议转换，不碰文件和命令
- **自动回退** — 原生通道不可用时退回提示词桥接，对客户端行为一致
- **未声明的内置工具** — 模型调用客户端没声明的工具时，网关回灌「工具不可用」让它直接作答，不丢内容
- **内置子代理映射** — 模型倾向调用上游 `Task` 子代理时，映射到客户端声明的子代理工具
- **超长工具结果分段读取** — V3 截断工具结果时会把全文缓存在网关，模型可通过内部 `read_tool_result` 按偏移分段读取

<details>
<summary><strong>原生工具配置</strong></summary>

```dotenv
TRAE_MOUTH_NATIVE_TOOLS=1            # 原生工具通道，默认开启
TRAE_MOUTH_NATIVE_V5=0               # V5 增量工具独立开关（默认关闭）；开启后约 900k token 内支持原生工具，更高上下文回退 V3
TRAE_MOUTH_NATIVE_V5_STREAM_ARGS=1       # V5：大字符串工具参数边收边下发，其余字段收齐后规范化补齐
TRAE_MOUTH_NATIVE_V5_FOLLOWUP_CONTINUE=1  # V5：工具结果与新消息一起到达时在原上下文续接，不整段重放
TRAE_MOUTH_NATIVE_V5_CARRY_HISTORY=1      # V5：新建上下文时带上已有会话的历史
TRAE_MOUTH_NATIVE_INTERVAL=0         # 单账号两次原生请求的最小间隔（秒），默认 0 不等待
```

</details>

### 请求指纹清洗

转发前把系统提示和工具描述里出现的第三方客户端名称（Claude Code、Codex、Cline 等）逐字替换成中性说法，减少上游按客户端特征识别请求的可能。只改系统提示（含 `developer` 消息）和工具描述，用户消息、历史对话和工具结果原样转发。

- **默认关闭** — `TRAE_MOUTH_FINGERPRINT_CLEAN=0`，可在设置页「请求指纹清洗」开启
- **内置规则始终生效** — 设置页「请求指纹清洗规则」可以覆盖某条内置规则的改写结果、停用它，或追加新规则；保存后对下一条请求生效，无需重启
- **按顺序逐字替换** — 不使用正则，区分大小写；规则按列表顺序依次应用

### 多模态

- **图片** — 按官方流程上传换取引用，只上传最后一条用户消息里的图片
- **附件** — PDF、docx / xlsx / pptx、文本在网关侧解析为文本随消息提交
- **不支持** — 扫描版 PDF、旧版 `.doc` / `.xls` / `.ppt`、音视频
- **Web 通道（Remote / Work）仅纯文本** — 图片、附件、音视频块会被直接丢弃（不报错、不上传）；需要多模态请用 `ide-` / `solo-` 模型。上游协议本身支持 `type:"image", data:{image_id}` 与 `type:"attachment"`，网关尚未实现，留待后续接入

### 账号池

- **会话粘性** — 对话 key 由模型 + 首条消息 + API Key 派生，同一会话优先落同一账号，TTL 7 天
- **失败换号** — 首字超时、限流、账号错误时自动换号，单次最多换 2 个；原生工具会话换号后用完整历史重建
- **冷却与闸值** — 失败账号冷却 120 秒；余额低于 100 的账号不接新请求
- **模拟设备** — 每账号独立生成对齐官方格式的模拟设备（机器码、设备号、主机名与硬件档案），首次使用时向上游 AHA 注册换取合法设备号并持久化
- **临期积分优先** — 新对话优先选 14 天内最早到期积分的账号
- **轮转分摊** — 空闲 30 分钟或消耗余额 20% 后允许换号
- **按 Key 绑定** — 把不同 Key 的流量固定到不同账号

### 自动维护

全部按上游风控特征调整过，针对账号池的操作一律错峰执行。

- **令牌续期** — 与官方客户端一致，剩余不足 24 小时才续期；按各账号自己的到期时间排队并随机延迟 0–6 小时，避免同批账号挤在同一分钟
- **自动签到** — 每账号独立设备号，被按设备限流时自动换号并冷却 15 分钟
- **积分与目录** — 积分默认每天 08:30 / 14:30 / 20:30 刷新，模型目录 IDE 按天、Web 按周过期
- **拥堵探针** — 默认关闭；在功能页开启后每天 09:00 对所选模型各发一个极小请求，模型页显示顺畅 / 正常 / 拥堵
- **错峰** — 账号间隔 10 秒、抖动 0–60 秒，不需要发请求的账号不占间隔

---

## 客户端接入

OpenAI SDK：

```python
from openai import OpenAI
client = OpenAI(base_url="http://127.0.0.1:18792/v1", api_key="<你的 Key>")
rsp = client.chat.completions.create(model="<模型 ID>", messages=[{"role": "user", "content": "你好"}])
```

Anthropic SDK：

```python
import anthropic
client = anthropic.Anthropic(base_url="http://127.0.0.1:18792", api_key="<你的 Key>")
rsp = client.messages.create(model="<模型 ID>", max_tokens=1024, messages=[{"role": "user", "content": "你好"}])
```

Claude Code：

```bash
export ANTHROPIC_BASE_URL=http://127.0.0.1:18792
export ANTHROPIC_AUTH_TOKEN=<你的 Key>
claude
```

Codex（`~/.codex/config.toml`）：

```toml
model = "<模型 ID>"
model_provider = "trae-mouth"

[model_provider.trae-mouth]
name = "Trae Mouth"
base_url = "http://127.0.0.1:18792/v1"
wire_api = "responses"
```

### 图片与视频生成

图片同步生成：

```bash
curl http://127.0.0.1:18792/v1/images/generations \
  -H "Authorization: Bearer <你的 Key>" \
  -H "Content-Type: application/json" \
  -d '{"model":"seedream-5","prompt":"一只橘猫，扁平插画","size":"2048x2048"}'
```

视频异步生成：

```bash
curl http://127.0.0.1:18792/v1/videos/generations \
  -H "Authorization: Bearer <你的 Key>" \
  -H "Content-Type: application/json" \
  -d '{"model":"doubao-seedance-2-0-mini","prompt":"小猫在草地上散步","resolution":"480p","duration":5}'
```

创建后返回 `id` 和 `status_url`，轮询状态接口；成功结果里带 `url` 和 `poster_url`。图片支持 `watermark`、`reference_images`，视频支持 `reference_images`、`reference_video`；参考素材用 `data:image/...;base64` 或 `data:video/mp4;base64` 传入。结果 URL 带 1 小时签名，过期后重新查询任务即可。

创建请求可带 `Idempotency-Key` 避免重试时重复生成。视频任务可用 `POST /v1/videos/generations/{id}/cancel` 取消，失败或取消后可用 `POST /v1/videos/generations/{id}/retry` 重试；带参考素材的任务需要重新提交。生成结果默认永久保留，设置 `TRAE_MOUTH_MEDIA_RETENTION_DAYS`（天）后由后台定期清理。

### 管理面访问令牌

后台「设置 → 访问令牌」可以创建 `tma_` 管理令牌，供脚本、CI 或外部面板调用管理接口。令牌分只读和管理员两种权限，明文只在创建时显示一次。

外部面板用管理员令牌访问 `/api/keys`，可以创建、查询、改期和删除个人 `tm_` Key；令牌管理、管理员密码、账号导入、下游 Key 管理、设置、清日志和在线更新仍只接受浏览器会话。

---

## 配置

| 文件 | 说明 |
| --- | --- |
| `.env` | 监听、管理员、账号策略、对话与工具、上游地址；全部变量见 `.env.example` |
| `data/trae_mouth.db` | SQLite 数据库：账号、Key、设置、日志、用量 |
| `data/master.key` | 32 字节主密钥，首次启动自动生成；丢失后已加密的令牌不可恢复 |

后台「设置」页保存过的项存在数据库里，优先于环境变量。

| 变量 | 默认 | 说明 |
| --- | --- | --- |
| `TRAE_MOUTH_HOST` / `TRAE_MOUTH_PORT` | `127.0.0.1` / `18792` | 监听地址与端口 |
| `TRAE_MOUTH_API_KEY` | 空 | 下游主 Key，逗号分隔多个；留空只允许本机访问 |
| `TRAE_MOUTH_DATA_DIR` | `./data` | 数据目录 |
| `TRAE_MOUTH_ADMIN_PASSWORD` | — | 管理员初始密码，留空则首次访问时创建 |
| `TRAE_MOUTH_ALLOW_LOCAL_IMPORT` | `1` | 允许读本机 Trae `storage.json`，公网置 0 |
| `TRAE_MOUTH_NATIVE_TOOLS` | `1` | 原生工具通道 |
| `TRAE_MOUTH_NATIVE_V5` | `0` | V5 增量工具独立开关，默认关闭；开启后约 900k token 内支持原生工具，更高上下文或不可用时回退 V3 |
| `TRAE_MOUTH_NATIVE_V5_STREAM_ARGS` | `1` | V5：把大字符串工具参数（`content`、`command` 等）边收边下发给客户端，其余字段收齐后按 schema 规范化再补齐；关闭后退回一次性下发 |
| `TRAE_MOUTH_NATIVE_V5_FOLLOWUP_CONTINUE` | `1` | V5：工具结果和新的用户消息一起到达时，在原上下文里续接并带上这条消息，不再整段重放 |
| `TRAE_MOUTH_NATIVE_V5_CARRY_HISTORY` | `1` | V5：不得不新建上下文时（切换模型、换账号等），把已有会话的历史带进新上下文 |
| `TRAE_MOUTH_FINGERPRINT_CLEAN` | `0` | 请求指纹清洗：转发前把系统提示和工具描述里的客户端名称改成中性说法，默认关闭 |
| `TRAE_MOUTH_GLOBAL_IDE` | `1` | 关闭 web 通道；开启后只走 IDE / SOLO，Remote / Work 不可用 |
| `TRAE_MOUTH_FIRST_TOKEN_TIMEOUT` | `60` | 等待上游首字超时（秒） |
| `TRAE_MOUTH_MIN_ACCOUNT_CREDITS` | `100` | 最低积分闸值，0 不限制 |
| `TRAE_MOUTH_BILLING_WINDOW` | `60` | 账单结算等待窗口（秒），超过仍未到账单按估算落账 |
| `TRAE_MOUTH_BILLING_SCAN` | `5` | 账单轮询与估算扫描间隔（秒） |
| `TRAE_MOUTH_UPDATE_REPO` | `taylorpelisse/Trae-mouth` | 在线更新源，显式留空则不联网 |
| `TRAE_MOUTH_DISABLE_SELF_UPDATE` | `0` | 容器部署置 1 |
| `TRAE_MOUTH_AUTO_UPDATE` | `0` | 自动更新：开启后每小时检查一次 Release，发现允许范围内的新版本就自动安装并重启（等到没有请求在处理时才重启）；管理后台可以打开 |
| `TRAE_MOUTH_AUTO_UPDATE_SCOPE` | `patch` | 自动更新允许的范围：`patch` 仅补丁版本，`minor` 补丁和小版本；大版本用「一键更新」手动安装 |
| `TRAE_MOUTH_LOG_LEVEL` | `INFO` | `DEBUG` / `INFO` / `WARNING` / `ERROR` |

---

## 运维

<details>
<summary><strong>备份与恢复</strong></summary>

```bash
python tools/backup.py --root . --data ./data --out ./backups --keep 7
python tools/backup.py --root . --with-code   # 连同源码与前端构建
python tools/backup.py --root . --without-media  # 只备份数据和密钥
```

SQLite 在线备份导出一致快照，连同 `master.key`、管理员密码文件、`.env` 和 `data/media` 生成结果打成 zip，带 `manifest.sha256` 校验。恢复：停止服务，解压覆盖 `data/` 与 `.env`，重新启动。

</details>

<details>
<summary><strong>升级</strong></summary>

- **Docker** — 拉新镜像后重建容器；容器内自更新已禁用
- **在线更新** — 「设置」页每小时检查一次 Release，可一键安装；安装前校验安装包，替换前自动备份，新版本启动失败时自动回滚
- **手动** — 下载 `trae-mouth-<tag>.zip`，替换程序文件后重启

数据库启动时自动迁移，`.env` 与 `data/` 不受影响。

在线更新的保护措施：

- **安装前核对** — 校验安装包的 SHA-256，并核对包内版本号与 Release 标签一致；不一致时取消更新，不改动任何文件
- **自动备份** — 替换前把旧的 `app/`、`admin-web/dist/` 和被覆盖的文件存到 `data/update/backup-<时间>/`，最多保留最近两份
- **自动回滚** — 替换过程出错时立即还原；新版本加载不了或启动失败时，下次启动自动还原到更新前的版本，原因显示在「设置」页的更新状态里
- **平滑重启** — Linux 上先让服务把进行中的请求处理完，最多等待 30 秒，然后才重新启动
- **手动回滚** — 停止服务，把 `data/update/backup-<时间>/` 里对应的目录和文件复制回原位置，再启动

</details>

```bash
curl http://127.0.0.1:18792/healthz     # 200 即正常，Docker 已内置 HEALTHCHECK
curl http://127.0.0.1:18792/v1/status   # 版本、运行时长、账号供给、通道与工具能力
curl http://127.0.0.1:18792/metrics     # Prometheus 文本格式
```

---

## 版本号规则

版本号统一三段式，按 semver 排序：

| 位 | 含义 | 例子 |
| --- | --- | --- |
| `x.0.0` | 大版本 | 2.0.0 |
| `0.x.0` | 小版本 | 1.1.0 |
| `0.0.x` | 补丁 | 1.0.1 |

---

## 已知限制

- 单实例运行：同一 `data/` 目录有文件锁，不支持多 worker 或多机共享
- 账号令牌 AES-256-GCM 加密存储；管理端 HttpOnly Cookie + CSRF，写操作校验；登录按用户名 + IP 限流
- Web 通道（Remote / Work）不支持下游工具：带 `tools` 且 `tool_choice` 不为 `none` 时直接返回 400，不会退文本桥
- Web 通道（Remote / Work）目前只支持纯文本：图片、附件、音视频块被静默丢弃；需要多模态请用 `ide-` / `solo-` 模型
- 历史图片不重复上传，正文保留引用；模型需要查看旧图时通过 view_image 回灌图片内容
- 带 `tools` 但模型只产出思考时，网关返回错误（`model returned reasoning but no tool call`），由客户端重试或换号；不再把思考镜像成正文
- 多账号模型信息是合并视图：上下文取最大值，推理能力取并集

---

## 开发

```bash
python -m pytest -q                        # 后端
cd admin-web && npm ci && npm run build    # 前端；修改后必须重新构建 dist/
```

Python / FastAPI / SQLite WAL；React / Vite / TypeScript / Tailwind。前端构建产物随仓库提交，无外部 CDN 依赖。

## 致谢

管理面访问令牌的权限模型参考了 WorkBuddy Manager 的设计。

## 许可证

Apache-2.0，见 [LICENSE](LICENSE)。

## 免责声明

本项目仅供学习与个人使用。使用前请确认符合 Trae 服务条款与当地法律法规；因使用本项目导致的账号限制、额度损失等后果由使用者自行承担。
