# CLI 绑定大模型渠道的 9 类隐式注入解剖与原生 API 净化方法论

> **适用范围**：官方 Codex CLI（ChatGPT Plus/Pro/Team 订阅额度）、各类中转站 `Codex` 专用分组、官方 Claude Code CLI 与 `CC` 专用分组，以及其他绑定特定编程 Agent CLI 的大模型渠道。

---

## 一、为什么“能调通 CLI”不等于“原生 API 调用水平”？

当前大量大模型渠道（无论是官方包月订阅额度，还是第三方 API 聚合平台的 `Codex` / `CC` 专用分组）在网关层实施了严格的**客户端协议指纹校验**：
- 强制校验特定端点（如 Codex 的 `/v1/responses` SSE 流）与专属请求头（`User-Agent: codex_exec/...`、`x-codex-turn-metadata`、Anthropic CLI 元数据等）；
- 直接用标准 `openai` / `anthropic` SDK 发包会返回 `401/403`，甚至触发平台异常环境风控。

为了绕开限制，许多开发者或研究者直接通过子进程调用 `codex exec` / `claude -p`，或使用未做深度剥离的简易 CLI 转 API 包装器。然而，**编程 Agent CLI 在默认状态下绝不是一个透明的文本补全管道**——它每次发包会在底层静默注入 **8,000～15,000+ tokens** 的重型 Agent 上下文，引发两大严重后果：

1. **接入 Cursor / Cline / Roo Code 等外部 Agent 时发生“双重 Agent 大脑冲突（Double-Agent Brain Collision）”**：
   - 上层 Cursor 已经下发了针对当前编辑器的系统提示词与专属工具集（如 `edit_file`、`read_file`）；
   - 下层未净化的 Codex CLI 又强行注入一套“你是终端命令行助手，请用 `apply_patch` 和 `shell` 修改代码、先用 `update_plan` 写计划”的内置指令与第二套工具 Schema；
   - **结果**：模型同时收到两套互相矛盾的身份设定与工具规范，每轮白烧上万输入 Token，频繁输出错误的补丁格式、拒绝调用上层工具，表现为严重的**“降智”**。
2. **科研实验、经济学博弈与 Benchmark 评测产生系统性偏差**：
   - 内置提示词中的合作规范（Collaboration Mode）、风险规避安全守则、宿主机当前日期/操作系统/目录树（`<environment_context>`），乃至公式中偶然命中 `$share$` 触发的本地技能文件，都会彻底改变模型的先验分布，导致实验失去内部效度与可复现性。

---

## 二、9 类隐式注入全解剖与 Codex CLI 逐层手术方案

通过对 `codex-cli` 二进制（含 `0.149.1` 稳定基线与 `0.160+` 新版）源码结构与本地回环抓包的逐项取证，污染源共有 **7 层**，缺一不可：

### 第 1 层：数千词内置主系统提示词（`base_instructions`）
- **污染机制**：未指定指令文件时，CLI 自动加载编译进二进制的官方编程 Agent 系统提示词。
- **净化方案**：在隔离配置目录的 `config.toml` 中设置 `model_instructions_file = "/绝对路径/instructions.txt"`（注意 Codex **不展开 `~`**，且 Windows 路径必须转为正斜杠 `/` 以免 TOML 反斜杠转义报错）。
- **零词空提示词边界（`U+200B` 技巧）**：CLI 底层对 `model_instructions_file` 执行 Rust `str::trim().is_empty()` 检查，0 字节或纯空格文件会直接报错 `Error: model instructions file is empty`。当需要**无系统提示词（`system=""`）**调用时，切勿填入英文句子（如 `"You are a helpful assistant."`，会在多语种或行为实验中引入语种锚定与语气偏置）；写入单个 **Unicode 零宽空格 `"\u200b"`（`U+200B`，Category `Cf`）** 即可在 Rust 中满足 `'\u{200b}'.is_whitespace() == false`，同时实现 **0 自然语言词汇注入**！

### 第 2 层：4 类附加系统/环境说明块
- **污染机制**：即便覆盖了 `model_instructions_file`，CLI 默认仍会拼接沙盒权限说明、App 说明、协作模式提示词，以及包含宿主机 OS、Shell、工作目录树与系统时间的 `<environment_context>`。
- **净化方案**：在 `config.toml` 顶层显式关闭全部 4 个开关：
  ```toml
  include_permissions_instructions = false
  include_apps_instructions = false
  include_collaboration_mode_instructions = false
  include_environment_context = false
  ```

### 第 3 层：`AGENTS.md` 与项目规则的隐式用户消息注入
- **污染机制**：抓包证实，只要 `CODEX_HOME/AGENTS.md` 或工作目录祖先链存在 `AGENTS.md`，即便配了 `model_instructions_file`，CLI 仍会在发包 `input` 数组的第 0 项偷偷插入一条伪装成用户消息的指令块：
  `{"role": "user", "content": [{"type": "input_text", "text": "# AGENTS.md instructions\n<INSTRUCTIONS>..."}]}`！
  此外，许多第三方配置切换工具（如 CC-Switch）开启“自动审核”生成的 `codex-model-catalog.json` 会在每个模型条目内部硬编码 100KB 的 `base_instructions` 与 `instructions_template`，重新覆盖系统提示词！
