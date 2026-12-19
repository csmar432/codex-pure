# codex-pure（中文文档）

<p align="center">
  <b>将官方 Codex 订阅、各类中转 <code>Codex / CC</code> 专用分组彻底净化为 100% 零污染的原生 OpenAI API</b><br/>
  <i>一键剥离 12,000+ tokens 隐藏内置提示词、工具集与 <code>$skill</code> 穿透泄漏 —— 无损接入 Cursor、Cline、Roo Code、各类 Agent 与科研评测。</i>
</p>

<p align="center">
  <a href="./README.md"><b>English</b></a> •
  <a href="./README_ZH.md"><b>简体中文</b></a> •
  <a href="./docs/METHODOLOGY_ZH.md"><b>8 层净化技术白皮书</b></a> •
  <a href="./docs/CURSOR_AND_AGENTS_ZH.md"><b>Cursor 与 Agent 接入指南</b></a>
</p>

---

## 一、痛点：为什么原生 Codex 或中转 `Codex / CC` 分组直接用会严重污染与“降智”？

无论是 **OpenAI 官方 Codex CLI**（ChatGPT Plus / Pro / Team 订阅登录），还是市面上绝大多数第三方中转站的 **`Codex分组` / `CC分组`**，都在网关层强制绑定了 CLI 客户端指纹（校验 `/v1/responses` SSE 协议与专属元数据头，禁止第三方 SDK 直连）。

很多人直接用子进程包一层 `codex exec` 或使用市面上的简易 CLI 转 API 工具，却忽略了一个致命事实：**默认状态下的 Codex CLI 是一个重型终端编程 Agent，绝不是干净的原生 API！** 每次请求它都会在后台静默塞入 **8,000～15,000+ tokens** 的隐藏内容：

| 实测维度（本地回环抓包 + 上游消费账单核验） | 未净化的 `codex exec` / 普通 CLI 转 API 工具 | `codex-pure`（8 层物理剥离与隔离） |
| :--- | :--- | :--- |
| **单次真实计费输入 Token**（12 字 system + `{"ping":1}`） | **`~10,500 – 15,200 tokens`**（巨额隐形损耗） | **`30 tokens`**（100% 纯净原始负载） |
| **内置编程助手主系统提示词**（~6,000 词） | 强行注入（要求使用 `apply_patch`、`shell`、写计划） | **`0 字节`**（逐字节等于你的 `system`，无系统词时用零宽字符 `\u200b`） |
| **内置工具集 Schema**（`shell`、`update_plan` 等） | 注入 10+ 个重型工具 JSON Schema | **`tools: []`**（发包报文严格为空数组） |
| **宿主机环境目录树 `<environment_context>`** | 泄露本机操作系统、当前路径、Shell 与目录结构 | **`0 字节`** |
| **`AGENTS.md` 与 `codex-model-catalog.json`** | 在 `input[0]` 偷偷插入隐藏指令，或覆盖 100KB 官方提示词 | **`0 字节`**（`project_doc_max_bytes = 0` 硬熔断） |
| **数学/LaTeX 公式 `$skill$` 穿透泄漏** | 文本含 `$share$`、`$loop$` 时静默注入宿主机 **50KB** 技能文件！ | **`0 字节`**（子进程独立隔离 `HOME` / `USERPROFILE`） |
| **内置模型目录（`gpt-5.4`、`gpt-5.6-*` 等）** | 注入 `apply_patch` 语法工具、第二套人设与 `verbosity: low`（`config.toml` 无开关可关） | **每路 `model_catalog_json` 纯净目录覆盖归零** |
| **宿主机 `IGNORE_USER_CONFIG=1` 环境变量陷阱** | 静默跳过整个 `config.toml`，上万 Token 官方提示词重新裸奔！ | **全量环境变量清洗 + 回环抓包验证** |
| **接入 Cursor / Cline / Roo Code 表现** | **双重 Agent 大脑冲突**（两套矛盾提示词与工具打架，严重降智） | **100% 原厂纯净大脑** + 标准 OpenAI `tool_calls` 无损桥接 |

---

## 二、核心特性

1. **全渠道通吃（不绑定任何特定中转商）**：
   - **官方原生 Codex OAuth（`--auth-source native-oauth`）**：直接复用 `codex login` 生成的 `~/.codex/auth.json`（ChatGPT Plus/Pro/Team 额度），自动回写刷新后的 OAuth 令牌；
   - **任意第三方 `Codex` 中转渠道（`--auth-source relay`）**：支持任意兼容 `/v1/responses` 的中转站，支持 `keys.txt` **1～N 把多密钥并发池**、单钥 `429/403` 自动冷却换钥与主备线路自动故障转移；
   - **Claude Code CLI 净化后端（`--backend claude`）**：内置对官方 Claude Code 及中转 `CC` 分组的同等零污染剥离支持。
