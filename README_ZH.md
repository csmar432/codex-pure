# codex-pure：把你 Codex 账号里的额度，干净地接进 Cursor / Cline / 任何 OpenAI 兼容工具

[English](./README.md) · [原理白皮书](./docs/METHODOLOGY_ZH.md) · [Cursor / Agent 接入细节](./docs/CURSOR_AND_AGENTS_ZH.md)

这是一个**教程 + 一个零依赖的小工具**。解决一个很多人遇到但没意识到的问题：

> 你有 ChatGPT Plus / Pro / Team 订阅，Codex CLI 里有额度。你想把这份额度拿到 Cursor、Cline、Roo Code、LangChain 里用。
> 网上的做法基本是“用子进程包一层 `codex exec`，转成 OpenAI 接口”。**这样做能用，但每次请求都会被 Codex 偷偷塞进几万 token 的东西。**

## 一、到底塞了什么？（实测）

同一个两行提示词（`system` 一句话，`user` 是 `{"ping":1}`），用自己的 Codex 账号登录态调用：

| | 直接包一层 `codex exec` | 用 codex-pure |
| :--- | ---: | ---: |
| 上游实际计费的输入 token | **41,336** | **30** |
| 请求里附带的工具 | 13 个（ChatGPT 连接器 / MCP），约 256 KB | 0 个 |
| 系统提示词 | Codex 内置的编程 Agent 人设 | 你自己写的，一字不差 |

多出来的东西主要有：
1. **ChatGPT 连接器（`codex_apps`）**：用账号登录时，Codex 会自动挂上 GitHub、自动化、站点等连接器工具。**只有账号登录才会出现**，用 API key 或中转站测试时看不到，所以很容易漏掉。
2. **内置编程 Agent 提示词和工具**：`apply_patch`、`shell`、`update_plan`、“你是 Codex，一个编程 Agent……”。
3. **本机环境信息**：操作系统、当前目录、目录树、`AGENTS.md`，甚至你提示词里出现 `$share$` 这类字样时，会把本机 `~/.agents/skills` 里的同名技能文件整个塞进去。

后果：
- **接 Cursor 时**：Cursor 自己有一套提示词和工具，底下的 Codex 又加一套，两套互相冲突。模型会输出 Cursor 不认识的补丁格式，不调用 Cursor 的工具，表现像“降智”。
- **额度**：每次请求白白多烧几万 token，你的 Codex 用量上限会被更快用完。

codex-pure 把这些全部关掉（共 9 类，见[白皮书](./docs/METHODOLOGY_ZH.md)），并且自带一个**本机抓包自检**，你可以自己验证发出去的请求是干净的，不用信我。

---

## 二、5 分钟上手：自己的 Codex 账号 → Cursor / Cline

### 准备
- Python 3.9 或更新（只用标准库，不用装任何 pip 包）
- 官方 Codex CLI，并且已经登录过：
  ```bash
  npm i -g @openai/codex   # 已经装过可以跳过
  codex login              # 用你的 ChatGPT 账号登录，会生成 ~/.codex/auth.json
  ```

### 第 1 步：下载
```bash
git clone https://github.com/csmar432/codex-pure.git
cd codex-pure
pip install -e .          # 可选，装完可以直接用 codex-pure 命令；不装就用 python3 -m codex_pure
```

### 第 2 步：用你自己的账号做一次抓包自检（推荐）
```bash
codex-pure audit-payload --auth-source native-oauth
```
它会在本机 `127.0.0.1` 起一个假服务器，把 Codex 的请求截下来检查 16 项（工具是否为空、系统提示词是否一字不差、有没有 `AGENTS.md` / 技能 / 环境信息泄漏等）。**你的登录凭证只会发到本机这个假服务器，不会发到任何外部地址，这一步也不消耗额度。** 全部是 `true` 就说明当前机器上的 Codex 版本可以被净化干净。

### 第 3 步：启动本地服务
```bash
codex-pure serve --auth-source native-oauth --model gpt-5.6-terra --effort high
```
默认监听 `http://127.0.0.1:18080/v1`。模型名填你账号在 Codex 里能用的那些（在 `codex` 里输入 `/model` 可以看到）。

### 第 4 步：接到工具里

