"""Public protocol and provider lifecycle contracts."""

import os
import signal
import subprocess
import sys
import time
import unittest
from unittest.mock import Mock, patch

os.environ.setdefault("CAG_CLIENT_ID", "test-client")
os.environ.setdefault("CAG_CREDENTIALS_PATH", "/tmp/cag-contract-missing.json")
os.environ.setdefault("CAG_DEVICE_ID_PATH", "/tmp/cag-contract-device")
os.environ.setdefault("CAG_LOG_DIR", "/tmp/cag-contract-logs")

from codex_bridge.appserver import AppServerPool
from codex_bridge.chat import build_input
from codex_bridge.process import AppServerProcess, _child_environment
from codex_bridge.protocol import RunResult
from codex_bridge.protocol import start_thread
from gateway.compat import chat_to_response, responses_to_chat
from gateway.config import GatewayConfig
from gateway.http.routes import RouteMixin
from gateway.provider.health import UpstreamHealth


class ResponsesContractTests(unittest.TestCase):
    def test_request_maps_instructions_reasoning_and_tools(self):
        body = {
            "model": "codex-sol",
            "instructions": "Be concise",
            "input": "hello",
            "max_output_tokens": 64,
            "reasoning": {"effort": "high"},
            "tools": [{
                "type": "function",
                "name": "lookup",
                "description": "Lookup a value",
                "parameters": {"type": "object"},
            }],
        }
        chat = responses_to_chat(body)
        self.assertEqual(chat["messages"][0]["role"], "system")
        self.assertEqual(chat["messages"][1]["content"], "hello")
        self.assertEqual(chat["max_tokens"], 64)
        self.assertEqual(chat["reasoning_effort"], "high")
        self.assertEqual(chat["tools"][0]["function"]["name"], "lookup")

    def test_chat_completion_maps_to_response(self):
        chat = {
            "choices": [{"message": {
                "role": "assistant", "content": "OK",
            }}],
            "usage": {
                "prompt_tokens": 2,
                "completion_tokens": 1,
                "total_tokens": 3,
            },
        }
        response = chat_to_response(chat, {"model": "codex-sol"})
        self.assertEqual(response["object"], "response")
        self.assertEqual(response["output"][0]["content"][0]["text"], "OK")
        self.assertEqual(response["usage"]["total_tokens"], 3)


class ImageInputContractTests(unittest.TestCase):
    def test_chat_images_keep_order_detail_and_history_markers(self):
        url = "data:image/png;base64,dGVzdA=="
        inputs = build_input([
            {"role": "user", "content": [
                {"type": "text", "text": "first"},
                {"type": "image_url", "image_url": {"url": url, "detail": "high"}},
            ]},
            {"role": "user", "content": [
                {"type": "image_url", "image_url": "https://example.com/second.png"},
            ]},
        ])
        self.assertIn("[附图 1", inputs[0]["text"])
        self.assertIn("[附图 2", inputs[0]["text"])
        self.assertEqual(inputs[1], {"type": "image", "url": url, "detail": "high"})
        self.assertEqual(inputs[2]["url"], "https://example.com/second.png")

    def test_responses_images_survive_conversion(self):
        for image in (
            {"type": "input_image", "image_url": "data:image/png;base64,dGVzdA==", "detail": "original"},
            {"type": "input_image", "file_id": "file-test", "detail": "low"},
        ):
            with self.subTest(image=image):
                for items in ([image], [{"role": "user", "content": [image]}]):
                    chat = responses_to_chat({"input": items})
                    actual = build_input(chat["messages"])[1]
                    self.assertEqual(actual["detail"], image["detail"])
                    if "file_id" in image:
                        self.assertEqual(actual["fileId"], image["file_id"])
                    else:
                        self.assertEqual(actual["url"], image["image_url"])

    def test_invalid_image_is_not_silently_dropped(self):
        for image in (
            {"type": "image_url", "image_url": "file:///tmp/private.png"},
            {"type": "input_image"},
            {"type": "input_image", "image_url": "https://example.com/a.png", "detail": "invalid"},
        ):
            with self.subTest(image=image), self.assertRaises(ValueError):
                build_input([{"role": "user", "content": [image]}])

    def test_process_passes_multimodal_input_to_turn_start(self):
        inputs = [{"type": "text", "text": "read"}, {"type": "image", "url": "https://example.com/a.png"}]
        process = AppServerProcess()
        with patch.object(process, "start"), \
                patch("codex_bridge.process.start_thread", return_value="thread-a"), \
                patch("codex_bridge.process.send") as send, \
                patch("codex_bridge.process.await_turn", return_value=RunResult(content="done")):
            process.run(inputs, "/tmp")
        self.assertEqual(send.call_args.args[1]["params"]["input"], inputs)


class ConfigurationContractTests(unittest.TestCase):
    def test_legacy_prefix_is_not_read(self):
        with patch.dict(os.environ, {
            "CAG_CLIENT_ID": "",
            "KCP_CLIENT_ID": "legacy-value",
        }):
            config = GatewayConfig.from_env()
        self.assertEqual(config.client_id, "")
        config.validate()


