"""JSON-RPC helpers for the Codex App Server protocol."""

import json
import queue
import re
import time
from dataclasses import dataclass
from typing import Optional


@dataclass
class RunResult:
    content: str = ""
    tool_call: Optional[dict] = None
    tool_request_id: object = None


class AppServerError(RuntimeError):
    pass


class RateLimitError(AppServerError):
    status_code = 429

    def __init__(self, retry_after=60):
        self.retry_after = max(1, int(retry_after))
        super().__init__(f"Codex 后端限流（429），请在约 {self.retry_after} 秒后重试。")


class SessionBusyError(AppServerError):
    status_code = 503
    retry_after = 5


def raise_turn_error(error, fatal=True):
    text = error if isinstance(error, str) else json.dumps(error, ensure_ascii=False)
    if re.search(r"\b429\b|rateLimitExceeded|usageLimitExceeded", text):
        delay = re.search(r"(?:retry[-_ ]?after[\s:=\"]+|\bin\s+)(\d+(?:\.\d+)?)\s*(?:s(?:ec(?:onds)?)?\b|[,}])", text, re.I)
        raise RateLimitError(float(delay[1]) if delay else 60)
    if fatal:
        raise AppServerError(error.get("message", text) if isinstance(error, dict) else text)


def read_lines(stream, output):
    for line in stream:
        output.put(line)
    output.put(None)


def send(proc, payload):
    proc.stdin.write(json.dumps(payload, ensure_ascii=False) + "\n")
    proc.stdin.flush()


def start_thread(proc, output, cwd, tools, model, timeout):
    params = {
        "cwd": cwd,
        "ephemeral": True, "serviceName": "code-agent-gateway",
    }
    if tools:
        params["dynamicTools"] = tools
    if model:
        params["model"] = model
    send(proc, {"method": "thread/start", "id": 1, "params": params})
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        message = next_message(output, deadline)
        if message.get("id") == 1:
            raise_rpc_error(message)
            thread_id = message.get("result", {}).get("thread", {}).get("id")
            if thread_id:
                return thread_id
            raise AppServerError("thread/start did not return a thread id")
    raise AppServerError("thread/start timed out")


def list_models(proc, output, timeout):
    deadline = time.monotonic() + timeout
    request_id, cursor, models = 100, None, []
    while time.monotonic() < deadline:
        params = {"includeHidden": False}
        if cursor:
            params["cursor"] = cursor
        send(proc, {
            "method": "model/list", "id": request_id, "params": params,
        })
        while time.monotonic() < deadline:
            message = next_message(output, deadline)
            if message.get("id") != request_id:
                continue
            raise_rpc_error(message)
            result = message.get("result", {})
            models.extend(
                item["id"] for item in result.get("data", [])
                if isinstance(item, dict) and item.get("id")
            )
            cursor = result.get("nextCursor")
            break
        if not cursor:
            return list(dict.fromkeys(models))
        request_id += 1
    raise AppServerError("model/list timed out")


def await_turn(output, timeout, on_delta=None, include_progress=False):
    deadline = time.monotonic() + timeout
    final_messages, unknown_messages, phases, streamed_ids = [], [], {}, set()
    visible, visible_ids = [], set()

    def publish(item_id, text):
        if not text:
            return
        if item_id not in visible_ids:
            if visible:
                visible.append("\n\n")
                if on_delta:
                    on_delta("\n\n")
            visible_ids.add(item_id)
        visible.append(text)
        if on_delta:
            on_delta(text)

    def content():
        if include_progress:
            return "".join(visible)
        return "\n".join(x for x in (final_messages or unknown_messages) if x)

    while time.monotonic() < deadline:
        message = next_message(output, deadline)
        if message.get("id") == 2:
            raise_rpc_error(message)
        method, params = message.get("method"), message.get("params", {})
        if method == "error":
            raise_turn_error(params.get("error") or "Codex turn failed", fatal=not params.get("willRetry", False))
        if method == "item/tool/call":
            return RunResult(content=content() if include_progress else "\n".join(final_messages), tool_call={
                "id": params.get("callId"), "name": params.get("tool"),
                "arguments": params.get("arguments", {}),
            }, tool_request_id=message.get("id"))
        item = params.get("item", {})
        if method == "item/started" and item.get("type") == "agentMessage":
            phases[item.get("id")] = item.get("phase")
        if method == "item/agentMessage/delta":
            item_id, delta = params.get("itemId"), params.get("delta", "")
            if include_progress and delta:
                # Public agent messages only; reasoning events are never exposed.
                publish(item_id, delta)
                streamed_ids.add(item_id)
            elif on_delta and delta and phases.get(item_id) == "final_answer":
                on_delta(delta)
                streamed_ids.add(item_id)
        if method == "item/completed" and item.get("type") == "agentMessage":
            target = final_messages if item.get("phase") == "final_answer" else unknown_messages
            target.append(item.get("text", ""))
            if include_progress and item.get("id") not in streamed_ids:
                publish(item.get("id"), item.get("text", ""))
            elif not include_progress and on_delta and item.get("text") and item.get("phase") == "final_answer":
                if item.get("id") not in streamed_ids:
                    on_delta(item["text"])
        if method == "turn/completed":
            turn = params.get("turn", {})
            if turn.get("status") == "failed":
                raise_turn_error(turn.get("error") or "Codex turn failed")
            return RunResult(content=content())
    raise AppServerError("Codex turn timed out")


def next_message(output, deadline):
    try:
        line = output.get(timeout=max(0.1, min(1.0, deadline - time.monotonic())))
    except queue.Empty:
        return {}
    if line is None:
        raise AppServerError("Codex app-server exited unexpectedly")
    try:
        return json.loads(line)
    except json.JSONDecodeError:
        return {}


def raise_rpc_error(message):
    if message.get("error"):
        raise_turn_error(message["error"])
