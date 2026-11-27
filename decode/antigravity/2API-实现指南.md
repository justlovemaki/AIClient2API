# Antigravity CLI 后端 · 2API 实现完整指南

> 配套文档：接口全字段表见 [`Antigravity-CLI-接口手册.md`](Antigravity-CLI-接口手册.md)（51 RPC / 716 消息类型 / 逐字段树）。
> 本文只解决一件事：**照着它能把 OpenAI 兼容的 2API 写出来并跑起来**。
>
> 证据等级：**[A]** 二进制内 `FileDescriptorProto`（字段、编号、`google.api.field_behavior` 必填标注，权威）｜**[B]** 本地实测抓包（请求体、UA、头、调用顺序）｜**[C]** 待真实账号确认（已给出校准命令）。

---

## 1. 就绪度结论

| 事项 | 状态 | 说明 |
|---|---|---|
| 端点 / 路径 / 方法 | ✅ 可写 | `POST {BASE}/v1internal:{method}`，少量 GET |
| 认证（含刷新） | ✅ 可写 | 四流程 + token 文件格式全部实测 |
| 启动链（拿 project） | ✅ 可写 | 实测请求体，两轮 `loadCodeAssist` |
| 推理请求体 | ✅ 可写 | 官方 REQUIRED = `project` / `request` / `model`（§3） |
| 流式解析 | ✅ 可写 | envelope + `data:` 行 + in-band error（§4） |
| 工具调用 | ⚠️ 可写但需校准 | 双向 JSON 结构 [A] 明确，实际键名需一次真实抓包 |
| 模型 id 集合 | ⚠️ 可写但需校准 | 静态 80 个 id；生效集合由服务端 `fetchAvailableModels` 决定 |
| thinking 签名回传 | ❌ 未验证 | 多轮 thinking 模型必须回传 `thoughtSignature`，字段 [A] 有，行为 [C] |
| 限流 / 取消 | ⚠️ 部分 | 429 语义、`x-cancel-request` 需实测 |

一句话：**单轮文本对话今天就能上线；工具调用与多轮 thinking 需要一次真实抓包校准。**

---

## 2. 端到端调用链

```
① 读 token  ~/.gemini/antigravity-cli/antigravity-oauth-token   [B]
   {"token":{access_token,token_type,refresh_token,expiry,expires_in},auth_method,id_token_email}

② 过期则刷新  POST https://oauth2.googleapis.com/token          [B]
   client_id=1071006060591-…&client_secret=GOCSPX-K58…&grant_type=refresh_token&refresh_token=…

③ 拿 project  POST {BASE}/v1internal:loadCodeAssist              [B]
   {"metadata":{"ideType":"ANTIGRAVITY"}}                  ← 首轮，无 project
   → {"currentTier":{…},"cloudaicompanionProject":"projects/…"}
   第二轮带上 project 再问一次（CLI 实测行为，2api 可只发一次）

④ 元数据（并行、可缓存，非必需）                                  [B]
   fetchAvailableModels / fetchAdminControls / fetchUserInfo /
   retrieveUserQuotaSummary / listExperiments      body 均为 {"project":"…"}

⑤ 推理  POST {BASE}/v1internal:streamGenerateContent?alt=sse      [A]+[B]
   headers: Authorization / Content-Type: application/json / User-Agent

⑥ 解析 SSE：data: {envelope} 逐帧 → text / functionCall / usageMetadata
```

**实测 UA（必须带）**

```
antigravity/cli/1.5.18 (aidev_client; os_type=linux; arch=amd64; cl=1030252320; auth_method=consumer)
```

`auth_method` 与 token 文件的 `auth_method` 联动；缺失 UA 的行为未验证（建议照抄）。

---

## 3. 官方 REQUIRED 字段（`google.api.field_behavior`，[A]）

从 descriptor 的 `FieldOptions(1052)` 提取，共 35 条。**写 2api 只需关注请求消息这几条**：

