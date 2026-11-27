# Antigravity 2API · 最小运行包

4 个文件即可运行；`接口手册.md` 与 `2API-实现指南.md` 只在改字段映射时需要查。

## 1. 装依赖
```bash
pip install -r requirements.txt
```

## 2. 拿到登录态（一次）
```bash
agy          # 交互登录；成功后写 ~/.gemini/antigravity-cli/antigravity-oauth-token
```

## 3. 先自测（零依赖，会告诉你上游是否放行）
```bash
python3 probe.py --model gemini-4-hydrogen-high --prompt "say hi"
# 产物：/tmp/probe-loadCodeAssist.json  /tmp/probe-models.json  /tmp/probe-stream.txt
```
`probe.py` 第 2 步输出的 models key 就是**合法 model id 集合**，把它填进
`openai_to_ccpa.py` 的 `KNOWN_MODELS`。

## 4. 起服务
```bash
python3 openai_to_ccpa.py            # 监听 127.0.0.1:8787
# 任意 OpenAI 客户端：
#   base_url = http://127.0.0.1:8787/v1
#   api_key  = 任意非空值
```

## 5. 环境变量（按需）
| 变量 | 作用 |
|---|---|
| `CLOUD_CODE_URL` | 覆盖后端（默认 daily-cloudcode-pa） |
| `CCPA_ACCESS_TOKEN` / `CCPA_REFRESH_TOKEN` | 不走 token 文件，直接用环境变量 |
| `CCPA_UA` | 覆盖 User-Agent（默认已用实测值） |
| `CCPA_THINKING_BUDGET` | 给 generationConfig.thinkingConfig.thinkingBudget 填值 |
| `PORT` | 服务端口，默认 8787 |

## 6. 上线前必须校准的项
见 `2API-实现指南.md` §10（7 项，多数由 `probe.py` 一次关闭）。