**Cline / Roo Code / Continue / OpenCode 等（请求从你本机发出）**
- Provider：`OpenAI Compatible`
- Base URL：`http://127.0.0.1:18080/v1`
- API Key：随便填，例如 `local`
- Model：`gpt-5.6-terra`（或你在第 3 步用的模型名）

**Cursor（请求从 Cursor 的服务器发出，要多两步）**

Cursor 的自定义 Base URL 是由 Cursor 云端去请求的，它访问不到你电脑上的 `127.0.0.1`。所以需要开一个隧道，并且**一定要加访问密码**，否则任何人拿到隧道地址都能用你的额度：

```bash
# 终端 1：带密码启动
codex-pure serve --auth-source native-oauth --model gpt-5.6-terra --effort high --bridge-api-key 换成你自己的长随机密码

# 终端 2：开一个免费的临时 HTTPS 隧道（需先安装 cloudflared）
cloudflared tunnel --url http://127.0.0.1:18080
```
然后在 Cursor → Settings → Models：
- 打开 **Override OpenAI Base URL**，填 `https://隧道给你的地址.trycloudflare.com/v1`
- **OpenAI API Key** 填上面那个密码
- 添加模型名 `gpt-5.6-terra`

推理时间长也不会断：codex-pure 每 5 秒发一个心跳，避开 Cloudflare 的 100 秒超时。

---

## 三、其他用法（简要）

**用中转站的 Codex 分组 key（不是自己账号）**：把 key 写进 `keys.txt`（每行一个，可以放多个，会自动并发和轮换）：
```bash
codex-pure serve --keys-file keys.txt --base-url https://你的中转地址/v1 --model 中转支持的模型名
```

**Claude Code（官方登录或中转 CC 分组）**：加 `--backend claude`，原理相同。

**在 Python 里直接调用**（适合跑实验、批量任务）：
```python
from codex_pure import CodexPureClient

client = CodexPureClient(auth_source="native-oauth", model="gpt-5.6-terra", reasoning_effort="high")
res = client.ask_full(user="17 * 23 = ?", system="只输出数字。")
print(res.text, res.usage)   # usage 是上游真实计费的 token 数
```

**批量跑 JSONL**：`codex-pure batch --input tasks.jsonl --output results.jsonl`（单条失败不影响其他，中断后重跑会自动续上）。

---

## 四、常见问题

**会不会把我的登录凭证/密钥传出去？**
不会。凭证只在你本机使用：每次调用时把 `~/.codex/auth.json` 复制到一个临时隔离目录给 Codex 用，用完删除。Codex 自动刷新了 token 的话，会写回你原来的 `~/.codex/auth.json`（写之前会检查是合法 JSON）。仓库里也不包含任何密钥，`keys.txt`、`auth.json` 都在 `.gitignore` 里。

**为什么默认只开 1 路并发？**
账号登录用的 refresh token 可能是一次性的。多路同时刷新 token 有可能互相顶掉，导致需要重新 `codex login`。如果你确定要更高并发，可以加 `--oauth-lanes 2`，风险自负。中转站 key 模式没有这个问题，key 有几个就开几路。

**支持哪些 Codex 版本？**
实测过 `0.149.1` 和 `0.154`。新版本可能会新增默认开启的功能，所以**升级 Codex 之后请重新跑一次第 2 步的自检**。如果某项变成 `false`，说明新版本加了新的注入，欢迎提 issue。
`codex-pure install` 可以下载并校验一个固定的 `0.149.1`（不需要 Node/npm），适合想锁版本的人。

**`temperature`、`max_tokens` 这些参数有用吗？**
没有。Codex 走的推理接口不支持这些参数，codex-pure 会忽略它们，并在响应头 `X-Codex-Pure-Ignored-Params` 里告诉你忽略了哪些。也不支持图片输入和 `logprobs`（会直接报 400，不会悄悄丢掉）。

**这样用合规吗？**
用量会计入你的 Codex 额度和速率限制，和你直接用 Codex CLI 一样。具体能否用于第三方工具，请以你的订阅条款为准。这个项目只负责把请求弄干净，不绕过任何限制。

---

## 五、原理

想自己动手改，或者想把同样的方法用到别的 CLI 渠道上，看这两篇：
- [9 类隐式注入逐层解剖与关闭方法（中文）](./docs/METHODOLOGY_ZH.md)
- [Cursor / Cline / Agent 接入细节（中文）](./docs/CURSOR_AND_AGENTS_ZH.md)

MIT License。
