#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
OpenAI Chat Completions  ⇄  Kiro（Amazon Q / CodeWhisperer CLI 后端）完整桥

基于实测（2026-12-01，真实账号验证）：
  · 流式端点 = https://runtime.{region}.kiro.dev/          （旧的 q.{region}.amazonaws.com 已退役）
  · 模型清单 = https://management.{region}.kiro.dev/       （KiroControlPlaneBearerService.ListAvailableModels）
  · 响应 = AWS event stream（二进制帧），:event-type 取值：
        initial-response / assistantResponseEvent / reasoningContentEvent /
        toolUseEvent / metadataEvent / contextUsageEvent / meteringEvent / invalidStateEvent
    实测 payload：
        initial-response      {"conversationId": ""}
        assistantResponseEvent{"content": "..."}
        reasoningContentEvent {"redactedContent": "<base64>"}   ← 不是明文，别当正文
        metadataEvent         {"stopReason": "END_TURN"}
        contextUsageEvent     {"contextUsagePercentage": 0.19}
        meteringEvent         {"unit":"credit","unitPlural":"credits","usage":0.0048}
  · 请求必须有 profileArn；origin 必须 "KIRO_CLI"（填 IDE 会 INVALID_MODEL_ID）
  · agentTaskType 只接受 "vibe"

运行: python3 openai_to_kiro.py            # 127.0.0.1:8788
依赖: pip install fastapi uvicorn httpx

必填环境变量
  KIRO_TOKEN        访问令牌（社交登录的 accessToken）或 KIRO_API_KEY
  KIRO_PROFILE_ARN  arn:aws:codewhisperer:<region>:<account>:profile/<name>
可选
  KIRO_REGION       默认 us-east-1
  KIRO_RUNTIME_URL  覆盖推理端点
  KIRO_MGMT_URL     覆盖控制面端点
  KIRO_MODEL        默认模型（缺省用 ListAvailableModels 的 defaultModel，再退 "auto"）
  KIRO_TOKENTYPE    社交登录填 SOCIAL；API Key 填 API_KEY；留空则不发该头
  KIRO_TOKEN_CMD    取/刷新令牌的 shell 命令，401 时执行一次并重读 stdout
  KIRO_ORIGIN       默认 KIRO_CLI（不要改）
  KIRO_AGENT_TASK   默认 vibe
  KIRO_EMIT_REASONING=1  把 reasoningContentEvent 的明文 reasoningText（若有）映射为 reasoning_content；
                          redactedContent 是密文，默认丢弃
  KIRO_EMIT_CREDITS=1    在 usage 里附 credits_used
  KIRO_LOG=1        打印上游请求摘要
