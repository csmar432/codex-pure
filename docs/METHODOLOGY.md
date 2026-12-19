# The Universal CLI-to-Native API Purification Specification

> **Scope**: Official OpenAI Codex CLI (ChatGPT Plus/Pro/Team OAuth quota), third-party `Codex`-only API relays, Anthropic Claude Code CLI (`cc`-group relays & Pro/Max subscriptions), and general coding-agent CLI channels.

---

## 1. The Hidden Crisis: Why Raw CLI Wrappers Fail

Many high-value LLM channels—both official subscription CLIs and specialized relay tiers (`Codex` group, `CC` group)—enforce strict **CLI protocol fingerprinting** (`/v1/responses` SSE wire format, `User-Agent: codex_exec/...`, turn metadata headers). Standard `openai` or `anthropic` SDKs cannot connect to them directly without triggering `401/403` errors or account bans.

However, coding-agent CLIs are **not** raw completion endpoints. Out of the box, every `codex exec` or `claude -p` invocation silently injects **8,000–15,000+ tokens** of hidden instructions and tool schemas, causing two severe failures:

1. **Double-Agent Brain Collision in Cursor / Cline / Roo Code / Agents**:
   - Your IDE agent (Cursor, Cline, Roo Code) sends its *own* carefully engineered system prompt and tool definitions (`edit_file`, `read_file`, `run_command`).
   - Underneath, an unpurified Codex CLI injects a *second*, conflicting 10,000-token persona ("You are a terminal coding agent; use `apply_patch`, `shell`, and `update_plan`").
   - The model receives two contradictory system prompts and two competing toolsets—wasting ~12k tokens per turn, hallucinating `apply_patch` blocks inside Cursor, and suffering severe capability degradation.
2. **Contaminated Scientific Benchmarks & Evals**:
   - Hidden safety/collaboration prompts, leaked `<environment_context>` (host OS, date, directory tree), and accidentally triggered `$skill` files bias behavioral, economic, and reasoning benchmarks.

---

## 2. Anatomy of the 9 Contamination Vectors in Codex CLI

Through binary inspection and local loopback wire capture on `codex-cli` (`0.149.1` locked baseline & `0.160+`), `codex-pure` eliminates all 9 hidden vectors:

1. **Built-in Agent Base Instructions (~6,000 tokens)**:
   - *Fix*: Override completely via `model_instructions_file = "/abs/posix/path/instructions.txt"`.
   - *Empty System Prompt Edge Case (`U+200B`)*: Codex CLI runs Rust `str::trim().is_empty()` on `model_instructions_file` and aborts on 0-byte or ASCII-whitespace files. Instead of injecting English words like `"You are a helpful assistant."` (which introduces language priming), `codex-pure` writes a single **Zero-Width Space `"\u200b"` (`U+200B`, Unicode Category `Cf`)**—passing Rust's `.trim().is_empty() == false` check with **zero natural-language words**.
2. **Four Auxiliary System/Environment Blocks**:
   - *Fix*: Set `include_permissions_instructions = false`, `include_apps_instructions = false`, `include_collaboration_mode_instructions = false`, and `include_environment_context = false`.
3. **`AGENTS.md`, `.rules`, and `codex-model-catalog.json` Injection**:
   - *Trap*: If `AGENTS.md` exists in `CODEX_HOME` or ancestor directories, Codex silently prepends a hidden `# AGENTS.md instructions` user message at `input[0]`. Worse, enabling GUI "auto-review" (`model_catalog_json`) embeds 100KB of default coding `base_instructions` inside every model catalog entry.
   - *Fix*: Set `project_doc_max_bytes = 0`, whitelist-clean `CODEX_HOME`, run `-C` inside an empty temp directory with `--skip-git-repo-check --ignore-rules`, and never load `codex-model-catalog.json`.
4. **Host `~/.agents/skills` `$skill` Mention Leakage (50KB Silent Leak!)**:
   - *Binary Finding*: `[skills] include_instructions = false` only hides the automatic skill directory listing. Explicit `$skill` resolution (`host_prompt.rs`) **still scans `$HOME/.agents/skills`**. If an economics or math prompt contains `market $share$` or `in each $loop$`, and the host happens to have `share` or `loop` installed in `~/.agents/skills`, Codex injects **50KB of `SKILL.md` text** into `input`!
   - *Fix*: Redirect child process `HOME` (and `USERPROFILE` on Windows) to the isolated empty lane directory alongside `[skills] include_instructions = false` and `skill_search = false`.
