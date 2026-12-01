# openai_to_kiro.py — Kiro 版桥（实测驱动）

配套文件：`../openai_to_kiro.py`（桥本体）、`mock_kiro.py`（上游 mock）、`test_e2e.py`（45 项断言）。

## 一、为什么这套字段是可信的

不是从文档抄的，是**用真实账号打真接口抓下来的**（2026-12-01）：

| 事实 | 证据 |
|---|---|
| 流式端点 = `https://runtime.{region}.kiro.dev/` | 同请求打 `q.{region}.amazonaws.com` → 400 `UnsupportedClientVersionException`；打 `runtime.*` → 200 |
| 模型清单 = `management.{region}.kiro.dev` 的 `ListAvailableModels` | 200，返回 23 个模型 + `defaultModel.modelId="auto"` |
| `profileArn` 流式必需 | 缺失 → `profileArn is required for this request.` |
| `origin` 必须 `KIRO_CLI` | 改 `IDE` → 400 `INVALID_MODEL_ID`；小写 → `REQUEST_BODY_INVALID` |
| `agentTaskType` 只接受 `vibe` | `spec`/`autonomous` → `REQUEST_BODY_INVALID` |
| 响应是 AWS event stream 二进制帧 | `:event-type` 小驼峰，已用真实响应解码 |

真实响应帧（原文，取自一次 `modelId=auto` 的调用）：

```
initial-response      {"conversationId":""}
assistantResponseEvent{"content":"Hello"}
assistantResponseEvent{"content":","}
reasoningContentEvent {"redactedContent":"LktVUn5+ZXlKbGJt…"}      ← 密文，不是明文
metadataEvent         {"stopReason":"END_TURN"}                    ← 真正的结束信号
contextUsageEvent     {"contextUsagePercentage":0.19099…}
meteringEvent         {"unit":"credit","unitPlural":"credits","usage":0.00479…}
```

两个关键推论：

1. **`reasoningContentEvent.redactedContent` 是 base64 密文**。把它当 `reasoning_content` 输出，客户端就会"只看到一堆乱码/思考"，然后误以为结束——这正是"只看到思考就中断"最容易踩的坑。本实现默认丢弃它，只有上游给明文 `reasoningText` 时才映射（`KIRO_EMIT_REASONING=1`）。
2. **结束必须以 `metadataEvent.stopReason` 为准**，不能靠"流结束"或某个字数判断。`END_TURN→stop`、`TOOL_USE→tool_calls`、`MAX_TOKENS→length`。

## 二、能力清单

### 请求（OpenAI → Kiro）

| 能力 | 映射 |
|---|---|
| system / developer | → `history[0].userInputMessage.content` = `"Follow this instruction: …"`（与官方 CLI 一致） |
| 多轮 user/assistant | → `history[]`，assistant 的 `tool_calls` → `assistantResponseMessage.toolUses[{toolUseId,name,input}]` |
| 最后一条 user | → `conversationState.currentMessage.userInputMessage.content` |
| `role:"tool"` | → `currentMessage...userInputMessageContext.toolResults[{toolUseId, content:[{text}], status}]`；结构化内容 JSON 化为 text 块 |
| tools | → `userInputMessageContext.tools[].toolSpecification{name,description,inputSchema:{json}}`，schema 递归清洗（去 `$schema`/`additionalProperties`/`strict`…） |
| 环境 | `envState{operatingSystem, currentWorkingDirectory}` 自动填 |
| 模型 | 请求 `model` → 否则 `KIRO_MODEL` → 否则 `ListAvailableModels.defaultModel` → 否则 `auto` |
| 会话 | 请求头 `X-Kiro-Conversation-Id` 可续会话；响应头回传；缺省生成 uuid |
| 其它 | `additional_model_request_fields` 透传；`profileArn` 必有 |

### 响应（Kiro → OpenAI）

