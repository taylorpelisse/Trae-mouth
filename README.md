# Trae Mouth

<img src="assets/logo.svg" alt="Trae Mouth" width="88" align="right">

把 Trae CN 账号池变成标准的 OpenAI / Anthropic 接口。

```text
客户端（Codex · Claude Code · OpenAI / Anthropic SDK） → Trae Mouth → Trae CN 账号池
```

一个 Python 进程加一个 SQLite 数据库，自带管理后台；可选多 worker 分担并发。
[更新日志](https://github.com/taylorpelisse/Trae-mouth/releases) · [问题反馈](https://github.com/taylorpelisse/Trae-mouth/issues)

**适用场景**

- 单账号也要标准接口：给 Codex、Claude Code 或任何 OpenAI / Anthropic 兼容客户端用
- 多账号分摊额度：自动选号、会话粘性、轮换分摊、失败换号、临期积分优先
- 多人多 Key：配额、IP 白名单、scope、按 Key 绑定账号或按账号池服务，各管各的
- 长期托管：自动令牌续期、账号保活、积分刷新、每日签到、模型目录与拥堵探针

---

## 管理后台

| 仪表盘 | 模型 |
| --- | --- |
| <img src="assets/dashboard.png" alt="仪表盘：账号健康、调用趋势与上游状态"> | <img src="assets/models.png" alt="模型目录：模型与能力标记"> |

- **仪表盘** — 账号健康（总数 / 正常 / 冷却 / 待重登）、调用与错误趋势、Token 构成、缓存命中率、积分收支、上游状态；约 0.5 秒自动刷新
- **账号** — 支持登录助手 / 手动 / 本机三种导入方式；顶部按账号池筛选或新建池，表格展示状态、积分、并发、模型请求开关、所属池与最近错误；每行可以查看账号日志、设备信息与注册状态、刷新令牌、刷新积分、测试账号、编辑备注/标签/单账号并发、拖拽排序、移入其他池、启用/停用、删除；「池子数据」弹窗汇总各池账号数、绑定密钥、积分、今日消耗和 14 天内过期积分
- **模型** — 汇总全部账号的模型目录：上下文、最大输出、推理档位、视觉、原生工具、1M 变体、通道标记；可一键复制模型 ID，并显示拥堵探针状态
- **密钥** — 创建和管理下游 `tm_` Key：配额（Token / 请求数）、来源 IP 白名单、scope、账号绑定、按账号池服务、有效期、启停、重置用量和删除；库里只存哈希，明文只在创建时展示一次
- **日志** — 请求日志支持按时间范围、模型、来源 IP、请求 ID 过滤，展示账号、状态码、Token、缓存命中、积分与计费类型（真实账单 / 观测扣费 / 未计费 / 未知）、通道与工具调用标记；可清空全部日志。账号日志弹窗按「签到 / 续期 / 积分 / 维护 / 状态 / 账号」分类筛选，每个账号保留最近 1000 条
- **设置** — 分「通用 / 账号 / 系统 / 访问令牌」四个页签：管理员安全（改密后清空旧会话）、行为开关（令牌自动续期、原生工具、V5、指纹清洗、临期积分优先等）、请求限制、账单结算、模型返回通道、上游配置与版本码、版本更新与自动更新范围、并发与限流、运行信息与只读配置；保存后即时生效并落库（多 worker 自动同步）
- **功能** — 图片生成、视频生成（带历史记录、进度、取消 / 重试 / 删除与媒体统计）、模型映射（别名）、Key 账号绑定、拥堵探针（可开关、选模型、立即运行）
- **测试台** — 直接选账号、模型和测试项（对话、工具探针、1M 探针等）向上游发流式请求，逐项展示耗时、状态与结果；不经过网关 `/v1` 接口，不换号
- **重启服务** — 顶栏提供「重启服务」按钮，确认后重启当前实例并等待新实例就绪；容器部署下禁用

管理台适配不支持平滑圆角（`corner-shape: squircle`）的浏览器：检测到不支持时全站圆角统一减半，支持时保持圆角并启用 squircle。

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

- **导入账号** — 登录助手生成导入码并下载脚本，浏览器授权后自动回传；也可以粘贴 Cloud-IDE-JWT / refreshToken，或在与 Trae 同机时直接读取本机 `storage.json`
- **创建密钥** — 在「密钥」页创建下游 API Key，可限制配额、IP、scope、账号或账号池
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
<summary><strong>反向代理（nginx）</strong></summary>

流式响应需要关闭代理缓冲，并把读超时设长；`X-Real-IP` 与 `X-Forwarded-For` 请写成真实客户端地址，登录限流和 API Key IP 白名单按它判断，不要把客户端自带的 XFF 透传进来：

```nginx
location / {
    proxy_pass http://127.0.0.1:18792;
    proxy_http_version 1.1;
    proxy_set_header Host $host;
    proxy_set_header X-Real-IP $remote_addr;
    proxy_set_header X-Forwarded-For $remote_addr;
    proxy_set_header X-Forwarded-Proto $scheme;
    proxy_buffering off;
    proxy_request_buffering off;
    proxy_read_timeout 600s;
    proxy_send_timeout 600s;
}
```

- `/healthz`、`/metrics` 只允许本机直连访问，公网请求会返回 404；请在服务器本机做健康检查。
- `/v1/status` 是冻结了账号统计的公开能力接口；`/admin/api/*` 除登录、初始化和初始化状态查询外都需要管理员会话或管理令牌。
- `X-Forwarded-Proto: https` 需要透传，`TRAE_MOUTH_COOKIE_SECURE=auto` 据此给会话 Cookie 加 Secure。

</details>

---

## 架构

```text
 Trae Mouth
 ├─ 协议层     /v1/chat/completions · /v1/responses · /v1/messages
 │             只做协议翻译，其余全部复用 chat 链路
 ├─ 对话链路   鉴权 → 模型解析 → 账号选择 → 通道选择 → 原生/文本对话 → 流式转换
 │             失败换号 · 心跳 · 账单回查与估算 · 用量记录
 ├─ 账号池     导入与设备注册 · 账号池分组 · 粘性 · 轮转 · 冷却 · 并发 · Key 绑定
 ├─ 维护调度   令牌续期 · 保活 · 积分 · 每日签到 · 模型目录 · 拥堵探针（全部错峰）
 ├─ 生成任务   图片同步生成 · 视频异步任务 · 参考素材 · 媒体历史与清理
 └─ 上游适配   IDE / SOLO / Web 通道 · 原生工具 V3 / V5 · 图片上传 · 附件解析

 存储 SQLite（WAL）+ master.key  ·  管理后台 /admin（React 单页应用）
```

| 层 | 职责 |
| --- | --- |
| 协议层 | 三套下游协议的请求解析、响应与 SSE 事件转换；Responses 与 Messages 不自己选号、不计费，统一走 Chat 主链路 |
| 对话链路 | 鉴权、Key 配额与 scope、模型解析、账号选择、失败换号、流式心跳、用量与计费 |
| 账号池 | 导入与加密存储、账号池分组、会话粘性、轮转、冷却、并发上限、按 Key/池绑定、模型请求开关 |
| 维护调度 | 令牌续期、保活、积分刷新、自动签到、模型目录刷新、拥堵探针，多 worker 下由 leader 执行 |
| 生成任务 | 图片同步生成、视频异步生成与查询、参考图/视频、幂等键、历史记录与定时清理 |
| 上游适配 | IDE / SOLO / Web 通道对话、原生工具 V3 / V5、图片上传、附件解析、模型目录、签到与积分接口 |
| 管理后台 | React + Vite + TypeScript + Tailwind，构建产物随仓库提交，由 FastAPI 在 `/admin` 直接提供 |

<details>
<summary><strong>一次请求的处理顺序</strong></summary>

1. **鉴权**：`Authorization: Bearer <key>` 或 `x-api-key`；校验 scope、配额、过期时间和 IP 白名单
2. **模型解析**：按模型名（可带通道前缀）和全局配置决定通道、是否用 1M 变体，以及模型别名映射
3. **账号选择**：显式指定 → 会话粘性 → Key 绑定账号 / 账号池范围 → 临期积分优先 → 最小在途；跳过未启用、冷却中、令牌过期、低于积分闸值或模型被摘除的账号
4. **通道选择**：带 `tools` 且 `tool_choice` 不为 `none`，或消息里带图片时优先走原生工具通道（V5 / V3）；原生不可用自动退回文本桥；Remote / Work 纯文本
5. **流式转换**：上游 SSE 转回下游协议事件；无输出期间按 `TRAE_MOUTH_STREAM_HEARTBEAT` 发心跳；首字超过 `TRAE_MOUTH_FIRST_TOKEN_TIMEOUT` 视为可换号错误
6. **失败换号**：限流、账号级错误、首字超时自动换号，单次最多换 `TRAE_MOUTH_ACCOUNT_FAILOVER_LIMIT` 个；原生工具会话换号后用完整历史重建；失败账号进入冷却
7. **用量与计费**：Token、缓存命中、首字延迟、耗时、错误落库；积分优先由上游账单接口异步回查，超过结算窗口仍无账单时按模型倍率估算落账

</details>

---

## 核心功能

### 能力总览

| 通道 | 前缀 | 工具调用 | 多模态 | 1M 上下文 |
| --- | --- | --- | --- | --- |
| **IDE** | 默认（`ide-`） | 支持（原生优先，失败退文本桥） | 支持 | 支持 |
| **Solo** | `solo-` | 支持（原生优先，失败退文本桥） | 支持 | 支持（目录提供时） |
| **Remote** | `remote-` | 不支持（带 `tools` 直接 400） | 不支持（纯文本） | — |
| **Work** | `work-` | 不支持（带 `tools` 直接 400） | 不支持（纯文本） | — |

下游协议：OpenAI Chat Completions、OpenAI Responses、Anthropic Messages，均支持流式、工具调用、思考内容映射；OpenAI Chat 的思考内容放在 `reasoning_content`，Responses API 映射为 `reasoning` 输出项，Anthropic 暂不下发 thinking 块（上游没有可回传的签名）。

<details>
<summary><strong>切换通道与模型列表</strong></summary>

```dotenv
# 关闭 web 通道（默认开启）：模型 ID 直接写，所有请求走 IDE / SOLO
TRAE_MOUTH_GLOBAL_IDE=1
# 关闭后用前缀选通道：remote-<模型 ID>、work-<模型 ID>
# 也可以用请求头 X-Trae-Channel
TRAE_MOUTH_MODELS_IDE=1       # /v1/models 是否返回 IDE 模型
TRAE_MOUTH_MODELS_SOLO=1      # 是否返回 SOLO 模型
TRAE_MOUTH_MODELS_REMOTE=0    # 仅关闭 web 通道后生效
TRAE_MOUTH_MODELS_WORK=0      # 仅关闭 web 通道后生效
```

模型目录按通道版本码分区抓取，软件里配置了每个通道的版本号与版本码（`TRAE_IDE_VERSION`、`TRAE_IDE_VERSION_CODE`、`TRAE_SOLO_VERSION_CODE`、`TRAE_REMOTE_VERSION_CODE`、`TRAE_WORK_VERSION_CODE`）。目录快照缓存在数据库，默认 24 小时过期，启动可预热，每天按 `catalog_refresh_time`（默认 10:00）轮询刷新；修改版本码会自动作废旧快照并重抓。模型别名可在「功能 → 模型映射」里配置，作为真实模型名之后的兜底；上游 4031 摘除的模型会按账号记住并从选号中跳过，次日自动重试。

</details>

<details>
<summary><strong>下游接口一览</strong></summary>

| 接口 | 说明 |
| --- | --- |
| `POST /v1/chat/completions` | OpenAI Chat Completions（流式 / 非流式 / 工具 / 多模态） |
| `POST /v1/messages`、`POST /v1/messages/count_tokens` | Anthropic Messages 协议，复用 Chat 主链路 |
| `POST /v1/responses`、`GET /v1/responses/{id}` | OpenAI Responses 协议，支持 `previous_response_id` 续接 |
| `GET /v1/models` | 合并后的模型目录，模型 ID 可带通道前缀 |
| `GET /v1/usage/{request_id}` | 按 `X-Request-Id` 回查单条请求的用量与结算 |
| `GET /v1/status` | 公开能力状态：版本、运行时长、模式、工具与协议能力、上游域名；不含账号统计与密钥 |
| `POST /v1/images/generations` | 图片同步生成 |
| `POST /v1/videos/generations` 等 | 视频异步生成、查询、取消、重试 |
| `GET /v1/media/{job_id}`、`/poster` | 媒体结果文件与视频封面（带签名，过期后重新查询任务） |
| `GET /v1/sessions/{id}` 等 | 会话控制：查看、清空、停止、压缩 |
| `GET/POST/PATCH/DELETE /api/keys` | 用管理员级 `tma_` 令牌管理个人 `tm_` Key |

每个响应都带排查用的头：

| 头 | 含义 |
| --- | --- |
| `X-Request-Id` | 请求 ID，用于 `GET /v1/usage/{request_id}` 回查用量与结算 |
| `X-Trae-Account-Id` | 处理本次请求的账号 |
| `X-Trae-Model` / `X-Trae-Provider-Model` | 解析到的上游配置名与模型 ID |
| `X-Trae-Max-Mode` | 是否使用了 1M 变体 |
| `X-Trae-Failover` | `1` 表示发生过换号 |
| `X-Trae-Channel` | 实际通道：`v5` / `v3` / `text` / `web` |
| `X-Trae-Conversation-Id` | 会话键，可直接用于会话控制接口 |
| `X-Trae-After-Compaction` | `1` 表示本轮高上下文/已压缩路径携带了 `after_compaction=true` |

`/v1/*` 错误统一为 OpenAI 结构 `{"error":{"message","type","code"}}`：

| 码 | 场景 |
| --- | --- |
| 400 | 参数校验失败；Anthropic 缺 `max_tokens`；工具参数不是合法 JSON；Web 通道带 `tools` |
| 401 / 403 | Key 无效 / scope 不足、IP 不在白名单；未配置静态 Key 时的非本机访问 |
| 404 | 模型不在目录中；会话或任务不存在 |
| 429 | Key 配额用尽 / 上游限流 |
| 503 | 无可用账号；Key 绑定账号全部不可用时 `no allowed account for this api key` |
| 504 | 等待上游首字超时 |

</details>

### 账号池与调度

- **账号池** — 一个账号最多属于一个账号池（空表示未分组）；密钥可以绑定账号池，只从池内账号选号，池为空时严格返回 503，不回落其他账号；导入码可以绑定账号池，用该码导入的账号直接进池；手动刷新积分 / 全部刷新支持按池限定范围；池接口支持改名、备注、开关自动签到和删除（仍有密钥使用该池时禁止删除）
- **会话粘性** — 对话 key 由模型 + 首条消息 + API Key 派生，同一会话优先落同一账号，默认 TTL 7 天
- **轮转分摊** — 空闲超过 30 分钟或本对话消耗达到账号余额 20% 后允许换号
- **失败换号** — 首字超时、限流、账号级错误自动换号，单次最多换 2 个；原生工具会话换号后用完整历史重建
- **冷却与闸值** — 失败账号冷却 120 秒；余额低于 100 的账号不接新请求（可设 0 关闭）
- **临期积分优先** — 新对话优先选 14 天内最早到期积分的账号，先消耗会作废的额度
- **并发控制** — 全局默认并发与单账号并发上限，选号时优先在途较少的账号；支持在账号页单独调整单账号并发
- **账号状态** — `active` 正常、`cooldown` 冷却、`relogin_required` 需重新登录、`invalid` 失效、`disabled` 已停用；停用可只停用模型请求（`model_requests_enabled=false`），此时签到、令牌续期与积分刷新照常
- **按 Key 绑定** — 把不同 Key 的流量固定到指定账号（`allowed_accounts`）或指定账号池（`pool_id`，优先于账号绑定）

### 工具调用与原生通道

带 `tools` 且 `tool_choice` 不为 `none` 的请求走原生工具通道：模型发起调用后网关下发 `tool_calls`，客户端执行完回传结果，网关在同一任务里续轮。没有 `tools` 但带图片的请求也走原生通道，以便回看历史图片。

- **工具在调用方执行** — 网关只做协议转换，不碰文件和命令
- **自动回退** — 原生通道不可用时退回提示词桥接，对客户端行为一致
- **未声明的内置工具** — 模型调用客户端没声明的工具时，网关回灌「工具不可用」让它直接作答，不丢内容
- **内置子代理映射** — 模型倾向调用上游 `Task` 子代理时，映射到客户端声明的子代理工具
- **超长工具结果分段读取** — V3 截断工具结果时会把全文缓存在网关，模型可通过内部 `read_tool_result` 按偏移分段读取
- **V5 原生协议** — 独立开关，默认关闭；开启后在约 900k token 内支持原生工具与续接，更高上下文或不可用时自动回退 V3
- **瞬时故障重试** — 连接错误、5xx、上游 4011 限流按 `TRAE_MOUTH_NATIVE_RETRIES` 重试（只重试尚未向下游产出内容的部分，避免重复生成）

<details>
<summary><strong>原生工具与上下文配置</strong></summary>

```dotenv
TRAE_MOUTH_NATIVE_TOOLS=1                 # 原生工具通道，默认开启
TRAE_MOUTH_NATIVE_V5=0                    # V5 增量工具独立开关（默认关闭）
TRAE_MOUTH_NATIVE_V5_STREAM_ARGS=1        # V5：大字符串工具参数边收边下发，其余字段收齐后规范化补齐
TRAE_MOUTH_NATIVE_V5_FOLLOWUP_CONTINUE=1  # V5：工具结果与新消息一起到达时在原上下文续接，不整段重放
TRAE_MOUTH_NATIVE_V5_CARRY_HISTORY=1      # V5：新建上下文时带上已有会话历史
TRAE_MOUTH_NATIVE_INTERVAL=0              # 单账号两次原生请求的最小间隔（秒），默认 0 不等待
TRAE_MOUTH_NATIVE_RETRIES=3               # 原生瞬时失败重试次数，0 不重试
TRAE_MOUTH_NATIVE_EARLY_TOOL_HEADER=0     # 参数生成期间先下发工具调用头，默认关闭
TRAE_MOUTH_NATIVE_HISTORY_CHARS=0         # 原生历史字符硬顶，0 按上下文自动推算
TRAE_MOUTH_NATIVE_HISTORY_RATIO=1.0       # 原生历史预算占模型输入上限的比例
TRAE_MOUTH_TEXT_HISTORY_RATIO=0.875       # 文本通道历史预算比例
TRAE_MOUTH_NATIVE_HISTORY_TTL=86400       # 原生待回灌工具调用闲置上限（秒），0 不限制
TRAE_MOUTH_TOOL_RESULT_MAX_CHARS=30000   # 单条工具结果进入历史的字符上限
TRAE_MOUTH_HISTORY_MAX_CHARS=0            # 历史总字符预算，0 按模型上下文自动计算
TRAE_MOUTH_HISTORY_MAX_MESSAGES=0         # 历史消息条数上限，0 不限制
TRAE_MOUTH_STRICT_TOOL_ARGS=1             # 工具参数不是合法 JSON 时直接 400
TRAE_MOUTH_REASONING_AS_CONTENT=1         # 是否把思考内容当正文下发
TRAE_MOUTH_MAX_TOOL_SCHEMA_CHARS=48000    # 提示词工具桥的 schema 预算
```

</details>

### 会话与上下文

- 用请求头 `x-conversation-id`（或 body 的 `conversation_id` / 响应头 `X-Trae-Conversation-Id`）指定会话；会话粘性按该键落账号
- 原生会话状态（协议、`context_id`、`user_message_id`、分支、待回灌工具调用、历史）存在 SQLite，重启不丢；闲置超过 `TRAE_MOUTH_NATIVE_HISTORY_TTL` 不再续接
- 历史图片引用默认 12 小时过期（`TRAE_MOUTH_IMAGE_HISTORY_TTL`）；过期视为新会话，旧图引用清掉

| 接口 | 作用 |
| --- | --- |
| `GET /v1/sessions/{session_id}` | 查看会话保存的原生分支、协议、`context_id`、待回灌工具与历史计数 |
| `DELETE /v1/sessions/{session_id}` | 清空该会话的原生状态与历史图片引用（幂等） |
| `POST /v1/sessions/{session_id}/stop` | 对 V5 上下文发送 `{"action":"cancel"\|"finish"}`，可选 `branch_id` |
| `POST /v1/sessions/{session_id}/compact` | 手动压缩 V5 上下文，可选 `{"prompt":"...","branch_id":"..."}`，返回并保存摘要更新 |

### 多模态与附件

- **图片** — 按官方流程上传换取引用，只上传最后一条用户消息里的图片；旧图不重复上传，模型需要通过 `view_image` 回灌图片内容
- **附件** — PDF、docx / xlsx / pptx、文本在网关侧解析为文本随消息提交
- **不支持** — 扫描版 PDF、旧版 `.doc` / `.xls` / `.ppt`、音视频
- **Web 通道（Remote / Work）仅纯文本** — 图片、附件、音视频块会被直接丢弃（不报错、不上传）；需要多模态请用 IDE / SOLO 模型

### 请求指纹清洗

转发前把系统提示和工具描述里出现的第三方客户端名称（Claude Code、Codex、Cline 等）逐字替换成中性说法，减少上游按客户端特征识别请求的可能。只改系统提示（含 `developer` 消息）和工具描述，用户消息、历史对话和工具结果原样转发。

- **默认关闭** — `TRAE_MOUTH_FINGERPRINT_CLEAN=0`，可在设置页「请求指纹清洗」开启
- **内置规则始终生效** — 设置页「请求指纹清洗规则」可以覆盖某条内置规则的改写结果、停用它，或追加新规则；保存后对下一条请求生效，无需重启
- **按顺序逐字替换** — 不使用正则，区分大小写；规则按列表顺序依次应用

### 每日签到

- **手动签到** — 账号页「每日签到」弹窗左侧按所选账号池列出账号，逐个查询状态并补签，失败原因显示在账号下；今天已有签到记录的账号直接显示「今日已签」，不再向上游重复查询或提交
- **自动签到** — 每天在设定时刻（默认 09:00）给参与的启用账号签到；弹窗右侧配置总开关、签到时刻和「参与自动签到的账号池」二级弹窗，可对「未分组」和每个账号池分别开关是否参与；被排除的账号不查询、不提交，也不进入补签队列
- **补签** — 当天没签成的每 30 分钟补签一次，至 23:30 截止；当天签完后重新开启某个号池或新增可签账号，会立即补跑一轮；进度和结果持久化，服务重启后接着走
- **限流处理** — 上游按设备号限流时更换下一代签到设备号并冷却 15 分钟，冷却期内不提交；账号之间间隔 3 秒
- **积分入账** — 签到成功记录签到积分（金额未知时记 `checkin:unknown`，由后续积分校准补记），整轮结束后触发一次积分校准

### 令牌续期

- **时机** — 令牌剩余不足设定提前量（默认 24 小时，可在「账号 → 续期提前量」按小时设置）才续期；按各账号自己的到期时间排队并随机延迟 0–6 小时，避免同批账号挤在同一分钟
- **刷新通道** — 先用带设备签名的原生接口 `ExchangeToken`（设备公钥做 DeviceProof），令牌不是本设备签发时自动回退到旧接口并记住；可在设置里关闭「续期走设备签名」强制走旧接口
- **失败处理** — 失败后逐次加长重试间隔（5 分钟 / 15 分钟 / 1 小时 / 6 小时）；429 进入 5 分钟冷却；鉴权失败标记 `relogin_required`，需要重新导入；多 worker 下同一账号用文件锁 + SQLite 锁串行刷新
- **全局续期开关** — 设置 → 行为开关「令牌自动续期」（`token_refresh_enabled`，默认开启）。关闭后所有账号都不再自动换新令牌：定时续期、即时兜底和单账号手动刷新都会跳过，维护任务不再排续期队列，账号页刷新提示「令牌续期已关闭，未刷新」；积分刷新、保活、目录和签到不受影响。适合同一账号还在本地 Trae 等处登录时，避免两边共用同一 refresh token 链互相顶掉（关闭后令牌到期约 14 天，需要重新导入）

### 账号导入与设备管理

- **登录助手（推荐）** — 在「账号 → 添加账号 → 登录助手」生成一次性导入码并下载专属 `start_login.bat`，在装有 Trae CN 的机器上双击运行，浏览器完成授权后自动回传账号并关闭；导入码 10 分钟有效、只能使用一次，生成新码会立即作废旧码，码上可绑定账号池
- **手动导入** — 粘贴 Cloud-IDE-JWT / refreshToken（以及可选的 UID、client_id、宿主、标签、账号池），只有 refreshToken 时会先换取令牌
- **本机导入** — 与服务同机时直接读取本机 Trae `storage.json`（需 `TRAE_MOUTH_ALLOW_LOCAL_IMPORT=1`，公网部署请置 0）；也支持上传加密凭据值
- **公开导入接口** — `/public/accounts/import/check`、`/oauth`、`/storage` 和 `/public/helper/oneclick.bat`、`/public/helper/bundle` 都需要有效导入码，码以哈希形式存储
- **模拟设备与注册** — 每个账号生成一套对齐官方格式的模拟设备（机器码、设备号、主机名、硬件档案与密钥对），首次使用时向上游 AHA 注册换取合法设备号并持久化；账号页可查看设备信息与注册状态（已注册 / 未注册 / 未确认），并对单个或全部未注册账号补注册
- **账号操作** — 刷新令牌、刷新积分、测试账号可用性、查看账号日志、编辑标签备注与单账号并发、移入账号池、拖拽排序、启用 / 停用 / 仅停模型请求、删除（同时移除令牌与设备信息）

### 自动维护与错峰

全部按上游风控特征调整过，针对账号池的操作一律错峰执行；进度与最近结果保存在数据库，服务重启后继续。

| 任务 | 默认计划 | 说明 |
| --- | --- | --- |
| 令牌续期 | 到期前 24 小时内随机 0–6 小时 | 才用队列与提前量，不固定时刻；可全局关闭 |
| 账号保活 | 每天 10:30 | 拉取账号资料 / 昵称，失败记录事件 |
| 积分刷新 | 每天 08:30 / 14:30 / 20:30 | 刷新余额与权益包到期信息；签到结束后额外补一次 |
| 模型目录 | 每天 10:00 | IDE / Web 快照按天 / 按周过期，轮询一个账号拉取 |
| 拥堵探针 | 每天 09:00（默认关闭） | 在功能页开启并选模型后，对所选模型各发一个极小请求，模型页显示顺畅 / 正常 / 拥堵 |
| 每小时兜底 | 每小时 | 检查令牌剩余不足 6 小时的账号立即刷新，清理过期冷却 |

- **错峰** — 账号之间间隔默认 10 秒、随机抖动 0–60 秒；不需要发请求的账号不占间隔；令牌刷新队列按账号与到期时间计算独立延迟
- **定时时刻** — 维护时刻可在设置页按 `HH:MM` 配置，留空表示关闭对应的定时任务；多 worker 下任务由主 worker 执行，跨进程锁保证只跑一份

### 计费与用量

- **积分口径** — 积分来自上游用量 / 权益接口；本地记录缓存余额、今日消耗和 14 天内过期权益包；有效余额 = 校准余额 - 两次校准间已结算消耗，避免两次刷新之间账号耗尽仍被选号
- **账单回查** — 流式事件不带完整账单，后台按轮询间隔（默认 5 秒）回查真实账单，默认最多等待 60 秒；超过窗口按模型倍率估算落账并标记估算，每小时用真实账单校准估算系数
- **计费类型** — 请求日志区分真实账单 `bill`、观测扣费 `observed`、未计费 `unmetered`、未知 `unknown`；区分文本 / 图片 / 视频扣费
- **缓存命中** — 只有已回查账单的请求计入缓存命中率，未知请求不混进分母
- **用量与收支** — 仪表盘展示最近时间段的请求 / 错误趋势、Token 构成、缓存命中率、积分收支；「积分收支」与「使用趋势」支持本周 / 本月 / 最近 N 天（最多 90 天）；日志保留最近 10000 条，每日汇总单独落库不受日志裁剪影响

### 图片与视频生成

```bash
# 图片同步生成
curl http://127.0.0.1:18792/v1/images/generations \
  -H "Authorization: Bearer <你的 Key>" \
  -H "Content-Type: application/json" \
  -d '{"model":"seedream-5","prompt":"一只橘猫，扁平插画","size":"2048x2048"}'

# 视频异步生成
curl http://127.0.0.1:18792/v1/videos/generations \
  -H "Authorization: Bearer <你的 Key>" \
  -H "Content-Type: application/json" \
  -d '{"model":"doubao-seedance-2-0-mini","prompt":"小猫在草地上散步","resolution":"480p","duration":5}'
```

- 图片同步返回结果；视频创建后返回 `id` 和 `status_url`，轮询状态接口，成功结果里带 `url` 和 `poster_url`
- 图片支持 `watermark`、`reference_images`；视频支持 `reference_images`、`reference_video`；参考素材用 `data:image/...;base64` 或 `data:video/mp4;base64` 传入；结果 URL 带签名，过期后重新查询任务即可
- 创建请求可带 `Idempotency-Key` 避免重试时重复生成；视频任务支持取消与失败/取消后重试（带参考素材的任务需要重新提交）
- 高清生图与视频生成在域名不可用或网络异常时会在多个域名间自动切换，生图成功后再取地址/下载失败不重复生成
- 管理后台「功能 → 图片生成 / 视频生成」提供生成表单、历史记录、进度、耗时、积分、取消 / 重试 / 删除与媒体统计；生成结果默认永久保留，可设置 `TRAE_MOUTH_MEDIA_RETENTION_DAYS` 定期清理

### 密钥与访问令牌

**下游 API Key（`tm_`）**

- 字段：名称、备注、scope（默认 `chat,models`）、来源 IP 白名单（逗号分隔）、绑定账号列表、绑定账号池、Token 配额、请求数配额、过期时间、启停
- 支持重置用量、编辑、删除；列表只显示前缀，明文仅创建时展示一次
- 静态主 Key：`TRAE_MOUTH_API_KEY` 可配置多个（逗号分隔），不受 Key 配额与 IP 白名单限制；留空时只接受本机回环请求

**管理面访问令牌（`tma_`）**

- 后台「设置 → 访问令牌」创建，分只读和管理员两种权限，明文只在创建时显示一次，库里只存哈希、按前缀定位并常量时间比较
- 外部面板用管理员令牌访问 `/api/keys`，可以创建、查询、改期和删除个人 `tm_` Key
- 令牌管理、管理员密码、账号导入、下游 Key 管理、设置、清日志、在线更新等接口仍只接受浏览器会话；只读令牌只能 GET，写操作返回 403

---

## 安全性

- **管理员登录** — 密码用 scrypt 加盐哈希；登录按「用户名 + 来源 IP」限流（5 次失败 / 5 分钟）；支持环境变量初始化和「首次访问创建」
- **会话** — 会话令牌哈希后存库，Cookie `HttpOnly` + `SameSite=Lax` + 按需 `Secure`；修改密码后清空该管理员全部会话，旧会话立即失效
- **CSRF** — 写操作校验双提交 CSRF Token，缺失或不匹配返回 403
- **管理接口默认拒绝** — `/admin/api/*` 除登录、初始化和初始化状态查询外，未带有效管理员会话或管理令牌的请求在中间件层直接 401，不依赖单个接口自行挂鉴权；管理令牌只能访问明确授权的管理接口
- **来源 IP** — 反向代理模式下只信任代理写入的 `X-Real-IP` 或 `X-Forwarded-For` 最后一跳，客户端伪造 XFF 前缀无法绕过登录限流或 API Key IP 白名单
- **公开面收口** — `/healthz`、`/metrics` 仅本机可访问；`/v1/status` 不含账号统计；`/admin/api/status` 只回答是否已初始化；`/public/**` 需要有效一次性导入码；`/v1/*` 需要 API Key
- **凭据加密** — 账号令牌、设备私钥等敏感字段用 `data/master.key` 做 AES-256-GCM 加密存储；主密钥丢失后已加密令牌不可恢复
- **导入限制** — 公网部署建议 `TRAE_MOUTH_ALLOW_LOCAL_IMPORT=0`，关闭读取本机 Trae `storage.json`

## 多 worker

设置 `TRAE_MOUTH_WORKERS`（环境变量或代码，管理台不提供该项）大于 1 时，主进程会拉起多个 worker 共享端口与数据库：

- 后台定时任务（签到、维护、账单轮询、更新检查、拥堵探针等）只在主 worker（leader）运行，leader 退出后其他 worker 自动接管
- 在途请求计数、令牌刷新锁、账号维护任务锁、登录失败计数、管理台事件推送改用 SQLite / 文件锁共享
- 配置修改、模型目录快照、模型别名与指纹清洗规则通过配置版本号在其他 worker 上自动同步，无需重启
- 同一 `data/` 目录有实例文件锁，避免重复启动；修改 worker 数需重启服务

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

---

## 配置

| 文件 | 说明 |
| --- | --- |
| `.env` | 监听、管理员、账号策略、对话与工具、上游地址；全部变量见 `.env.example` |
| `data/trae_mouth.db` | SQLite 数据库：账号、密钥、账号池、设置、日志、用量、原生会话、媒体任务 |
| `data/master.key` | 32 字节主密钥，首次启动自动生成；丢失后已加密的令牌不可恢复 |
| `data/media/` | 图片 / 视频生成结果与上传素材 |
| `data/update/` | 在线更新状态、备份与更新日志 |

后台「设置」页保存过的项存在数据库里，优先于环境变量。

### 常用环境变量

| 变量 | 默认 | 说明 |
| --- | --- | --- |
| `TRAE_MOUTH_HOST` / `TRAE_MOUTH_PORT` | `127.0.0.1` / `18792` | 监听地址与端口 |
| `TRAE_MOUTH_WORKERS` | `1` | worker 进程数，改完需重启 |
| `TRAE_MOUTH_API_KEY` | 空 | 下游主 Key，逗号分隔多个；留空只允许本机访问 |
| `TRAE_MOUTH_DATA_DIR` | `./data` | 数据目录 |
| `TRAE_MOUTH_ADMIN_USERNAME` / `TRAE_MOUTH_ADMIN_PASSWORD` | `admin` / — | 管理员账号与初始密码，留空则首次访问时创建 |
| `TRAE_MOUTH_SESSION_TTL` | `604800` | 管理端会话有效期（秒） |
| `TRAE_MOUTH_PUBLIC_BASE_URL` | 空 | 对外地址，用于生成下载地址等 |
| `TRAE_MOUTH_TRUST_PROXY` | `0` | 反向代理后置 1，信任代理头 |
| `TRAE_MOUTH_COOKIE_SECURE` | `auto` | 会话 Cookie 的 Secure 标志：`auto` / `true` / `false` |
| `TRAE_MOUTH_ALLOW_LOCAL_IMPORT` | `1` | 允许读取本机 Trae `storage.json`，公网置 0 |
| `TRAE_MOUTH_IMPORT_CODE_TTL` | `600` | 登录助手导入码有效期（秒） |
| `TRAE_MOUTH_REFRESH_WINDOW` | `86400` | 令牌续期提前量（秒）；后台「续期提前量」按小时可改 |
| `TRAE_REFRESH_DEVICE_INFO` | `1` | 续期优先走带设备签名的原生接口 |
| `TRAE_MOUTH_REFRESH_INTERVAL` | `300` | 维护循环兜底检查间隔（秒） |
| `TRAE_MOUTH_DEFAULT_CONCURRENCY` | `3` | 新账号默认并发上限 |
| `TRAE_MOUTH_ACCOUNT_FAILOVER_LIMIT` | `2` | 单次请求最多换号次数 |
| `TRAE_MOUTH_ACCOUNT_COOLDOWN` | `120` | 账号失败冷却（秒） |
| `TRAE_MOUTH_MIN_ACCOUNT_CREDITS` | `100` | 最低积分闸值，0 不限制 |
| `TRAE_MOUTH_PREFER_EXPIRING_CREDITS` | `1` | 临期积分优先 |
| `TRAE_MOUTH_CONVERSATION_AFFINITY_TTL` | `604800` | 会话粘性 TTL（秒） |
| `TRAE_MOUTH_MODEL_CATALOG_TTL` | `86400` | 模型目录快照有效期（秒） |
| `TRAE_MOUTH_PREWARM_CATALOGS` | `1` | 启动时预热模型目录 |
| `TRAE_MOUTH_FIRST_TOKEN_TIMEOUT` | `60` | 等待上游首字超时（秒） |
| `TRAE_MOUTH_STREAM_HEARTBEAT` | `15` | 流式心跳间隔（秒） |
| `TRAE_MOUTH_MAX_REQUEST_BYTES` | `67108864` | 请求体上限（字节） |
| `TRAE_MOUTH_BILLING_WINDOW` / `TRAE_MOUTH_BILLING_SCAN` | `60` / `5` | 账单结算窗口 / 轮询间隔（秒） |
| `TRAE_MOUTH_IMAGE_HISTORY_TTL` | `43200` | 历史图片引用有效期（秒） |
| `TRAE_MOUTH_MEDIA_RETENTION_DAYS` | `0` | 生成结果保留天数，0 永久保留 |
| `TRAE_MOUTH_UPDATE_REPO` | `taylorpelisse/Trae-mouth` | 在线更新源，显式留空则不联网 |
| `TRAE_MOUTH_DISABLE_SELF_UPDATE` | `0` | 容器部署置 1 |
| `TRAE_MOUTH_AUTO_UPDATE` | `0` | 自动更新总开关（后台可改） |
| `TRAE_MOUTH_AUTO_UPDATE_SCOPE` | `patch` | 自动更新范围：`patch` 仅补丁 / `minor` 补丁和小版本 |
| `TRAE_MOUTH_LOG_LEVEL` | `INFO` | `DEBUG` / `INFO` / `WARNING` / `ERROR` |

对话、原生工具、V5、指纹清洗、上游地址与各通道版本码等完整变量见仓库根目录 `.env.example`，管理后台「设置」页也提供了对应开关与说明。

---

## 运维

<details>
<summary><strong>健康检查与状态</strong></summary>

```bash
curl http://127.0.0.1:18792/healthz     # 仅本机可访问；200 即正常，Docker 已内置 HEALTHCHECK
curl http://127.0.0.1:18792/metrics     # 仅本机可访问；Prometheus 文本格式
curl http://127.0.0.1:18792/v1/status   # 公开能力状态；不含账号统计
```

</details>

<details>
<summary><strong>备份与恢复</strong></summary>

```bash
python tools/backup.py --root . --data ./data --out ./backups --keep 7
python tools/backup.py --root . --with-code        # 连同源码与前端构建
python tools/backup.py --root . --without-media    # 只备份数据和密钥
```

SQLite 在线备份导出一致快照，连同 `master.key`、管理员密码文件、`.env` 和 `data/media` 生成结果打成 zip，带 `manifest.sha256` 校验。恢复：停止服务，解压覆盖 `data/` 与 `.env`，重新启动。

</details>

<details>
<summary><strong>升级与自动更新</strong></summary>

- **Docker** — 拉新镜像后重建容器；容器内自更新已禁用
- **在线更新** — 「设置」页定期检查 Release 并显示更新说明，可一键安装任意版；安装前校验安装包，替换前自动备份，新版本启动失败时自动回滚
- **自动更新** — 设置页「版本更新」可打开自动更新并选择范围（仅补丁 / 补丁和小版本，默认仅补丁）；后台任务启动 60 秒后每小时检查一次，发现允许范围内的新版本后，等待至少 60 秒无请求且无在途请求才安装并重启；有流量时每 5 分钟重试；大版本始终需要手动「一键更新」
- **手动** — 下载 `trae-mouth-<tag>.zip`，替换程序文件后重启

数据库启动时自动迁移，`.env` 与 `data/` 不受影响。

在线更新的保护措施：

- **安装前核对** — 校验安装包 SHA-256，并核对包内版本号与 Release 标签一致；不一致时取消更新，不改动任何文件
- **自动备份** — 替换前把旧的 `app/`、`admin-web/dist/` 和被覆盖的文件存到 `data/update/backup-<时间>/`，最多保留最近两份
- **自动回滚** — 替换过程出错时立即还原；新版本加载不了或启动失败时，下次启动自动还原到更新前的版本，原因显示在「设置」页更新状态里
- **平滑重启** — Linux 上先让服务把进行中的请求处理完（最多 30 秒）再重启；管理台也提供手动「重启服务」
- **手动回滚** — 停止服务，把 `data/update/backup-<时间>/` 里对应目录和文件复制回原位置，再启动

</details>

---

## 版本号规则

版本号统一三段式，按 semver 排序：

| 位 | 含义 | 例子 |
| --- | --- | --- |
| `x.0.0` | 大版本（含不兼容变更） | 2.0.0 |
| `0.x.0` | 小版本（新功能或向后兼容改进） | 1.7.0 |
| `0.0.x` | 补丁（修复为主） | 1.6.2 |

---

## 已知限制

- 账号令牌 AES-256-GCM 加密存储；管理端 HttpOnly Cookie + CSRF，写操作校验；登录按用户名 + IP 限流；管理接口默认拒绝
- Web 通道（Remote / Work）不支持下游工具：带 `tools` 且 `tool_choice` 不为 `none` 时直接返回 400，不会退文本桥
- Web 通道（Remote / Work）目前只支持纯文本：图片、附件、音视频块被静默丢弃；需要多模态请用 IDE / SOLO 模型
- 同一账号不要同时在 trae-mouth 号池续期与本地 Trae 长期登录：两边共用同一条 refresh token 链，一方刷新可能使另一方登录态失效；可关闭「令牌自动续期」或改用独立账号
- 历史图片不重复上传，正文保留引用；模型需要查看旧图时通过 `view_image` 回灌图片内容
- 带 `tools` 但模型只产出思考时，网关返回错误（`model returned reasoning but no tool call`），由客户端重试或换号；不再把思考镜像成正文
- 多账号模型信息是合并视图：上下文取最大值，推理能力取并集
- 扫描版 PDF、旧版 Office 格式（`.doc` / `.xls` / `.ppt`）与音视频附件不支持解析

---

## 开发

```bash
python -m pytest -q                        # 后端测试
cd admin-web && npm ci && npm run build    # 前端构建；修改后必须重新构建 dist/
```

Python / FastAPI / SQLite WAL；React / Vite / TypeScript / Tailwind。前端构建产物随仓库提交，无外部 CDN 依赖。

## 致谢

管理面访问令牌的权限模型参考了 WorkBuddy Manager 的设计。

## 许可证

Apache-2.0，见 [LICENSE](LICENSE)。

## 免责声明

本项目仅供学习与个人使用。使用前请确认符合 Trae 服务条款与当地法律法规；因使用本项目导致的账号限制、额度损失等后果由使用者自行承担。
