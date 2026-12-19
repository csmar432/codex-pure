#!/usr/bin/env python3
"""codex-pure core engine: Purify Codex CLI & Claude Code CLI channels into a zero-pollution native API.

Eliminates all 9 hidden contamination vectors in CLI-bound LLM channels (~8,000-15,000+ polluted tokens -> 0)
(vector 8: built-in model-catalog metadata such as `apply_patch_tool_type`, neutralized via a per-lane `model_catalog_json`):
  1. Built-in Agent base system prompt -> replaced 100% via `model_instructions_file` (or `--system-prompt`)
  2. Extra permissions / apps / collaboration / <environment_context> blocks -> disabled
  3. Project rules & `AGENTS.md` / `CLAUDE.md` scan -> `project_doc_max_bytes = 0` + isolated empty dir
  4. Host `$HOME/.agents/skills` `$skill` mention injection -> isolated child `HOME` / `USERPROFILE`
  5. Built-in Agent tool schemas (shell, apply_patch, update_plan, web_search, MCP) -> `tools = []`
  6. Session/rollout persistence & remote storage -> `--ephemeral` (`store = false`)
  7. Host env traps (`IGNORE_USER_CONFIG`, `OPENAI_*`, `CODEX_*`) & cross-process races -> scrubbed + per-instance dirs

Supports:
  - Upstreams : Official Codex OAuth (`codex login`), Official OpenAI Key, Any Codex Relay (1..N keys), & Claude Code CLI
  - Frontends : Cursor, Cline, Roo Code, Continue, OpenCode, LangChain, OpenAI SDK (with Tool-Calling Bridge + SSE Keep-Alive),
                Python native library (`CodexPureClient`), and Crash-Resilient JSONL Research Batch Runner.
"""
from __future__ import annotations

import argparse
import atexit
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import asdict, dataclass, field
import hashlib
import hmac
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import platform
import random
import re
import shutil
import signal
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
from typing import Any, Callable, Sequence
import urllib.request
import uuid

DEFAULT_INSTALL_HOME = Path.home() / ".codex-pure"
VERSION_CACHE_FILE = DEFAULT_INSTALL_HOME / ".version_cache.json"
KEY_LOCK_DIR = DEFAULT_INSTALL_HOME / "locks"

DEFAULT_MODEL = "gpt-5.6-terra"
DEFAULT_EFFORT = "high"
DEFAULT_EMPTY_SYSTEM_FALLBACK = "\u200b"

VALID_REASONING_EFFORTS = frozenset({"minimal", "low", "medium", "high", "xhigh", "max"})
MODEL_ID_RE = re.compile(r"^[A-Za-z0-9._:/-]{1,96}$")
PROVIDER_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,48}$")
BASE_URL_RE = re.compile(r"^https?://[A-Za-z0-9._:/-]+$")

SCRUBBED_ENV_EXACT = frozenset({
    "IGNORE_USER_CONFIG",
    "IGNORE_RULES",
    "OUTPUT_SCHEMA",
    "LAST_MESSAGE_FILE",
})

KNOWN_01491_SHA256 = {
    "win32-x64": "a395030b56b126f608f2403036dddb654a9c063213e9c2b5f85d954cf490ebe6",
    "darwin-arm64": "f0d8762236594359b60cfbe17f4c7e945a3ce8d1c91e74778838c968d250fb6c",
}

# Codex CLI ships an embedded model catalog (models.json). When a request's model slug matches a built-in entry
# (e.g. gpt-5.4), the CLI applies per-model metadata that config.toml CANNOT override:
#   - `apply_patch_tool_type: "freeform"` -> silently injects a 1.3KB `apply_patch` Lark-grammar tool
#   - `model_messages.instructions_template` -> a second built-in coding-agent persona template
#   - `tool_mode: "code_mode_only"`, `default_verbosity: "low"`, websockets transport, usage-instruction toggles
# codex-pure writes a per-lane *pure* catalog via `model_catalog_json`, replacing every slug with a neutral entry.
PURE_MODEL_TEMPLATE: dict[str, Any] = {
    "prefer_websockets": False,
    "support_verbosity": False,
    "default_verbosity": None,
    "apply_patch_tool_type": None,
    "web_search_tool_type": "text",
    "input_modalities": ["text"],
    "supports_image_detail_original": False,
    "truncation_policy": {"mode": "tokens", "limit": 10000},
    "tool_mode": None,
    "multi_agent_version": None,
    "use_responses_lite": False,
    "include_skills_usage_instructions": False,
    "include_plugin_usage_instructions": False,
    "include_apps_usage_instructions": False,
    "auto_review_model_override": None,
    "context_window": 272000,
    "max_context_window": 1000000,
    "auto_compact_token_limit": None,
    "comp_hash": "0",
    "reasoning_summary_format": "none",
    "default_reasoning_summary": "none",
    "description": "codex-pure neutral model entry",
    "default_reasoning_level": "medium",
    "supported_reasoning_levels": [
        {"effort": "low", "description": "low"},
        {"effort": "medium", "description": "medium"},
        {"effort": "high", "description": "high"},
        {"effort": "xhigh", "description": "xhigh"},
        {"effort": "max", "description": "max"},
    ],
    "shell_type": "shell_command",
    "visibility": "list",
    "minimal_client_version": "0.1.0",
    "supported_in_api": True,
    "availability_nux": None,
    "upgrade": None,
    "priority": 1,
    "model_messages": None,
    "experimental_supported_tools": [],
    "supports_search_tool": False,
    "default_service_tier": None,
    "service_tiers": [],
    "additional_speed_tiers": [],
    "supports_reasoning_summaries": False,
}


def build_pure_catalog(model_slug: str, base_instructions: str) -> bytes:
    entry = dict(PURE_MODEL_TEMPLATE)
    entry["slug"] = model_slug
    entry["display_name"] = model_slug
    # Mirror the exact effective system prompt so wire `instructions` are identical regardless of precedence.
    entry["base_instructions"] = base_instructions
    return json.dumps({"models": [entry]}, ensure_ascii=False, indent=1).encode("utf-8")


TOOL_CALL_OPEN = "<codex_pure_tool_calls_v1>"
TOOL_CALL_CLOSE = "</codex_pure_tool_calls_v1>"


class CodexConfigError(RuntimeError):
    """Non-retryable configuration, binary, or authentication failure."""


class CodexBadRequestError(ValueError):
    """Deterministic client/input/schema validation failure (maps to HTTP 400)."""


@dataclass
class AskResult:
    text: str
    model: str
    reasoning_effort: str
    effective_system: str
    used_empty_system_fallback: bool
    elapsed_s: float
    attempts: int
    lane_id: int
    backend: str
    auth_source: str
    base_url: str
    usage: dict[str, int] = field(default_factory=dict)


def safe_unlink(path: Path | None, retries: int = 5) -> None:
    if path is None:
        return
    for i in range(retries):
        try:
            path.unlink(missing_ok=True)
            return
        except PermissionError:
            if i == retries - 1:
                return
            time.sleep(0.04 * (i + 1))
        except OSError:
            return


def safe_rmtree(path: Path | None) -> None:
    if path is None or not path.exists():
        return
    for i in range(4):
        try:
            shutil.rmtree(path)
            return
        except OSError:
            if i == 3:
                shutil.rmtree(path, ignore_errors=True)
                return
            time.sleep(0.05 * (i + 1))


def atomic_write(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=path.name + ".", suffix=".tmp", dir=path.parent)
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as fh:
            fd = -1
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        for i in range(6):
            try:
                os.replace(tmp_path, path)
                break
            except PermissionError:
                if i == 5:
                    raise
                time.sleep(0.05 * (i + 1))
    except BaseException:
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass
        safe_unlink(tmp_path)
        raise


def redact_key(key: str) -> str:
    k = key.strip()
    if len(k) <= 12:
        return "***"
    return f"{k[:6]}...{k[-4:]}"


def scrub_secrets(text: str, keys: Sequence[str] = (), strict_opaque: bool = False) -> str:
    out = text
    for k in keys:
        ks = k.strip()
        if not ks or ks.startswith("oauth-lane-"):
            continue
        rep = "***REDACTED***" if strict_opaque else redact_key(ks)
        if ks in out:
            out = out.replace(ks, rep)
        if len(ks) >= 24 and ks[-20:] in out:
            out = out.replace(ks[-20:], "***REDACTED***")
    out = re.sub(r"sk-[A-Za-z0-9_-]{8,}", "sk-***REDACTED***", out)
    out = re.sub(r"eyJ[A-Za-z0-9_-]{20,}\.[A-Za-z0-9_-]{20,}\.[A-Za-z0-9_-]{10,}", "***JWT_REDACTED***", out)
    return out


def validate_model_id(model: str) -> str:
    m = (model or "").strip()
    if not MODEL_ID_RE.fullmatch(m):
        raise CodexBadRequestError(f"Invalid model identifier: {model!r}")
    return m


def validate_provider_id(provider: str) -> str:
    p = (provider or "").strip()
    if not PROVIDER_ID_RE.fullmatch(p):
        raise CodexBadRequestError(f"Invalid provider identifier: {provider!r}")
    return p


def validate_reasoning_effort(effort: str) -> str:
    e = (effort or "").strip().lower()
    if e not in VALID_REASONING_EFFORTS:
        raise CodexBadRequestError(
            f"Invalid reasoning_effort: {effort!r} (expected one of {sorted(VALID_REASONING_EFFORTS)})"
        )
    return e


def validate_base_url(url: str) -> str:
    u = (url or "").strip().rstrip("/")
    if not BASE_URL_RE.fullmatch(u):
        raise CodexBadRequestError(f"Invalid base_url: {url!r}")
    return u


def validate_strict_json_schema(schema: Any, path: str = "$") -> None:
    """Pre-validate OpenAI Responses API strict JSON schema rules."""
    if not isinstance(schema, dict):
        raise CodexBadRequestError(f"json_schema at {path} must be a dict")
    if schema.get("type") == "object" or "properties" in schema:
        if schema.get("additionalProperties") is not False:
            raise CodexBadRequestError(
                f"OpenAI Strict JSON Schema requires 'additionalProperties': False at {path}"
            )
        props = schema.get("properties")
        if isinstance(props, dict):
            req = schema.get("required")
            req_set = set(req) if isinstance(req, list) else set()
            missing_req = sorted(set(props.keys()) - req_set)
            if missing_req:
                raise CodexBadRequestError(
                    f"OpenAI Strict JSON Schema requires all properties in {path}.required; missing: {missing_req}"
                )
            for k, sub in props.items():
                validate_strict_json_schema(sub, f"{path}.properties.{k}")
    if "items" in schema and isinstance(schema["items"], dict):
        validate_strict_json_schema(schema["items"], f"{path}.items")
    for defs_key in ("$defs", "definitions"):
        if isinstance(schema.get(defs_key), dict):
            for k, sub in schema[defs_key].items():
                validate_strict_json_schema(sub, f"{path}.{defs_key}.{k}")
    for comb in ("anyOf", "oneOf", "allOf"):
        if isinstance(schema.get(comb), list):
            for idx, sub in enumerate(schema[comb]):
                if isinstance(sub, dict):
                    validate_strict_json_schema(sub, f"{path}.{comb}[{idx}]")


