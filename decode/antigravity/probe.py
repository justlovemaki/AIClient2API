#!/usr/bin/env python3
"""零依赖连通性自测：验证"直连 cloudcode-pa 做 2api"这条路在真实账号下是否成立。

用法:
  python3 probe.py                     # 读 ~/.gemini/antigravity-cli/antigravity-oauth-token
  python3 probe.py --model gemini-4-hydrogen-high --prompt "hi"

输出: 每一步的 HTTP 状态码 / 上游报错原文 / SSE 前 3 帧 —— 这些正是 roadmap 里 P0 缺的样本。
"""
import argparse, json, os, sys, urllib.request, urllib.error, ssl

BASE = os.environ.get("CLOUD_CODE_URL", "https://daily-cloudcode-pa.googleapis.com")
UA = os.environ.get("CCPA_UA",
    "antigravity/cli/1.5.18 (aidev_client; os_type=linux; arch=amd64; cl=1030252320; auth_method=consumer)")
TOKEN_FILE = os.path.expanduser("~/.gemini/antigravity-cli/antigravity-oauth-token")


def load_token():
    if os.environ.get("CCPA_ACCESS_TOKEN"):
        return os.environ["CCPA_ACCESS_TOKEN"]
    try:
        blob = json.load(open(TOKEN_FILE))
        return blob.get("token", {}).get("access_token")
    except FileNotFoundError:
        sys.exit(f"找不到 {TOKEN_FILE}；先登录 agy，或设置 CCPA_ACCESS_TOKEN")


def call(path, body, tok, stream=False, dump=None):
    url = BASE + path
    data = json.dumps(body).encode()
    req = urllib.request.Request(url, data=data, method="POST")
    req.add_header("Authorization", f"Bearer {tok}")
    req.add_header("Content-Type", "application/json")
    req.add_header("User-Agent", UA)
    if stream:
        req.add_header("Accept", "text/event-stream")
    try:
        r = urllib.request.urlopen(req, timeout=90)
    except urllib.error.HTTPError as e:
        raw = e.read().decode("utf-8", "replace")
        print(f"  ✗ {path} → HTTP {e.code}\n    {raw[:600]}")
        return None, e.code, raw
    ct = r.headers.get("Content-Type", "")
    print(f"  ✓ {path} → HTTP {r.status}  content-type={ct}")
    if not stream:
        raw = r.read().decode("utf-8", "replace")
        if dump:
            open(dump, "w").write(raw)
        return raw, 200, ct
    frames, buf = [], b""
    for line in r:
        buf += line
        if buf.endswith(b"\n\n") or buf.endswith(b"\r\n\r\n"):
            frames.append(buf.decode("utf-8", "replace"))
            buf = b""
            if len(frames) >= 3:
                break
    for i, f in enumerate(frames, 1):
        print(f"  frame{i}: {f[:400].rstrip()}")
    return frames, 200, ct


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--model", default="gemini-4-hydrogen-high")
    ap.add_argument("--prompt", default="say hi")
    ap.add_argument("--project")
    a = ap.parse_args()
    tok = load_token()
    print(f"base={BASE}\nmodel={a.model}")

    print("\n[1] loadCodeAssist")
    raw, code, ct = call("/v1internal:loadCodeAssist",
                         {"metadata": {"ideType": "ANTIGRAVITY"}}, tok, dump="/tmp/probe-loadCodeAssist.json")
    project = a.project
    if raw:
        d = json.loads(raw)
        project = project or d.get("cloudaicompanionProject")
        print(f"  currentTier={d.get('currentTier', {}).get('id')}  project={project}  "
              f"allowedTiers={[t.get('id') for t in d.get('allowedTiers', [])][:5]}")
        print(f"  ineligible={[t.get('reasonCode') for t in d.get('ineligibleTiers', [])]}")

    print("\n[2] fetchAvailableModels  ← P0-1 的权威样本")
    raw, _, _ = call("/v1internal:fetchAvailableModels", {"project": project or "default-cli-project"},
                     tok, dump="/tmp/probe-models.json")
    if raw:
        try:
            models = json.loads(raw).get("models", {})
            print(f"  models={len(models)}  keys示例={list(models)[:6]}")
        except Exception as e:
            print("  解析失败:", e)

    print("\n[3] streamGenerateContent?alt=sse  ← P0-3 的原始帧")
    body = {"project": project or "default-cli-project", "model": a.model, "requestType": "chat",
            "request": {"contents": [{"role": "user", "parts": [{"text": a.prompt}]}]}}
    call("/v1internal:streamGenerateContent?alt=sse", body, tok, stream=True, dump="/tmp/probe-stream.txt")

    print("\n完成。把 /tmp/probe-*.json / probe-stream.txt 回填到 roadmap 的 P0-1/P0-3 即可定稿。")


if __name__ == "__main__":
    main()