| 请求消息 | REQUIRED 字段 |
|---|---|
| `GenerateContentRequest`（推理信封） | `project(1)`、`request(3)`、`model(4)` |
| `CountTokensRequest` | `request(1)` |
| `RetrieveUserQuotaRequest` | `project(1)` |
| `FetchCodeCustomizationStateRequest` | `project(1)` |
| `SearchSnippetsRequest` | `project(1)`、`query(2)` |
| `InternalAtomicAgenticChatRequest` | `project(1)` |
| `ListAgentsRequest` / `ListRemoteRepositoriesRequest` | `project(1)` |
| `ListModelConfigsRequest` | `domain(2)` |
| `RewriteUriRequest` | `original_uri(1)` |
| `CheckUrlDenylistRequest` / `CheckUrlAntivirusRequest` | `url(1)` |
| `FetchFromTrawlerCacheRequest` | `url(1)` |
| `GetAgentPluginRequest` | `name(1)` |
| `GetHealthRequest` | `name(1)` |
| `WriteTrajectoryACLsRequest` | `trajectory_id(1)` |
| `RecordTrajectoryAnalyticsRequest` | `trajectory(5)`、`start_step_index(2)`、`start_generator_metadata_index(3)`、`metadata(6)` |
| `BattleModeOverridesRequest` | `model_ids(1)`、`auto_triggered(2)` |
| `TabChatRequest` | `project(1)`、`request(2)` |

**结论**：推理请求的最小子集就是 `{project, model, request:{contents:[…]}}`；`requestId` / `userPromptId` / `requestType` / `userAgent` 全部**可选**（CLI 自己会带，2api 带上无害）。

---

## 4. SSE 解析契约（[A] descriptor + [B] 传输实测）

### 4.1 帧结构

```
data: {"response":{…GenerateContentResponse…},"traceId":"…","consumedCredits":[…],"remainingCredits":[…],"metadata":{…}}
```

- 每行以 `data: ` 开头，帧以空行分隔（`parseSSEBlock` + `dropCR` 已确认处理 `\r`）。
- 载荷是**信封**（`v1internal.GenerateContentResponse`），内层 `response` 才是 Vertex 的 `GenerateContentResponse`。
- **结束**：正常是 EOF；也兼容 `data: [DONE]` 哨兵（解析代码同时存在两种判定）。

### 4.2 in-band 错误帧（易漏！[B]）

错误信息串 `decoding in-band SSE JSON error: %w` 证明：**流中途可以出现 `{"error":{…}}` 帧**。HTTP 状态仍是 200。2api 必须检测 `obj.error` 并中断转译，否则会把错误当空回复。

### 4.3 内层 `response` 的字段（[A]，来自 `aiplatform/v1beta1/content.proto`）

| 层 | 关键字段 |
|---|---|
| `GenerateContentResponse` | `candidates[]`、`promptFeedback`、`usageMetadata`、`modelVersion`、`responseId` |
| `Candidate` | `index(1)`、`content(2)`、`finishReason(3)`(`STOP=1/RECITATION=2/PROHIBITED_CONTENT=3`)、`finishMessage(5)`、`citationMetadata(6)`、`groundingMetadata(7)`、`score(8)`、`avgLogprobs(9)`、`logprobsResult(10)`、`urlContextMetadata(13)`、`continuationToken(15)` |
| `Content` | `role(1)`（`user`/`model`）、`parts(2)` |
| `Part` | `text(1)`、`inlineData(2)`、`fileData(3)`、`functionCall(5)`、`functionResponse(6)`、`executableCode(8)`、`codeExecutionResult(9)`、`toolCall(18)`、`toolResponse(19)`、`functionDeclaration(25)`；控制位 `thought(10)`、`thoughtSignature(11)`、`mediaResolution(12)` |
| `usageMetadata` | `promptTokenCount`、`candidatesTokenCount`、`totalTokenCount`、`thoughtsTokenCount`、`cachedContentTokenCount` |

**四件必须做的事**：① 跳过 `part.thought == true`（思考内容不外发）；② 收 `part.functionCall` 转 `tool_calls`；③ 缓存 `part.thoughtSignature` 供下一轮回传；④ `Candidate.continuationToken` 用于断流续读。

---

## 5. OpenAI ↔ CCPA 字段映射

