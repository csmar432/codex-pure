"""Unit and local protocol-bridge tests for codex-pure (zero external dependencies)."""
from __future__ import annotations

import json
import socket
import threading
import time
import unittest
import urllib.error
import urllib.request

from codex_pure.core import (
    AskResult,
    CodexBadRequestError,
    TOOL_CALL_CLOSE,
    TOOL_CALL_OPEN,
    format_chat_messages,
    parse_bridged_tool_calls,
    scrub_secrets,
    serve_openai_bridge,
    validate_base_url,
    validate_model_id,
    validate_reasoning_effort,
    validate_strict_json_schema,
)


class _FakeClient:
    """Deterministic fake client for testing the OpenAI HTTP Bridge without external binaries."""

    backend = "codex"
    auth_source = "relay"
    model = "gpt-5.4"
    reasoning_effort = "high"
    version_str = "codex-cli 0.149.1-test"
    keys = ["test-placeholder-not-a-real-key"]

    def __init__(self, delay_s: float = 0.0, reply_text: str = '{"ok": 1}') -> None:
        self.delay_s = delay_s
        self.reply_text = reply_text
        self.last_user = ""
        self.last_system = ""

    def ask_full(self, user: str, system: str = "", **kwargs) -> AskResult:
        self.last_user = user
        self.last_system = system
        if self.delay_s > 0:
            time.sleep(self.delay_s)
        return AskResult(
            text=self.reply_text,
            model=kwargs.get("model") or self.model,
            reasoning_effort=kwargs.get("reasoning_effort") or self.reasoning_effort,
            effective_system=system or "\u200b",
            used_empty_system_fallback=not bool(system.strip()),
            elapsed_s=self.delay_s,
            attempts=1,
            lane_id=0,
            backend="codex",
            auth_source="relay",
            base_url="http://127.0.0.1/v1",
            usage={"prompt_tokens": 28, "completion_tokens": 8, "reasoning_tokens": 12, "total_tokens": 36},
        )