| 事件 | 输出 |
|---|---|
| `initial-response` | 记录 conversationId |
| `assistantResponseEvent` | `delta.content` |
| `reasoningContentEvent` | 默认丢弃密文；`KIRO_EMIT_REASONING=1` 且有 `reasoningText` 时 → `delta.reasoning_content` |
| `toolUseEvent` | 聚合成一次 `delta.tool_calls[]`（`id` 用 `toolUseId`，`arguments` 为 JSON 字符串） |
| `metadataEvent` | `finish_reason`（END_TURN/TOOL_USE/MAX_TOKENS…） |
| `contextUsageEvent` / `meteringEvent` | 进 `usage.context_usage_percentage` / `usage.credits_used` |
| `:exception-type` 帧 | → OpenAI `error` 帧（保留原始 code/明细），之前的正文不丢 |
| 首帧 role | 任何 delta 之前发 `{"role":"assistant","content":""}` |
| 收尾 | 仅一次 `finish_reason` + `usage` + `[DONE]` |

### 服务

`POST /v1/chat/completions`（stream / 非 stream）、`GET /v1/models`（来自控制面）、`GET /healthz`。
401 时可执行 `KIRO_TOKEN_CMD` 刷新令牌并重试一次。

## 三、验证

```bash
cd /workspace/work/kiro-api-re
python3 _repro_kiro/test_e2e.py      # 结果: 45/45 通过
```

覆盖：文本流、思考密文不泄漏、工具调用、工具多轮（toolUses/toolResults）、system 映射、schema 清洗、早到 metadataEvent 不截断、异常帧、空响应、帧跨 TCP 分片、非流式、/v1/models、/healthz。

真实多轮请求体（测试产出）：

```jsonc
{"conversationState":{
  "conversationId":"2d60…","chatTriggerType":"MANUAL","agentTaskType":"vibe",
  "history":[
    {"userInputMessage":{"content":"Follow this instruction: 你是助手","origin":"KIRO_CLI"}},
    {"assistantResponseMessage":{"content":"","toolUses":[
      {"toolUseId":"tooluse_AAA","name":"get_weather","input":{"city":"北京"}},
      {"toolUseId":"tooluse_BBB","name":"get_weather","input":{"city":"上海"}}]}}],
  "currentMessage":{"userInputMessage":{
    "content":"北京天气","modelId":"auto","origin":"KIRO_CLI",
    "userInputMessageContext":{
      "envState":{"operatingSystem":"linux","currentWorkingDirectory":"/workspace/work/kiro-api-re"},
      "tools":[{"toolSpecification":{"name":"get_weather","inputSchema":{"json":{…}}}}],
      "toolResults":[
        {"toolUseId":"tooluse_AAA","content":[{"text":"{\"temp\":3}"}],"status":"success"},
        {"toolUseId":"tooluse_BBB","content":[{"text":"晴"}],"status":"success"}]}}}},
 "profileArn":"arn:aws:codewhisperer:us-east-1:699475941385:profile/EHGA3GRVQMUK"}
```

## 四、环境变量

```bash
KIRO_TOKEN          # 访问令牌（社交登录 accessToken）
KIRO_API_KEY        # 或 API Key（自动带 tokentype: API_KEY）
KIRO_TOKENTYPE      # SOCIAL / API_KEY；留空则不发该头
KIRO_PROFILE_ARN    # 必填
KIRO_REGION         # 默认 us-east-1
KIRO_MODEL          # 默认模型；不填用 defaultModel
KIRO_RUNTIME_URL    # 覆盖推理端点（测试指向 mock）
KIRO_MGMT_URL       # 覆盖控制面端点
KIRO_TOKEN_CMD      # 401 时执行的刷新命令（输出最后一行作为新 token）
KIRO_EMIT_REASONING # 1 = 输出 reasoningText 明文（默认 0，避免密文）
KIRO_EMIT_CREDITS   # 1 = usage 里带 credits_used（默认 1）
KIRO_LOG            # 1 = 打印出站请求摘要
HOST / PORT         # 默认 127.0.0.1:8788
```

## 五、未实测项（不藏）

| 项 | 状态 |
|---|---|
| `toolUseEvent` 的 payload 字段 | 用二进制字符串证据（`name`/`toolUseId`/`input`）+ 你的请求体日志印证；**没有抓到真实 toolUse 帧**（当时 token 已过期，refresh 端点只支持 authorization_code） |
| `reasoningText` 明文是否存在 | 实测那次只有 `redactedContent`；`reasoningText` 分支是防御性实现 |
| `toolResults[].status` 取值域 | 用 `"success"`；错误态可能需要 `"error"`（未验证） |
| 会话续接语义 | `conversationId` 由客户端头透传；服务端是否强校验未验证 |
| token 刷新 | Kiro 的 `/oauth/token` 只接受 authorization_code 三件套，refresh 走不通；因此改为 `KIRO_TOKEN_CMD` 外部注入 |