2. **专为 Cursor / Cline / Roo Code / Agent 打造的工具桥接与防断流网关**：
   - **`--tool-mode bridge`（默认开启）**：彻底清空底层 CLI 自带工具的同时，将上层 Cursor / Cline / LangChain 下发的 OpenAI `tools` 与 `tool_calls` 完美双向桥接；
   - **5 秒级 SSE `: keep-alive` 保活心跳**：彻底攻克高推理档位（`effort=high/max`）深度思考超过 100 秒时被 Cloudflare Tunnel / 反代网关 `524` 掐断连接的顽疾。
3. **专为学术实验与严谨 Benchmark 打造的 `strict-raw` 模式与 16 项抓包自证**：
   - 内置 `codex-pure audit-payload`：在本机 `127.0.0.1` 启动回环抓包器并主动投毒测试，**用 16 项数学断言直接证明发往上游的 JSON 报文 0 污染**；
   - 内置 `codex-pure batch`：支持大规模 JSONL 并发批跑、单条异常隔离不丢在途数据、原子 `fsync` 断点续跑。
4. **零第三方依赖，跨平台开箱即用**：
   - 100% Python 3.9+ 标准库实现（无需 `pip` 装任何外部包，甚至无需安装 Node.js / `npm`——`codex-pure install` 可直接用 Python 标准库拉取并做 SHA-256 校验安装锁定的 `codex-cli 0.149.1`）。

---

## 三、60 秒快速上手

```bash
git clone https://github.com/csmar432/codex-pure.git
cd codex-pure
pip install -e .   # 可选：注册全局 `codex-pure` 命令（也可直接运行 `python3 -m codex_pure`）

# 1. 自动下载并 SHA-256 校验安装离线基线版 codex-cli 0.149.1（若本机已装 codex 可跳过）
codex-pure install

# 2. 本机回环抓包自检（亲眼验证 16 项零系统提示词 / 零工具 / 零 $skill 泄漏断言全为 true！）
codex-pure audit-payload
```

### 启动本地 OpenAI 兼容网关（接入 Cursor / Cline / Roo Code / SDK）

- **用官方 ChatGPT 订阅额度（`codex login`）**：
  ```bash
  codex-pure serve --auth-source native-oauth --model gpt-5.4 --effort high --port 18080
  ```
- **用任意中转站 `Codex` 分组密钥（单把或多把写入 `keys.txt`）**：
  ```bash
  codex-pure serve \
    --auth-source relay \
    --keys-file keys.txt \
    --base-url https://你的中转站地址/v1 \
    --model gpt-5.4 \
    --effort high \
    --port 18080
  ```
  > 详细接入 Cursor（含 `cloudflared` 隧道 + `--bridge-api-key` 鉴权配置）、Cline、Roo Code 的分步图文级命令见 👉 **[Cursor 与 Agent 保姆级接入指南](./docs/CURSOR_AND_AGENTS_ZH.md)**。

### 在 Python 代码中作为纯净原生库直接调用

```python
from codex_pure import CodexPureClient

client = CodexPureClient(
    keys_file="keys.txt",                      # 或传 auth_source="native-oauth" 使用官方登录态
    base_url="https://你的中转站地址/v1",
    model="gpt-5.4",
    reasoning_effort="high",
)

# 1. 带自定义 system 的纯净调用（逐字节原样发送，返回真实计费 Token 明细）
res = client.ask_full(user="17 * 23 = ?", system="只输出最终整数，不要任何解释。")
print(res.text, res.usage)

# 2. 真正零自然语言词汇污染的“无系统提示词”调用（底层采用零宽字符 \u200b 绕过 CLI 非空限制，零语种偏置）
ans = client.ask("用一句话解释纳什均衡。")

# 3. 多密钥池满速并发批处理
results = client.map_parallel(
    [{"user": f"计算 {i} 的平方", "system": "只输出数字"} for i in range(20)],
    max_workers=10,
)
```

---

## 四、深度技术文档

- 📘 **[CLI 渠道 8 大隐式污染源解剖与原生 API 净化白皮书（中文）](./docs/METHODOLOGY_ZH.md)**（涵盖 Codex CLI `0.149.1` / `0.160+`、Claude Code CLI 等通用配置模板，可直接照方抓药改造你自己的项目）
- 🛠️ **[将净化后的 Codex / CLI 额度接入 Cursor、Cline、Roo Code 指南](./docs/CURSOR_AND_AGENTS_ZH.md)**
- 📗 **[8-Layer CLI Purification Specification (English)](./docs/METHODOLOGY.md)**

---

## 五、开源协议

本项目基于 [MIT License](./LICENSE) 开源，欢迎提 Issue、PR 或分享给深受 CLI 渠道提示词污染困扰的开发者与科研同行！
