# codex-pure

<p align="center">
  <b>Purify Codex CLI & CLI-Bound LLM Channels into a 100% Zero-Pollution Native OpenAI API</b><br/>
  <i>Eliminate 12,000+ tokens of hidden agent prompts, tool schemas & <code>$skill</code> leaks — for Cursor, Cline, Roo Code, SDKs, and Scientific Benchmarks.</i>
</p>

<p align="center">
  <a href="./README.md"><b>English</b></a> •
  <a href="./README_ZH.md"><b>简体中文</b></a> •
  <a href="./docs/METHODOLOGY.md"><b>8-Layer Purification Whitepaper</b></a> •
  <a href="./docs/CURSOR_AND_AGENTS_ZH.md"><b>Cursor & Agent Guide (中文)</b></a>
</p>

<p align="center">
  <img src="https://img.shields.io/badge/python-3.9%2B-blue" alt="Python 3.9+"/>
  <img src="https://img.shields.io/badge/dependencies-zero%20(stdlib%20only)-brightgreen" alt="Zero Dependencies"/>
  <img src="https://img.shields.io/badge/wire%20audit-16%2F16%20invariants%20verified-success" alt="16/16 Wire Invariants"/>
  <img src="https://img.shields.io/badge/license-MIT-lightgrey" alt="MIT License"/>
</p>

---

## Why `codex-pure` Exists

Official **OpenAI Codex CLI** subscriptions (ChatGPT Plus / Pro / Team OAuth) and specialized **CLI-locked API relays** (`Codex` group, `Claude Code / CC` group) enforce strict client protocol fingerprinting (`/v1/responses` SSE streams, `codex_exec` metadata headers). Standard OpenAI SDKs cannot call them directly without triggering `401/403` rejections.

People work around this by wrapping `codex exec` (or `claude -p`). **There is a massive hidden problem**: out of the box, Codex CLI is a heavy terminal coding agent—**not** a raw LLM API. Every single call silently injects **8,000 to 15,000+ tokens** of hidden instructions and tool schemas:

| Metric (Measured on Wire & Billing Logs) | Unpurified `codex exec` / Standard CLI Proxies | `codex-pure` (8-Layer Surgical Isolation) |
| :--- | :--- | :--- |
| **Billed Input Tokens** (`{"ping":1}` + 12-word system) | **`~10,500 – 15,200 tokens`** | **`30 tokens`** *(100% pure payload)* |
| **Built-in Agent System Prompt** (~6,000 words) | Injected (`apply_patch`, `shell`, coding persona) | **`0 bytes`** (exact `system` or zero-word `\u200b`) |
| **Built-in Agent Tools** (`shell`, `update_plan`, etc.) | 10+ heavy tool JSON schemas injected | **`tools: []`** (strictly empty on wire) |
| **Host Environment & `<environment_context>`** | Leaks host OS, CWD, shell & directory tree | **`0 bytes`** |
| **Ancestor `AGENTS.md` & `.rules` Scan** | Prepends hidden `input[0]` user message | **`0 bytes`** (`project_doc_max_bytes = 0`) |
| **LaTeX / Math `$skill$` Leak (`$share$`, `$loop$`)** | Silently injects **50 KB** from `~/.agents/skills`! | **`0 bytes`** (isolated child `HOME` / `USERPROFILE`) |
| **Built-in Model Catalog (`gpt-5.4`, `gpt-5.6-*`)** | Injects `apply_patch` Lark tool + 2nd persona + `verbosity: low` (no config switch!) | **Neutralized** via per-lane `model_catalog_json` |
| **Host `IGNORE_USER_CONFIG=1` Trap** | Silently skips `config.toml` & re-injects all 12k tokens! | **Scrubbed & mathematically verified** |
| **Cursor / Cline / Roo Code Behavior** | **Double-Agent Brain Collision** (2 conflicting prompts & toolsets) | **100% Clean Native Brain** + OpenAI `tool_calls` Bridge |

---

## Architecture

```mermaid
flowchart LR
    subgraph Clients["Downstream Clients & Research"]
        A["Cursor / Cline / Roo Code / OpenCode"]
        B["OpenAI Python & JS SDK / LangChain"]
        C["Python Library (CodexPureClient)"]
        D["Crash-Resilient JSONL Benchmark Runner"]
    end

    subgraph Engine["codex-pure (Zero External Dependencies)"]
        E["OpenAI HTTP Bridge (/v1/chat/completions & /v1/responses)\n• Agent Tool-Calling Bridge (tools <-> tool_calls)\n• 5s SSE Keep-Alive Heartbeats (Cloudflare 100s Proof)"]
        F["8-Layer Surgical Isolation Pool (1..N Lanes)\n• Per-(UID, PID, Instance, Lane) Isolated Runtime\n• Cross-Process OS Key Locks + 429/403 Cooldown Rotation\n• 16-Point Local Loopback Wire Auditor (audit-payload)"]
    end

    subgraph Upstreams["Supported CLI-Bound Upstreams"]
        G["Official Codex OAuth (codex login)"]
        H["Any Third-Party Codex Relay (1..N Keys)"]
        I["Official OpenAI Key / Claude Code CLI (CC Relays)"]
    end

    A & B --> E --> F
    C & D --> F
    F --> G & H & I
```

---

## 60-Second Quickstart