## 六、与 Antigravity 那份的区别

`/workspace/work/antigravity-2api/openai_to_ccpa.py` 是 Google CCPA（`streamGenerateContent` + SSE + JSON parts），**跟 Kiro 完全无关**。之前误把两者混为一谈，已分开：Kiro 版在 `kiro-api-re/openai_to_kiro.py`。

## 七、2026-12-01 真实 token 端到端验证记录

用真实社交账号 token（`expiresAt 10:12Z`）跑通全链路：

### 7.1 `/v1/models`

```
count: 23   default: auto
['auto','claude-opus-5.5','claude-sonnet-5.5','claude-haiku-5.5',
 'gpt-5.6-sol','gpt-5.6-terra','gpt-5.6-luna','grok-4.7', …]
```

### 7.2 普通流式对话

```
finish: stop
usage: {prompt_tokens:0, completion_tokens:0, total_tokens:0,
        credits_used:0.009685…, context_usage_percentage:0.1973}
正文: 我是 Kiro，一个通用的 AI 助手，帮你完成各类任务并减轻你的负担…
```

### 7.3 工具调用（**发现并修正了一个真 bug**）

真实上游的 `toolUseEvent` 是**增量分片**，不是一条完整对象：

```
{"name":"get_weather","toolUseId":"toolu_bdrk_01Ao…"}
{"input":"{\"city\"","name":…}          ← input 是字符串片段
{"input":": \"北京\"}","name":…}
{"name":"get_weather","stop":true,…}
{"stopReason":"TOOL_USE"}
```

原实现把每条都当一个完整对象，会产出坏参数。已改为按 `toolUseId` 累加 `input` 字符串，流末统一 `json.loads` 后一次性下发。真实桥的输出：

```
finish: tool_calls
tool_calls: [{"id":"toolu_bdrk_01CGxxx…","function":{"name":"get_weather",
              "arguments":"{\"city\": \"北京\"}"}},
             {"id":"toolu_bdrk_01Fvk7…","function":{"name":"get_weather",
              "arguments":"{\"city\": \"Beijing\"}"}}]
```

（模型这次并行调了两次，一次中文一次英文——真实行为。）

### 7.4 工具结果回传（第二回合）

补齐两条 tool 结果后：

```
finish: stop
正文: 北京现在晴,气温 3°C。
```

说明 `history[].assistantResponseMessage.toolUses` 与
`currentMessage.userInputMessageContext.toolResults` 都被上游接受，
且 `currentMessage.content` 允许为空串。

### 7.5 少回一条 tool 结果会怎样（踩过的坑）

```
HTTP 400 com.amazon.kiro.runtimeservice#ValidationException
reason: TOOL_USE_RESULT_MISMATCH
message: messages.2: `tool_use` ids were found without `tool_result` blocks
         immediately after: B. Each `tool_use` block must have a corresponding
         `tool_result` block in the next message.
```

即 **toolUses 与 toolResults 必须一一对应**，否则整轮 400（桥会把它作为 error 帧透出）。

## 八、验证状态更新

| 项 | 之前 | 现在 |
|---|---|---|
| `toolUseEvent` 字段 | 二进制推断 | **实测（含增量语义）** |
| `stopReason` 工具值 | 猜 `TOOL_USE` | **实测确认 `TOOL_USE`** |
| `toolResults` 接受度 | 未验证 | **实测 200，能按结果作答** |
| `toolUses` 在 history 里 | 未验证 | **实测 200** |
| `content` 空串 | 未验证 | **实测接受** |
| `TOOL_USE_RESULT_MISMATCH` | 未知 | **实测 400 + reason** |
| `reasoningText` 明文 | 未见过 | 仍只有 `redactedContent` |
| `toolResults[].status` 错误态取值 | 未知 | 未验证 |