# 将净化后的 Codex / CLI 额度接入 Cursor、Cline、Roo Code 与各类 Agent 指南

直接把未净化的 Codex CLI 转成 API 接入 Cursor 或 Cline，会出现严重的**“双重 Agent 大脑冲突”**（Cursor 发一套编辑器提示词与工具，底层 Codex 又塞入 12,000 tokens 的终端助手提示词与 `apply_patch`/`shell` 工具）。

使用 `codex-pure serve` 启动本地网关后，**底层 Codex 的内置提示词与内置工具被 100% 清零**，同时网关自动开启 **`--tool-mode bridge`（OpenAI 工具调用协议桥接）** 与 **5 秒级 SSE `: keep-alive` 保活心跳**，让上层 Agent 获得完全纯净的原厂级大脑。

---

## 一、第一步：启动 `codex-pure` 本地净化网关

### 场景 A：使用你自己的官方 ChatGPT Plus / Pro / Team 订阅额度（`codex login`）
```bash
# 先确保你已执行过一次官方 codex login（生成 ~/.codex/auth.json）
codex-pure serve \
  --auth-source native-oauth \
  --model gpt-5.6-terra \
  --effort high \
  --port 18080
```

### 场景 B：使用任意第三方中转站的 `Codex分组` 密钥（支持单钥或多钥负载均衡池）
将 1 把或多把 `sk-...` 密钥写入 `keys.txt`（每行一把，10 把密钥即自动获得 10 路并发池与限流自动换钥）：
```bash
codex-pure serve \
  --auth-source relay \
  --keys-file keys.txt \
  --base-url https://你的中转站接口地址/v1 \
  --model gpt-5.6-terra \
  --effort high \
  --port 18080
```

### 场景 C：使用 Claude Code（官方登录或中转 `CC` 分组）
```bash
codex-pure serve \
  --backend claude \
  --keys-file cc_keys.txt \
  --base-url https://你的CC中转地址 \
  --model claude-sonnet-4-6 \
  --port 18080
```

---

## 二、接入 Cline / Roo Code / Continue / OpenCode（本机直连，无需隧道）

这类 VS Code / 本地 Agent 插件由**你的本机直接发起 HTTP 请求**，无需公网隧道：

1. 打开 **Cline** 或 **Roo Code** 设置：
   - **API Provider**：选择 `OpenAI Compatible`
   - **Base URL**：填 `http://127.0.0.1:18080/v1`
   - **API Key**：填任意非空字符（如 `local`；若启动时设了 `--bridge-api-key`，则填该密码）
   - **Model ID**：填你上游支持的模型名（如 `gpt-5.6-terra`、`gpt-6.1-sol` 等）
2. 保存即可直接使用！包括文件读写、终端命令执行等 Agent 工具调用（`tools` / `tool_calls`）均由 `codex-pure` 自动无损桥接。

---

## 三、接入 Cursor IDE（关键架构说明 + 防 100 秒断流方案）

> **为什么 Cursor 不能直接填 `http://127.0.0.1:18080/v1`？**  
> Cursor 的自定义 OpenAI Base URL 请求并不是由你本机的 Cursor 客户端直接发出，而是**先发到 Cursor 云端服务器，再由 Cursor 云端请求你的 Base URL**。因此必须用一个安全 HTTPS 隧道暴露本地端口，并**强制开启 `--bridge-api-key` 鉴权保护你的额度**！

### 1. 带鉴权密码启动 `codex-pure`
```bash
codex-pure serve \
  --keys-file keys.txt \
  --base-url https://你的中转站接口地址/v1 \
  --model gpt-5.6-terra \
  --effort high \
  --port 18080 \
  --bridge-api-key my-strong-secret-key-2026
```

### 2. 一条命令开启免费 Cloudflare 临时 HTTPS 隧道
（安装 `cloudflared`：macOS `brew install cloudflared`，Windows `winget install Cloudflare.cloudflared`）
```bash
cloudflared tunnel --url http://127.0.0.1:18080
```
终端会打印出一个 `https://xxxx-xxxx.trycloudflare.com` 公网 HTTPS 地址。
> **防断流黑科技**：Cloudflare 隧道默认有 **100 秒无响应强制断开（524 Timeout）** 限制。高推理档位（`effort=high/max`）深度思考往往超过 100 秒；`codex-pure` 已专门内置 **即时首包响应 + 每 5 秒自动发送 `: keep-alive` SSE 心跳帧**，即使模型连续思考 15 分钟，Cloudflare 隧道与 Cursor 也**绝不断流**！

### 3. 在 Cursor Settings -> Models 中填入
1. 添加自定义模型名（如 `gpt-5.6-terra`）；
2. **OpenAI API Key**：填入刚才设置的 `my-strong-secret-key-2026`；
3. 打开 **Override OpenAI Base URL**：填入 `https://xxxx-xxxx.trycloudflare.com/v1`（注意末尾带 `/v1`），点击 **Verify** 即可通过！

---

## 四、接入 LangChain / CrewAI / OpenAI 官方 SDK

```python
from openai import OpenAI

client = OpenAI(
    base_url="http://127.0.0.1:18080/v1",
    api_key="local",
    timeout=600.0,
)

# 普通对话、流式输出、Structured Outputs (json_schema) 与 Function Tool Calling 全部原生可用！
resp = client.chat.completions.create(
    model="gpt-5.6-terra",
    messages=[{"role": "user", "content": "Hello from purified Codex!"}],
    stream=True,
)
for chunk in resp:
    if chunk.choices and chunk.choices[0].delta.content:
        print(chunk.choices[0].delta.content, end="", flush=True)
```