**Requirements**: Python **3.9+** only (**zero** `pip` dependencies; **zero** Node.js / `npm` required!).

```bash
git clone https://github.com/csmar432/codex-pure.git
cd codex-pure
pip install -e .   # Optional: registers the `codex-pure` command (or run `python3 -m codex_pure`)
```

### Step 1: Install Locked Baseline CLI & Mathematically Verify Zero Pollution

```bash
# Auto-downloads & SHA-256 verifies codex-cli 0.149.1 using pure Python stdlib (skip if codex is already installed)
codex-pure install

# Spins up a local 127.0.0.1 wire interceptor, plants poison AGENTS.md / IGNORE_USER_CONFIG / $share$ triggers,
# and asserts all 16 zero-pollution invariants on the actual outbound /v1/responses HTTP JSON!
codex-pure audit-payload
```

### Step 2: Connect Your Upstream Channel

#### Option A — Official ChatGPT Plus / Pro / Team Subscription (`codex login`)
```bash
# Uses your existing ~/.codex/auth.json OAuth session — stripped of all 12k Codex agent tokens!
codex-pure serve --auth-source native-oauth --model gpt-5.4 --effort high --port 18080
```

#### Option B — Any Third-Party `Codex` Relay (Single Key or Multi-Key Pool)
Put 1 to $N$ keys in `keys.txt` (one `sk-...` per line; $N$ keys = $N$ isolated concurrent lanes + automatic rate-limit rotation):
```bash
codex-pure serve \
  --auth-source relay \
  --keys-file keys.txt \
  --base-url https://your-relay-endpoint.example/v1 \
  --model gpt-5.4 \
  --effort high \
  --port 18080
```

#### Option C — Claude Code CLI (`CC` Relays or Native Subscription)
```bash
codex-pure serve --backend claude --keys-file cc_keys.txt --base-url https://your-cc-relay.example --model claude-sonnet-4-6 --port 18080
```

---

## Using with Cursor, Cline, Roo Code & OpenAI SDK

### 1. Cline / Roo Code / Continue / OpenCode (Direct Localhost)
- **Provider**: `OpenAI Compatible`
- **Base URL**: `http://127.0.0.1:18080/v1`
- **API Key**: `local` (or your `--bridge-api-key`)
- **Model**: `gpt-5.4` (or any model supported by your channel)

### 2. Cursor IDE (Cloud-Routed Base URL + 100s Timeout Protection)
Because Cursor routes custom Base URL requests through Cursor's cloud servers, expose port `18080` via an authenticated HTTPS tunnel:
```bash
# Terminal 1: Start bridge with mandatory Bearer authentication
codex-pure serve --keys-file keys.txt --base-url https://your-relay.example/v1 --port 18080 --bridge-api-key my-secret-token

# Terminal 2: Start free Cloudflare HTTPS tunnel
cloudflared tunnel --url http://127.0.0.1:18080
```
Paste `https://<random>.trycloudflare.com/v1` into Cursor's **Override OpenAI Base URL** and `my-secret-token` into **OpenAI API Key**.  
*(Built-in 5-second SSE `: keep-alive` heartbeats prevent Cloudflare's 100-second idle timeout even during 10-minute `effort=max` reasoning!)*

### 3. Pure Python Native Library (For Benchmarks, Evals & Data Pipelines)

```python
from codex_pure import CodexPureClient

client = CodexPureClient(
    keys_file="keys.txt",
    base_url="https://your-relay.example/v1",
    model="gpt-5.4",
    reasoning_effort="high",
)

# 1. Byte-exact single-turn call (0 wrapper tags, preserves leading/trailing whitespace)
res = client.ask_full(
    user='{"v": 1.25, "choices": [0.02, 0.05, 0.08]}',
    system='Output ONLY JSON: {"x": <one of choices>}.',
)
print(res.text, res.usage)  # Real server-billed prompt_tokens & reasoning_tokens!

# 2. Zero-word empty system prompt (`\u200b` bypasses CLI non-empty check with 0 language priming)
raw = client.ask("Explain focal-point tacit coordination in one sentence.")

# 3. Parallel N-lane execution across key pool
answers = client.map_parallel(
    [{"user": f"Classify item {i}", "system": "Output A or B."} for i in range(50)],
    max_workers=10,
)
```

### 4. Crash-Resilient JSONL Research Batch Runner
```bash
# For academic benchmarks: strict validation, per-item fault isolation, atomic fsync resume
codex-pure batch --input examples/sample_batch.jsonl --output results.jsonl --workers 10
```
*(Tip: For strict academic experiments over HTTP, pass `--tool-mode strict-raw --strict-params` to `codex-pure serve` so unsupported parameters like `temperature` or `tools` return an immediate `HTTP 400` rather than being emulated or ignored.)*

---

## Deep-Dive Documentation

- [**The 8-Layer CLI-to-Native Purification Specification (EN)**](./docs/METHODOLOGY.md)
- [**CLI 渠道 8 大隐式污染源解剖与原生净化白皮书 (中文)**](./docs/METHODOLOGY_ZH.md)
- [**Cursor / Cline / Roo Code / Agent 保姆级接入指南 (中文)**](./docs/CURSOR_AND_AGENTS_ZH.md)

---

## License

Released under the [MIT License](./LICENSE).