def load_clean_keys(keys_file: str | Path) -> list[str]:
    """Load API keys from UTF-8 (with or without BOM) file; supports optional label prefixes."""
    path = Path(keys_file)
    if not path.exists():
        raise CodexConfigError(f"Keys file not found: {path}")
    keys: list[str] = []
    seen: set[str] = set()
    for lineno, raw in enumerate(path.read_text(encoding="utf-8-sig").splitlines(), 1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        token = line.split()[-1].strip().lstrip("\ufeff")
        if len(token) < 12:
            raise CodexConfigError(f"Invalid API key format at {path}:{lineno}")
        if token not in seen:
            seen.add(token)
            keys.append(token)
    if not keys:
        raise CodexConfigError(f"No valid keys found in {path}")
    return keys


def _platform_vendor_subpath() -> tuple[str, str, str] | None:
    mach = platform.machine().lower()
    if sys.platform == "win32":
        if mach in ("amd64", "x86_64"):
            return ("win32-x64", "x86_64-pc-windows-msvc", "codex.exe")
        if mach in ("arm64", "aarch64"):
            return ("win32-arm64", "aarch64-pc-windows-msvc", "codex.exe")
    elif sys.platform == "darwin":
        if mach in ("arm64", "aarch64"):
            return ("darwin-arm64", "aarch64-apple-darwin", "codex")
        if mach == "x86_64":
            return ("darwin-x64", "x86_64-apple-darwin", "codex")
    elif sys.platform.startswith("linux"):
        if mach in ("x86_64", "amd64"):
            return ("linux-x64", "x86_64-unknown-linux-musl", "codex")
        if mach in ("aarch64", "arm64"):
            return ("linux-arm64", "aarch64-unknown-linux-musl", "codex")
    return None


def installed_codex_path(install_home: Path = DEFAULT_INSTALL_HOME) -> Path:
    exe = "codex.exe" if sys.platform == "win32" else "codex"
    return install_home / "bin" / exe


def detect_cli_version(bin_path_str: str) -> str:
    bin_path = Path(bin_path_str).resolve()
    try:
        st = bin_path.stat()
        fingerprint = f"{bin_path}:{st.st_size}:{st.st_mtime_ns}"
    except OSError:
        fingerprint = ""

    if fingerprint and VERSION_CACHE_FILE.exists():
        try:
            cache = json.loads(VERSION_CACHE_FILE.read_text(encoding="utf-8-sig"))
            if isinstance(cache, dict) and cache.get(fingerprint):
                return str(cache[fingerprint])
        except Exception:
            pass

    proc = subprocess.run(
        [bin_path_str, "--version"],
        text=True,
        encoding="utf-8",
        errors="replace",
        capture_output=True,
        timeout=180,
    )
    out = ((proc.stdout or "") + "\n" + (proc.stderr or "")).strip()
    if proc.returncode != 0:
        raise CodexConfigError(f"CLI --version failed (rc={proc.returncode}): {out[:200]}")

    if fingerprint:
        try:
            cache_obj: dict[str, str] = {}
            if VERSION_CACHE_FILE.exists():
                cache_obj = json.loads(VERSION_CACHE_FILE.read_text(encoding="utf-8-sig"))
            cache_obj[fingerprint] = out
            atomic_write(VERSION_CACHE_FILE, json.dumps(cache_obj, ensure_ascii=False, indent=2).encode("utf-8"))
        except Exception:
            pass
    return out


def is_legacy_0149_cli(version_str: str) -> bool:
    m = re.search(r"(\d+)\.(\d+)\.(\d+)", version_str)
    if not m:
        return "0.149." in version_str
    major, minor, _patch = int(m.group(1)), int(m.group(2)), int(m.group(3))
    return (major == 0 and minor < 158)


class _CrossProcessKeyLock:
    def __init__(self, lock_token: str) -> None:
        KEY_LOCK_DIR.mkdir(parents=True, exist_ok=True)
        if os.name == "posix":
            try:
                KEY_LOCK_DIR.chmod(0o700)
            except OSError:
                pass
        digest = hashlib.sha256(lock_token.encode("utf-8")).hexdigest()[:16]
        self.path = KEY_LOCK_DIR / f"lane-{digest}.lock"
        self._fh: Any = None

    def try_acquire(self) -> bool:
        try:
            fh = open(self.path, "a+b")
        except OSError:
            return False
        try:
            if sys.platform == "win32":
                import msvcrt
                fh.seek(0)
                if self.path.stat().st_size == 0:
                    fh.write(b"1")
                    fh.flush()
                    fh.seek(0)
                msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            self._fh = fh
            return True
        except OSError:
            try:
                fh.close()
            except OSError:
                pass
            return False

    def release(self) -> None:
        fh = self._fh
        self._fh = None
        if fh is None:
            return
        try:
            if sys.platform == "win32":
                import msvcrt
                fh.seek(0)
                msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl
                fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
        except OSError:
            pass
        finally:
            try:
                fh.close()
            except OSError:
                pass


def kill_process_tree(proc: subprocess.Popen[Any]) -> None:
    try:
        if sys.platform == "win32":
            subprocess.run(
                ["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                capture_output=True,
                timeout=15,
            )
        else:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except OSError:
                proc.kill()
    except OSError:
        pass
    finally:
        try:
            proc.wait(timeout=5)
        except Exception:
            pass


def wait_with_activity(
    proc: subprocess.Popen[Any],
    watched_files: Sequence[Path],
    soft_timeout: int = 900,
    hard_cap: int = 1800,
    poll_interval: float = 1.0,
) -> int:
    started = time.monotonic()
    last_activity = started
    last_sizes: dict[Path, int] = {}
    while True:
        rc = proc.poll()
        if rc is not None:
            return rc
        now = time.monotonic()
        if (now - started) >= hard_cap:
            kill_process_tree(proc)
            raise TimeoutError(f"CLI subprocess exceeded hard timeout ceiling ({hard_cap}s)")
        progressed = False
        for p in watched_files:
            try:
                sz = p.stat().st_size if p.exists() else 0
            except OSError:
                sz = 0
            if last_sizes.get(p, -1) != sz:
                last_sizes[p] = sz
                progressed = True
        if progressed:
            last_activity = now
        elif (now - last_activity) >= soft_timeout:
            kill_process_tree(proc)
            raise TimeoutError(f"CLI subprocess idle for {soft_timeout}s without output activity")
        time.sleep(poll_interval)


# ---------------------------------------------------------------------------
# Message & OpenAI Tool-Calling Bridge Serialization
# ---------------------------------------------------------------------------
def _extract_message_text(raw_content: Any) -> str:
    if raw_content is None:
        return ""
    if isinstance(raw_content, str):
        return raw_content
    if isinstance(raw_content, list):
        chunks: list[str] = []
        for part in raw_content:
            if isinstance(part, str):
                chunks.append(part)
                continue
            if not isinstance(part, dict):
                raise CodexBadRequestError(f"Invalid content part type: {type(part).__name__}")
            ptype = str(part.get("type") or "")
            if ptype in ("text", "input_text", "output_text"):
                chunks.append(str(part.get("text") or ""))
            else:
                raise CodexBadRequestError(
                    f"Unsupported non-text content part type={ptype!r} (vision/audio tools are stripped for purity)"
                )
        return "".join(chunks)
    raise CodexBadRequestError(f"Unsupported message content type: {type(raw_content).__name__}")


def _build_tool_bridge_instructions(
    tools: Sequence[dict[str, Any]],
    tool_choice: Any = "auto",
) -> str:
    """Build a compact, collision-safe tool-calling specification for downstream agents (Cursor, Cline, Roo Code)."""
    specs: list[dict[str, Any]] = []
    for t in tools:
        if not isinstance(t, dict):
            continue
        if t.get("type") == "function" and isinstance(t.get("function"), dict):
            fn = t["function"]
            specs.append({
                "name": fn.get("name"),
                "description": fn.get("description", ""),
                "parameters": fn.get("parameters", {"type": "object", "properties": {}}),
            })
        elif "name" in t:  # Legacy OpenAI `functions` format
            specs.append({
                "name": t.get("name"),
                "description": t.get("description", ""),
                "parameters": t.get("parameters", {"type": "object", "properties": {}}),
            })

    choice_rule = "You may either call one or more tools OR respond directly in plain text."
    if tool_choice == "required":
        choice_rule = "You MUST invoke at least one tool in this turn."
    elif isinstance(tool_choice, dict):
        fn_name = (tool_choice.get("function") or {}).get("name") or tool_choice.get("name")
        if fn_name:
            choice_rule = f"You MUST invoke the tool named {fn_name!r} in this turn."

    return (
        f"[Available Tools]\n"
        f"{json.dumps(specs, ensure_ascii=False)}\n\n"
        f"[Tool Invocation Protocol]\n"
        f"{choice_rule}\n"
        f"When calling tool(s), output ONLY the following XML block containing a JSON array of calls "
        f"(with exact `name` and `arguments` object), and no other text outside the block:\n"
        f"{TOOL_CALL_OPEN}\n"
        f'[{{"name": "tool_name", "arguments": {{"arg1": "val1"}}}}]\n'
        f"{TOOL_CALL_CLOSE}"
    )


def parse_bridged_tool_calls(text: str) -> tuple[str | None, list[dict[str, Any]] | None]:
    """Check if model reply contains `<codex_pure_tool_calls_v1>...</codex_pure_tool_calls_v1>`.

    Returns `(remaining_content_or_None, openai_tool_calls_list_or_None)`.
    """
    m = re.search(
        re.escape(TOOL_CALL_OPEN) + r"\s*(.*?)\s*" + re.escape(TOOL_CALL_CLOSE),
        text,
        flags=re.S,
    )
    if not m:
        return text, None
    raw_json = m.group(1).strip()
    try:
        parsed = json.loads(raw_json)
    except json.JSONDecodeError:
        return text, None
    if isinstance(parsed, dict) and "name" in parsed:
        parsed = [parsed]
    if not isinstance(parsed, list) or not parsed:
        return text, None

    calls: list[dict[str, Any]] = []
    for idx, item in enumerate(parsed):
        if not isinstance(item, dict) or not item.get("name"):
            return text, None
        args_val = item.get("arguments", {})
        args_str = args_val if isinstance(args_val, str) else json.dumps(args_val, ensure_ascii=False)
        calls.append({
            "id": f"call_{uuid.uuid4().hex[:20]}_{idx}",
            "type": "function",
            "function": {
                "name": str(item["name"]),
                "arguments": args_str,
            },
        })

    prefix = text[:m.start()].strip()
    suffix = text[m.end():].strip()
    rem = "\n".join(x for x in (prefix, suffix) if x) or None
    return rem, calls


def format_chat_messages(
    messages: Sequence[dict[str, Any]],
    *,
    allow_tool_messages: bool = False,
    tools: Sequence[dict[str, Any]] | None = None,
    tool_choice: Any = None,
    inject_multiturn_note: bool = False,
) -> tuple[str, str]:
    """Convert OpenAI `messages` (and optional `tools`) into `(system_prompt, user_input_payload)`.

    - Single user message with no tools -> 100% byte-for-byte verbatim passthrough!
    - Multi-turn or tool-bridged history -> preserves exact message chronology without mutating user's
      base system prompt (unless `tools` are actively bridged for Cursor / Cline / Agent clients).
    """
    if not messages:
        raise CodexBadRequestError("messages must not be empty")

    leading_sys: list[str] = []
    turns: list[tuple[str, str]] = []
    seen_non_sys = False
    active_tools = list(tools) if (allow_tool_messages and tools and tool_choice != "none") else []

    for msg in messages:
        if not isinstance(msg, dict):
            raise CodexBadRequestError("Each message must be a JSON object")
        role = str(msg.get("role") or "").strip().lower()
        has_tc = bool(msg.get("tool_calls") or msg.get("function_call"))

        if (has_tc or role in ("tool", "function")) and not allow_tool_messages:
            raise CodexBadRequestError(
                "Tool messages/tool_calls are disabled in strict-raw mode; enable `--tool-mode bridge` for Agent/Cursor support."
            )

        content = _extract_message_text(msg.get("content"))

        if role in ("system", "developer"):
            if not seen_non_sys:
                if content != "":
                    leading_sys.append(content)
            else:
                turns.append((role, content))
        elif role == "user":
            seen_non_sys = True
            turns.append(("user", content))
        elif role == "assistant":
            seen_non_sys = True
            if has_tc:
                tcs = msg.get("tool_calls") or []
                norm_calls = []
                for tc in tcs:
                    if isinstance(tc, dict) and isinstance(tc.get("function"), dict):
                        fn = tc["function"]
                        raw_args = fn.get("arguments", "{}")
                        try:
                            parsed_args = json.loads(raw_args) if isinstance(raw_args, str) else raw_args
                        except Exception:
                            parsed_args = raw_args
                        norm_calls.append({
                            "id": tc.get("id", ""),
                            "name": fn.get("name", ""),
                            "arguments": parsed_args,
                        })
                tc_block = f"{TOOL_CALL_OPEN}\n{json.dumps(norm_calls, ensure_ascii=False)}\n{TOOL_CALL_CLOSE}"
                combined = f"{content}\n{tc_block}".strip() if content else tc_block
                turns.append(("assistant", combined))
            else:
                turns.append(("assistant", content))
        elif role in ("tool", "function"):
            seen_non_sys = True
            tc_id = str(msg.get("tool_call_id") or msg.get("name") or "tool")
            turns.append(("tool_result", f"[id={tc_id}]\n{content}"))
        else:
            raise CodexBadRequestError(f"Unsupported message role: {role!r}")

    if not any(r in ("user", "tool_result") for r, _ in turns):
        raise CodexBadRequestError("messages must contain at least one user or tool message")

    system_prompt = "\n\n".join(leading_sys)
    if active_tools:
        tool_spec = _build_tool_bridge_instructions(active_tools, tool_choice=tool_choice)
        system_prompt = f"{system_prompt}\n\n{tool_spec}".strip() if system_prompt.strip() else tool_spec

    # Fast path: single pure user message -> 100% verbatim passthrough!
    if len(turns) == 1 and turns[0][0] == "user":
        return system_prompt, turns[0][1]

    joined_all = "\n".join(c for _, c in turns)
    if "<turn " in joined_all or "</turn>" in joined_all or "<conversation_history>" in joined_all:
        nonce = hashlib.sha256(joined_all.encode("utf-8")).hexdigest()[:8]
        hist_tag = f"conversation_history_{nonce}"
        turn_tag = f"turn_{nonce}"
    else:
        hist_tag = "conversation_history"
        turn_tag = "turn"

    lines: list[str] = [f"<{hist_tag}>"]
    for role, content in turns:
        lines.append(f'<{turn_tag} role="{role}">\n{content}\n</{turn_tag}>')
    lines.append(f"</{hist_tag}>")
    if turns[-1][0] != "assistant":
        lines.append("Reply with the next assistant response directly (do not wrap plain text in <turn> tags).")
    else:
        lines.append("Continue the assistant response directly (do not wrap plain text in <turn> tags).")

    if inject_multiturn_note:
        note = f"Conversation history is enclosed in <{hist_tag}>. Output only the next assistant turn."
        system_prompt = f"{system_prompt}\n\n{note}".strip() if system_prompt.strip() else note

    return system_prompt, "\n".join(lines)


# ---------------------------------------------------------------------------
# Universal Purified Client (`codex` & `claude` CLI Backends)
# ---------------------------------------------------------------------------
class CodexPureClient:
    """Thread-safe & cross-process-safe purified native-level client over Codex CLI or Claude Code CLI."""

    def __init__(
        self,
        *,
        backend: str = "codex",  # "codex" | "claude"
        auth_source: str = "auto",  # "auto" | "relay" | "native-oauth" | "openai-key"
        keys_file: str | Path | None = None,
        keys: Sequence[str] | None = None,
        native_auth_path: str | Path | None = None,
        oauth_lanes: int = 1,
        model: str = DEFAULT_MODEL,
        reasoning_effort: str = DEFAULT_EFFORT,
        base_url: str | None = None,
        backup_base_url: str | None = None,
        provider_name: str = "custom_relay",
        cli_bin: str | Path | None = None,
        home_prefix: str = "pure",
        cli_mode: str = "auto",  # "auto" | "01491" | "modern"
        empty_system_fallback: str = DEFAULT_EMPTY_SYSTEM_FALLBACK,
        strip_output: bool = False,
        soft_timeout: int = 900,
        hard_cap: int = 1800,
        max_attempts: int = 4,
    ) -> None:
        if backend not in ("codex", "claude"):
            raise ValueError(f"Unsupported backend: {backend!r} (expected 'codex' or 'claude')")
        self.backend = backend
        self.model = validate_model_id(model)
        self.reasoning_effort = validate_reasoning_effort(reasoning_effort)
        self.provider_name = validate_provider_id(provider_name)
        self.base_url = validate_base_url(base_url) if base_url else ""
        self.backup_base_url = validate_base_url(backup_base_url) if backup_base_url else None

        # Resolve authentication source & lane tokens
        self.native_auth_file = Path(native_auth_path) if native_auth_path else (Path.home() / ".codex" / "auth.json")
        resolved_auth, resolved_keys = self._resolve_auth_and_keys(
            auth_source=auth_source,
            keys=keys,
            keys_file=keys_file,
            base_url=self.base_url,
            oauth_lanes=oauth_lanes,
        )
        self.auth_source = resolved_auth
        self.keys = resolved_keys
        if self.auth_source == "relay" and not self.base_url:
            raise CodexConfigError("`--base-url` (or `CODEX_PURE_BASE_URL`) is required when using `relay` auth mode.")

        self.cli_bin = self._resolve_cli_bin(cli_bin, backend=self.backend)
        self.version_str = detect_cli_version(self.cli_bin)

        if self.backend == "codex":
            if cli_mode == "auto":
                self.legacy_01491 = is_legacy_0149_cli(self.version_str)
            elif cli_mode == "01491":
                self.legacy_01491 = True
            elif cli_mode == "modern":
                self.legacy_01491 = False
            else:
                raise ValueError(f"Unknown cli_mode: {cli_mode}")
        else:
            self.legacy_01491 = False

        if not empty_system_fallback or (empty_system_fallback.strip() == "" and "\u200b" not in empty_system_fallback):
            raise ValueError("empty_system_fallback must contain U+200B or at least one non-whitespace character")
        self.empty_system_fallback = empty_system_fallback
        self.strip_output = strip_output
        self.home_prefix = re.sub(r"[^A-Za-z0-9_-]", "-", home_prefix)
        self.soft_timeout = soft_timeout
        self.hard_cap = hard_cap
        self.max_attempts = max_attempts

        uid_tag = str(os.getuid()) if hasattr(os, "getuid") else os.environ.get("USERNAME", "u")
        uid_tag = re.sub(r"[^A-Za-z0-9_-]", "", uid_tag) or "u"
        self._runtime_root = (
            Path(tempfile.gettempdir())
            / f"codex-pure-rt-{self.home_prefix}-{uid_tag}-p{os.getpid()}-{id(self) & 0xFFFFF:05x}"
        )
        self._runtime_root.mkdir(parents=True, exist_ok=True)
        if os.name == "posix":
            try:
                self._runtime_root.chmod(0o700)
            except OSError:
                pass
        atexit.register(safe_rmtree, self._runtime_root)

        self._n_lanes = len(self.keys)
        self._lane_locks = [threading.Lock() for _ in range(self._n_lanes)]
        self._lane_cooldown_until = [0.0 for _ in range(self._n_lanes)]
        self._lane_bad_auth = [False for _ in range(self._n_lanes)]
        self._oauth_sync_lock = threading.Lock()
        self._pool_cond = threading.Condition()
        self._rr_cursor = 0

    def _resolve_auth_and_keys(
        self,
        *,
        auth_source: str,
        keys: Sequence[str] | None,
        keys_file: str | Path | None,
        base_url: str,
        oauth_lanes: int,
    ) -> tuple[str, list[str]]:
        if auth_source not in ("auto", "relay", "native-oauth", "openai-key"):
            raise ValueError(f"Unknown auth_source: {auth_source!r}")

        explicit_keys: list[str] = []
        if keys is not None:
            explicit_keys = [str(k).strip().lstrip("\ufeff") for k in keys if str(k).strip()]
        elif keys_file is not None and Path(keys_file).exists():
            explicit_keys = load_clean_keys(keys_file)
        elif os.environ.get("CODEX_PURE_API_KEYS"):
            explicit_keys = [k.strip() for k in os.environ["CODEX_PURE_API_KEYS"].split(",") if k.strip()]
        elif Path("keys.txt").exists() and auth_source != "native-oauth":
            explicit_keys = load_clean_keys(Path("keys.txt"))

        if auth_source == "native-oauth" or (
            auth_source == "auto" and not explicit_keys and (self.native_auth_file.exists() or self.backend == "claude")
        ):
            if self.backend == "codex" and not self.native_auth_file.exists():
                raise CodexConfigError(
                    f"Official Codex OAuth file not found at {self.native_auth_file}. Run `codex login` first or provide `--keys-file`."
                )
            n = max(1, int(oauth_lanes))
            return "native-oauth", [f"oauth-lane-{i:02d}" for i in range(n)]

        if not explicit_keys:
            if auth_source in ("openai-key", "auto") and os.environ.get("OPENAI_API_KEY"):
                explicit_keys = [os.environ["OPENAI_API_KEY"].strip()]
            else:
                raise CodexConfigError(
                    "No credentials found. Provide `--keys-file keys.txt`, `CODEX_PURE_API_KEYS`, or `--auth-source native-oauth`."
                )

        deduped = list(dict.fromkeys(explicit_keys))
        if auth_source == "auto":
            resolved = "relay" if base_url else "openai-key"
        else:
            resolved = auth_source
        return resolved, deduped

    def close(self) -> None:
        safe_rmtree(self._runtime_root)

    @staticmethod
    def _stage_to_fast_local_disk(bin_path_str: str) -> str:
        """Stage large CLI binaries off slow USB / removable mounts onto local temp SSD."""
        try:
            real_p = Path(bin_path_str).resolve()
            tmp_root = Path(tempfile.gettempdir()).resolve()
            need_stage = False
            if sys.platform == "darwin" and str(real_p).startswith("/Volumes/"):
                need_stage = True
            elif sys.platform.startswith("linux") and str(real_p).startswith(("/mnt/", "/media/", "/run/media/")):
                need_stage = True
            elif sys.platform == "win32" and real_p.drive and tmp_root.drive and real_p.drive.lower() != tmp_root.drive.lower():
                need_stage = True
            if not need_stage:
                return str(real_p)

            uid_tag = str(os.getuid()) if hasattr(os, "getuid") else os.environ.get("USERNAME", "u")
            uid_tag = re.sub(r"[^A-Za-z0-9_-]", "", uid_tag) or "u"
            cache_dir = Path(tempfile.gettempdir()) / f"codex-pure-bin-{uid_tag}"
            cache_dir.mkdir(parents=True, exist_ok=True)
            staged = cache_dir / real_p.name
            src_size = real_p.stat().st_size
            if not staged.exists() or staged.stat().st_size != src_size:
                fd, tmp_s = tempfile.mkstemp(prefix=real_p.name + ".", suffix=".tmp", dir=cache_dir)
                os.close(fd)
                tmp_p = Path(tmp_s)
                try:
                    shutil.copy2(real_p, tmp_p)
                    if os.name == "posix":
                        tmp_p.chmod(0o755)
                    os.replace(tmp_p, staged)
                    if sys.platform == "darwin":
                        subprocess.run(["xattr", "-d", "com.apple.quarantine", str(staged)], capture_output=True, timeout=10)
                except BaseException:
                    safe_unlink(tmp_p)
                    return str(real_p)
            return str(staged)
        except OSError:
            return bin_path_str

    @staticmethod
    def _resolve_npm_shim(found: str) -> str:
        """On Windows, npm installs `codex.cmd` (a shell shim). Resolve it to the real vendored `codex.exe`
        so subprocess stdin/args are not mangled by cmd.exe quoting rules."""
        p = Path(found)
        if sys.platform != "win32" or p.suffix.lower() not in (".cmd", ".bat", ".ps1", ""):
            return found
        pkg_dir = p.parent / "node_modules" / "@openai" / "codex"
        if pkg_dir.is_dir():
            cands = sorted(pkg_dir.rglob("codex.exe"), key=lambda x: len(x.parts))
            if cands:
                return str(cands[0])
        return found

    @classmethod
    def _resolve_cli_bin(cls, explicit: str | Path | None, backend: str = "codex") -> str:
        if explicit is not None:
            p = Path(explicit)
            if not p.exists():
                raise CodexConfigError(f"Specified CLI binary does not exist: {p}")
            return cls._stage_to_fast_local_disk(str(p))

        if backend == "claude":
            found_claude = shutil.which("claude")
            if found_claude:
                return found_claude
            raise CodexConfigError("Claude Code CLI (`claude`) not found in PATH.")

        inst = installed_codex_path(DEFAULT_INSTALL_HOME)
        if inst.exists():
            return cls._stage_to_fast_local_disk(str(inst))
        found = shutil.which("codex")
        if found:
            return cls._stage_to_fast_local_disk(cls._resolve_npm_shim(found))
        raise CodexConfigError("Codex CLI not found. Run `codex-pure install` (or `npm i -g @openai/codex`).")

    def lane_home(self, lane_id: int) -> Path:
        return self._runtime_root / f"lane{lane_id:02d}" / "home"

    def lane_workdir(self, lane_id: int) -> Path:
        return self._runtime_root / f"lane{lane_id:02d}" / "work"

    def _acquire_lane(self, forced_lane_id: int | None = None) -> tuple[int, _CrossProcessKeyLock]:
        if forced_lane_id is not None:
            if not (0 <= forced_lane_id < self._n_lanes):
                raise CodexBadRequestError(f"forced_lane_id={forced_lane_id} out of range (lanes={self._n_lanes})")
            self._lane_locks[forced_lane_id].acquire()
            os_lock = _CrossProcessKeyLock(f"{self.backend}:{self.auth_source}:{self.keys[forced_lane_id]}")
            while not os_lock.try_acquire():
                time.sleep(0.1)
            return forced_lane_id, os_lock

        while True:
            now = time.monotonic()
            with self._pool_cond:
                start = self._rr_cursor
                earliest_ready = now + 2.0
                for offset in range(self._n_lanes):
                    lid = (start + offset) % self._n_lanes
                    cd = self._lane_cooldown_until[lid]
                    if cd > now:
                        earliest_ready = min(earliest_ready, cd)
                        continue
                    if self._lane_locks[lid].acquire(blocking=False):
                        os_lock = _CrossProcessKeyLock(f"{self.backend}:{self.auth_source}:{self.keys[lid]}")
                        if os_lock.try_acquire():
                            self._rr_cursor = (lid + 1) % self._n_lanes
                            return lid, os_lock
                        self._lane_locks[lid].release()
                wait_s = max(0.05, min(0.5, earliest_ready - now))
                self._pool_cond.wait(timeout=wait_s)

    def _release_lane(self, lane_id: int, os_lock: _CrossProcessKeyLock, cooldown_s: float = 0.0) -> None:
        os_lock.release()
        with self._pool_cond:
            if cooldown_s > 0:
                self._lane_cooldown_until[lane_id] = max(
                    self._lane_cooldown_until[lane_id],
                    time.monotonic() + cooldown_s,
                )
            self._lane_locks[lane_id].release()
            self._pool_cond.notify_all()

    def _build_codex_auth_bytes(self, api_key: str) -> bytes:
        if self.auth_source == "native-oauth":
            with self._oauth_sync_lock:
                return self.native_auth_file.read_bytes()
        payload = (
            {"OPENAI_API_KEY": api_key}
            if self.legacy_01491
            else {"auth_mode": "apikey", "OPENAI_API_KEY": api_key}
        )
        return json.dumps(payload, ensure_ascii=False).encode("utf-8")

    def _build_codex_config_toml(
        self,
        inst_path: Path,
        api_key: str,
        model: str,
        reasoning_effort: str,
        base_url: str,
    ) -> str:
        inst_s = json.dumps(inst_path.as_posix(), ensure_ascii=False)
        model_s = json.dumps(validate_model_id(model), ensure_ascii=False)
        effort_s = json.dumps(validate_reasoning_effort(reasoning_effort), ensure_ascii=False)
        top_extra = "" if self.legacy_01491 else "disable_response_storage = true\n"

        use_custom_provider = bool(base_url)
        provider_header = f'model_provider = {json.dumps(self.provider_name)}\n' if use_custom_provider else ""
        provider_section = ""
        if use_custom_provider:
            url_s = json.dumps(validate_base_url(base_url), ensure_ascii=False)
            prov_extra = (
                ""
                if (self.legacy_01491 or self.auth_source == "native-oauth")
                else f"experimental_bearer_token = {json.dumps(api_key, ensure_ascii=False)}\n"
            )
            provider_section = (
                f"\n[model_providers.{self.provider_name}]\n"
                f"name = {json.dumps(self.provider_name)}\n"
                f"base_url = {url_s}\n"
                f'wire_api = "responses"\n'
                f"requires_openai_auth = true\n"
                f"{prov_extra}"
            )

        catalog_s = json.dumps((inst_path.parent / "pure_catalog.json").as_posix(), ensure_ascii=False)
        return (
            f"{top_extra}"
            f"project_doc_max_bytes = 0\n"
            f"model_catalog_json = {catalog_s}\n"
            f"model_reasoning_effort = {effort_s}\n"
            f'model_reasoning_summary = "none"\n'
            f"model = {model_s}\n"
            f"{provider_header}"
            f"model_instructions_file = {inst_s}\n"
            f"include_permissions_instructions = false\n"
            f"include_apps_instructions = false\n"
            f"include_collaboration_mode_instructions = false\n"
            f"include_environment_context = false\n"
            f'web_search = "disabled"\n'
            f"\n"
            f"[skills]\n"
            f"include_instructions = false\n"
            f"\n"
            f"[features]\n"
            f"apps = false\n"
            f"shell_tool = false\n"
            f"unified_exec = false\n"
            f"plugins = false\n"
            f"view_image = false\n"
            f"image_generation = false\n"
            f"computer_use = false\n"
            f"browser_use = false\n"
            f"multi_agent = false\n"
            f"skill_search = false\n"
            f"goals = false\n"
            f"\n"
            f"[tools.experimental_request_user_input]\n"
            f"enabled = false\n"
            f"\n"
            f"[tools.update_plan]\n"
            f"enabled = false\n"
            f"{provider_section}"
        )

    def _prepare_codex_lane(
        self,
        lane_id: int,
        api_key: str,
        effective_sys: str,
        model: str,
        reasoning_effort: str,
        base_url: str,
    ) -> tuple[Path, Path, bytes]:
        home = self.lane_home(lane_id)
        home.mkdir(parents=True, exist_ok=True)
        if os.name == "posix":
            try:
                home.chmod(0o700)
            except OSError:
                pass

        allowed_names = {"instructions.txt", "auth.json", "config.toml", "pure_catalog.json", "shell_snapshots", "sqlite"}
        for item in home.iterdir():
            if item.name not in allowed_names and not item.name.endswith((".sqlite", ".sqlite-wal", ".sqlite-shm", ".tmp")):
                if item.is_dir():
                    safe_rmtree(item)
                else:
                    safe_unlink(item)

        inst_p = home / "instructions.txt"
        auth_p = home / "auth.json"
        cfg_p = home / "config.toml"

        sys_bytes = effective_sys.encode("utf-8")
        auth_bytes = self._build_codex_auth_bytes(api_key)
        cfg_bytes = self._build_codex_config_toml(inst_p, api_key, model, reasoning_effort, base_url).encode("utf-8")

        cat_p = home / "pure_catalog.json"
        cat_bytes = build_pure_catalog(model, effective_sys)

        if not inst_p.exists() or inst_p.read_bytes() != sys_bytes:
            atomic_write(inst_p, sys_bytes)
        if not auth_p.exists() or auth_p.read_bytes() != auth_bytes:
            atomic_write(auth_p, auth_bytes)
        if not cfg_p.exists() or cfg_p.read_bytes() != cfg_bytes:
            atomic_write(cfg_p, cfg_bytes)
        if not cat_p.exists() or cat_p.read_bytes() != cat_bytes:
            atomic_write(cat_p, cat_bytes)

        if os.name == "posix":
            for p in (inst_p, auth_p, cfg_p, cat_p):
                try:
                    p.chmod(0o600)
                except OSError:
                    pass

        if inst_p.read_bytes() != sys_bytes or cfg_p.read_bytes() != cfg_bytes:
            raise CodexConfigError(f"Lane verification failed: {home}")

        work = self.lane_workdir(lane_id)
        work.mkdir(parents=True, exist_ok=True)
        for item in work.iterdir():
            if item.is_dir():
                safe_rmtree(item)
            else:
                safe_unlink(item)

        return home, work, auth_bytes

    def _sync_back_refreshed_oauth(self, lane_home_dir: Path, initial_auth_bytes: bytes) -> None:
        if self.auth_source != "native-oauth" or self.backend != "codex":
            return
        auth_p = lane_home_dir / "auth.json"
        if not auth_p.exists():
            return
        try:
            current_bytes = auth_p.read_bytes()
            if current_bytes and current_bytes != initial_auth_bytes:
                json.loads(current_bytes.decode("utf-8"))
                with self._oauth_sync_lock:
                    atomic_write(self.native_auth_file, current_bytes)
        except Exception:
            pass

    @staticmethod
    def _parse_codex_json_events(stdout_text: str) -> tuple[dict[str, int], list[str], bool, str | None]:
        inp_total = out_total = reas_total = cached_total = cache_write_total = 0
        has_usage = False
        errors: list[str] = []
        has_agent_msg = False
        last_agent_text: str | None = None

        for raw_line in stdout_text.splitlines():
            ln = raw_line.strip()
            if not ln.startswith("{"):
                continue
            try:
                ev = json.loads(ln)
            except json.JSONDecodeError:
                continue
            ev_type = ev.get("type")
            if ev_type == "item.completed" and isinstance(ev.get("item"), dict):
                item = ev["item"]
                if item.get("type") == "agent_message" and "text" in item:
                    has_agent_msg = True
                    msg_text = str(item["text"])
                    # A turn can contain several agent messages. If the model emitted a bridged tool-call block,
                    # keep that message: anything it wrote after "calling" the tool is speculation about a result
                    # it never received, and the downstream agent (Cursor/Cline) must execute the call itself.
                    if last_agent_text is None or TOOL_CALL_OPEN not in last_agent_text:
                        last_agent_text = msg_text
                elif item.get("type") == "error" and item.get("message"):
                    msg = str(item["message"])
                    if "fallback metadata" not in msg.lower():
                        errors.append(msg)
            elif ev_type == "turn.completed" and isinstance(ev.get("usage"), dict):
                u = ev["usage"]
                has_usage = True
                inp_total += int(u.get("input_tokens") or 0)
                out_total += int(u.get("output_tokens") or 0)
                reas_total += int(u.get("reasoning_output_tokens") or 0)
                cached_total += int(u.get("cached_input_tokens") or 0)
                cache_write_total += int(u.get("cache_write_input_tokens") or 0)
            elif ev_type == "error" and ev.get("message"):
                errors.append(str(ev["message"]))
            elif ev_type == "turn.failed" and isinstance(ev.get("error"), dict):
                errors.append(str(ev["error"].get("message") or ev["error"]))

        usage = (
            {
                "prompt_tokens": inp_total,
                "completion_tokens": out_total,
                "reasoning_tokens": reas_total,
                "cached_tokens": cached_total,
                "cache_write_tokens": cache_write_total,
                "total_tokens": inp_total + out_total,
            }
            if has_usage
            else {}
        )
        return usage, errors, has_agent_msg, last_agent_text

    def _exec_claude_code_once(
        self,
        *,
        lane_id: int,
        api_key: str,
        user: str,
        effective_sys: str,
        use_model: str,
        use_url: str,
        schema_arg: Path | None,
        extra_env_unset: Sequence[str],
    ) -> tuple[int, str, str, dict[str, int], Exception | None]:
        """Purified Claude Code CLI (`claude -p`) invocation with built-in system prompt, tools, MCP & memory stripped."""
        work = self.lane_workdir(lane_id)
        work.mkdir(parents=True, exist_ok=True)
        for item in work.iterdir():
            safe_rmtree(item) if item.is_dir() else safe_unlink(item)

        env = os.environ.copy()
        for k in extra_env_unset:
            env.pop(k, None)
        env["CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC"] = "1"
        if self.auth_source != "native-oauth":
            env["ANTHROPIC_AUTH_TOKEN"] = api_key
            env["ANTHROPIC_API_KEY"] = api_key
        if use_url:
            # Claude Code expects base URL without `/v1` suffix
            env["ANTHROPIC_BASE_URL"] = re.sub(r"/v1$", "", use_url)

        in_p = self._runtime_root / f"claude-l{lane_id:02d}-in.txt"
        so_p = self._runtime_root / f"claude-l{lane_id:02d}-stdout.json"
        err_p = self._runtime_root / f"claude-l{lane_id:02d}-stderr.txt"
        in_p.write_bytes(user.encode("utf-8"))
        safe_unlink(so_p)
        safe_unlink(err_p)

        cmd = [
            self.cli_bin,
            "-p",
            "--output-format",
            "json",
            "--model",
            use_model,
            "--system-prompt",
            effective_sys,
            "--tools",
            "",
            "--no-session-persistence",
            "--setting-sources",
            "",
            "--strict-mcp-config",
            "--mcp-config",
            '{"mcpServers":{}}',
        ]
        if schema_arg is not None:
            cmd.extend(["--json-schema", schema_arg.read_text(encoding="utf-8-sig")])

        timed_out_err: Exception | None = None
        rc = -1
        proc: subprocess.Popen[Any] | None = None
        try:
            with open(in_p, "rb") as in_f, open(so_p, "wb") as so_f, open(err_p, "wb") as err_f:
                popen_kw: dict[str, Any] = {"cwd": work, "stdin": in_f, "stdout": so_f, "stderr": err_f, "env": env}
                if os.name == "posix":
                    popen_kw["start_new_session"] = True
                proc = subprocess.Popen(cmd, **popen_kw)
                try:
                    rc = wait_with_activity(proc, [so_p, err_p], soft_timeout=self.soft_timeout, hard_cap=self.hard_cap)
                except TimeoutError as exc:
                    timed_out_err = exc
                finally:
                    if proc is not None and proc.poll() is None:
                        kill_process_tree(proc)

            so_raw = so_p.read_text(encoding="utf-8", errors="replace") if so_p.exists() else ""
            err_raw = err_p.read_text(encoding="utf-8", errors="replace") if err_p.exists() else ""
        finally:
            for p in (in_p, so_p, err_p):
                safe_unlink(p)

        usage: dict[str, int] = {}
        reply_text = ""
        if rc == 0 and so_raw.strip():
            try:
                obj = json.loads(so_raw)
                if isinstance(obj, dict):
                    if obj.get("is_error"):
                        return 1, "", str(obj.get("result") or so_raw), {}, timed_out_err
                    reply_text = str(obj.get("result") or "")
                    u = obj.get("usage") or {}
                    if isinstance(u, dict):
                        inp = int(u.get("input_tokens") or 0)
                        out = int(u.get("output_tokens") or 0)
                        usage = {
                            "prompt_tokens": inp,
                            "completion_tokens": out,
                            "reasoning_tokens": 0,
                            "cached_tokens": int(u.get("cache_read_input_tokens") or 0),
                            "total_tokens": inp + out,
                        }
            except json.JSONDecodeError:
                reply_text = so_raw
        return rc, reply_text, err_raw, usage, timed_out_err

    def ask_full(
        self,
        user: str,
        system: str = "",
        *,
        json_schema: dict[str, Any] | Path | None = None,
        model: str | None = None,
        reasoning_effort: str | None = None,
        base_url: str | None = None,
        strip_output: bool | None = None,
        max_attempts: int | None = None,
        extra_env_unset: Sequence[str] = (),
        forced_lane_id: int | None = None,
    ) -> AskResult:
        if not isinstance(user, str):
            raise CodexBadRequestError("user must be a string")
        if not user or not user.strip():
            raise CodexBadRequestError("user prompt must not be empty or whitespace-only")
        if not isinstance(system, str):
            raise CodexBadRequestError("system must be a string")

        use_model = validate_model_id(model or self.model)
        use_effort = validate_reasoning_effort(reasoning_effort or self.reasoning_effort)
        primary_url = validate_base_url(base_url) if base_url else self.base_url
        allow_backup = (base_url is None and self.backup_base_url is not None and self.backup_base_url != primary_url)
        do_strip = self.strip_output if strip_output is None else strip_output
        attempts_limit = max(1, max_attempts if max_attempts is not None else self.max_attempts)

        used_fallback = not bool(system and system.strip())
        effective_sys = self.empty_system_fallback if used_fallback else system

        schema_tmp: Path | None = None
        schema_arg: Path | None = None
        if isinstance(json_schema, Path):
            if not json_schema.exists():
                raise CodexBadRequestError(f"JSON Schema file not found: {json_schema}")
            try:
                loaded_schema = json.loads(json_schema.read_text(encoding="utf-8-sig"))
            except Exception as exc:
                raise CodexBadRequestError(f"Invalid JSON Schema file: {exc}") from exc
            if self.backend == "codex":
                validate_strict_json_schema(loaded_schema)
            schema_arg = json_schema
        elif isinstance(json_schema, dict):
            if self.backend == "codex":
                validate_strict_json_schema(json_schema)
            fd_s, s_name = tempfile.mkstemp(prefix="pure-schema-", suffix=".json", dir=self._runtime_root)
            os.close(fd_s)
            schema_tmp = Path(s_name)
            schema_tmp.write_text(json.dumps(json_schema, ensure_ascii=False), encoding="utf-8")
            schema_arg = schema_tmp
        elif json_schema is not None:
            raise CodexBadRequestError("json_schema must be a dict, Path, or None")

        try:
            consecutive_net_failures = 0
            for attempt in range(1, attempts_limit + 1):
                use_url = (
                    self.backup_base_url
                    if (allow_backup and consecutive_net_failures >= 2 and self.backup_base_url)
                    else primary_url
                )
                lane_id, os_lock = self._acquire_lane(forced_lane_id=forced_lane_id)
                cooldown_s = 0.0
                try:
                    api_key = self.keys[lane_id]
                    t0 = time.monotonic()

                    if self.backend == "claude":
                        rc, reply_raw, err_text, usage, timed_out_err = self._exec_claude_code_once(
                            lane_id=lane_id,
                            api_key=api_key,
                            user=user,
                            effective_sys=effective_sys,
                            use_model=use_model,
                            use_url=use_url,
                            schema_arg=schema_arg,
                            extra_env_unset=extra_env_unset,
                        )
                        elapsed = round(time.monotonic() - t0, 2)
                        ev_errors: list[str] = []
                        ok_call = (timed_out_err is None and rc == 0 and reply_raw != "")
                    else:
                        home, work, init_auth_bytes = self._prepare_codex_lane(
                            lane_id=lane_id,
                            api_key=api_key,
                            effective_sys=effective_sys,
                            model=use_model,
                            reasoning_effort=use_effort,
                            base_url=use_url,
                        )
                        env = os.environ.copy()
                        for k in list(env.keys()):
                            if k.startswith(("OPENAI_", "CODEX_")) or k in SCRUBBED_ENV_EXACT:
                                env.pop(k, None)
                        for k in extra_env_unset:
                            env.pop(k, None)
                        env["CODEX_HOME"] = str(home)
                        env["HOME"] = str(home)
                        if sys.platform == "win32":
                            env["USERPROFILE"] = str(home)

                        in_p = self._runtime_root / f"l{lane_id:02d}-in.txt"
                        out_p = self._runtime_root / f"l{lane_id:02d}-out.txt"
                        so_p = self._runtime_root / f"l{lane_id:02d}-stdout.jsonl"
                        err_p = self._runtime_root / f"l{lane_id:02d}-stderr.txt"
                        in_p.write_bytes(user.encode("utf-8"))
                        for p in (out_p, so_p, err_p):
                            safe_unlink(p)

                        cmd = [
                            self.cli_bin,
                            "exec",
                            "--skip-git-repo-check",
                            "--ephemeral",
                            "--json",
                            "--color",
                            "never",
                            "-s",
                            "read-only",
                            "-C",
                            str(work),
                            "-o",
                            str(out_p),
                        ]
                        if self.legacy_01491:
                            cmd.insert(4, "--strict-config")
                            cmd.insert(5, "--ignore-rules")
                        if schema_arg is not None:
                            cmd.extend(["--output-schema", str(schema_arg)])
                        cmd.append("-")

                        rc = -1
                        timed_out_err = None
                        proc: subprocess.Popen[Any] | None = None
                        try:
                            with open(in_p, "rb") as in_f, open(so_p, "wb") as so_f, open(err_p, "wb") as err_f:
                                popen_kw: dict[str, Any] = {
                                    "cwd": work,
                                    "stdin": in_f,
                                    "stdout": so_f,
                                    "stderr": err_f,
                                    "env": env,
                                }
                                if os.name == "posix":
                                    popen_kw["start_new_session"] = True
                                proc = subprocess.Popen(cmd, **popen_kw)
                                try:
                                    rc = wait_with_activity(
                                        proc, [out_p, so_p, err_p], soft_timeout=self.soft_timeout, hard_cap=self.hard_cap
                                    )
                                except TimeoutError as exc:
                                    timed_out_err = exc
                                finally:
                                    if proc is not None and proc.poll() is None:
                                        kill_process_tree(proc)

                            out_text = out_p.read_text(encoding="utf-8", errors="replace") if out_p.exists() else ""
                            so_text = so_p.read_text(encoding="utf-8", errors="replace") if so_p.exists() else ""
                            err_text = err_p.read_text(encoding="utf-8", errors="replace") if err_p.exists() else ""
                            self._sync_back_refreshed_oauth(home, init_auth_bytes)
                        finally:
                            for p in (in_p, out_p, so_p, err_p):
                                safe_unlink(p)

                        elapsed = round(time.monotonic() - t0, 2)
                        usage, ev_errors, has_agent_msg, last_agent_text = self._parse_codex_json_events(so_text)
                        ok_call = (
                            timed_out_err is None
                            and rc == 0
                            and not ev_errors
                            and (has_agent_msg or out_text.strip() != "")
                        )
                        reply_raw = (
                            last_agent_text if (has_agent_msg and last_agent_text is not None) else out_text
                        )

                    if ok_call:
                        final_reply = reply_raw.strip() if do_strip else reply_raw
                        self._lane_bad_auth[lane_id] = False
                        return AskResult(
                            text=final_reply,
                            model=use_model,
                            reasoning_effort=use_effort,
                            effective_system=effective_sys,
                            used_empty_system_fallback=used_fallback,
                            elapsed_s=elapsed,
                            attempts=attempt,
                            lane_id=lane_id,
                            backend=self.backend,
                            auth_source=self.auth_source,
                            base_url=use_url or "official-default",
                            usage=usage,
                        )

                    full_err_clean = scrub_secrets(
                        f"{timed_out_err or ''} | stderr={err_text} | events={' ; '.join(ev_errors)}",
                        self.keys,
                        strict_opaque=True,
                    )
                    lower_full = full_err_clean.lower()
                    short_err = (
                        f"{scrub_secrets(str(timed_out_err or ''), self.keys, True)[:120]} "
                        f"| stderr={scrub_secrets(err_text, self.keys, True)[-260:]} "
                        f"| events={scrub_secrets(' ; '.join(ev_errors), self.keys, True)[-260:]}"
                    ).strip()

                    if any(tok in lower_full for tok in (
                        "unknown field",
                        "unknown variant",
                        "model instructions file is empty",
                        "no prompt provided",
                        "output schema",
                    )):
                        raise CodexConfigError(f"CLI configuration error: {short_err}")

                    if any(tok in lower_full for tok in (
                        "invalid_json_schema",
                        "invalid schema",
                        "context_length_exceeded",
                        "maximum context length",
                        "model_not_found",
                        "does not exist",
                        "unsupported_value",
                        "unsupported parameter",
                    )):
                        raise CodexBadRequestError(f"Upstream rejected request parameter (HTTP 400): {short_err}")

                    is_auth_or_plan = any(tok in lower_full for tok in (
                        "401 unauthorized",
                        "status 401",
                        "http 401",
                        "invalid_api_key",
                        "incorrect api key",
                        "403 forbidden",
                        "status 403",
                        "usage_not_included",
                        "insufficient_quota",
                    ))
                    is_rate_limit = any(tok in lower_full for tok in ("429", "rate_limit", "too many requests"))

                    if is_auth_or_plan:
                        self._lane_bad_auth[lane_id] = True
                        cooldown_s = 180.0
                        if forced_lane_id is not None or self._n_lanes == 1 or all(self._lane_bad_auth):
                            raise CodexConfigError(f"Authentication or plan quota error (lane={lane_id}): {short_err}")
                    elif is_rate_limit:
                        cooldown_s = 15.0
                    else:
                        consecutive_net_failures += 1

                    if attempt == attempts_limit:
                        raise RuntimeError(f"Failed after {attempts_limit} attempts (rc={rc}): {short_err}")
                finally:
                    self._release_lane(lane_id, os_lock, cooldown_s=cooldown_s)

                if cooldown_s > 0 and forced_lane_id is None and self._n_lanes > 1:
                    time.sleep(random.uniform(0.15, 0.45))
                else:
                    time.sleep(min(20.0, 1.8 * (1.5 ** (attempt - 1))) + random.uniform(0.0, 0.6))

            raise RuntimeError("unreachable")
        finally:
            safe_unlink(schema_tmp)

    def ask(
        self,
        user: str,
        system: str = "",
        *,
        json_schema: dict[str, Any] | Path | None = None,
        model: str | None = None,
        reasoning_effort: str | None = None,
        base_url: str | None = None,
        strip_output: bool | None = None,
        max_attempts: int | None = None,
    ) -> str:
        return self.ask_full(
            user=user,
            system=system,
            json_schema=json_schema,
            model=model,
            reasoning_effort=reasoning_effort,
            base_url=base_url,
            strip_output=strip_output,
            max_attempts=max_attempts,
        ).text

    def chat_full(
        self,
        messages: Sequence[dict[str, Any]],
        *,
        json_schema: dict[str, Any] | Path | None = None,
        model: str | None = None,
        reasoning_effort: str | None = None,
        base_url: str | None = None,
        strip_output: bool | None = None,
        max_attempts: int | None = None,
        allow_tool_messages: bool = False,
        tools: Sequence[dict[str, Any]] | None = None,
        tool_choice: Any = None,
        inject_multiturn_note: bool = False,
    ) -> AskResult:
        sys_prompt, user_payload = format_chat_messages(
            messages,
            allow_tool_messages=allow_tool_messages,
            tools=tools,
            tool_choice=tool_choice,
            inject_multiturn_note=inject_multiturn_note,
        )
        return self.ask_full(
            user=user_payload,
            system=sys_prompt,
            json_schema=json_schema,
            model=model,
            reasoning_effort=reasoning_effort,
            base_url=base_url,
            strip_output=strip_output,
            max_attempts=max_attempts,
        )

    def chat(
        self,
        messages: Sequence[dict[str, Any]],
        *,
        json_schema: dict[str, Any] | Path | None = None,
        model: str | None = None,
        reasoning_effort: str | None = None,
        base_url: str | None = None,
        strip_output: bool | None = None,
        max_attempts: int | None = None,
    ) -> str:
        return self.chat_full(
            messages=messages,
            json_schema=json_schema,
            model=model,
            reasoning_effort=reasoning_effort,
            base_url=base_url,
            strip_output=strip_output,
            max_attempts=max_attempts,
        ).text

    def map_parallel(
        self,
        items: Sequence[dict[str, Any]],
        max_workers: int | None = None,
        return_exceptions: bool = False,
        on_progress: Callable[[int, int, AskResult | Exception], None] | None = None,
    ) -> list[Any]:
        if not items:
            return []
        workers = min(max_workers or self._n_lanes, self._n_lanes, len(items))
        results: list[Any] = [None] * len(items)
        done_count = 0

        def _worker(idx: int, item: dict[str, Any]) -> tuple[int, AskResult]:
            if not isinstance(item, dict):
                raise CodexBadRequestError(f"Task #{idx} must be a dict")
            schema = item.get("json_schema")
            mdl = item.get("model")
            eff = item.get("reasoning_effort")
            burl = item.get("base_url")
            att = item.get("max_attempts")
            strip_opt = item.get("strip_output")
            if "messages" in item:
                res = self.chat_full(
                    item["messages"],
                    json_schema=schema,
                    model=mdl,
                    reasoning_effort=eff,
                    base_url=burl,
                    strip_output=strip_opt,
                    max_attempts=att,
                )
            else:
                if not isinstance(item.get("user"), str):
                    raise CodexBadRequestError(f"Task #{idx} missing string 'user' field")
                sys_val = item.get("system", "")
                res = self.ask_full(
                    user=item["user"],
                    system="" if sys_val is None else str(sys_val),
                    json_schema=schema,
                    model=mdl,
                    reasoning_effort=eff,
                    base_url=burl,
                    strip_output=strip_opt,
                    max_attempts=att,
                )
            return idx, res

        pool = ThreadPoolExecutor(max_workers=workers)
        try:
            futs = {pool.submit(_worker, i, it): i for i, it in enumerate(items)}
            for fut in as_completed(futs):
                orig_idx = futs[fut]
                try:
                    idx, res = fut.result()
                    results[idx] = res.text
                    done_count += 1
                    if on_progress is not None:
                        on_progress(done_count, len(items), res)
                except Exception as exc:
                    if not return_exceptions:
                        pool.shutdown(wait=False, cancel_futures=True)
                        raise
                    results[orig_idx] = exc
                    done_count += 1
                    if on_progress is not None:
                        on_progress(done_count, len(items), exc)
            pool.shutdown(wait=True)
            return results
        except BaseException:
            pool.shutdown(wait=False, cancel_futures=True)
            raise


# ---------------------------------------------------------------------------
# OpenAI-Compatible HTTP Bridge (with Cursor / Agent Tool-Bridge & SSE Keep-Alive)
# ---------------------------------------------------------------------------
class _DaemonReuseHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True
    request_queue_size = 128


def _extract_schema_from_response_format(resp_fmt: Any) -> tuple[dict[str, Any] | None, bool]:
    if resp_fmt is None:
        return None, False
    if not isinstance(resp_fmt, dict):
        raise CodexBadRequestError("response_format must be a JSON object")
    rtype = resp_fmt.get("type")
    if rtype in (None, "text"):
        return None, False
    if rtype == "json_object":
        return None, True
    if rtype == "json_schema":
        js = resp_fmt.get("json_schema")
        schema = js.get("schema") if isinstance(js, dict) else None
        if not isinstance(schema, dict):
            raise CodexBadRequestError("response_format.type='json_schema' requires json_schema.schema dict")
        return schema, False
    raise CodexBadRequestError(f"Unsupported response_format.type: {rtype!r}")


def _read_http_body(handler: BaseHTTPRequestHandler, max_bytes: int = 32 * 1024 * 1024) -> bytes:
    te = (handler.headers.get("Transfer-Encoding") or "").lower()
    if "chunked" in te:
        chunks: list[bytes] = []
        total = 0
        while True:
            line = handler.rfile.readline(65536)
            if not line:
                break
            size_str = line.split(b";", 1)[0].strip()
            if not size_str:
                continue
            chunk_len = int(size_str, 16)
            if chunk_len == 0:
                handler.rfile.readline(65536)
                break
            total += chunk_len
            if total > max_bytes:
                raise CodexBadRequestError(f"Request body exceeds {max_bytes} bytes")
            chunks.append(handler.rfile.read(chunk_len))
            handler.rfile.read(2)
        return b"".join(chunks)

    cl_raw = handler.headers.get("Content-Length")
    if cl_raw is None:
        return b""
    length = int(cl_raw)
    if length < 0 or length > max_bytes:
        raise CodexBadRequestError(f"Invalid Content-Length: {length}")
    return handler.rfile.read(length) if length > 0 else b""


def serve_openai_bridge(
    client: CodexPureClient,
    *,
    host: str = "127.0.0.1",
    port: int = 18080,
    bridge_api_key: str | None = None,
    cors_origin: str | None = None,
    allow_insecure_lan: bool = False,
    tool_mode: str = "bridge",  # "bridge" (Cursor/Cline/Agents) | "strict-raw" (Research benchmarks)
    strict_params: bool = False,
    advertised_models: Sequence[str] = (),
    keepalive_interval_s: float = 5.0,
) -> int:
    if tool_mode not in ("bridge", "strict-raw"):
        raise ValueError(f"Unknown tool_mode: {tool_mode!r}")

    effective_token = (bridge_api_key or os.environ.get("CODEX_PURE_BRIDGE_KEY") or "").strip() or None
    is_loopback = host in ("127.0.0.1", "localhost", "::1")
    if not is_loopback and effective_token is None and not allow_insecure_lan:
        raise CodexConfigError(
            f"Refusing to bind non-loopback address ({host}) without `--bridge-api-key` (or `CODEX_PURE_BRIDGE_KEY`)."
        )

    ignored_sampling_keys = (
        "temperature", "top_p", "seed", "presence_penalty", "frequency_penalty",
        "max_tokens", "max_completion_tokens", "stop",
    )

    class BridgeHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def _cors_headers(self) -> list[tuple[str, str]]:
            if not cors_origin:
                return []
            return [
                ("Access-Control-Allow-Origin", cors_origin),
                ("Access-Control-Allow-Methods", "GET, POST, OPTIONS"),
                ("Access-Control-Allow-Headers", "Authorization, Content-Type, X-Requested-With, OpenAI-Beta"),
            ]

        def _check_auth(self) -> bool:
            if effective_token is None:
                return True
            auth_hdr = (self.headers.get("Authorization") or "").strip()
            expected = f"Bearer {effective_token}"
            if hmac.compare_digest(auth_hdr.encode("utf-8"), expected.encode("utf-8")):
                return True
            self._send_json(401, {"error": {"message": "Invalid or missing bridge Bearer token", "type": "authentication_error"}})
            return False

        def _send_json(self, status: int, obj: dict[str, Any], extra_headers: Sequence[tuple[str, str]] = ()) -> None:
            body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
            try:
                self.send_response(status)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                for hk, hv in self._cors_headers():
                    self.send_header(hk, hv)
                for hk, hv in extra_headers:
                    self.send_header(hk, hv)
                self.send_header("Connection", "close")
                self.end_headers()
                self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError):
                pass
            finally:
                self.close_connection = True

        def do_OPTIONS(self) -> None:
            if not cors_origin:
                self._send_json(403, {"error": {"message": "CORS disabled; pass --cors-origin to enable.", "type": "invalid_request_error"}})
                return
            try:
                self.send_response(204)
                for hk, hv in self._cors_headers():
                    self.send_header(hk, hv)
                self.send_header("Content-Length", "0")
                self.send_header("Connection", "close")
                self.end_headers()
            except (BrokenPipeError, ConnectionResetError):
                pass
            finally:
                self.close_connection = True

        def do_GET(self) -> None:
            if not self._check_auth():
                return
            path = self.path.split("?", 1)[0].rstrip("/")
            if path in ("/health", "/v1/health"):
                self._send_json(200, {
                    "status": "ok",
                    "backend": client.backend,
                    "auth_source": client.auth_source,
                    "tool_mode": tool_mode,
                    "default_model": client.model,
                    "lanes": len(client.keys),
                })
                return
            if path == "/v1/models":
                now = int(time.time())
                models = list(dict.fromkeys([client.model, *advertised_models]))
                self._send_json(200, {
                    "object": "list",
                    "data": [
                        {"id": m, "object": "model", "created": now, "owned_by": f"codex-pure-{client.backend}"}
                        for m in models
                    ],
                })
                return
            self._send_json(404, {"error": {"message": f"Unknown GET endpoint: {self.path}", "type": "invalid_request_error"}})

        def do_POST(self) -> None:
            if not self._check_auth():
                return
            path = self.path.split("?", 1)[0].rstrip("/")
            try:
                raw_bytes = _read_http_body(self)
                raw_str = raw_bytes.decode("utf-8")
                req_obj = json.loads(raw_str) if raw_str.strip() else {}
                if not isinstance(req_obj, dict):
                    raise CodexBadRequestError("JSON body must be an object")
            except CodexBadRequestError as exc:
                self._send_json(400, {"error": {"message": str(exc), "type": "invalid_request_error"}})
                return
            except Exception as exc:
                self._send_json(400, {"error": {"message": f"Invalid JSON request body: {exc}", "type": "invalid_request_error"}})
                return

            if path == "/v1/chat/completions":
                self._handle_chat_completions(req_obj)
            elif path == "/v1/responses":
                self._handle_responses(req_obj)
            else:
                self._send_json(404, {"error": {"message": f"Unknown POST endpoint: {self.path}", "type": "invalid_request_error"}})

        def _check_params(self, req_obj: dict[str, Any]) -> list[tuple[str, str]]:
            has_tools = bool(req_obj.get("tools") or req_obj.get("functions"))
            if has_tools and tool_mode == "strict-raw":
                raise CodexBadRequestError(
                    "Tools/functions are rejected in `--tool-mode strict-raw`. "
                    "Use `--tool-mode bridge` (default) for Cursor/Agent tool calling, or `response_format={'type':'json_schema',...}`."
                )
            if int(req_obj.get("n") or 1) != 1:
                raise CodexBadRequestError("`n > 1` is not supported; dispatch parallel requests instead.")
            if req_obj.get("logprobs") or req_obj.get("top_logprobs"):
                raise CodexBadRequestError("Token `logprobs` are not exposed by CLI Responses channels.")

            present_ignored = [k for k in ignored_sampling_keys if req_obj.get(k) is not None]
            if present_ignored:
                if strict_params:
                    raise CodexBadRequestError(f"Unsupported sampling parameters under --strict-params: {present_ignored}")
                return [("X-Codex-Pure-Ignored-Params", ",".join(present_ignored))]
            return []

        def _run_with_sse_keepalive(self, fn: Callable[[], AskResult], extra_hdrs: Sequence[tuple[str, str]], init_sse_chunk: str = "") -> tuple[AskResult | None, Exception | None]:
            """Flush HTTP 200 SSE headers immediately and send `: keep-alive` comments every 5s during long reasoning."""
            try:
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream; charset=utf-8")
                self.send_header("Cache-Control", "no-cache")
                self.send_header("X-Accel-Buffering", "no")
                for hk, hv in self._cors_headers():
                    self.send_header(hk, hv)
                for hk, hv in extra_hdrs:
                    self.send_header(hk, hv)
                self.send_header("Connection", "close")
                self.end_headers()
                if init_sse_chunk:
                    self.wfile.write(init_sse_chunk.encode("utf-8"))
                    self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError) as exc:
                self.close_connection = True
                return None, exc

            box: dict[str, Any] = {}
            done_ev = threading.Event()

            def _target() -> None:
                try:
                    box["res"] = fn()
                except Exception as exc:
                    box["err"] = exc
                finally:
                    done_ev.set()

            threading.Thread(target=_target, daemon=True).start()
            while not done_ev.wait(timeout=keepalive_interval_s):
                try:
                    self.wfile.write(b": keep-alive\n\n")
                    self.wfile.flush()
                except (BrokenPipeError, ConnectionResetError) as exc:
                    self.close_connection = True
                    return None, exc
            return box.get("res"), box.get("err")

        def _handle_chat_completions(self, req_obj: dict[str, Any]) -> None:
            try:
                extra_hdrs = self._check_params(req_obj)
                messages = req_obj.get("messages")
                if not isinstance(messages, list) or not messages:
                    raise CodexBadRequestError("Missing non-empty `messages` array")
                model = validate_model_id(str(req_obj.get("model") or client.model))
                effort = validate_reasoning_effort(str(req_obj.get("reasoning_effort") or client.reasoning_effort))
                stream = bool(req_obj.get("stream", False))
                stream_opts = req_obj.get("stream_options")
                include_usage = bool(isinstance(stream_opts, dict) and stream_opts.get("include_usage"))
                schema, json_hint = _extract_schema_from_response_format(req_obj.get("response_format"))

                bridging_tools = (tool_mode == "bridge")
                req_tools = req_obj.get("tools") or req_obj.get("functions") or None
                req_tool_choice = req_obj.get("tool_choice") or req_obj.get("function_call")

                sys_prompt, user_payload = format_chat_messages(
                    messages,
                    allow_tool_messages=bridging_tools,
                    tools=req_tools if bridging_tools else None,
                    tool_choice=req_tool_choice,
                )
                if json_hint and "json" not in (sys_prompt + " " + user_payload).lower():
                    sys_prompt = f"{sys_prompt}\nOutput valid JSON only.".strip()
                if schema is not None and client.backend == "codex":
                    validate_strict_json_schema(schema)
            except CodexBadRequestError as exc:
                self._send_json(400, {"error": {"message": str(exc), "type": "invalid_request_error"}})
                return

            def _do_call() -> AskResult:
                return client.ask_full(
                    user=user_payload,
                    system=sys_prompt,
                    json_schema=schema,
                    model=model,
                    reasoning_effort=effort,
                )

            created = int(time.time())
            cid = f"chatcmpl-{int(time.time() * 1000)}"

            if not stream:
                try:
                    res = _do_call()
                except CodexBadRequestError as exc:
                    self._send_json(400, {"error": {"message": str(exc), "type": "invalid_request_error"}})
                    return
                except CodexConfigError as exc:
                    self._send_json(422, {"error": {"message": scrub_secrets(str(exc), client.keys, True), "type": "configuration_error"}})
                    return
                except Exception as exc:
                    self._send_json(502, {"error": {"message": scrub_secrets(str(exc), client.keys, True), "type": "upstream_error"}})
                    return

                content_text, tool_calls = (
                    parse_bridged_tool_calls(res.text) if (bridging_tools and req_tools) else (res.text, None)
                )
                msg_obj: dict[str, Any] = {"role": "assistant", "content": content_text}
                finish_reason = "stop"
                if tool_calls:
                    msg_obj["tool_calls"] = tool_calls
                    finish_reason = "tool_calls"

                usage_obj = {
                    "prompt_tokens": res.usage.get("prompt_tokens", 0),
                    "completion_tokens": res.usage.get("completion_tokens", 0),
                    "total_tokens": res.usage.get("total_tokens", 0),
                    "completion_tokens_details": {"reasoning_tokens": res.usage.get("reasoning_tokens", 0)},
                }
                self._send_json(
                    200,
                    {
                        "id": cid,
                        "object": "chat.completion",
                        "created": created,
                        "model": res.model,
                        "choices": [{"index": 0, "message": msg_obj, "finish_reason": finish_reason}],
                        "usage": usage_obj,
                    },
                    extra_headers=extra_hdrs,
                )
                return

            # Streaming path with immediate role chunk + 5s keep-alive heartbeats (Cloudflare/Cursor 100s timeout proof!)
            role_chunk = {
                "id": cid,
                "object": "chat.completion.chunk",
                "created": created,
                "model": model,
                "choices": [{"index": 0, "delta": {"role": "assistant", "content": ""}, "finish_reason": None}],
            }
            res_opt, err_opt = self._run_with_sse_keepalive(
                _do_call,
                extra_hdrs,
                init_sse_chunk=f"data: {json.dumps(role_chunk, ensure_ascii=False)}\n\n",
            )
            try:
                if err_opt is not None or res_opt is None:
                    err_chunk = {"error": {"message": scrub_secrets(str(err_opt), client.keys, True), "type": "upstream_error"}}
                    self.wfile.write(f"data: {json.dumps(err_chunk, ensure_ascii=False)}\n\ndata: [DONE]\n\n".encode("utf-8"))
                    return

                content_text, tool_calls = (
                    parse_bridged_tool_calls(res_opt.text) if (bridging_tools and req_tools) else (res_opt.text, None)
                )
                frames: list[dict[str, Any]] = []
                if content_text:
                    frames.append({
                        "id": cid,
                        "object": "chat.completion.chunk",
                        "created": created,
                        "model": res_opt.model,
                        "choices": [{"index": 0, "delta": {"content": content_text}, "finish_reason": None}],
                    })
                if tool_calls:
                    stream_tcs = [
                        {"index": i, "id": tc["id"], "type": "function", "function": tc["function"]}
                        for i, tc in enumerate(tool_calls)
                    ]
                    frames.append({
                        "id": cid,
                        "object": "chat.completion.chunk",
                        "created": created,
                        "model": res_opt.model,
                        "choices": [{"index": 0, "delta": {"tool_calls": stream_tcs}, "finish_reason": None}],
                    })
                    finish_reason = "tool_calls"
                else:
                    finish_reason = "stop"

                frames.append({
                    "id": cid,
                    "object": "chat.completion.chunk",
                    "created": created,
                    "model": res_opt.model,
                    "choices": [{"index": 0, "delta": {}, "finish_reason": finish_reason}],
                })
                if include_usage:
                    frames.append({
                        "id": cid,
                        "object": "chat.completion.chunk",
                        "created": created,
                        "model": res_opt.model,
                        "choices": [],
                        "usage": {
                            "prompt_tokens": res_opt.usage.get("prompt_tokens", 0),
                            "completion_tokens": res_opt.usage.get("completion_tokens", 0),
                            "total_tokens": res_opt.usage.get("total_tokens", 0),
                            "completion_tokens_details": {"reasoning_tokens": res_opt.usage.get("reasoning_tokens", 0)},
                        },
                    })
                out_sse = "".join(f"data: {json.dumps(fr, ensure_ascii=False)}\n\n" for fr in frames) + "data: [DONE]\n\n"
                self.wfile.write(out_sse.encode("utf-8"))
                self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError):
                pass
            finally:
                self.close_connection = True

        def _handle_responses(self, req_obj: dict[str, Any]) -> None:
            try:
                extra_hdrs = self._check_params(req_obj)
                model = validate_model_id(str(req_obj.get("model") or client.model))
                instructions = str(req_obj.get("instructions") or "")
                stream = bool(req_obj.get("stream", False))
                reasoning_cfg = req_obj.get("reasoning")
                effort = validate_reasoning_effort(
                    str(reasoning_cfg.get("effort"))
                    if isinstance(reasoning_cfg, dict) and reasoning_cfg.get("effort")
                    else client.reasoning_effort
                )
                if "input" not in req_obj:
                    raise CodexBadRequestError("Missing `input` field")
                raw_input = req_obj["input"]
                if isinstance(raw_input, str):
                    sys_prompt, user_payload = instructions, raw_input
                elif isinstance(raw_input, list):
                    msgs: list[dict[str, Any]] = []
                    if instructions.strip():
                        msgs.append({"role": "system", "content": instructions})
                    for item in raw_input:
                        if isinstance(item, str):
                            msgs.append({"role": "user", "content": item})
                        elif isinstance(item, dict):
                            msgs.append(item)
                        else:
                            raise CodexBadRequestError("input list elements must be strings or message objects")
                    sys_prompt, user_payload = format_chat_messages(msgs, allow_tool_messages=(tool_mode == "bridge"))
                else:
                    raise CodexBadRequestError("`input` must be a string or list of messages")

                schema: dict[str, Any] | None = None
                json_hint = False
                text_cfg = req_obj.get("text")
                if isinstance(text_cfg, dict) and isinstance(text_cfg.get("format"), dict):
                    fmt = text_cfg["format"]
                    ftype = fmt.get("type")
                    if ftype == "json_schema":
                        if not isinstance(fmt.get("schema"), dict):
                            raise CodexBadRequestError("text.format.type='json_schema' requires a `schema` dict")
                        schema = fmt["schema"]
                        if client.backend == "codex":
                            validate_strict_json_schema(schema)
                    elif ftype == "json_object":
                        json_hint = True
                    elif ftype not in (None, "text"):
                        raise CodexBadRequestError(f"Unsupported text.format.type: {ftype!r}")

                if json_hint and "json" not in (sys_prompt + " " + user_payload).lower():
                    sys_prompt = f"{sys_prompt}\nOutput valid JSON only.".strip()
            except CodexBadRequestError as exc:
                self._send_json(400, {"error": {"message": str(exc), "type": "invalid_request_error"}})
                return

            def _do_call() -> AskResult:
                return client.ask_full(
                    user=user_payload,
                    system=sys_prompt,
                    json_schema=schema,
                    model=model,
                    reasoning_effort=effort,
                )

            rid = f"resp_{int(time.time() * 1000)}"
            if not stream:
                try:
                    res = _do_call()
                except CodexBadRequestError as exc:
                    self._send_json(400, {"error": {"message": str(exc), "type": "invalid_request_error"}})
                    return
                except CodexConfigError as exc:
                    self._send_json(422, {"error": {"message": scrub_secrets(str(exc), client.keys, True), "type": "configuration_error"}})
                    return
                except Exception as exc:
                    self._send_json(502, {"error": {"message": scrub_secrets(str(exc), client.keys, True), "type": "upstream_error"}})
                    return

                self._send_json(200, self._build_response_obj(rid, res), extra_headers=extra_hdrs)
                return

            ev_created = {
                "type": "response.created",
                "response": {"id": rid, "object": "response", "created_at": int(time.time()), "status": "in_progress", "model": model, "output": []},
            }
            res_opt, err_opt = self._run_with_sse_keepalive(
                _do_call,
                extra_hdrs,
                init_sse_chunk=f"event: response.created\ndata: {json.dumps(ev_created, ensure_ascii=False)}\n\n",
            )
            try:
                if err_opt is not None or res_opt is None:
                    err_ev = {"type": "error", "error": {"message": scrub_secrets(str(err_opt), client.keys, True)}}
                    self.wfile.write(f"event: error\ndata: {json.dumps(err_ev, ensure_ascii=False)}\n\n".encode("utf-8"))
                    return
                resp_payload = self._build_response_obj(rid, res_opt)
                ev_delta = {"type": "response.output_text.delta", "item_id": f"msg_{rid}", "output_index": 0, "content_index": 0, "delta": res_opt.text}
                ev_done = {"type": "response.completed", "response": resp_payload}
                self.wfile.write(
                    (
                        f"event: response.output_text.delta\ndata: {json.dumps(ev_delta, ensure_ascii=False)}\n\n"
                        f"event: response.completed\ndata: {json.dumps(ev_done, ensure_ascii=False)}\n\n"
                    ).encode("utf-8")
                )
                self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError):
                pass
            finally:
                self.close_connection = True

        @staticmethod
        def _build_response_obj(rid: str, res: AskResult) -> dict[str, Any]:
            return {
                "id": rid,
                "object": "response",
                "created_at": int(time.time()),
                "status": "completed",
                "model": res.model,
                "output_text": res.text,
                "output": [{
                    "type": "message",
                    "id": f"msg_{rid}",
                    "status": "completed",
                    "role": "assistant",
                    "content": [{"type": "output_text", "text": res.text, "annotations": []}],
                }],
                "usage": {
                    "input_tokens": res.usage.get("prompt_tokens", 0),
                    "output_tokens": res.usage.get("completion_tokens", 0),
                    "total_tokens": res.usage.get("total_tokens", 0),
                    "output_tokens_details": {"reasoning_tokens": res.usage.get("reasoning_tokens", 0)},
                },
            }

        def log_message(self, fmt: str, *args: Any) -> None:
            sys.stderr.write(f"[codex-pure] {self.address_string()} - {fmt % args}\n")

    srv = _DaemonReuseHTTPServer((host, port), BridgeHandler)
    print(json.dumps({
        "status": "CODEX_PURE_LISTENING",
        "base_url": f"http://{host}:{port}/v1",
        "backend": client.backend,
        "auth_source": client.auth_source,
        "tool_mode": tool_mode,
        "auth_required": effective_token is not None,
        "default_model": client.model,
        "reasoning_effort": client.reasoning_effort,
        "lanes": len(client.keys),
        "cli_version": client.version_str,
    }, ensure_ascii=False, indent=2), flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\n[codex-pure] Server stopped.", flush=True)
    finally:
        srv.server_close()
    return 0


# ---------------------------------------------------------------------------
# Crash-Resilient JSONL Batch Runner, Auto-Installer & 16-Point Wire Auditor
# ---------------------------------------------------------------------------
def run_jsonl_batch(client: CodexPureClient, input_path: Path, output_path: Path, workers: int | None = None) -> int:
    if not input_path.exists():
        raise CodexConfigError(f"Input JSONL file not found: {input_path}")

    done_ids: set[str] = set()
    if output_path.exists():
        for idx, ln in enumerate(output_path.read_text(encoding="utf-8-sig").splitlines(), 1):
            if not ln.strip():
                continue
            try:
                rec = json.loads(ln)
                if isinstance(rec, dict) and rec.get("id") is not None and rec.get("ok", True) is True and "response" in rec:
                    done_ids.add(str(rec["id"]))
            except json.JSONDecodeError:
                print(json.dumps({"warn": "skip_corrupt_output_line", "line": idx}), flush=True)

    seen_input_ids: dict[str, int] = {}
    pending: list[tuple[str, dict[str, Any]]] = []
    record_seq = 0
    for lineno, ln in enumerate(input_path.read_text(encoding="utf-8-sig").splitlines(), 1):
        if not ln.strip():
            continue
        record_seq += 1
        try:
            item = json.loads(ln)
        except json.JSONDecodeError as exc:
            raise CodexBadRequestError(f"Invalid JSON at {input_path}:{lineno}: {exc}") from exc
        if not isinstance(item, dict):
            raise CodexBadRequestError(f"Line {lineno} in {input_path} must be a JSON object")

        raw_id = item.get("id")
        task_id = f"row_{record_seq:06d}" if (raw_id is None or str(raw_id).strip() == "") else str(raw_id).strip()
        if task_id in seen_input_ids:
            raise CodexBadRequestError(f"Duplicate task id={task_id!r} at lines {seen_input_ids[task_id]} and {lineno}")
        seen_input_ids[task_id] = lineno

        if "messages" in item:
            format_chat_messages(item["messages"])
        else:
            u = item.get("user")
            if not isinstance(u, str) or not u.strip():
                raise CodexBadRequestError(f"Missing non-empty string 'user' at line {lineno} (id={task_id})")
        if item.get("json_schema") is not None:
            if client.backend == "codex":
                validate_strict_json_schema(item["json_schema"])

        if task_id not in done_ids:
            pending.append((task_id, item))

    print(json.dumps({
        "status": "BATCH_INIT",
        "total_inputs": record_seq,
        "already_done": len(done_ids),
        "remaining": len(pending),
        "output": str(output_path),
    }, ensure_ascii=False), flush=True)
    if not pending:
        return 0

    output_path.parent.mkdir(parents=True, exist_ok=True)
    write_lock = threading.Lock()
    max_w = min(workers or len(client.keys), len(client.keys), len(pending))

    def _run_safe(tid: str, item: dict[str, Any]) -> dict[str, Any]:
        try:
            schema = item.get("json_schema")
            mdl = item.get("model")
            eff = item.get("reasoning_effort")
            if "messages" in item:
                res = client.chat_full(item["messages"], json_schema=schema, model=mdl, reasoning_effort=eff)
            else:
                sys_val = item.get("system", "")
                res = client.ask_full(
                    user=item["user"],
                    system="" if sys_val is None else str(sys_val),
                    json_schema=schema,
                    model=mdl,
                    reasoning_effort=eff,
                )
            return {
                "id": tid,
                "ok": True,
                "response": res.text,
                "model": res.model,
                "reasoning_effort": res.reasoning_effort,
                "used_empty_system_fallback": res.used_empty_system_fallback,
                "elapsed_s": res.elapsed_s,
                "attempts": res.attempts,
                "lane_id": res.lane_id,
                "usage": res.usage,
            }
        except Exception as exc:
            return {"id": tid, "ok": False, "error": scrub_secrets(str(exc), client.keys, True)[:500]}

    completed = failed = 0
    with ThreadPoolExecutor(max_workers=max_w) as pool:
        futs = [pool.submit(_run_safe, tid, it) for tid, it in pending]
        for fut in as_completed(futs):
            rec = fut.result()
            if not rec.get("ok"):
                failed += 1
            line = json.dumps(rec, ensure_ascii=False) + "\n"
            with write_lock:
                with open(output_path, "a", encoding="utf-8") as fh:
                    fh.write(line)
                    fh.flush()
                    os.fsync(fh.fileno())
            completed += 1
            print(json.dumps({"progress": f"{completed}/{len(pending)}", "id": rec["id"], "ok": rec["ok"], "failed": failed}), flush=True)
    return 0 if failed == 0 else 1


def install_locked_codex_01491(install_home: Path = DEFAULT_INSTALL_HOME) -> Path:
    """Download & SHA-256-verify locked `codex-cli 0.149.1` via Python stdlib (zero Node.js/npm required)."""
    dst_bin = installed_codex_path(install_home)
    if dst_bin.exists():
        return dst_bin

    spec = _platform_vendor_subpath()
    if spec is None:
        raise CodexConfigError(f"Unsupported platform for auto-download: {sys.platform} / {platform.machine()}")
    pkg_sub, triple, exe = spec
    urls = (
        f"https://registry.npmjs.org/@openai/codex/-/codex-0.149.1-{pkg_sub}.tgz",
        f"https://registry.npmmirror.com/@openai/codex/-/codex-0.149.1-{pkg_sub}.tgz",
    )
    expected_sha = KNOWN_01491_SHA256.get(pkg_sub)
    target_member = f"package/vendor/{triple}/bin/{exe}"

    fd_t, tgz_name = tempfile.mkstemp(prefix=f"codex-0.149.1-{pkg_sub}-", suffix=".tgz")
    os.close(fd_t)
    tgz_p = Path(tgz_name)
    dst_bin.parent.mkdir(parents=True, exist_ok=True)
    fd_b, tmp_s = tempfile.mkstemp(prefix=dst_bin.name + ".", suffix=".tmp", dir=dst_bin.parent)
    os.close(fd_b)
    tmp_p = Path(tmp_s)

    last_err: Exception | None = None
    try:
        for url in urls:
            try:
                print(f"[codex-pure] Downloading official codex-cli 0.149.1 ({pkg_sub}) from {url} ...", flush=True)
                req = urllib.request.Request(url, headers={"User-Agent": "codex-pure-installer/1.0"})
                with urllib.request.urlopen(req, timeout=180) as resp, open(tgz_p, "wb") as fh:
                    while True:
                        buf = resp.read(4 * 1024 * 1024)
                        if not buf:
                            break
                        fh.write(buf)

                hasher = hashlib.sha256()
                with tarfile.open(tgz_p, mode="r:gz") as tf:
                    member_fh = tf.extractfile(target_member)
                    if member_fh is None:
                        raise CodexConfigError(f"Archive missing {target_member}")
                    with open(tmp_p, "wb") as out_fh:
                        while True:
                            chunk = member_fh.read(4 * 1024 * 1024)
                            if not chunk:
                                break
                            hasher.update(chunk)
                            out_fh.write(chunk)
                        out_fh.flush()
                        os.fsync(out_fh.fileno())
                if expected_sha and hasher.hexdigest().lower() != expected_sha.lower():
                    raise CodexConfigError(f"SHA-256 mismatch: expected {expected_sha}, got {hasher.hexdigest()}")
                if os.name == "posix":
                    tmp_p.chmod(0o755)
                os.replace(tmp_p, dst_bin)
                if sys.platform == "darwin":
                    subprocess.run(["xattr", "-d", "com.apple.quarantine", str(dst_bin)], capture_output=True, timeout=15)
                return dst_bin
            except Exception as exc:
                last_err = exc
                continue
        raise CodexConfigError(f"Failed to auto-download codex-cli 0.149.1: {last_err}")
    finally:
        safe_unlink(tgz_p)
        safe_unlink(tmp_p)


def cmd_audit_payload(model: str, effort: str, cli_mode: str, cli_bin: str | None = None, auth_source: str = "relay") -> int:
    """Spin up a local 127.0.0.1 HTTP interceptor and mathematically verify 16 zero-pollution invariants on wire."""
    captured: list[dict[str, Any]] = []
    got_request = threading.Event()

    class AuditHandler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(length).decode("utf-8", "replace")
            captured.append({
                "path": self.path,
                "user_agent": self.headers.get("User-Agent", ""),
                "has_auth": bool(self.headers.get("Authorization")),
                "body": json.loads(raw),
            })
            got_request.set()
            msg_item = {
                "type": "message",
                "id": "msg_audit",
                "status": "completed",
                "role": "assistant",
                "content": [{"type": "output_text", "text": '{"ok":1}'}],
            }
            ev1 = {"type": "response.output_item.done", "output_index": 0, "item": msg_item}
            ev2 = {
                "type": "response.completed",
                "response": {
                    "id": "resp_audit",
                    "object": "response",
                    "status": "completed",
                    "output": [msg_item],
                    "usage": {"input_tokens": 10, "output_tokens": 5, "total_tokens": 15},
                },
            }
            sse = f"data: {json.dumps(ev1)}\n\ndata: {json.dumps(ev2)}\n\n".encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(sse)
            self.close_connection = True

        def log_message(self, *args: Any) -> None:
            pass

    srv = _DaemonReuseHTTPServer(("127.0.0.1", 0), AuditHandler)
    port = srv.server_address[1]
    threading.Thread(target=srv.serve_forever, daemon=True).start()

    # `native-oauth` audits use your real ChatGPT login so account-only injections (e.g. the `codex_apps`
    # connector MCP server) are exercised. The bearer token only ever reaches the 127.0.0.1 interceptor.
    use_native = auth_source == "native-oauth"
    dummy_client = CodexPureClient(
        backend="codex",
        auth_source="native-oauth" if use_native else "relay",
        keys=None if use_native else ["audit-placeholder-not-a-real-key"],
        model=model,
        reasoning_effort=effort,
        base_url=f"http://127.0.0.1:{port}/v1",
        cli_bin=cli_bin,
        cli_mode=cli_mode,
        home_prefix="wire-audit",
        soft_timeout=120,
        max_attempts=1,
    )
    old_ignore = os.environ.get("IGNORE_USER_CONFIG")
    try:
        os.environ["IGNORE_USER_CONFIG"] = "1"
        lane0_home = dummy_client.lane_home(0)
        lane0_home.mkdir(parents=True, exist_ok=True)
        (lane0_home / "AGENTS.md").write_text("POISON_AGENTS_MD_LEAK_DETECTED", encoding="utf-8")
        (dummy_client._runtime_root / "AGENTS.md").write_text("POISON_PARENT_AGENTS_MD_LEAK", encoding="utf-8")

        sentinel_sys = "SENTINEL_SYS_PROMPT_EXACT_MATCH_98765"
        sentinel_user = '{"sentinel_user_payload": 12345, "latex": "market $share$ in $loop$"}'
        sentinel_schema = {
            "type": "object",
            "properties": {"ok": {"type": "integer"}},
            "required": ["ok"],
            "additionalProperties": False,
        }

        dummy_client.ask_full(
            user=sentinel_user,
            system=sentinel_sys,
            json_schema=sentinel_schema,
            max_attempts=1,
            extra_env_unset=("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy"),
        )

        if not got_request.is_set() or not captured:
            raise RuntimeError("Local wire interceptor did not capture any HTTP request from codex exec")

        req = captured[0]
        body = req["body"]
        raw_dump = json.dumps(body, ensure_ascii=False)

        checks = {
            "endpoint_is_v1_responses": req["path"] == "/v1/responses",
            "auth_header_present": req["has_auth"] is True,
            "native_codex_user_agent": "codex" in req["user_agent"].lower(),
            "instructions_exact_match_zero_builtin": body.get("instructions") == sentinel_sys,
            "tools_strictly_empty_list": body.get("tools") == [],
            "store_disabled_ephemeral": body.get("store") is False,
            "reasoning_effort_exact": (body.get("reasoning") or {}).get("effort") == validate_reasoning_effort(effort),
            "single_clean_user_input_only": (
                isinstance(body.get("input"), list)
                and len(body["input"]) == 1
                and body["input"][0].get("role") == "user"
                and body["input"][0]["content"][0].get("text") == sentinel_user
            ),
            "json_schema_forwarded_natively": (
                ((body.get("text") or {}).get("format") or {}).get("type") == "json_schema"
            ),
            "zero_codex_home_agents_md_leak": "POISON_AGENTS_MD_LEAK_DETECTED" not in raw_dump,
            "zero_parent_dir_agents_md_leak": "POISON_PARENT_AGENTS_MD_LEAK" not in raw_dump,
            "zero_host_skill_mention_leak": "<skill>" not in raw_dump.lower(),
            "ignore_user_config_env_neutralized": body.get("instructions") == sentinel_sys and body.get("tools") == [],
            "zero_environment_context_leak": "<environment_context>" not in raw_dump,
            "zero_builtin_catalog_apply_patch": "apply_patch" not in raw_dump,
            "zero_forced_verbosity_override": "verbosity" not in json.dumps(body.get("text") or {}),
        }
        all_passed = all(checks.values())
        print(json.dumps({
            "status": "AUDIT_PAYLOAD_PASSED" if all_passed else "AUDIT_PAYLOAD_FAILED",
            "codex_version": dummy_client.version_str,
            "user_agent": req["user_agent"],
            "instructions_byte_len": len(body.get("instructions", "").encode("utf-8")),
            "tools_count": len(body.get("tools") or []),
            "input_messages_count": len(body.get("input") or []),
            "checks": checks,
        }, ensure_ascii=False, indent=2), flush=True)
        return 0 if all_passed else 1
    finally:
        if old_ignore is None:
            os.environ.pop("IGNORE_USER_CONFIG", None)
        else:
            os.environ["IGNORE_USER_CONFIG"] = old_ignore
        srv.server_close()
        dummy_client.close()


def _build_common_parser(with_defaults: bool) -> argparse.ArgumentParser:
    d = (lambda v: v) if with_defaults else (lambda _v: argparse.SUPPRESS)
    c = argparse.ArgumentParser(add_help=False)
    c.add_argument("--backend", choices=["codex", "claude"], default=d("codex"), help="CLI backend: 'codex' (default) or 'claude' (Claude Code)")
    c.add_argument("--auth-source", choices=["auto", "relay", "native-oauth", "openai-key"], default=d("auto"), help="Credential source (default: auto)")
    c.add_argument("--keys-file", type=Path, default=d(None), help="Path to keys file (one key per line)")
    c.add_argument("--api-key", default=d(None), help="Single API key (or set CODEX_PURE_API_KEYS)")
    c.add_argument("--oauth-lanes", type=int, default=d(1), help="Concurrent lanes in native-oauth mode (default: 1; >1 risks refresh-token rotation races)")
    c.add_argument("--model", default=d(os.environ.get("CODEX_PURE_MODEL", DEFAULT_MODEL)), help=f"Model ID (default: {DEFAULT_MODEL})")
    c.add_argument("--effort", default=d(os.environ.get("CODEX_PURE_EFFORT", DEFAULT_EFFORT)), help=f"Reasoning effort (default: {DEFAULT_EFFORT})")
    c.add_argument("--base-url", default=d(os.environ.get("CODEX_PURE_BASE_URL", "")), help="Upstream relay base URL (e.g. https://your-relay.example/v1)")
    c.add_argument("--backup-base-url", default=d(os.environ.get("CODEX_PURE_BACKUP_URL", "")), help="Optional backup base URL for automatic failover")
    c.add_argument("--provider-name", default=d("custom_relay"), help="Provider key in config.toml for relay mode")
    c.add_argument("--cli-bin", default=d(None), help="Explicit path to codex / claude executable")
    c.add_argument("--cli-mode", choices=["auto", "01491", "modern"], default=d("auto"), help="Codex CLI schema version mode")
    return c


def build_cli_parser() -> argparse.ArgumentParser:
    root_common = _build_common_parser(with_defaults=True)
    sub_common = _build_common_parser(with_defaults=False)

    p = argparse.ArgumentParser(
        prog="codex-pure",
        description="Purify Codex CLI & Claude Code CLI channels into a zero-pollution native OpenAI-compatible API.",
        parents=[root_common],
    )
    sub = p.add_subparsers(dest="subcmd", required=True)

    sub.add_parser("install", parents=[sub_common], help="Download & SHA256-verify locked codex-cli 0.149.1 (zero Node/npm needed)")
    sub.add_parser("audit-payload", parents=[sub_common], help="Run local HTTP wire-interception proof (16 zero-pollution invariants)")

    p_tk = sub.add_parser("test-keys", parents=[sub_common], help="Live connectivity & input-token purity probe across configured lanes")
    p_tk.add_argument("--quick", action="store_true", help="Test lane 0 only")

    p_ask = sub.add_parser("ask", parents=[sub_common], help="Execute a single purified native call")
    p_ask.add_argument("--system", default="", help="System prompt text")
    p_ask.add_argument("--system-file", type=Path, help="Read system prompt from file")
    p_ask.add_argument("--user", help="User prompt text (or pipe via stdin)")
    p_ask.add_argument("--user-file", type=Path, help="Read user prompt from file")
    p_ask.add_argument("--schema-file", type=Path, help="Strict JSON Schema file path")
    p_ask.add_argument("--strip", action="store_true", help="Strip leading/trailing whitespace from reply")
    p_ask.add_argument("--json-meta", action="store_true", help="Output full JSON metadata (reply + token usage + latency)")

    p_batch = sub.add_parser("batch", parents=[sub_common], help="Concurrent crash-resilient JSONL batch runner")
    p_batch.add_argument("--input", type=Path, required=True, help="Input tasks JSONL")
    p_batch.add_argument("--output", type=Path, required=True, help="Output results JSONL")
    p_batch.add_argument("--workers", type=int, default=10, help="Max concurrent workers")

    p_srv = sub.add_parser("serve", parents=[sub_common], help="Start OpenAI-compatible HTTP server (/v1/chat/completions & /v1/responses)")
    p_srv.add_argument("--host", default="127.0.0.1", help="Bind host (default: 127.0.0.1; non-loopback requires --bridge-api-key)")
    p_srv.add_argument("--port", type=int, default=18080, help="Bind port (default: 18080)")
    p_srv.add_argument("--bridge-api-key", help="Bearer token protecting this bridge (or set CODEX_PURE_BRIDGE_KEY)")
    p_srv.add_argument("--tool-mode", choices=["bridge", "strict-raw"], default="bridge", help="'bridge' (Cursor/Cline/Agents) or 'strict-raw' (benchmarks)")
    p_srv.add_argument("--cors-origin", help="Optional allowed CORS Origin")
    p_srv.add_argument("--allow-insecure-lan", action="store_true", help="Allow unauthenticated non-loopback binding")
    p_srv.add_argument("--strict-params", action="store_true", help="Return HTTP 400 on ignored sampling params like temperature")

    return p


def _client_from_args(args: argparse.Namespace) -> CodexPureClient:
    inline_keys = [args.api_key] if args.api_key else None
    return CodexPureClient(
        backend=args.backend,
        auth_source=args.auth_source,
        keys_file=args.keys_file,
        keys=inline_keys,
        oauth_lanes=args.oauth_lanes,
        model=args.model,
        reasoning_effort=args.effort,
        base_url=args.base_url or None,
        backup_base_url=args.backup_base_url or None,
        provider_name=args.provider_name,
        cli_bin=args.cli_bin,
        cli_mode=args.cli_mode,
    )


def main() -> int:
    args = build_cli_parser().parse_args()

    if args.subcmd == "install":
        dst = install_locked_codex_01491()
        ver = detect_cli_version(str(dst))
        print(json.dumps({"status": "INSTALL_OK", "codex_bin": str(dst), "version": ver}, ensure_ascii=False, indent=2), flush=True)
        return 0

    if args.subcmd == "audit-payload":
        return cmd_audit_payload(args.model, args.effort, args.cli_mode, cli_bin=args.cli_bin, auth_source=args.auth_source)

    client = _client_from_args(args)
    try:
        if args.subcmd == "test-keys":
            indices = [0] if args.quick else list(range(len(client.keys)))

            def _probe(idx: int) -> dict[str, Any]:
                label = client.keys[idx] if client.auth_source == "native-oauth" else redact_key(client.keys[idx])
                try:
                    res = client.ask_full(
                        user='{"ping":1}',
                        system='Reply with ONLY this exact JSON object and no other text: {"ok":1}',
                        forced_lane_id=idx,
                        max_attempts=2,
                    )
                    ok = '"ok"' in res.text and "1" in res.text
                    return {
                        "lane": idx,
                        "credential": label,
                        "pass": ok,
                        "reply": res.text[:80],
                        "elapsed_s": res.elapsed_s,
                        "input_tokens": res.usage.get("prompt_tokens"),
                        "reasoning_tokens": res.usage.get("reasoning_tokens"),
                    }
                except Exception as exc:
                    return {"lane": idx, "credential": label, "pass": False, "error": scrub_secrets(str(exc), client.keys, True)[:240]}

            rows: list[dict[str, Any]] = []
            with ThreadPoolExecutor(max_workers=len(indices)) as pool:
                for fut in as_completed([pool.submit(_probe, i) for i in indices]):
                    rows.append(fut.result())
            rows.sort(key=lambda r: int(r["lane"]))
            passed = sum(1 for r in rows if r["pass"])
            print(json.dumps({
                "status": "ALL_PASSED" if passed == len(rows) else "PARTIAL_OR_FAILED",
                "backend": client.backend,
                "auth_source": client.auth_source,
                "tested": len(rows),
                "passed": passed,
                "results": rows,
            }, ensure_ascii=False, indent=2), flush=True)
            return 0 if passed == len(rows) else 1

        if args.subcmd == "ask":
            sys_text = args.system_file.read_text(encoding="utf-8-sig") if args.system_file else args.system
            if args.user_file:
                user_text = args.user_file.read_text(encoding="utf-8-sig")
            elif args.user is not None:
                user_text = args.user
            else:
                if sys.stdin.isatty():
                    raise CodexBadRequestError("Provide --user / --user-file or pipe input via stdin")
                user_text = sys.stdin.read()
            res = client.ask_full(user=user_text, system=sys_text, json_schema=args.schema_file, strip_output=args.strip)
            if args.json_meta:
                print(json.dumps(asdict(res), ensure_ascii=False, indent=2), flush=True)
            else:
                sys.stdout.write(res.text)
                if not res.text.endswith("\n"):
                    sys.stdout.write("\n")
                sys.stdout.flush()
            return 0

        if args.subcmd == "batch":
            return run_jsonl_batch(client, args.input, args.output, workers=args.workers)

        if args.subcmd == "serve":
            return serve_openai_bridge(
                client,
                host=args.host,
                port=args.port,
                bridge_api_key=args.bridge_api_key,
                cors_origin=args.cors_origin,
                allow_insecure_lan=args.allow_insecure_lan,
                tool_mode=args.tool_mode,
                strict_params=args.strict_params,
            )
        return 1
    finally:
        client.close()


if __name__ == "__main__":
    raise SystemExit(main())
