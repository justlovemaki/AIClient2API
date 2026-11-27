#!/usr/bin/env python3
"""
OpenAI Chat Completions  →  Cloud Code PA（Antigravity CLI 后端）桥

依据等级（见文档 §9）：
  [A] 二进制内 protobuf FileDescriptorProto（字段/编号/必填标注，权威）
  [B] 本地实测抓包（请求体、UA、头、主链路顺序）
  [C] 仍需真实账号验证（骨架按最保守取值，并在对应行标注）

依赖: pip install fastapi uvicorn httpx
运行: python3 openai_to_ccpa.py     (端口 8787)
"""
import json, os, time, uuid, asyncio
from typing import AsyncIterator, Optional

import httpx
from fastapi import FastAPI, Request
from fastapi.responses import StreamingResponse, JSONResponse

# ───────── 常量 ─────────
CCPA_BASE = os.environ.get("CLOUD_CODE_URL", "https://daily-cloudcode-pa.googleapis.com")   # [B]
TOKEN_URL = "https://oauth2.googleapis.com/token"                                          # [B]
CLIENT_ID = os.environ.get(
    "CCPA_CLIENT_ID",
    "1071006060591-tmhssin2h21lcre235vtolojh4g403ep.apps.googleusercontent.com")            # [B] 实测授权 URL
CLIENT_SECRET = os.environ.get(
    "CCPA_CLIENT_SECRET", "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")                            # [B] 实测 token body
UA = os.environ.get(
    "CCPA_UA", "antigravity/cli/1.5.18 (aidev_client; os_type=linux; arch=amd64; "
               "cl=1030252320; auth_method=consumer)")                                      # [B] 实测
TOKEN_FILE = os.path.expanduser("~/.gemini/antigravity-cli/antigravity-oauth-token")        # [B]

# 静态模型表（来自二进制内 80 个 id；真实可用集合请用 /v1/models 或 probe.py 校准 [C]）
KNOWN_MODELS = [
    "gemini-4-hydrogen-high", "gemini-4-hydrogen-medium", "gemini-4-hydrogen-low", "gemini-4-hydrogen-xhigh",
    "gemini-4-carbon-high", "gemini-4-carbon-medium", "gemini-4-carbon-low",
    "gemini-4-neon-high", "gemini-4-neon-medium", "gemini-4-neon-low", "gemini-4-neon-xhigh",
    "gemini-4-argon-high", "gemini-4-argon-medium", "gemini-4-argon-low",
    "gemini-3.8-flash-high", "gemini-3.7-flash-high", "gemini-3.5-flash",
    "claude-sonnet-5-5-high", "claude-sonnet-5-5-medium", "claude-sonnet-5-5-low",
    "claude-opus-5-5-high", "claude-opus-5-5-max", "claude-haiku-4-5",
]

app = FastAPI()
S = {"access_token": None, "refresh_token": None, "expiry": 0.0, "project": None}


# ───────── 凭据 ─────────
def load_credentials():
    """启动时尽力加载；缺失不致命，请求时返回 401 并提示修复方式。"""
    if os.environ.get("CCPA_ACCESS_TOKEN"):
        S["access_token"] = os.environ["CCPA_ACCESS_TOKEN"]
        S["refresh_token"] = os.environ.get("CCPA_REFRESH_TOKEN")
        return
    try:
        with open(TOKEN_FILE) as f:
            blob = json.load(f)                  # [B] 实测格式
    except FileNotFoundError:
        S["error"] = (f"未找到 {TOKEN_FILE}；先运行 agy 登录，"
                      f"或设置 CCPA_ACCESS_TOKEN / CCPA_REFRESH_TOKEN")
        return
    except json.JSONDecodeError as e:
        S["error"] = f"token 文件解析失败: {e}"
        return
    t = blob.get("token", {})
    S["access_token"], S["refresh_token"] = t.get("access_token"), t.get("refresh_token")
    exp = t.get("expiry")
    if exp:
        S["expiry"] = time.mktime(time.strptime(exp[:19], "%Y-%m-%dT%H:%M:%S")) - time.timezone


async def token(client: httpx.AsyncClient) -> str:
    if S["access_token"] and time.time() < S["expiry"] - 60:
        return S["access_token"]
    if not S["refresh_token"]:
        return S["access_token"]
    r = await client.post(TOKEN_URL, data={
        "client_id": CLIENT_ID, "client_secret": CLIENT_SECRET,
        "grant_type": "refresh_token", "refresh_token": S["refresh_token"]})   # [B] 实测 body
    r.raise_for_status()
    d = r.json()
    S["access_token"] = d["access_token"]
    S["expiry"] = time.time() + d.get("expires_in", 3600)
    S["refresh_token"] = d.get("refresh_token") or S["refresh_token"]
    return S["access_token"]