class FakeProcess:
    starts = 0

    def __init__(self):
        self.proc = None
        self._alive = False
        self.completed_turns = 0

    @property
    def alive(self):
        return self._alive

    def start(self):
        if not self._alive:
            self._alive = True
            FakeProcess.starts += 1

    def run(self, prompt, cwd, **_kwargs):
        self.start()
        return prompt, cwd

    def close(self):
        self._alive = False


class ProcessPoolTests(unittest.TestCase):
    def test_codex_thread_inherits_local_permissions(self):
        with patch("codex_bridge.protocol.send") as send, patch(
            "codex_bridge.protocol.next_message",
            return_value={"id": 1, "result": {"thread": {"id": "thread-1"}}},
        ):
            self.assertEqual(
                start_thread(Mock(), Mock(), "/tmp", None, None, 1),
                "thread-1",
            )
        params = send.call_args.args[1]["params"]
        self.assertNotIn("sandbox", params)
        self.assertNotIn("approvalPolicy", params)

    def test_codex_proxy_is_scoped_to_child_environment(self):
        proxy = "http://127.0.0.1:7897"
        with patch.dict(os.environ, {"CAG_CODEX_PROXY": proxy}):
            child_env = _child_environment()
        self.assertEqual(child_env["HTTPS_PROXY"], proxy)
        self.assertEqual(child_env["https_proxy"], proxy)

    def test_process_is_reused_between_requests(self):
        FakeProcess.starts = 0
        with patch("codex_bridge.appserver.AppServerProcess", FakeProcess):
            pool = AppServerPool(1)
            self.assertEqual(pool.run("one", "/tmp"), ("one", "/tmp"))
            self.assertEqual(pool.run("two", "/tmp"), ("two", "/tmp"))
            self.assertEqual(FakeProcess.starts, 1)
            self.assertEqual(pool.stats()["processes"], 1)
            pool.close()

    def test_process_rotates_after_request_limit(self):
        FakeProcess.starts = 0
        with patch("codex_bridge.appserver.AppServerProcess", FakeProcess):
            pool = AppServerPool(1, max_turns=2)
            self.assertEqual(pool.run("one", "/tmp"), ("one", "/tmp"))
            self.assertEqual(pool.run("two", "/tmp"), ("two", "/tmp"))
            self.assertEqual(pool.stats()["processes"], 0)
            self.assertEqual(pool.run("three", "/tmp"), ("three", "/tmp"))
            self.assertEqual(FakeProcess.starts, 2)
            pool.close()

    @unittest.skipUnless(os.name == "posix", "requires process groups")
    def test_close_stops_child_process_group(self):
        script = (
            "import subprocess, sys, time; "
            "child = subprocess.Popen([sys.executable, '-c', "
            "'import time; time.sleep(60)'], start_new_session=True); "
            "print(child.pid, flush=True); time.sleep(60)"
        )
        parent = subprocess.Popen(
            [sys.executable, "-c", script], stdout=subprocess.PIPE,
            text=True, start_new_session=True,
        )
        child_pid = int(parent.stdout.readline().strip())
        process = AppServerProcess()
        process.proc = parent
        process._process_group = parent.pid
        try:
            process.close()
            self.assertIsNotNone(parent.poll())
            for _ in range(20):
                state = subprocess.run(
                    ["ps", "-p", str(child_pid), "-o", "stat="],
                    capture_output=True, text=True, check=False,
                ).stdout.strip()
                if not state or state.startswith("Z"):
                    break
                time.sleep(0.05)
            self.assertTrue(not state or state.startswith("Z"), state)
        finally:
            try:
                os.killpg(parent.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            if parent.poll() is None:
                parent.kill()
            parent.wait()


class ProviderHealthTests(unittest.TestCase):
    def test_codex_failure_degrades_combined_health(self):
        health = UpstreamHealth(codex_probe=lambda: False)
        health._check_interval = 1
        health._do_probe = lambda: "healthy"
        self.assertFalse(health.check())
        self.assertTrue(health.is_ready())
        self.assertEqual(
            health.provider_status(), {"kimi": True, "codex": False}
        )


class PublicRouteTests(unittest.TestCase):
    def test_root_returns_service_discovery_without_forwarding(self):
        calls = []
        route = RouteMixin()
        route.path = "/"
        route._json = lambda status, payload: calls.append((status, payload))
        route._forward = lambda method: self.fail(f"forwarded {method}")

        route.do_GET()

        self.assertEqual(calls[0][0], 200)
        self.assertEqual(calls[0][1]["health"], "/healthz")
        self.assertEqual(calls[0][1]["models"], "/v1/models")

    def test_json_response_treats_broken_pipe_as_client_reset(self):
        route = RouteMixin()
        route.send_response = Mock()
        route.send_header = Mock()
        route.end_headers = Mock()
        route.wfile = Mock()
        route.wfile.write.side_effect = BrokenPipeError
        route.logger = Mock()
        route.metrics = Mock()

        route._json(200, {"status": "ok"})

        route.metrics.record_client_reset.assert_called_once_with()


if __name__ == "__main__":
    unittest.main()
