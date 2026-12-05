"""Isolated, bounded background Codex windows for stateful chat clients."""

import hashlib
import json
import math
import threading
import time

from .chat import build_input, collect_images
from .process import AppServerProcess
from .protocol import AppServerError, RateLimitError, SessionBusyError


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False,
                                     separators=(",", ":")).encode()).hexdigest()


def message_hash(message):
    # Transport metadata and token-accounting fields do not change history.
    content = message.get("content") or ""
    if isinstance(content, list) and all(
        isinstance(p, dict) and p.get("type") in {"text", "input_text"}
        and isinstance(p.get("text", ""), str) for p in content
    ):
        # Clients can encode the same plain text as a string or text parts.
        # Match build_input's newline semantics, without normalizing images.
        content = "\n".join(p.get("text", "") for p in content)
    value = {"role": message.get("role"), "content": content}
    if message.get("is_error"):
        value["is_error"] = True
    if message.get("name"):
        value["name"] = message["name"]
    if message.get("tool_call_id"):
        value["tool_call_id"] = message["tool_call_id"]
    if message.get("tool_calls"):
        calls = []
        for call in message["tool_calls"]:
            fn = call.get("function", {})
            arguments = fn.get("arguments", {})
            if isinstance(arguments, str):
                try:
                    arguments = json.loads(arguments)
                except ValueError:
                    pass
            calls.append({"id": call.get("id"), "name": fn.get("name"),
                          "arguments": arguments})
        value["tool_calls"] = calls
    return digest(value)


def session_key(body, headers, model, cwd):
    conversation = next((headers.get(k) for k in (
        "x-conversation-id", "x-codex-session-id", "x-session-id"
    ) if headers.get(k)), None)
    if not isinstance(conversation, str) or not conversation.strip() or len(conversation) > 512:
        return None
    return digest([headers.get("authorization", ""), conversation,
                   headers.get("x-agent-type", ""), model, cwd])


def tool_content(content):
    if not isinstance(content, list):
        text = content if isinstance(content, str) else json.dumps(content, ensure_ascii=False)
        return [{"type": "inputText", "text": text}]
    result = []
    for part in content:
        if not isinstance(part, dict):
            result.append({"type": "inputText", "text": str(part)})
        elif part.get("type") in {"image_url", "input_image", "image"}:
            url = part.get("image_url") or part.get("url")
            if isinstance(url, dict):
                url = url.get("url")
            if not url and part.get("data"):
                url = f"data:{part.get('mimeType', 'image/png')};base64,{part['data']}"
            if not url:
                raise ValueError("Tool image output requires an image URL")
            result.append({"type": "inputImage", "imageUrl": url})
        else:
            result.append({"type": "inputText", "text": part.get("text") or json.dumps(part, ensure_ascii=False)})
    return result


class Window:
    def __init__(self):
        self.process = AppServerProcess()
        self.lock = threading.Lock()
        self.users = 0
        self.touched = time.monotonic()
        self.expected = []
        self.signature = None
        self.pending = None
        self.last_input = None
        self.last_result = None

    def reset(self):
        self.process.close()
        self.expected = []
        self.pending = None
        self.last_input = self.last_result = None