5. **Built-in Agent Tool Schemas (`tools: []`)**:
   - *Fix*: Set `web_search = "disabled"`, disable all 10 `[features]` flags (`shell_tool`, `unified_exec`, `plugins`, `view_image`, `image_generation`, `computer_use`, `browser_use`, `multi_agent`, `skill_search`, `goals`), and set `enabled = false` on `[tools.experimental_request_user_input]` and `[tools.update_plan]`.
6. **Session Persistence & Remote Storage**:
   - *Fix*: Pass `--ephemeral` (`"store": false` on wire) and `disable_response_storage = true` on `0.160+`.
7. **Host Clap Environment Traps & Cross-Process Collisions**:
   - *Critical Trap*: Codex binds `--ignore-user-config` to the `IGNORE_USER_CONFIG` environment variable. If set on the host, Codex silently ignores `config.toml` while still authenticating via `auth.json`, re-injecting all 12,000+ polluted tokens without warning!
   - *Fix*: Scrub all `OPENAI_*`, `CODEX_*`, `IGNORE_USER_CONFIG`, `IGNORE_RULES`, `OUTPUT_SCHEMA`, and `LAST_MESSAGE_FILE` variables, and isolate runtime directories per `(uid, pid, instance_id, lane_id)` with cross-process OS file locks.
8. **Built-in Model Catalog Metadata (not controllable from `config.toml`!)**:
   - *Trap*: Codex embeds a `models.json` catalog. When the requested slug matches a built-in entry (e.g. `gpt-5.4`, `gpt-5.6-sol`), per-model metadata is applied with **no config.toml switch**: `apply_patch_tool_type: "freeform"` silently injects a Lark-grammar `apply_patch` custom tool even with every `[features]` flag off (wire capture: `tools_count = 1`), plus a second `instructions_template` persona, `tool_mode: "code_mode_only"`, and `default_verbosity: "low"`. Custom relay slugs (not in the catalog) fall back to different metadata, so the same config behaves differently per model name.
   - *Fix*: Write a per-lane neutral `pure_catalog.json` and point `model_catalog_json` at it: one entry for the active slug with `apply_patch_tool_type = null`, `tool_mode = null`, `support_verbosity = false`, `model_messages = null`, all `include_*_usage_instructions = false`, text-only modalities, and `base_instructions` byte-identical to `instructions.txt`. Verified on wire for both built-in and custom slugs.

9. **Account-login-only ChatGPT connectors (`codex_apps` MCP server)**:
   - *Trap*: With a ChatGPT account login (`codex login`, `auth_mode = chatgpt`), Codex auto-mounts its built-in `codex_apps` MCP server, attaching every connector on the account (GitHub, automations, sites, video understanding, …) plus 3 MCP resource tools. Measured: **13 tools, ~256 KB of JSON**, and a two-line request billed **41,336** input tokens. This **only appears with account login**, so API-key or relay testing shows `tools: []` after the other 8 fixes and looks clean.
   - *Fix*: Add `apps = false` under `[features]` in `config.toml` (accepted by `0.149.1` and `0.154` under `--strict-config`). The same request then bills **30** input tokens.
   - *Verify*: `codex-pure audit-payload --auth-source native-oauth` uses your real login but routes the request to a `127.0.0.1` interceptor, so credentials stay local and no quota is used.

---

## 3. Extending the Pattern to Claude Code CLI (`--backend claude`)

The same zero-pollution methodology applies to Claude Code (`cc`-group relays and native subscriptions), built directly into `codex-pure --backend claude`:

```bash
claude -p \
  --output-format json \
  --model claude-sonnet-4-6 \
  --system-prompt "<exact_system_or_U+200B>" \
  --tools "" \
  --no-session-persistence \
  --setting-sources "" \
  --strict-mcp-config \
  --mcp-config '{"mcpServers":{}}'
```

---

## 4. Mathematical Verification via Local Loopback Wire Audit

Never trust configuration files blindly across CLI upgrades. Run `codex-pure audit-payload` to spin up a local `127.0.0.1` HTTP interceptor, plant poison `AGENTS.md`, `IGNORE_USER_CONFIG=1`, and `$share$` skill triggers, and verify all **16 wire-level invariants** before running production agents or research workloads.
