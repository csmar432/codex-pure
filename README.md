# codex-pure: use your Codex account quota in Cursor / Cline / any OpenAI-compatible tool — without the hidden payload

[简体中文](./README_ZH.md) · [How it works](./docs/METHODOLOGY.md) · [Cursor / agent setup (中文)](./docs/CURSOR_AND_AGENTS_ZH.md)

This is **a tutorial plus a small zero-dependency tool**.

> You have a ChatGPT Plus / Pro / Team plan and Codex quota. You want to use it from Cursor, Cline, Roo Code or LangChain.
> The usual trick is "wrap `codex exec` in a subprocess and expose an OpenAI endpoint". **It works, but every request silently carries tens of thousands of extra tokens.**

## What gets injected (measured)

Same two-line prompt (one-sentence `system`, `user` = `{"ping":1}`), sent through your own Codex login:

| | Plain `codex exec` wrapper | codex-pure |
| :--- | ---: | ---: |
| Input tokens billed upstream | **41,336** | **30** |
| Tools attached to the request | 13 (ChatGPT connectors / MCP), ~256 KB | 0 |
| System prompt | Codex's built-in coding-agent persona | Yours, byte-for-byte |

The extra payload is mainly:
1. **ChatGPT connectors (`codex_apps`)**: with an account login, Codex auto-attaches connector tools (GitHub, automations, sites, …). **This only happens with account login**, so testing with an API key or relay never shows it.
2. **The built-in agent prompt and tools**: `apply_patch`, `shell`, `update_plan`, "You are Codex, a coding agent…".
3. **Local machine context**: OS, working directory, directory tree, `AGENTS.md`, and even entire skill files from `~/.agents/skills` if your prompt happens to contain text like `$share$`.

Consequences:
- **In Cursor**: Cursor sends its own prompt and tools, Codex adds a second conflicting set underneath. The model emits patch formats Cursor doesn't understand and ignores Cursor's tools.
- **Quota**: tens of thousands of wasted input tokens per request burn through your Codex limits.

codex-pure turns all of this off (9 vectors, see [How it works](./docs/METHODOLOGY.md)) and ships a **local wire audit** so you can verify the outgoing request yourself.

---

## 5-minute setup: your Codex account → Cursor / Cline

### Prerequisites
- Python 3.9+ (standard library only, nothing to `pip install`)
- Official Codex CLI, logged in:
  ```bash
  npm i -g @openai/codex   # skip if already installed
  codex login              # sign in with your ChatGPT account; creates ~/.codex/auth.json
  ```

### Step 1: Get it
```bash
git clone https://github.com/csmar432/codex-pure.git
cd codex-pure
pip install -e .          # optional; otherwise use `python3 -m codex_pure`
```

### Step 2: Audit with your own login (recommended)
```bash
codex-pure audit-payload --auth-source native-oauth
```
Starts a fake server on `127.0.0.1`, captures the request Codex would send, and checks 16 invariants (no tools, exact system prompt, no `AGENTS.md` / skills / environment leakage, …). **Your credentials are only sent to that local fake server, and this uses no quota.** All `true` means your installed Codex version purifies cleanly.

### Step 3: Start the local server
```bash
codex-pure serve --auth-source native-oauth --model gpt-5.6-terra --effort high
```
Listens on `http://127.0.0.1:18080/v1`. Use any model name your account can use in Codex (type `/model` inside `codex` to list them).

### Step 4: Point your tool at it

**Cline / Roo Code / Continue / OpenCode (requests come from your machine)**
- Provider: `OpenAI Compatible`
- Base URL: `http://127.0.0.1:18080/v1`
- API key: anything, e.g. `local`
- Model: `gpt-5.6-terra` (or whatever you used in step 3)

**Cursor (requests come from Cursor's servers)**

Cursor's servers call your custom Base URL, so they can't reach `127.0.0.1`. Expose it with a tunnel and **always set a password**, otherwise anyone with the tunnel URL can spend your quota:

```bash
# Terminal 1
codex-pure serve --auth-source native-oauth --model gpt-5.6-terra --effort high --bridge-api-key <long-random-secret>

# Terminal 2 (install cloudflared first)
cloudflared tunnel --url http://127.0.0.1:18080
```
In Cursor → Settings → Models: enable **Override OpenAI Base URL** = `https://<your-tunnel>.trycloudflare.com/v1`, set **OpenAI API Key** = your secret, add model `gpt-5.6-terra`.

Long reasoning won't drop: codex-pure sends a heartbeat every 5 s, staying under Cloudflare's 100 s idle timeout.

---

## Other ways to use it

**Relay `Codex`-group keys instead of your account** — one key per line in `keys.txt` (multiple keys = parallel lanes with rotation):
```bash
codex-pure serve --keys-file keys.txt --base-url https://your-relay.example/v1 --model <relay-model-name>
```

**Claude Code** (official login or `CC` relays): add `--backend claude`.

**Python** (experiments, batch jobs):
```python
from codex_pure import CodexPureClient

client = CodexPureClient(auth_source="native-oauth", model="gpt-5.6-terra", reasoning_effort="high")
res = client.ask_full(user="17 * 23 = ?", system="Digits only.")
print(res.text, res.usage)   # usage = tokens actually billed upstream
```

**JSONL batches**: `codex-pure batch --input tasks.jsonl --output results.jsonl` (per-item failure isolation, resumable).

---

## FAQ

**Does it send my credentials anywhere?**
No. For each call, `~/.codex/auth.json` is copied into a temporary isolated directory, used by Codex locally, then deleted. If Codex refreshes the token, the new one is written back to your `~/.codex/auth.json` (after validating it's well-formed JSON). The repo contains no keys; `keys.txt` and `auth.json` are git-ignored.

**Why only 1 concurrent lane by default with account login?**
Account refresh tokens may be single-use; concurrent refreshes can invalidate each other and force you to `codex login` again. Use `--oauth-lanes 2` at your own risk. Relay-key mode doesn't have this issue.

**Which Codex versions work?**
Tested on `0.149.1` and `0.154`. New releases may add default-on features, so **re-run the step 2 audit after upgrading Codex**; if a check turns `false`, please open an issue. `codex-pure install` downloads and SHA-256-verifies a pinned `0.149.1` (no Node/npm needed) if you want a fixed version.

**Do `temperature` / `max_tokens` work?**
No. The Codex reasoning endpoint doesn't support them; codex-pure ignores them and lists ignored params in the `X-Codex-Pure-Ignored-Params` response header. Image inputs and `logprobs` are rejected with HTTP 400 rather than silently dropped.

**Is this allowed?**
Usage counts against your Codex quota and rate limits exactly like using the Codex CLI directly. Whether third-party tool use is permitted depends on your plan's terms. This project only cleans the request; it doesn't bypass any limits.

---

MIT License.
