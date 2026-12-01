"""OpenAI-compatible HTTP delivery for the in-process Codex provider."""

import json
import time

from codex_bridge.responses import stream_chunk, stream_common, tool_call_delta
from gateway.provider import AppServerError


class CodexMixin:
    @staticmethod
    def _codex_error_payload(error):
        status = getattr(error, "status_code", 502)
        payload = {"message": str(error), "type": "rate_limit_error" if status == 429 else "codex_backend_error",
                   "code": "rate_limit_exceeded" if status == 429 else "codex_backend_error"}
        if hasattr(error, "retry_after"):
            payload["retry_after"] = error.retry_after
        return status, payload

    def _codex_preflight(self, model, started_at):
        try:
            self.context.codex_provider.check_ready()
            return True
        except AppServerError as error:
            status, payload = self._codex_error_payload(error)
            self.context.metrics.record_request(time.time() - started_at, status,
                                                model=model, provider="codex")
            self._json(status, {"error": payload}, {"Retry-After": getattr(error, "retry_after", 5)})
            return False

    def _forward_codex(self, body, started_at, request_id, client_ip):
        if not self._codex_preflight(body.get("model", ""), started_at):
            return
        config = self.context.config()
        lease, queue_wait = self.context.admission.acquire(config["queue_timeout"])
        if not lease:
            self.context.metrics.record_request(
                time.time() - started_at, 503, queue_wait,
                model=body.get("model", ""), provider="codex",
            )
            return self._send_error(
                503, "Gateway concurrency limit exceeded",
                {"Retry-After": str(min(120, config["upstream_timeout"]))},
            )
        with lease:
            return self._run_codex_request(
                body, started_at, request_id, client_ip, queue_wait
            )

    def _run_codex_request(
        self, body, started_at, request_id, client_ip, queue_wait
    ):
        headers = {key.lower(): value for key, value in self.headers.items()}
        try:
            if body.get("stream"):
                return self._stream_codex(
                    body, headers, started_at, request_id, queue_wait
                )
            payload = self.context.codex_provider.complete(body, headers)
            latency = time.time() - started_at
            self.context.metrics.record_request(
                latency, 200, queue_wait, model=body.get("model", ""),
                provider="codex",
            )
            self.context.logger.info(
                "[%s] %s -> 200 (codex) latency=%.2fs model=%s",
                request_id, client_ip, latency, body.get("model", "-"),
            )
            return self._json(200, payload)
        except (ValueError, json.JSONDecodeError) as error:
            return self._json(400, {
                "error": {"message": str(error), "type": "invalid_request_error"}
            })
        except AppServerError as error:
            status, payload = self._codex_error_payload(error)
            self.context.metrics.record_request(
                time.time() - started_at, status, queue_wait,
                model=body.get("model", ""), provider="codex",
            )
            return self._json(status, {"error": payload},
                              {"Retry-After": error.retry_after} if hasattr(error, "retry_after") else None)
        except Exception as error:
            self.context.metrics.record_request(
                time.time() - started_at, 500, queue_wait,
                model=body.get("model", ""), provider="codex",
            )
            self.context.logger.error(
                "[%s] Codex provider failed: %s", request_id, error, exc_info=True
            )
            return self._json(500, {
                "error": {"message": "Codex provider failed", "type": "internal_error"}
            })

    def _stream_codex(
        self, body, headers, started_at, request_id, queue_wait
    ):
        model = body.get("model") or "codex-sol"
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "close")
        self.end_headers()
        common = stream_common(model)
        self._write_sse(stream_chunk(common, {"role": "assistant", "content": ""}))
        try:
            result, _ = self.context.codex_provider.run(
                body, headers,
                on_delta=lambda text: self._write_sse(
                    stream_chunk(common, {"content": text})
                ),
            )
            if result.tool_call:
                self._write_sse(stream_chunk(common, tool_call_delta(result.tool_call)))
                finish = "tool_calls"
            else:
                finish = "stop"
            self._write_sse(stream_chunk(common, {}, finish))
            self.wfile.write(b"data: [DONE]\n\n")
            self.wfile.flush()
            self.context.metrics.record_request(
                time.time() - started_at, 200, queue_wait, model=model,
                provider="codex",
            )
        except (BrokenPipeError, ConnectionResetError):
            self.context.metrics.record_client_reset()
        except AppServerError as error:
            status, payload = self._codex_error_payload(error)
            self.context.metrics.record_request(
                time.time() - started_at, status, queue_wait, model=model,
                provider="codex",
            )
            self._write_sse({"error": payload})
            self.wfile.write(b"data: [DONE]\n\n")
            self.wfile.flush()
        self.context.logger.info(
            "[%s] Codex stream finished latency=%.2fs model=%s",
            request_id, time.time() - started_at, model,
        )

    def _write_sse(self, payload):
        data = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
        self.wfile.write(f"data: {data}\n\n".encode())
        self.wfile.flush()