"""
from __future__ import annotations

import json
import os
import struct
import subprocess
import sys
import time
import uuid
import zlib
from typing import Any, AsyncIterator, Optional

import httpx
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, StreamingResponse

# ═══════════════════════ 配置 ═══════════════════════
REGION = os.environ.get("KIRO_REGION", "us-east-1")
RUNTIME_URL = os.environ.get("KIRO_RUNTIME_URL", f"https://runtime.{REGION}.kiro.dev").rstrip("/")
MGMT_URL = os.environ.get("KIRO_MGMT_URL", f"https://management.{REGION}.kiro.dev").rstrip("/")
PROFILE_ARN = os.environ.get("KIRO_PROFILE_ARN", "")
ORIGIN = os.environ.get("KIRO_ORIGIN", "KIRO_CLI")
AGENT_TASK = os.environ.get("KIRO_AGENT_TASK", "vibe")
LOG = os.environ.get("KIRO_LOG", "0") != "0"
EMIT_REASONING = os.environ.get("KIRO_EMIT_REASONING", "0") != "0"
EMIT_CREDITS = os.environ.get("KIRO_EMIT_CREDITS", "1") != "0"
UA = os.environ.get(
    "KIRO_UA",
    "aws-sdk-rust/1.6.0 ua/2.1 api/codewhispererstreaming/0.1.19636 os/linux lang/rust/1.94.1 "
    "md/appVersion-3.8.0 app/AmazonQ-For-CLI")

S: dict[str, Any] = {"token": os.environ.get("KIRO_TOKEN") or os.environ.get("KIRO_API_KEY"),
                     "tokentype": os.environ.get("KIRO_TOKENTYPE") or ("API_KEY" if os.environ.get("KIRO_API_KEY") else None),
                     "model": os.environ.get("KIRO_MODEL"), "default_model": None,
                     "models": None, "error": None, "last_error": None}


def log(*a):
    if LOG:
        print("[kiro]", *a, file=sys.stderr, flush=True)


def refresh_via_cmd() -> bool:
    cmd = os.environ.get("KIRO_TOKEN_CMD")
    if not cmd:
        return False
    try:
        out = subprocess.run(cmd, shell=True, capture_output=True, text=True, timeout=30)
        tok = (out.stdout or "").strip().splitlines()[-1].strip()
        if tok:
            S["token"] = tok
            log("token 已通过 KIRO_TOKEN_CMD 刷新")
            return True
    except Exception as e:
        log("KIRO_TOKEN_CMD 失败", e)
    return False


def hdrs(sse: bool = False, target: Optional[str] = None) -> dict:
    h = {"content-type": "application/x-amz-json-1.0", "accept": "application/x-amz-json-1.0",
         "user-agent": UA, "amz-sdk-request": "attempt=1; max=3",
         "authorization": f"Bearer {S['token']}"}
    if S.get("tokentype"):
        h["tokentype"] = S["tokentype"]
    if target:
        h["x-amz-target"] = target
    if sse:
        h["accept"] = "*/*"
    return h


# ═══════════════════════ 模型清单 ═══════════════════════
async def load_models(client: httpx.AsyncClient) -> list[dict]:
    if S.get("models"):
        return S["models"]
    body: dict[str, Any] = {"origin": ORIGIN, "maxResults": 50}
    if PROFILE_ARN:
        body["profileArn"] = PROFILE_ARN
    r = await client.post(f"{MGMT_URL}/", headers=hdrs(target="KiroControlPlaneBearerService.ListAvailableModels"),
                          json=body, timeout=45)
    if r.status_code == 401 and refresh_via_cmd():
        r = await client.post(f"{MGMT_URL}/", headers=hdrs(target="KiroControlPlaneBearerService.ListAvailableModels"),
                              json=body, timeout=45)
    if r.status_code != 200:
        raise RuntimeError(f"ListAvailableModels {r.status_code}: {r.text[:300]}")
    d = r.json()
    S["models"] = d.get("models") or []
    S["default_model"] = (d.get("defaultModel") or {}).get("modelId")
    return S["models"]


async def pick_model(client: httpx.AsyncClient, requested: Optional[str]) -> str:
    if requested:
        return requested
    if S.get("model"):
        return S["model"]
    try:
        await load_models(client)
    except Exception as e:
        log("模型清单拉取失败:", e)
    return S.get("default_model") or "auto"


# ═══════════════════════ 请求转换（OpenAI → Kiro） ═══════════════════════
_SCHEMA_DROP = {"$schema", "additionalProperties", "strict", "title", "default", "examples",
                "$id", "$comment", "definitions", "$defs"}


def clean_schema(node: Any) -> Any:
    if isinstance(node, dict):
        return {k: clean_schema(v) for k, v in node.items() if k not in _SCHEMA_DROP}
    if isinstance(node, list):
        return [clean_schema(v) for v in node]
    return node


def text_of(content: Any) -> str:
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        out = []
        for b in content:
            if isinstance(b, str):
                out.append(b)
            elif isinstance(b, dict) and b.get("type") in ("text", "input_text"):
                out.append(b.get("text", ""))
        return "".join(out)
    return str(content)


def convert_tools(tools: list[dict]) -> list[dict]:
    out = []
    for t in tools or []:
        fn = (t or {}).get("function") or t or {}
        if not fn.get("name"):
            continue
        spec: dict[str, Any] = {"name": fn["name"]}
        if fn.get("description"):
            spec["description"] = fn["description"]
        params = fn.get("parameters")
        spec["inputSchema"] = {"json": clean_schema(params) if isinstance(params, dict)
                               else {"type": "object", "properties": {}}}
        out.append({"toolSpecification": spec})
    return out


def convert_tool_result(content: Any) -> list[dict]:
    """OpenAI tool 结果 → Kiro toolResult.content 块数组。"""
    if isinstance(content, str):
        return [{"text": content}]
    if isinstance(content, list):
        blocks = []
        for b in content:
            if isinstance(b, str):
                blocks.append({"text": b})
            elif isinstance(b, dict) and b.get("type") in ("text", "input_text"):
                blocks.append({"text": b.get("text", "")})
            elif isinstance(b, dict):
                blocks.append({"text": json.dumps(b, ensure_ascii=False)})
        return blocks or [{"text": ""}]
    return [{"text": json.dumps(content, ensure_ascii=False)}]


def build_kir_request(body: dict, model: str, conversation_id: str, cwd: str, os_name: str) -> dict:
    """完整映射：system → history[0]；assistant/tool → history + toolResults；末条 user → currentMessage。"""
    messages = body.get("messages") or []
    system_parts, turns = [], []
    for m in messages:
        role = (m.get("role") or "user").lower()
        if role in ("system", "developer"):
            t = text_of(m.get("content"))
            if t:
                system_parts.append(t)
        else:
            turns.append(m)

    # 末尾连续的 tool 消息 → 本轮 toolResults
    trailing_tools: list[dict] = []
    while turns and (turns[-1].get("role") or "").lower() == "tool":
        trailing_tools.insert(0, turns.pop())

    tool_results = [{"toolUseId": t.get("tool_call_id") or t.get("tool_use_id") or "",
                     "content": convert_tool_result(t.get("content")),
                     "status": "success"} for t in trailing_tools]

    history: list[dict] = []
    if system_parts:                                   # 与官方 CLI 一致：系统提示词伪装成 user 指令
        history.append({"userInputMessage": {"content": "Follow this instruction: " + "\n\n".join(system_parts),
                                             "origin": ORIGIN}})

    # 最后一条 user 作为 currentMessage；其余（含 assistant 的 toolUses）按序进 history
    last_user_idx = None
    for i, m in enumerate(turns):
        if (m.get("role") or "user").lower() in ("user", "function"):
            last_user_idx = i
    current_text = text_of(turns[last_user_idx].get("content")) if last_user_idx is not None else ""

    current_text = ""
    for i, m in enumerate(turns):
        if i == last_user_idx:
            current_text = text_of(m.get("content"))
            if (m.get("role") or "").lower() == "function":
                tool_results.append({"toolUseId": m.get("tool_call_id") or m.get("name") or "",
                                     "content": convert_tool_result(m.get("content")),
                                     "status": "success"})
            continue
        role = (m.get("role") or "user").lower()
        if role == "assistant":
            am: dict[str, Any] = {"content": text_of(m.get("content"))}
            tcs = m.get("tool_calls") or []
            if tcs:
                uses = []
                for tc in tcs:
                    fn = tc.get("function") or {}
                    args = fn.get("arguments")
                    if isinstance(args, str):
                        try:
                            args = json.loads(args) if args.strip() else {}
                        except Exception:
                            args = {"_raw": args}
                    uses.append({"toolUseId": tc.get("id") or f"call_{uuid.uuid4().hex[:8]}",
                                 "name": fn.get("name", ""), "input": args or {}})
                am["toolUses"] = uses
            history.append({"assistantResponseMessage": am})
        else:                                          # user（含老式 function role）
            t = text_of(m.get("content"))
            if role == "function":
                tool_results.append({"toolUseId": m.get("tool_call_id") or m.get("name") or "",
                                     "content": convert_tool_result(m.get("content")),
                                     "status": "success"})
                continue
            # 非末条 user（多轮历史）直接进 history
            if t:
                history.append({"userInputMessage": {"content": t, "origin": ORIGIN}})

    ctx: dict[str, Any] = {"envState": {"operatingSystem": os_name, "currentWorkingDirectory": cwd}}
    tools = convert_tools(body.get("tools") or [])
    if tools:
        ctx["tools"] = tools
    if tool_results:
        ctx["toolResults"] = tool_results

    uim: dict[str, Any] = {"content": current_text, "modelId": model,
                           "origin": ORIGIN, "userInputMessageContext": ctx}

    state: dict[str, Any] = {"conversationId": conversation_id, "chatTriggerType": "MANUAL",
                             "currentMessage": {"userInputMessage": uim}}
    if AGENT_TASK:
        state["agentTaskType"] = AGENT_TASK
    if history:
        state["history"] = history

    req: dict[str, Any] = {"conversationState": state}
    if PROFILE_ARN:
        req["profileArn"] = PROFILE_ARN
    amrf = body.get("additional_model_request_fields") or body.get("additionalModelRequestFields")
    if isinstance(amrf, dict):
        req["additionalModelRequestFields"] = amrf
    return req


# ═══════════════════════ 事件流解析 ═══════════════════════
def parse_frames(buf: bytes) -> list[tuple[dict, bytes]]:
    """AWS event stream 分帧：total_len | headers_len | prelude_crc | headers | payload | message_crc"""
    out, i, n = [], 0, len(buf)
    while i + 12 <= n:
        total, hlen, _pcrc = struct.unpack_from(">III", buf, i)
        if total <= 0 or i + total > n:
            break
        j, hend, headers = i + 12, i + 12 + hlen, {}
        while j < hend:
            nlen = buf[j]; j += 1
            name = buf[j:j + nlen].decode("utf-8", "replace"); j += nlen
            t = buf[j]; j += 1
            if t == 0:
                headers[name] = True
            elif t == 1:
                headers[name] = False
            elif t == 2:
                headers[name] = struct.unpack_from(">b", buf, j)[0]; j += 1
            elif t == 3:
                headers[name] = struct.unpack_from(">h", buf, j)[0]; j += 2
            elif t == 4:
                headers[name] = struct.unpack_from(">i", buf, j)[0]; j += 4
            elif t == 5:
                headers[name] = struct.unpack_from(">q", buf, j)[0]; j += 8
            elif t == 7:
                vlen = struct.unpack_from(">H", buf, j)[0]; j += 2
                headers[name] = buf[j:j + vlen].decode("utf-8", "replace"); j += vlen
            elif t == 8:
                headers[name] = struct.unpack_from(">q", buf, j)[0]; j += 8
            elif t == 9:
                headers[name] = buf[j:j + 16].hex(); j += 16
            else:
                break
        out.append((headers, buf[hend:i + total - 4]))
        i += total
    return out


class FrameReader:
    """增量读取 event stream 帧（跨 chunk 边界安全）。"""

    def __init__(self, buf: bytes = b""):
        self.buf = buf

    def feed(self, chunk: bytes) -> list[tuple[dict, bytes]]:
        self.buf += chunk
        frames: list[tuple[dict, bytes]] = []
        while True:
            if len(self.buf) < 12:
                return frames
            total, hlen, _ = struct.unpack_from(">III", self.buf, 0)
            if total <= 0 or len(self.buf) < total:
                return frames
            frames.extend(parse_frames(self.buf[:total]))
            self.buf = self.buf[total:]

    def flush(self) -> list[tuple[dict, bytes]]:
        rest, self.buf = self.buf, b""
        return parse_frames(rest) if rest else []


STOP_MAP = {"END_TURN": "stop", "STOP": "stop", "MAX_TOKENS": "length", "LENGTH": "length",
            "TOOL_USE": "tool_calls", "TOOL_CALL": "tool_calls", "TOOL_USE_REQUEST": "tool_calls",
            "CONTENT_FILTERED": "content_filter", "GUARDRAIL": "content_filter"}


def sse(obj: dict) -> bytes:
    return b"data: " + json.dumps(obj, ensure_ascii=False).encode() + b"\n\n"


def chunk(model: str, cid: str, **delta) -> bytes:
    return sse({"id": cid, "object": "chat.completion.chunk", "created": int(time.time()),
                "model": model,
                "choices": [{"index": 0, "delta": delta, "finish_reason": None}]})


def final(model: str, cid: str, fr: str, usage: Optional[dict]) -> bytes:
    o = {"id": cid, "object": "chat.completion.chunk", "created": int(time.time()),
         "model": model, "choices": [{"index": 0, "delta": {}, "finish_reason": fr}]}
    if usage:
        o["usage"] = usage
    return sse(o)


# ═══════════════════════ 上游调用 ═══════════════════════
async def stream_kiro(payload: dict, model: str, cid: str) -> AsyncIterator[bytes]:
    """生成器内自建 client，避免 StreamingResponse 消费时连接已关闭。"""
    url = f"{RUNTIME_URL}/"
    target = "AmazonCodeWhispererStreamingService.GenerateAssistantResponse"
    async with httpx.AsyncClient(http2=False, timeout=None) as client:
        req = client.build_request("POST", url, headers=hdrs(sse=True, target=target), json=payload)
        r = await client.send(req, stream=True)
        if r.status_code == 401 and refresh_via_cmd():
            await r.aclose()
            req = client.build_request("POST", url, headers=hdrs(sse=True, target=target), json=payload)
            r = await client.send(req, stream=True)
        try:
            if r.status_code != 200:
                raw = await r.aread()
                detail = raw.decode("utf-8", "replace")[:800]
                S["last_error"] = detail
                yield sse({"error": {"message": f"upstream {r.status_code}", "type": "upstream_error",
                                     "code": r.status_code, "detail": detail}})
                yield b"data: [DONE]\n\n"
                return

            reader = FrameReader()
            emitted_role = False
            tool_calls: list[dict] = []
            # toolUseEvent 是增量帧：input 是字符串片段，需按 toolUseId 累加，stop=true 表示结束
            tool_acc: dict[str, dict] = {}
            finish_reason = "stop"
            credits: Optional[float] = None
            ctx_usage: Optional[float] = None
            conversation_id: Optional[str] = None

            def role_chunk():
                return chunk(model, cid, role="assistant", content="")

            async for data in r.aiter_bytes():
                for headers, payload_bytes in reader.feed(data):
                    etype = headers.get(":event-type") or headers.get(":exception-type") or ""
                    try:
                        obj = json.loads(payload_bytes) if payload_bytes else {}
                    except Exception:
                        obj = {}
                    if headers.get(":exception-type"):
                        S["last_error"] = json.dumps(obj, ensure_ascii=False)[:500]
                        yield sse({"error": {"message": str(obj.get("message") or etype),
                                             "type": "upstream_error", "code": etype,
                                             "detail": obj}})
                        continue
                    if etype == "initial-response":
                        conversation_id = obj.get("conversationId") or conversation_id
                    elif etype == "assistantResponseEvent":
                        c = obj.get("content")
                        if c:
                            if not emitted_role:
                                yield role_chunk(); emitted_role = True
                            yield chunk(model, cid, content=c)
                    elif etype == "reasoningContentEvent":
                        if EMIT_REASONING:
                            txt = obj.get("reasoningText") or obj.get("text")
                            if txt:
                                if not emitted_role:
                                    yield role_chunk(); emitted_role = True
                                yield chunk(model, cid, reasoning_content=txt)
                        # redactedContent 是密文，默认丢弃
                    elif etype == "toolUseEvent":
                        call_id = obj.get("toolUseId") or obj.get("tool_use_id") or ""
                        if not call_id:
                            continue
                        acc = tool_acc.setdefault(call_id, {"name": "", "buf": "", "done": False})
                        if obj.get("name"):
                            acc["name"] = obj["name"]
                        piece = obj.get("input")
                        if isinstance(piece, str):
                            acc["buf"] += piece
                        elif isinstance(piece, (dict, list)):
                            acc["buf"] = json.dumps(piece, ensure_ascii=False)
                        if obj.get("stop") is True:
                            acc["done"] = True
                        finish_reason = "tool_calls"
                    elif etype == "contextUsageEvent":
                        ctx_usage = obj.get("contextUsagePercentage")
                    elif etype == "meteringEvent":
                        credits = obj.get("usage")
                    elif etype == "metadataEvent":
                        sr = str(obj.get("stopReason") or "").upper()
                        finish_reason = STOP_MAP.get(sr, finish_reason)
                    elif etype == "invalidStateEvent":
                        S["last_error"] = json.dumps(obj, ensure_ascii=False)[:500]
                        yield sse({"error": {"message": obj.get("message") or "invalid state",
                                             "type": "upstream_error", "code": obj.get("reason")}})

            for headers, payload_bytes in reader.flush():
                pass

            for call_id, acc in tool_acc.items():
                raw = acc["buf"].strip()
                if raw:
                    try:
                        args_str = json.dumps(json.loads(raw), ensure_ascii=False)
                    except Exception:
                        args_str = json.dumps({"_raw": raw}, ensure_ascii=False)
                else:
                    args_str = "{}"
                tool_calls.append({"index": len(tool_calls), "id": call_id, "type": "function",
                                   "function": {"name": acc["name"], "arguments": args_str}})

            if not emitted_role:
                yield role_chunk()
            if tool_calls:
                yield chunk(model, cid, tool_calls=tool_calls)
                if finish_reason == "stop":
                    finish_reason = "tool_calls"

            usage: dict[str, Any] = {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}
            if EMIT_CREDITS and credits is not None:
                usage["credits_used"] = credits
            if ctx_usage is not None:
                usage["context_usage_percentage"] = ctx_usage
            yield final(model, cid, finish_reason, usage)
            yield b"data: [DONE]\n\n"
        finally:
            await r.aclose()


# ═══════════════════════ 路由 ═══════════════════════
app = FastAPI(title="openai→kiro bridge", version="1.0")


@app.get("/healthz")
async def healthz():
    return {"ok": bool(S.get("token")), "region": REGION, "runtime": RUNTIME_URL,
            "mgmt": MGMT_URL, "profile_arn": PROFILE_ARN, "tokentype": S.get("tokentype"),
            "model": S.get("model") or S.get("default_model"), "last_error": S.get("last_error")}


@app.get("/v1/models")
async def models():
    async with httpx.AsyncClient(timeout=45) as client:
        try:
            ms = await load_models(client)
        except Exception as e:
            return JSONResponse(status_code=502, content={"error": {"message": str(e), "type": "upstream_error"}})
    data = [{"id": m.get("modelId"), "object": "model", "owned_by": "kiro", "created": 0,
             "name": m.get("modelName"), "token_limits": m.get("tokenLimits"),
             "rate_multiplier": m.get("rateMultiplier")} for m in ms if m.get("modelId")]
    return {"object": "list", "data": data, "default": S.get("default_model")}


@app.post("/v1/chat/completions")
async def chat(req: Request):
    if not S.get("token"):
        return JSONResponse(status_code=401, content={"error": {
            "message": "缺少 KIRO_TOKEN（或 KIRO_API_KEY）", "type": "configuration_error"}})
    if not PROFILE_ARN:
        return JSONResponse(status_code=401, content={"error": {
            "message": "缺少 KIRO_PROFILE_ARN（流式接口必需）", "type": "configuration_error"}})
    try:
        return await _chat(req)
    except Exception as e:
        S["last_error"] = f"{type(e).__name__}: {e}"
        return JSONResponse(status_code=502, content={"error": {
            "message": f"{type(e).__name__}: {e}", "type": "upstream_error"}})


async def _chat(req: Request):
    body = await req.json()
    conv_id = req.headers.get("x-kiro-conversation-id") or str(uuid.uuid4())
    cwd = os.getcwd()
    os_name = {"linux": "linux", "darwin": "macos", "win32": "windows"}.get(
        sys.platform if sys.platform in ("linux", "darwin") else "win32", sys.platform)

    async with httpx.AsyncClient(timeout=45) as client:
        model = await pick_model(client, body.get("model"))

    payload = build_kir_request(body, model, conv_id, cwd, os_name)
    if LOG:
        try:
            log("→", json.dumps(payload, ensure_ascii=False)[:1200])
        except Exception:
            pass
    cid = f"chatcmpl-{uuid.uuid4().hex[:16]}"
    extra = {"X-Kiro-Conversation-Id": conv_id}

    if body.get("stream"):
        return StreamingResponse(stream_kiro(payload, model, cid), media_type="text/event-stream",
                                 headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no", **extra})

    text, reasoning, tcs, usage, fr = [], [], [], None, "stop"
    async for c in stream_kiro(payload, model, cid):
        if c.startswith(b"data: [DONE]"):
            break
        try:
            o = json.loads(c[6:])
        except Exception:
            continue
        if o.get("error"):
            return JSONResponse(status_code=502, content={"error": o["error"]})
        for ch in o.get("choices") or []:
            d = ch.get("delta") or {}
            if d.get("content"):
                text.append(d["content"])
            if d.get("reasoning_content"):
                reasoning.append(d["reasoning_content"])
            if d.get("tool_calls"):
                tcs = d["tool_calls"]
            if ch.get("finish_reason"):
                fr = ch["finish_reason"]
        if o.get("usage"):
            usage = o["usage"]

    msg: dict[str, Any] = {"role": "assistant", "content": "".join(text) or None}
    if tcs:
        msg["tool_calls"] = tcs
    if reasoning:
        msg["reasoning_content"] = "".join(reasoning)
    return JSONResponse({"id": cid, "object": "chat.completion", "created": int(time.time()),
                         "model": model,
                         "choices": [{"index": 0, "message": msg, "finish_reason": fr}],
                         "usage": usage or {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}},
                        headers=extra)


if __name__ == "__main__":
    if not S.get("token"):
        S["error"] = "缺少 KIRO_TOKEN / KIRO_API_KEY"
    import uvicorn
    uvicorn.run(app, host=os.environ.get("HOST", "127.0.0.1"), port=int(os.environ.get("PORT", "8788")))