class SessionManager:
    def __init__(self, limit=30, ttl=900, logger=None, replay_images=True):
        self.limit, self.ttl, self.logger = limit, ttl, logger
        self.replay_images = replay_images
        self._lock = threading.Lock()
        self._windows = {}
        self._stop = threading.Event()
        self._cooldown_until = 0.0
        self._backoff = 60
        self._reset_reasons = {}
        self._counts = {"created": 0, "reused": 0, "reset": 0,
                        "expired": 0, "replayed": 0, "rate_limited": 0}
        threading.Thread(target=self._reaper, daemon=True, name="codex-session-reaper").start()

    def check_ready(self):
        with self._lock:
            remaining = math.ceil(self._cooldown_until - time.monotonic())
        if remaining > 0:
            raise RateLimitError(remaining)

    def mark_limited(self, error):
        with self._lock:
            now = time.monotonic()
            if now >= self._cooldown_until:
                delay = max(error.retry_after, self._backoff)
                self._cooldown_until = now + delay
                self._backoff = min(600, self._backoff * 2)
            elif error.retry_after > 60:
                self._cooldown_until = max(self._cooldown_until, now + error.retry_after)
            self._counts["rate_limited"] += 1
            error.retry_after = max(1, math.ceil(self._cooldown_until - now))

    def status(self):
        with self._lock:
            return {"enabled": True, "limit": self.limit, "idle_ttl_s": self.ttl,
                    "windows": len(self._windows),
                    "active": sum(w.users > 0 for w in self._windows.values()),
                    "waiting_for_tool": sum(w.pending is not None for w in self._windows.values()),
                    "cooldown_remaining_s": max(0, math.ceil(self._cooldown_until - time.monotonic())),
                    "reset_reasons": dict(self._reset_reasons),
                    **self._counts}

    def _reserve(self, key):
        retired = None
        with self._lock:
            window = self._windows.get(key)
            if window is None:
                if len(self._windows) >= self.limit:
                    candidates = [(k, w) for k, w in self._windows.items()
                                  if not w.users and w.pending is None]
                    if not candidates:
                        raise SessionBusyError("Codex 后台会话已满，请稍后重试。")
                    oldest, retired = min(candidates, key=lambda pair: pair[1].touched)
                    del self._windows[oldest]
                window = self._windows[key] = Window()
                self._counts["created"] += 1
            window.users += 1
        if retired:
            retired.process.close()
        return window

    def run(self, key, messages, cwd, tools=None, effort=None, model=None,
            timeout=900, queue_timeout=10, on_delta=None):
        self.check_ready()
        window = self._reserve(key)
        acquired = window.lock.acquire(timeout=min(10, queue_timeout))
        attempted = False
        try:
            if not acquired:
                raise SessionBusyError("同一 WorkBuddy 聊天仍有请求在执行，请稍后重试。")
            self.check_ready()
            signature = digest([tools, model, cwd])
            hashes = [message_hash(m) for m in messages]
            request_hash = digest([hashes, signature, effort])
            if window.process.alive and window.last_input == request_hash:
                with self._lock:
                    self._counts["replayed"] += 1
                if on_delta and window.last_result.content:
                    on_delta(window.last_result.content)
                return window.last_result
            continuing = (window.process.alive and window.signature == signature
                          and window.expected and hashes[:len(window.expected)] == window.expected)
            reason = ("new_window" if not window.expected else
                      "process_exited" if not window.process.alive else
                      "configuration_changed" if window.signature != signature else
                      "history_changed" if not continuing else None)
            delta = messages[len(window.expected):] if continuing else messages
            tool_reply = None
            if continuing and window.pending:
                call, rpc_id = window.pending
                if (len(delta) == 1 and delta[0].get("role") == "tool"
                        and delta[0].get("tool_call_id") == call["id"]):
                    tool_reply = (rpc_id, tool_content(delta[0].get("content", "")),
                                  not bool(delta[0].get("is_error", False)))
                else:
                    continuing = False
                    reason = "pending_tool_messages_changed"
            if not continuing or not delta:
                if window.expected:
                    reason = reason or "no_new_messages"
                    with self._lock:
                        self._counts["reset"] += 1
                        self._reset_reasons[reason] = self._reset_reasons.get(reason, 0) + 1
                    if self.logger:
                        prefix = next((i for i, (a, b) in enumerate(zip(hashes, window.expected)) if a != b),
                                      min(len(hashes), len(window.expected)))
                        self.logger.info("Codex window=%s reset_reason=%s common_prefix=%s expected_messages=%s input_messages=%s delta_roles=%s",
                            key[:12], reason, prefix, len(window.expected), len(messages),
                            [m.get("role") for m in delta[:5]])
                window.reset()
                continuing = False
                delta, tool_reply = messages, None
            else:
                with self._lock:
                    self._counts["reused"] += 1
            prompt = build_input(delta)
            if continuing:
                prompt[0]["text"] = prompt[0]["text"].replace(
                    "这是截至当前请求的完整对话记录", "以下仅为新增消息，之前的历史已保留在当前会话中")
                # Re-attach reference images from earlier turns. Incremental
                # messages contain no images, so without this the model loses
                # any screenshot the user is asking it to imitate.
                if self.replay_images:
                    current = {p.get("url") or p.get("fileId")
                               for p in prompt[1:] if isinstance(p, dict)}
                    replayed = [img for img in collect_images(messages)
                                if (img.get("url") or img.get("fileId")) not in current]
                    if replayed:
                        prompt[0]["text"] += (
                            "\n\n此前对话中出现过的参考图片随本轮一并附上，请继续对照它们完成任务。"
                        )
                        prompt.extend(replayed)
                        if self.logger:
                            self.logger.info(
                                "Codex window=%s replayed_images=%s (deduped from history)",
                                key[:12], len(replayed),
                            )
            attempted = True
            result = window.process.session_turn(
                prompt, cwd, tools=tools, effort=effort, model=model,
                timeout=timeout, on_delta=on_delta, tool_reply=tool_reply)
            if result.tool_call and result.tool_request_id is None:
                raise AppServerError("Codex tool request did not include a JSON-RPC id")
            assistant = {"role": "assistant", "content": result.content or ""}
            if result.tool_call:
                call = result.tool_call
                assistant["tool_calls"] = [{"id": call["id"], "type": "function",
                    "function": {"name": call["name"], "arguments": call.get("arguments", {})}}]
            window.expected = hashes + [message_hash(assistant)]
            window.signature = signature
            window.pending = (result.tool_call, result.tool_request_id) if result.tool_call else None
            window.last_input, window.last_result = request_hash, result
            with self._lock:
                if time.monotonic() >= self._cooldown_until:
                    self._backoff = 60
            if self.logger:
                self.logger.info("Codex window=%s action=%s thread=%s input_messages=%s delta_messages=%s pending_tool=%s",
                    key[:12], "continue" if continuing else "start", window.process.thread_id,
                    len(messages), len(delta), bool(window.pending))
                self.logger.info("Codex window=%s timing=%s", key[:12],
                                 json.dumps(getattr(window.process, "timings", {}), separators=(",", ":")))
            return result
        except RateLimitError as error:
            if attempted:
                window.reset()
                self.mark_limited(error)
            raise
        except Exception:
            if acquired:
                window.reset()
            raise
        finally:
            if acquired:
                window.lock.release()
            with self._lock:
                window.users -= 1
                window.touched = time.monotonic()

    def reap(self):
        with self._lock:
            now = time.monotonic()
            expired = [key for key, w in self._windows.items()
                       if not w.users and now - w.touched > self.ttl]
            retired = [self._windows.pop(key) for key in expired]
            self._counts["expired"] += len(retired)
        for window in retired:
            window.process.close()

    def _reaper(self):
        while not self._stop.wait(min(30, self.ttl)):
            self.reap()

    def close(self):
        self._stop.set()
        with self._lock:
            windows, self._windows = list(self._windows.values()), {}
        for window in windows:
            window.process.close()
