#!/usr/bin/env python3
"""Example 2: Connecting standard OpenAI SDK / Agents (with Function Tool-Calling!) to `codex-pure serve`."""
from __future__ import annotations

import json
import urllib.request


def demo_tool_calling_http(port: int = 18080) -> None:
    """Demonstrates standard OpenAI `tools` -> `tool_calls` bridging for Cursor / Cline / LangChain Agents."""
    payload = {
        "model": "gpt-5.6-terra",
        "messages": [
            {"role": "user", "content": "What is the current weather in Tokyo?"},
        ],
        "tools": [
            {
                "type": "function",
                "function": {
                    "name": "get_weather",
                    "description": "Fetch live weather for a given city.",
                    "parameters": {
                        "type": "object",
                        "properties": {"city": {"type": "string"}},
                        "required": ["city"],
                    },
                },
            }
        ],
        "tool_choice": "auto",
    }
    req = urllib.request.Request(
        f"http://127.0.0.1:{port}/v1/chat/completions",
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json", "Authorization": "Bearer local"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=600) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    print(json.dumps(data["choices"][0], ensure_ascii=False, indent=2))


if __name__ == "__main__":
    demo_tool_calling_http()