- **净化方案**：
  1. `config.toml` 顶层设置 **`project_doc_max_bytes = 0`**（从字节上限层彻底熔断项目文档读取）；
  2. 每次调用前白名单清理隔离 `CODEX_HOME`，严禁加载 `AGENTS.md`、`AGENTS.override.md` 与 `codex-model-catalog.json`；
  3. 子进程工作目录 `-C` 指向系统临时目录下的专属空目录，并加 `--skip-git-repo-check`（及 `--ignore-rules`）。

### 第 4 层：LaTeX / 公式中的 `$skill` 宿主机技能穿透注入（极易漏检！）
- **污染机制**：二进制源码（`ext/skills/src/host_prompt.rs`）取证发现：设置 `[skills] include_instructions = false` **仅关闭技能目录自动列表**，显式提及解析依然生效（*"Host skills are not listed automatically. Explicit skill mentions can still be resolved"*），且搜索根路径通过宿主机 `HOME` / `USERPROFILE` 指向 **`~/.agents/skills`**（不随 `CODEX_HOME` 改变）！
  一旦用户正常提问或数学公式中出现 `market $share$`、`in each $loop$`、`at the $origin$`，若宿主机 `~/.agents/skills/` 下恰有 `share`、`loop`、`origin` 等常见技能，CLI 会在后台静默把 **50KB 的 `SKILL.md` 全文**塞进 `input` 数组发给模型！
- **净化方案**：除设置 `[skills] include_instructions = false` 与 `[features] skill_search = false` 外，**必须在子进程环境变量中将 `HOME`（及 Windows `USERPROFILE`）一并重定向到纯净的隔离目录**，物理切断对宿主机 `~/.agents/skills` 的访问。

### 第 5 层：全套内置工具 Schema（`tools: []`）
- **污染机制**：任何残留开启的内置工具都会在 `/v1/responses` 的 `tools` 数组中注入庞大 JSON Schema，既消耗计费 Token 又诱导模型输出工具调用而非正文。
- **净化方案**：
  ```toml
  web_search = "disabled"

  [features]
  shell_tool = false
  unified_exec = false
  plugins = false
  view_image = false
  image_generation = false
  computer_use = false
  browser_use = false
  multi_agent = false
  skill_search = false
  goals = false

  [tools.experimental_request_user_input]
  enabled = false

  [tools.update_plan]
  enabled = false
  ```

### 第 6 层：跨轮次会话落盘与远端存储
- **净化方案**：命令行强制传 `--ephemeral`（使发包报文中 `"store": false`；新版 `0.160+` 同时在 `config.toml` 加 `disable_response_storage = true`），严禁使用 `resume` / `fork`。多轮上下文完全由客户端在内存侧无状态构建。

### 第 7 层：宿主机 Clap 隐式绑定环境变量与跨进程竞态
- **致命陷阱**：`codex exec` 的 `--ignore-user-config` 参数隐式绑定了宿主机环境变量 **`IGNORE_USER_CONFIG`**！一旦宿主机存在 `IGNORE_USER_CONFIG=1`，CLI 会**完全跳过 `config.toml`**（但仍读取 `auth.json` 正常鉴权发包），导致上万 Token 官方提示词与工具集瞬间在无报错情况下重新裸奔注入！同理，宿主机残留的 `OPENAI_API_KEY` / `OPENAI_BASE_URL` 会覆盖 `auth.json` 引发 `401`。
- **净化方案**：子进程启动前强制清空所有 `OPENAI_*`、`CODEX_*`、`IGNORE_USER_CONFIG`、`IGNORE_RULES`、`OUTPUT_SCHEMA`、`LAST_MESSAGE_FILE` 环境变量；且运行目录按 `(uid, pid, instance_id, lane_id)` 动态隔离，杜绝多进程并发覆写同一 `instructions.txt` 或触发内部 SQLite 锁冲突。

---

### 第 9 层：内置模型目录（`models.json`）的逐模型硬编码元数据（`config.toml` 无法关闭！）
- **污染机制**：Codex CLI 二进制内嵌一份模型目录。当请求的模型名**命中内置条目**（如 `gpt-5.4`、`gpt-5.6-sol`）时，CLI 会应用该条目的逐模型元数据，而这些字段在 `config.toml` 中**没有任何开关**：
  - `apply_patch_tool_type: "freeform"`：即使关掉全部 `[features]`，仍会静默注入一个带 Lark 语法定义的 **`apply_patch` 自定义工具**（抓包实测 `tools_count = 1`）；
  - `model_messages.instructions_template`：第二套内置编程 Agent 人设模板；
  - `tool_mode: "code_mode_only"`、`default_verbosity: "low"`（改写输出长度分布）、websocket 传输与各类 usage 说明开关。
  模型名**不在**内置目录时（如中转站自定义的 `gpt-6.1-sol`）则走回退元数据。同一份配置换个模型名，表现就不一样，这是最隐蔽的一类污染。
