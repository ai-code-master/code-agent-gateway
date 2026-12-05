"""Background windows must preserve tool ownership and isolate conversations."""

import json
import queue
import threading
import time
import unittest
from unittest.mock import Mock, patch

from codex_bridge.protocol import RunResult, RateLimitError, SessionBusyError, await_turn
from codex_bridge.process import AppServerProcess
from codex_bridge.responses import stream_chunks
from codex_bridge.sessions import SessionManager, session_key, tool_content
from gateway.http.codex import CodexMixin


class FakeWindowProcess:
    instances = []

    def __init__(self):
        self.alive = False
        self.thread_id = None
        self.calls = []
        self.results = []
        self.instances.append(self)

    def close(self):
        self.alive = False
        self.thread_id = None

    def session_turn(self, prompt, cwd, **kwargs):
        self.alive = True
        self.thread_id = self.thread_id or f"thread-{len(self.calls)}"
        self.calls.append((prompt, kwargs))
        result = self.results.pop(0) if self.results else RunResult(content="OK")
        if isinstance(result, Exception):
            raise result
        return result


class WindowTests(unittest.TestCase):
    def setUp(self):
        FakeWindowProcess.instances = []
        self.patch = patch("codex_bridge.sessions.AppServerProcess", FakeWindowProcess)
        self.patch.start()
        self.manager = SessionManager(limit=3, ttl=900)
        self.addCleanup(self.patch.stop)
        self.addCleanup(self.manager.close)
        self.first = [{"role": "user", "content": "Remember blue"}]

    def run_chat(self, messages, key="A", **kwargs):
        return self.manager.run(key, messages, "/tmp", model="gpt-test", **kwargs)

    def test_same_window_sends_only_new_messages_and_replays_duplicate(self):
        result = self.run_chat(self.first)
        process = FakeWindowProcess.instances[0]
        messages = self.first + [{"role": "assistant", "content": result.content},
                                 {"role": "user", "content": "What color?"}]
        self.run_chat(messages)
        prompt = process.calls[1][0][0]["text"]
        self.assertNotIn("Remember blue", prompt)
        self.assertIn("What color?", prompt)
        self.assertEqual(len(FakeWindowProcess.instances), 1)
        self.run_chat(messages)
        self.assertEqual(len(process.calls), 2)
        self.assertEqual(self.manager.status()["replayed"], 1)

    def test_incremental_turn_replays_reference_images_from_history(self):
        image = {"type": "image_url", "image_url": {"url": "data:image/png;base64,AAAA"}}
        first = [{"role": "user", "content": [
            {"type": "text", "text": "Imitate this"}, image,
        ]}]
        result = self.run_chat(first)
        process = FakeWindowProcess.instances[0]
        first_prompt = process.calls[0][0]
        self.assertEqual(sum(1 for p in first_prompt if p.get("type") == "image"), 1)

        messages = first + [
            {"role": "assistant", "content": result.content},
            {"role": "user", "content": "Make it blue"},
        ]
        self.run_chat(messages)
        second_prompt = process.calls[1][0]
        images = [p for p in second_prompt if p.get("type") == "image"]
        self.assertEqual(len(images), 1)
        self.assertEqual(images[0]["url"], "data:image/png;base64,AAAA")
        self.assertIn("参考图片", second_prompt[0]["text"])
        self.assertNotIn("Imitate this", second_prompt[0]["text"])

    def test_replay_images_can_be_disabled(self):
        manager = SessionManager(limit=3, ttl=900, replay_images=False)
        self.addCleanup(manager.close)
        image = {"type": "image_url", "image_url": {"url": "data:image/png;base64,BBBB"}}
        first = [{"role": "user", "content": [
            {"type": "text", "text": "Imitate"}, image,
        ]}]
        result = manager.run("B", first, "/tmp", model="gpt-test")
        process = FakeWindowProcess.instances[-1]
        messages = first + [
            {"role": "assistant", "content": result.content},
            {"role": "user", "content": "More"},
        ]
        manager.run("B", messages, "/tmp", model="gpt-test")
        second_prompt = process.calls[1][0]
        self.assertEqual(sum(1 for p in second_prompt if p.get("type") == "image"), 0)

    def test_conversation_and_credential_isolation(self):
        base = {"authorization": "one", "x-conversation-id": "chat"}
        one = session_key({}, base, "model", "/tmp")
        two = session_key({}, {**base, "authorization": "two"}, "model", "/tmp")
        three = session_key({}, {**base, "x-conversation-id": "chat2"}, "model", "/tmp")
        self.assertEqual(len({one, two, three}), 3)
        self.assertIsNone(session_key({}, {"x-request-id": "unstable"}, "model", "/tmp"))
        self.run_chat(self.first, key=one)
        self.run_chat(self.first, key=two)
        self.assertEqual(len(FakeWindowProcess.instances), 2)

    def test_history_rewrite_and_tool_schema_change_reload_full_history(self):
        self.run_chat(self.first)
        process = FakeWindowProcess.instances[0]
        self.run_chat([{"role": "user", "content": "Remember red"}])
        self.assertIn("Remember red", process.calls[-1][0][0]["text"])
        self.assertEqual(self.manager.status()["reset"], 1)
        self.run_chat(self.first, tools=[{"changed": True}])
        self.assertEqual(self.manager.status()["reset"], 2)

    def test_text_part_roundtrip_keeps_window_but_real_text_change_resets(self):
        self.run_chat(self.first)
        messages = [{"role": "user", "content": [{"type": "input_text", "text": "Remember blue"}]},
                    {"role": "assistant", "content": [{"type": "text", "text": "OK"}]},
                    {"role": "user", "content": "continue"}]
        self.run_chat(messages)
        self.assertEqual(self.manager.status()["reused"], 1)
        self.assertEqual(self.manager.status()["reset"], 0)
        messages[0]["content"][0]["text"] = "Remember red"
        self.run_chat(messages)
        self.assertEqual(self.manager.status()["reset_reasons"], {"history_changed": 1})

    def test_progress_with_tool_call_matches_next_client_history(self):
        window = self.manager._reserve("A")
        window.users -= 1
        call = {"id": "call-p", "name": "lookup", "arguments": {}}
        window.process.results = [RunResult(content="Checking now.", tool_call=call, tool_request_id=4)]
        self.run_chat(self.first)
        messages = self.first + [{"role": "assistant", "content": "Checking now.", "tool_calls": [
            {"id": "call-p", "type": "function", "function": {"name": "lookup", "arguments": "{}"}}]},
            {"role": "tool", "tool_call_id": "call-p", "content": "found"}]
        self.run_chat(messages)
        self.assertEqual(self.manager.status()["reused"], 1)
        self.assertEqual(window.process.calls[-1][1]["tool_reply"][0], 4)

    def test_tool_result_continues_original_json_rpc_request(self):
        window = self.manager._reserve("A")
        window.users -= 1
        process = window.process
        call = {"id": "call-1", "name": "lookup", "arguments": {"query": "x"}}
        process.results = [RunResult(tool_call=call, tool_request_id=77), RunResult(content="done")]
        self.run_chat(self.first)
        messages = self.first + [{"role": "assistant", "content": None, "tool_calls": [
            {"id": "call-1", "type": "function", "function": {
                "name": "lookup", "arguments": '{ "query": "x" }'}}]},
            {"role": "tool", "tool_call_id": "call-1", "content": "found"}]
        self.assertEqual(self.run_chat(messages).content, "done")
        self.assertEqual(process.calls[1][1]["tool_reply"],
                         (77, [{"type": "inputText", "text": "found"}], True))
        self.assertEqual(self.manager.status()["waiting_for_tool"], 0)
        self.assertTrue(process.alive)

    def test_wrong_tool_result_is_never_sent_to_pending_call(self):
        window = self.manager._reserve("A")
        window.users -= 1
        process = window.process
        process.results = [RunResult(tool_call={"id": "correct", "name": "x", "arguments": {}}, tool_request_id=7)]
        self.run_chat(self.first)
        messages = self.first + [{"role": "tool", "tool_call_id": "wrong", "content": "bad"}]
        self.run_chat(messages)
        self.assertIsNone(process.calls[-1][1]["tool_reply"])

    def test_busy_window_is_not_evicted_or_used_concurrently(self):
        window = self.manager._reserve("A")
        window.users -= 1
        window.lock.acquire()
        try:
            with self.assertRaises(SessionBusyError):
                self.run_chat(self.first, queue_timeout=0.01)
            self.assertEqual(len(window.process.calls), 0)
        finally:
            window.lock.release()

    def test_reaper_leaves_active_windows_and_closes_idle_ones(self):
        self.run_chat(self.first)
        window = self.manager._windows["A"]
        window.touched -= 1000
        window.users = 1
        self.manager.reap()
        self.assertTrue(window.process.alive)
        window.users = 0
        self.manager.reap()
        self.assertFalse(window.process.alive)
        self.assertEqual(self.manager.status()["windows"], 0)

    def test_429_closes_only_affected_process_and_blocks_new_inference(self):
        self.run_chat(self.first, key="B")
        window = self.manager._reserve("A")
        window.users -= 1
        window.process.results = [RateLimitError(120)]
        with self.assertRaises(RateLimitError):
            self.run_chat(self.first)
        with self.assertRaises(RateLimitError):
            self.run_chat(self.first, key="C")
        self.assertTrue(self.manager._windows["B"].process.alive)
        self.assertFalse(window.process.alive)
        self.assertGreaterEqual(self.manager.status()["cooldown_remaining_s"], 119)


