#!/usr/bin/env python3
"""Example 1: Pure Python native invocation (Official Codex OAuth or Any Relay Multi-Key Pool)."""
from __future__ import annotations

from codex_pure import CodexPureClient


def main() -> None:
    # Mode A: Official Codex ChatGPT Plus/Pro/Team login (`~/.codex/auth.json` from `codex login`):
    # client = CodexPureClient(auth_source="native-oauth", model="gpt-5.6-terra", reasoning_effort="high")

    # Mode B: Any Codex relay channel with 1..N keys in `keys.txt`:
    client = CodexPureClient(
        auth_source="auto",
        model="gpt-5.6-terra",
        reasoning_effort="high",
    )

    # 1. Single-turn with exact custom system prompt (0 built-in Codex prompt characters)
    res = client.ask_full(
        user="Compute 17 * 23. Output the integer only.",
        system="You are a deterministic calculator. Output digits only.",
    )
    print("[1. Exact System]:", res.text, "| Billed Usage:", res.usage)

    # 2. Zero-word empty system prompt (`\u200b` placeholder, zero language priming)
    res_empty = client.ask_full("Summarize Nash equilibrium in under 15 words.")
    print("[2. Empty System]:", res_empty.text, "| Fallback used:", res_empty.used_empty_system_fallback)

    # 3. Strict JSON Schema structured output (native Responses API `text.format`)
    schema = {
        "type": "object",
        "properties": {
            "action": {"type": "string", "enum": ["BUY", "HOLD", "SELL"]},
            "confidence": {"type": "number"},
        },
        "required": ["action", "confidence"],
        "additionalProperties": False,
    }
    structured = client.ask(
        user="Asset fundamental value is 1.35 while market price is 1.02.",
        system="Return structured decision JSON.",
        json_schema=schema,
    )
    print("[3. Strict JSON Schema]:", structured)


if __name__ == "__main__":
    main()