| OpenAI 参数 | CCPA 落点 | 支持度 |
|---|---|---|
| `messages[].role=system` | `request.systemInstruction.parts[].text`（多段用 `\n` 合并） | ✅ |
| `messages[].role=user/assistant` | `request.contents[].role = user/model` | ✅ 注意 assistant→`model` |
| `messages[].content` 为数组 | 拼接各 block 的 `text` | ⚠️ 图片块需转 `inlineData{data,mimeType}`（[A] 字段已知，未实测） |
| `max_tokens` / `max_completion_tokens` | `request.generationConfig.maxOutputTokens` | ✅ |
| `temperature` / `top_p` / `stop` | `generationConfig.temperature/topP/stopSequences` | ✅ |
| `response_format={"type":"json_object"}` | `generationConfig.responseMimeType="application/json"`（+ `responseSchema` 可选） | ✅（字段 [A]） |
| `tools[].function` | `request.tools[].functionDeclarations[]{name,description,parameters}` | ⚠️ `parameters` 是 JSON Schema → Vertex `Schema`，直传是否被接受需校准 |
| `tool_choice` | `request.toolConfig.functionCallingConfig.mode`（`AUTO`/`ANY`/`NONE`） | ⚠️ 枚举值 [A] 已有，映射需校准 |
| `reasoning_effort` | 用**模型 id 后缀**表达（`-low/-medium/-high/-xhigh`）或 `thinkingConfig.thinkingBudget` | ⚠️ 两条路径并存 |
| `n` | 不支持（多候选需 `candidateCount`，[A] 有字段，未实测） | ❌ |
| `logprobs` / `top_logprobs` | `Candidate.logprobsResult`（有字段） | ❌ 未实测 |
| `presence_penalty` / `frequency_penalty` / `seed` | **无对应字段** | ❌ |
| `stream_options.include_usage` | 信封 `usageMetadata` 每帧可能携带 | ✅（按帧透传即可） |

---

## 6. 七个必须处理的坑

1. **模型 id 由服务端决定**。CLI 本地校验报 `model X is not recognized as a known model or custom model in settings` —— 说明 id 必须命中 `fetchAvailableModels` 的 map key。2api 上线前用 `probe.py` 拉一次真实 key 集合固化到配置里，别硬编码静态表。
2. **信封必填三项**：漏 `project` 或 `model` 直接 400；`request` 不能为 `null`。
3. **role 只有 `user`/`model`**：把 OpenAI 的 `assistant` 直传会被当无效 role。
4. **in-band error 帧**：200 的流里可能夹 `{"error":…}`，不检测就会返回空回复。
5. **thought 泄漏**：不判 `part.thought` 会把思考过程当正文吐给用户。
6. **thinking 签名回传**：第二轮不带 `thoughtSignature` 的行为未验证，保守做法是把上一轮所有 `part`（含签名）原样回填进 `contents`。
7. **计数口径**：`usageMetadata.totalTokenCount` 含思考 token；`consumedCredits/remainingCredits` 是另一套额度，做配额展示要分开算。

---

## 7. 参考实现

[`skeleton/openai_to_ccpa.py`](skeleton/openai_to_ccpa.py)（约 230 行，`pip install fastapi uvicorn httpx` 可跑）：

- `build_request()`：OpenAI → 信封，只填 REQUIRED + 有效可选字段，已离线单测通过；
- `stream_upstream()`：SSE → OpenAI chunk，含 in-band error、thought 过滤、functionCall 转换、usage 透传、`[DONE]` 收尾；
- `token()` / `project()`：token 刷新与 project 缓存；
- 路由：`POST /v1/chat/completions`（流式/非流式）、`GET /v1/models`。

关键片段（字段映射，已单测）：

```python
env = {"project": project_id, "model": model, "request": {
    "contents": [{"role": "user", "parts": [{"text": "hi"}]}],
    "systemInstruction": {"parts": [{"text": "be brief"}]},
    "generationConfig": {"maxOutputTokens": 256, "temperature": 0.3},
    "tools": [{"functionDeclarations": [{"name": "ls", "description": "list",
                                         "parameters": {"type": "object", "properties": {}}}]}],
    "toolConfig": {"functionCallingConfig": {"mode": "AUTO"}},
}}
```