- **净化方案**：每路隔离目录写入一份**纯净目录** `pure_catalog.json`，并在 `config.toml` 设置 `model_catalog_json = "/绝对路径/pure_catalog.json"`。目录里只放当前模型名的一个中性条目：`apply_patch_tool_type = null`、`tool_mode = null`、`support_verbosity = false`、`model_messages = null`、`include_*_usage_instructions = false`、`input_modalities = ["text"]`，且 `base_instructions` 与 `instructions.txt` 逐字节一致。抓包验证：内置和自定义模型名下都是 `tools: []`，也没有 `text.verbosity`。

### 第 9 层：账号登录专属的 ChatGPT 连接器（`codex_apps` MCP 服务器）
- **污染机制**：用 ChatGPT 账号登录（`codex login`，`auth_mode = chatgpt`）时，Codex 会自动挂载内置的 `codex_apps` MCP 服务器，把账号里的连接器（GitHub、自动化、站点、视频理解等）和 3 个 MCP 资源工具全部塞进 `tools`。实测：**13 个工具、约 256 KB JSON**，一个两行的请求计费 **41,336** 个输入 token。
  这一层**只在账号登录时出现**。用 API key 或中转站测试，上面 9 层全关之后看起来已经是 `tools: []`，于是很容易以为已经干净了。
- **净化方案**：在 `config.toml` 的 `[features]` 中加 `apps = false`。实测 `0.149.1` 和 `0.154` 均接受该字段（`--strict-config` 下不报错）。加上之后同一请求计费降到 **30** 个输入 token。
- **验证方法**：`codex-pure audit-payload --auth-source native-oauth`。它用你的真实登录态，但把请求指向本机 `127.0.0.1` 的拦截器，所以凭证不出本机，也不消耗额度。

---

## 三、跨 CLI 渠道通用净化范式扩展（Claude Code CLI / 其他 Agent CLI）

同一套“9 层污染归零”思想可直接推广至其他绑定 CLI 的渠道：

### 1. Claude Code CLI（官方订阅或中转 `CC` 分组）净化配方
Claude Code 默认会注入 ~14,000 tokens 的工程规范、自动扫描 `CLAUDE.md`、加载用户全局 `~/.claude/settings.json` 与 MCP 工具以及自动记忆。将其还原为纯净原生 API 的最小命令组合为（已集成于 `codex-pure --backend claude`）：

```bash
claude -p \
  --output-format json \
  --model claude-sonnet-4-6 \
  --system-prompt "<你的精确 system 提示词，空则用 \u200b>" \
  --tools "" \
  --no-session-persistence \
  --setting-sources "" \
  --strict-mcp-config \
  --mcp-config '{"mcpServers":{}}'
```
- `--tools ""`：清空全部内置 Bash / Edit / Read / Grep 工具 Schema；
- `--setting-sources ""`：禁止加载 user / project / local 设置与 `CLAUDE.md`；
- `--strict-mcp-config --mcp-config '{"mcpServers":{}}'`：清零全部外部 MCP 工具；
- `--no-session-persistence` + 空临时工作目录 + `CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC=1`：确保单次无状态零残留。

### 2. CodeBuddy / 同类衍生 CLI 渠道净化配方
- 环境变量设置 `CODEBUDDY_DISABLE_AUTO_MEMORY=1`；
- 运行于独立空子目录，传 `--no-session-persistence --tools "" --max-turns 1 --output-format text`。

---

## 四、数学级自证：为什么必须内置本地回环抓包审计（`audit-payload`）

由于 CLI 工具版本迭代可能随时新增默认开启的 `feature` 开关，**任何仅凭经验编写的配置文件都不应盲信**。`codex-pure audit-payload` 提供了标准的自动化验证范式：
1. 在本机 `127.0.0.1:<随机端口>` 启动一个微型 HTTP 拦截器，将 CLI 的 `base_url` 临时指向该回环端口；
2. 主动投毒测试环境：在父目录和 `CODEX_HOME` 植入毒化 `AGENTS.md`，在环境变量植入 `IGNORE_USER_CONFIG=1`，在用户消息植入 `market $share$ in $loop$`；
3. 捕获 CLI 真实发出的 `/v1/responses` JSON 请求体，逐项断言：
   - `body["instructions"] == sentinel_sys`（1 个字符不多，1 个字符不少）
   - `body["tools"] == []`
   - `body["store"] is False`
   - `len(body["input"]) == 1` 且无 `<skill>`、无 `AGENTS.md`、无 `<environment_context>`。

只有 `16/16` 断言全绿通过，才证明当前机器上的二进制真正达到了 **100% 原生 API 级调用纯度**。