def hdr(tok: str, sse: bool = False) -> dict:
    h = {"Authorization": f"Bearer {tok}", "Content-Type": "application/json", "User-Agent": UA}  # [B]
    if sse:
        h["Accept"] = "text/event-stream"
    return h


async def project(client: httpx.AsyncClient, tok: str) -> str:
    """loadCodeAssist：REQUIRED 无 project 字段；实测首轮只发 metadata [A]+[B]"""
    if S["project"]:
        return S["project"]
    r = await client.post(f"{CCPA_BASE}/v1internal:loadCodeAssist",
                          headers=hdr(tok), json={"metadata": {"ideType": "ANTIGRAVITY"}}, timeout=60)
    if r.status_code != 200:
        raise RuntimeError(f"loadCodeAssist {r.status_code}: {r.text[:300]}")
    d = r.json()
    S["project"] = d.get("cloudaicompanionProject") or "default-cli-project"
    return S["project"]


# ───────── OpenAI → CCPA ─────────
def build_request(body: dict, project_id: str) -> dict:
    """信封 [A]: REQUIRED = project(1) / request(3) / model(4)；其余可选"""
    contents, system = [], []
    for m in body.get("messages", []):
        role, c = m.get("role"), m.get("content")
        if isinstance(c, list):                                  # 多模态 block 数组
            c = "".join(p.get("text", "") for p in c if isinstance(p, dict))
        if role == "system":
            system.append(c or "")
        else:
            contents.append({"role": "model" if role == "assistant" else "user",
                             "parts": [{"text": c or ""}]})

    inner = {"contents": contents}                               # [A] Content{role, parts[]}
    if system:
        inner["systemInstruction"] = {"parts": [{"text": "\n".join(system)}]}   # [A] 内层(8)

    gc = {}
    mt = body.get("max_completion_tokens") or body.get("max_tokens")
    if mt: gc["maxOutputTokens"] = mt                            # [A] GenerationConfig(3)
    if body.get("temperature") is not None: gc["temperature"] = body["temperature"]
    if body.get("top_p") is not None: gc["topP"] = body["top_p"]
    if body.get("stop"): gc["stopSequences"] = body["stop"] if isinstance(body["stop"], list) else [body["stop"]]
    if os.environ.get("CCPA_THINKING_BUDGET"):                   # [A] thinkingConfig.thinkingBudget
        gc["thinkingConfig"] = {"thinkingBudget": int(os.environ["CCPA_THINKING_BUDGET"])}
    if gc: inner["generationConfig"] = gc

    tools = [t for t in (body.get("tools") or []) if (t or {}).get("function", {}).get("name")]
    if tools:
        decls = []
        for t in tools:
            fn = t["function"]
            d = {"name": fn["name"], "description": fn.get("description", "")}
            if fn.get("parameters"): d["parameters"] = fn["parameters"]   # [A] Schema；[C] JSONSchema 直传待验
            decls.append(d)
        inner["tools"] = [{"functionDeclarations": decls}]                 # [A] Tool(6)
        inner["toolConfig"] = {"functionCallingConfig": {"mode": "AUTO"}}  # [A] (7)

    env = {"project": project_id, "model": body.get("model", KNOWN_MODELS[0]),
           "request": inner}                                     # 三个 REQUIRED 字段
    env["requestType"] = "chat"                                  # [C] 可选，实测 CLI 会带
    env["requestId"] = str(uuid.uuid4())                         # [C] 可选，建议唯一
    return env


def chunk(model: str, cid: str, **delta) -> bytes:
    return b"data: " + json.dumps({"id": cid, "object": "chat.completion.chunk",
        "created": int(time.time()), "model": model,
        "choices": [{"index": 0, "delta": delta, "finish_reason": None}]}).encode() + b"\n\n"


def final(model: str, cid: str, fr: str, usage: dict | None = None) -> bytes:
    obj = {"id": cid, "object": "chat.completion.chunk", "created": int(time.time()),
           "model": model, "choices": [{"index": 0, "delta": {}, "finish_reason": fr}]}
    if usage: obj["usage"] = usage
    return b"data: " + json.dumps(obj).encode() + b"\n\n"