---

## 8. 部署与运维

| 项 | 做法 |
|---|---|
| 多账号 | 每账号一份独立 app data dir（`agy --app-data-dir`）或多份 token 文件，进程内建 token 池；`auth_method` 决定 UA 末段，别混用 |
| 并发 | 上游无显式并发声明；按账号做信号量（建议 ≤4）并配合 429 退避 |
| 限流 | 透传 `Retry-After`；命中 `RESOURCE_EXHAUSTED` 时按 `retry_model_capacity_exhausted` 语义换模型重试 |
| 取消 | 客户端断开时向上游关闭连接；若需显式取消，试 `x-cancel-request` 头（binary 内存在该字面量，[C]） |
| 观测 | 记录 `traceId`（信封字段）与 `X-Cloudaicompanion-Trace-Id`，便于对齐上游日志 |
| 版本 | UA 里的 `cl=`/版本号会随 CLI 升级变化；升级后重跑 `probe.py` |

---

## 9. 上线前验证清单

`python3 skeleton/probe.py`（零依赖）会依次打 3 个请求并把样本落盘，对照下表判定：

| 输出文件 | 看什么 | 通过标准 |
|---|---|---|
| `/tmp/probe-loadCodeAssist.json` | `currentTier.id`、`cloudaicompanionProject`、`ineligibleTiers` | 有 project；无 ineligible |
| `/tmp/probe-models.json` | `models` 的 key 集合 | key 即合法 model id，写入配置 |
| `/tmp/probe-stream.txt` | 前 3 帧 | 每帧 `data: {"response":…}`；有 `candidates[].content.parts[].text` |

任一步 4xx，脚本会打印上游原始错误体（`google.rpc.Status`），据此定位是 scope/项目/模型还是配额问题。

---

## 10. 尚未闭环的项（仅需真实账号）

| # | 项 | 关闭方式 |
|---|---|---|
| 1 | 真实 model id 与 `ModelDetails` 必需字段 | `probe.py` 第 2 步 |
| 2 | SSE 真实帧（是否每帧带 envelope、`[DONE]` 是否出现） | `probe.py` 第 3 步 |
| 3 | `functionCall.args` 实际编码（Struct 对象 vs JSON 字符串） | 触发一次工具调用抓包 |
| 4 | `thoughtSignature` 回传要求 | 两轮对话抓包比对 |
| 5 | 429 / 容量错误的确切 body 与退避 | 压测 |
| 6 | `parameters`(JSON Schema) 直传是否被接受 | 一次带 tools 的请求 |
| 7 | 免费额度是否绑定 project/tier（多客户端共享配额） | 同 token 并发跑两条流看 `remainingCredits` |

---

## 11. 附件索引

| 文件 | 内容 |
|---|---|
| [`Antigravity-CLI-接口手册.md`](Antigravity-CLI-接口手册.md) | 接口全字段参考（51 RPC、UA 实测、认证、主链路、非推理域） |
| [`analysis/rpc-cloudcode.md`](analysis/rpc-cloudcode.md) / [`rpc-pred-jetski.md`](analysis/rpc-pred-jetski.md) / [`rpc-onboarding.md`](analysis/rpc-onboarding.md) | 逐 RPC 字段树（含嵌套与 oneof） |
| [`analysis/field-behavior.txt`](analysis/field-behavior.txt) | `google.api.field_behavior` 原始提取结果（35 条 REQUIRED） |
| [`analysis/roadmap-2api.md`](analysis/roadmap-2api.md) | 缺口矩阵与补法（本文件的早期版本） |
| [`skeleton/openai_to_ccpa.py`](skeleton/openai_to_ccpa.py) | OpenAI → CCPA 桥（流式 + 工具 + 刷新） |
| [`skeleton/probe.py`](skeleton/probe.py) | 零依赖连通性自测 / 样本采集 |
| [`analysis/mitm.py`](analysis/mitm.py) / [`mock_stream.py`](analysis/mock_stream.py) | TLS MITM 与 SSE mock（用于采真实响应） |
| `proto/`（280 个 `.proto`） | 从二进制反序列化出的完整 descriptor |