class TestCodexPureCore(unittest.TestCase):
    def test_whitelist_validators_block_toml_injection(self) -> None:
        self.assertEqual(validate_model_id("gpt-6.1-sol"), "gpt-6.1-sol")
        with self.assertRaises(CodexBadRequestError):
            validate_model_id('gpt-5"\n[features]\nshell_tool = true\n')
        with self.assertRaises(CodexBadRequestError):
            validate_reasoning_effort('max"\nmodel = "evil')
        with self.assertRaises(CodexBadRequestError):
            validate_base_url('https://api.example.com/v1"\n')

    def test_secret_scrubbing_handles_full_and_sliced_keys(self) -> None:
        # Synthetic key assembled at runtime so no key-shaped literal lives in the repo.
        secret = "sk-" + "TEST" * 10 + "FAKE"
        raw = f"Auth failed for {secret} and tail {secret[-22:]}"
        cleaned = scrub_secrets(raw, [secret], strict_opaque=True)
        self.assertNotIn(secret, cleaned)
        self.assertNotIn(secret[-20:], cleaned)

    def test_strict_json_schema_validation(self) -> None:
        good = {
            "type": "object",
            "properties": {"x": {"type": "number"}},
            "required": ["x"],
            "additionalProperties": False,
        }
        validate_strict_json_schema(good)

        missing_ap = {"type": "object", "properties": {"x": {"type": "number"}}, "required": ["x"]}
        with self.assertRaises(CodexBadRequestError):
            validate_strict_json_schema(missing_ap)

        missing_req = {"type": "object", "properties": {"x": {"type": "number"}}, "required": [], "additionalProperties": False}
        with self.assertRaises(CodexBadRequestError):
            validate_strict_json_schema(missing_req)

    def test_single_turn_passthrough_is_byte_exact(self) -> None:
        sys_p, usr_p = format_chat_messages([
            {"role": "system", "content": "Exact system."},
            {"role": "user", "content": "  indented line\nsecond line  "},
        ])
        self.assertEqual(sys_p, "Exact system.")
        self.assertEqual(usr_p, "  indented line\nsecond line  ")

    def test_multimodal_rejected_explicitly(self) -> None:
        with self.assertRaises(CodexBadRequestError):
            format_chat_messages([
                {"role": "user", "content": [{"type": "image_url", "image_url": {"url": "https://example.com/a.png"}}]}
            ])

    def test_tool_calling_bridge_roundtrip(self) -> None:
        tools = [{"type": "function", "function": {"name": "read_file", "parameters": {"type": "object"}}}]
        sys_p, usr_p = format_chat_messages(
            [
                {"role": "system", "content": "You are Cursor."},
                {"role": "user", "content": "Read main.py"},
                {
                    "role": "assistant",
                    "content": None,
                    "tool_calls": [{"id": "call_1", "type": "function", "function": {"name": "read_file", "arguments": '{"path":"main.py"}'}}],
                },
                {"role": "tool", "tool_call_id": "call_1", "content": "print('hi')"},
            ],
            allow_tool_messages=True,
            tools=tools,
        )
        self.assertIn("You are Cursor.", sys_p)
        self.assertIn("read_file", sys_p)
        self.assertIn("[id=call_1]", usr_p)

        model_raw = f'{TOOL_CALL_OPEN}\n[{{"name": "read_file", "arguments": {{"path": "util.py"}}}}]\n{TOOL_CALL_CLOSE}'
        rem, calls = parse_bridged_tool_calls(model_raw)
        self.assertIsNone(rem)
        assert calls is not None
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0]["function"]["name"], "read_file")
        self.assertEqual(json.loads(calls[0]["function"]["arguments"]), {"path": "util.py"})

    def test_multi_message_turn_keeps_tool_call_block(self) -> None:
        """Codex may emit a tool-call message and then keep talking in the same turn; keep the tool call."""
        from codex_pure.core import CodexPureClient

        block = f'{TOOL_CALL_OPEN}\n[{{"name":"read_file","arguments":{{"path":"src/app.py"}}}}]\n{TOOL_CALL_CLOSE}'
        events = "\n".join([
            json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": block}}),
            json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": "The tool returned nothing."}}),
            json.dumps({"type": "turn.completed", "usage": {"input_tokens": 10, "output_tokens": 5}}),
        ])
        _usage, errors, has_msg, text = CodexPureClient._parse_codex_json_events(events)
        self.assertTrue(has_msg)
        self.assertEqual(errors, [])
        self.assertEqual(text, block)

        plain = "\n".join([
            json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": "first"}}),
            json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": "final answer"}}),
        ])
        self.assertEqual(CodexPureClient._parse_codex_json_events(plain)[3], "final answer")

    def test_http_bridge_sse_keepalive_and_tool_calls(self) -> None:
        fake_tool_reply = f'{TOOL_CALL_OPEN}\n[{{"name": "search", "arguments": {{"q": "codex"}}}}]\n{TOOL_CALL_CLOSE}'
        fake = _FakeClient(delay_s=0.18, reply_text=fake_tool_reply)

        s = socket.socket()
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
        s.close()

        t = threading.Thread(
            target=serve_openai_bridge,
            kwargs={
                "client": fake,
                "host": "127.0.0.1",
                "port": port,
                "bridge_api_key": "secret-token",
                "tool_mode": "bridge",
                "keepalive_interval_s": 0.05,
            },
            daemon=True,
        )
        t.start()
        time.sleep(0.15)

        # 1. Unauthorized request must return 401
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            urllib.request.urlopen(f"http://127.0.0.1:{port}/v1/models", timeout=3)
        self.assertEqual(ctx.exception.code, 401)

        # 2. Authorized streaming tool-call request must emit `: keep-alive` + `tool_calls` delta + usage frame
        req = urllib.request.Request(
            f"http://127.0.0.1:{port}/v1/chat/completions",
            data=json.dumps({
                "model": "gpt-5.4",
                "stream": True,
                "stream_options": {"include_usage": True},
                "messages": [{"role": "user", "content": "Search codex"}],
                "tools": [{"type": "function", "function": {"name": "search", "parameters": {"type": "object"}}}],
            }).encode("utf-8"),
            headers={"Content-Type": "application/json", "Authorization": "Bearer secret-token"},
        )
        raw_sse = urllib.request.urlopen(req, timeout=5).read().decode("utf-8")
        self.assertIn(": keep-alive", raw_sse)
        self.assertIn('"tool_calls"', raw_sse)
        self.assertIn('"finish_reason": "tool_calls"', raw_sse)
        self.assertIn('"choices": []', raw_sse)
        self.assertIn("data: [DONE]", raw_sse)


if __name__ == "__main__":
    unittest.main()