class ProtocolTests(unittest.TestCase):
    @staticmethod
    def progress_events(ending):
        events = queue.Queue()
        for event in [
            {"method": "item/started", "params": {"item": {
                "id": "progress", "type": "agentMessage", "phase": "commentary"}}},
            {"method": "item/reasoning/textDelta", "params": {"delta": "private reasoning"}},
            {"method": "item/agentMessage/delta", "params": {"itemId": "progress", "delta": "Checking now."}},
            {"method": "item/completed", "params": {"item": {
                "id": "progress", "type": "agentMessage", "phase": "commentary", "text": "Checking now."}}},
        ] + ending:
            events.put(json.dumps(event))
        return events

    def test_public_progress_is_delivered_before_tool_and_retained_in_result(self):
        events = self.progress_events([{"method": "item/tool/call", "id": 4, "params": {
            "callId": "call-p", "tool": "lookup", "arguments": {}}}])
        deltas = []
        result = await_turn(events, 1, deltas.append, include_progress=True)
        self.assertEqual(deltas, ["Checking now."])
        self.assertEqual(result.content, "".join(deltas))
        self.assertEqual(result.tool_request_id, 4)

    def test_progress_final_and_completed_fallback_match_stream_without_duplicates(self):
        ending = [
            {"method": "item/started", "params": {"item": {
                "id": "final", "type": "agentMessage", "phase": "final_answer"}}},
            {"method": "item/agentMessage/delta", "params": {"itemId": "final", "delta": "Done."}},
            {"method": "item/completed", "params": {"item": {
                "id": "final", "type": "agentMessage", "phase": "final_answer", "text": "Done."}}},
            {"method": "item/completed", "params": {"item": {
                "id": "fallback", "type": "agentMessage", "phase": "final_answer", "text": "Extra."}}},
            {"method": "turn/completed", "params": {"turn": {"status": "completed"}}},
        ]
        deltas = []
        result = await_turn(self.progress_events(ending), 1, deltas.append, include_progress=True)
        self.assertEqual(result.content, "Checking now.\n\nDone.\n\nExtra.")
        self.assertEqual(result.content, "".join(deltas))

    def test_progress_nonstreaming_result_matches_streaming_content(self):
        ending = [{"method": "turn/completed", "params": {"turn": {"status": "completed"}}}]
        result = await_turn(self.progress_events(ending), 1, include_progress=True)
        self.assertEqual(result.content, "Checking now.")

    def test_chunk_helper_keeps_progress_alongside_tool_call(self):
        result = RunResult(content="Checking now.", tool_call={
            "id": "call-p", "name": "lookup", "arguments": {}})
        chunks = list(stream_chunks(result, "codex/test"))
        deltas = [c["choices"][0]["delta"] for c in chunks]
        self.assertEqual("".join(d.get("content", "") for d in deltas), result.content)
        self.assertEqual(deltas[2]["tool_calls"][0]["id"], "call-p")
        self.assertEqual(chunks[-1]["choices"][0]["finish_reason"], "tool_calls")

    def test_retryable_429_notification_returns_immediately(self):
        events = queue.Queue()
        events.put(json.dumps({"method": "error", "params": {"willRetry": True,
            "error": {"message": "Retry after: 473 seconds", "codexErrorInfo": {
                "responseTooManyFailedAttempts": {"httpStatusCode": 429}}}}}))
        with self.assertRaises(RateLimitError) as caught:
            await_turn(events, 1)
        self.assertEqual(caught.exception.retry_after, 473)

    def test_transient_non_429_notification_can_still_recover(self):
        events = queue.Queue()
        events.put(json.dumps({"method": "error", "params": {
            "willRetry": True, "error": {"message": "Temporary connection reset"}}}))
        events.put(json.dumps({"method": "turn/completed", "params": {"turn": {"status": "completed"}}}))
        self.assertEqual(await_turn(events, 1).content, "")

    def test_persistent_process_starts_thread_once_and_replies_to_tool(self):
        process = AppServerProcess()
        with patch.object(process, "start"), patch("codex_bridge.process.start_thread", return_value="t") as start, \
                patch("codex_bridge.process.send") as send, \
                patch("codex_bridge.process.await_turn", return_value=RunResult(content="OK")):
            process.session_turn([{"type": "text", "text": "one"}], "/tmp")
            process.session_turn([{"type": "text", "text": "two"}], "/tmp")
            process.session_turn([], "/tmp", tool_reply=(42, [{"type": "inputText", "text": "found"}], True))
        self.assertEqual(start.call_count, 1)
        self.assertEqual(send.call_args.args[1], {"id": 42, "result": {
            "contentItems": [{"type": "inputText", "text": "found"}], "success": True}})

    def test_tool_images_keep_image_content(self):
        self.assertEqual(tool_content([{"type": "image_url", "image_url": {"url": "https://example.com/a.png"}}]),
                         [{"type": "inputImage", "imageUrl": "https://example.com/a.png"}])

    def test_cooldown_http_response_is_429_with_retry_after(self):
        handler = CodexMixin()
        handler.context = Mock()
        handler.context.codex_provider.check_ready.side_effect = RateLimitError(120)
        handler._json = Mock()
        self.assertFalse(handler._codex_preflight("codex/test", time.time()))
        self.assertEqual(handler._json.call_args.args[0], 429)
        self.assertEqual(handler._json.call_args.args[2], {"Retry-After": 120})


if __name__ == "__main__":
    unittest.main()