# ───────── SSE 解析 ─────────
async def stream_upstream(client, payload, model, cid) -> AsyncIterator[bytes]:
    url = f"{CCPA_BASE}/v1internal:streamGenerateContent?alt=sse"        # [B]
    async with client.stream("POST", url, headers=hdr(S["access_token"], sse=True),
                             json=payload, timeout=None) as r:
        if r.status_code != 200:
            detail = (await r.aread()).decode("utf-8", "replace")[:600]
            yield b"data: " + json.dumps({"error": {"message": f"upstream {r.status_code}",
                                                    "type": "upstream_error", "detail": detail}}).encode() + b"\n\n"
            yield b"data: [DONE]\n\n"
            return

        tool_idx = 0
        async for line in r.aiter_lines():
            if not line.startswith("data:"):
                continue
            data = line[5:].strip()
            if data in ("", "[DONE]"):                                   # [A]+[B] EOF 或哨兵
                continue
            try:
                obj = json.loads(data)
            except json.JSONDecodeError:
                continue
            if isinstance(obj, dict) and obj.get("error"):                # [B] in-band error 帧（实测代码含此分支）
                yield b"data: " + json.dumps({"error": obj["error"]}).encode() + b"\n\n"
                continue

            inner = obj.get("response", obj)                              # [A] envelope.response
            for cand in inner.get("candidates", []):
                for part in (cand.get("content") or {}).get("parts", []):
                    if part.get("thought"):                               # [A] Part.thought(10)
                        continue
                    if "text" in part:
                        yield chunk(model, cid, content=part["text"])
                    fc = part.get("functionCall")                         # [A] Part.functionCall(5)
                    if fc:
                        args = fc.get("args")
                        a = json.dumps(args, ensure_ascii=False) if isinstance(args, (dict, list)) else (args or "{}")
                        yield chunk(model, cid, tool_calls=[{
                            "index": tool_idx, "id": fc.get("id") or f"call_{tool_idx}", "type": "function",
                            "function": {"name": fc.get("name", ""), "arguments": a}}])
                        tool_idx += 1
                if cand.get("finishReason"):
                    u = inner.get("usageMetadata") or {}                  # [A]
                    usage = {"prompt_tokens": u.get("promptTokenCount", 0),
                             "completion_tokens": u.get("candidatesTokenCount", 0),
                             "total_tokens": u.get("totalTokenCount", 0)} if u else None
                    yield final(model, cid, "tool_calls" if tool_idx else "stop", usage)
        yield b"data: [DONE]\n\n"


# ───────── 路由 ─────────
@app.get("/v1/models")
async def models():
    return {"object": "list", "data": [{"id": m, "object": "model", "owned_by": "antigravity"}
                                       for m in KNOWN_MODELS]}


@app.post("/v1/chat/completions")
async def chat(req: Request):
    if S.get("error"):
        return JSONResponse(status_code=401, content={"error": {
            "message": S["error"], "type": "configuration_error"}})
    try:
        return await _chat(req)
    except Exception as e:                      # 上游/网络/auth 失败统一转结构化错误
        return JSONResponse(status_code=502, content={"error": {
            "message": f"{type(e).__name__}: {e}", "type": "upstream_error"}})


async def _chat(req: Request):
    body = await req.json()
    model = body.get("model") or KNOWN_MODELS[0]
    cid = f"chatcmpl-{uuid.uuid4().hex[:16]}"
    async with httpx.AsyncClient(http2=False, timeout=None) as client:
        tok = await token(client)
        pid = await project(client, tok)
        payload = build_request(body, pid)
        if body.get("stream"):
            return StreamingResponse(stream_upstream(client, payload, model, cid),
                                     media_type="text/event-stream")

        text, usage = [], {}
        async for c in stream_upstream(client, payload, model, cid):
            if c.startswith(b"data: [DONE]"):
                break
            try:
                o = json.loads(c[6:])
            except Exception:
                continue
            if o.get("error"):
                return JSONResponse(status_code=502, content={"error": o["error"]})
            for ch in o.get("choices", []):
                text.append(((ch.get("delta") or {}).get("content")) or "")
            if o.get("usage"):
                usage = o["usage"]
        return JSONResponse({"id": cid, "object": "chat.completion", "created": int(time.time()),
            "model": model,
            "choices": [{"index": 0, "message": {"role": "assistant", "content": "".join(text)},
                         "finish_reason": "stop"}],
            "usage": usage or {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}})


if __name__ == "__main__":
    load_credentials()
    import uvicorn
    uvicorn.run(app, host="127.0.0.1", port=int(os.environ.get("PORT", "8787")))
