"""In-process Codex provider backed by the local Codex App Server."""

import os
import threading
import time

from codex_bridge.appserver import (
    AppServerError, discover_models, pool_stats, probe_codex, run_codex,
)
from codex_bridge.chat import build_input, detect_cwd, dynamic_tools
from codex_bridge.responses import completion
from codex_bridge.sessions import SessionManager, session_key
from codex_bridge.protocol import RateLimitError


MODEL_MAP = {
    "codex-local": ("gpt-5.6-sol", "high"),
    "codex-spark": ("gpt-5.3-codex-spark", "high"),
    "codex-sol": ("gpt-5.6-sol", "high"),
    # 2026-12-01: 与客户端 models.json 的默认思考强度保持一致
    "codex/gpt-6.2-sol": ("gpt-6.2-sol", "medium"),
    "codex/gpt-6.2-astra": ("gpt-6.2-astra", "medium"),
    "codex-terra": ("gpt-5.6-terra", "medium"),
    "codex-luna": ("gpt-5.6-luna", "low"),
}
PUBLIC_MODELS = ("codex-spark", "codex-sol", "codex-terra", "codex-luna")


class CodexProvider:
    def __init__(
        self, logger, queue_timeout=lambda: 30, request_timeout=lambda: 600
    ):
        self._logger = logger
        self._queue_timeout = queue_timeout
        self._request_timeout = request_timeout
        self._models = ()
        self._models_at = 0.0
        self._model_lock = threading.Lock()
        self._models_refreshing = False
        self.sessions = SessionManager(
            limit=max(1, int(os.environ.get("CAG_CODEX_SESSION_LIMIT", "30"))),
            ttl=max(1, int(os.environ.get("CAG_CODEX_SESSION_TTL", "900"))),
            logger=logger,
            replay_images=os.environ.get("CAG_CODEX_REPLAY_IMAGES", "1").lower() in {"1", "true", "yes"},
        )
        self._sessions_enabled = os.environ.get("CAG_CODEX_SESSIONS", "1").lower() in {"1", "true", "yes"}

    @staticmethod
    def handles(model):
        return isinstance(model, str) and (
            model in MODEL_MAP or model.startswith("codex/")
            or model.startswith("custom-local:codex/")
        )

    def model_records(self):
        discovered = self._discover_models()
        aliases = tuple(
            alias for alias in PUBLIC_MODELS
            if MODEL_MAP[alias][0] in discovered
        )
        names = tuple(dict.fromkeys(
            aliases + tuple(f"codex/{name}" for name in discovered)
        ))
        return [
            {"id": name, "object": "model", "owned_by": "openai"}
            for name in names
        ]

    def run(self, body, headers, on_delta=None):
        self.check_ready()
        messages = body.get("messages") or []
        requested = body.get("model") or "codex-sol"
        # 2026-12-01: 同时兼容新版 reasoning.effort 与旧版 reasoning_effort
        effort_hint = body.get("reasoning_effort")
        if not effort_hint:
            reasoning = body.get("reasoning")
            if isinstance(reasoning, dict):
                effort_hint = reasoning.get("effort")
        model, effort = self._resolve(requested, effort_hint)
        cwd = detect_cwd(messages, headers)
        tools = dynamic_tools(body.get("tools"))
        self._logger.info(
            "Codex request model=%s resolved=%s effort=%s cwd=%s",
            requested, model, effort, cwd,
        )
        key = session_key(body, headers, model, cwd) if self._sessions_enabled else None
        if key:
            result = self.sessions.run(
                key, messages, cwd, tools=tools, effort=effort, model=model,
                timeout=self._request_timeout(), queue_timeout=self._queue_timeout(),
                on_delta=on_delta,
            )
        else:
            try:
                result = run_codex(
                    build_input(messages), cwd, tools=tools, effort=effort,
                    model=model, timeout=self._request_timeout(),
                    pool_timeout=self._queue_timeout(), on_delta=on_delta,
                )
            except RateLimitError as error:
                self.sessions.mark_limited(error)
                raise
        return result, requested

    def check_ready(self):
        self.sessions.check_ready()

    def uses_sessions(self, headers):
        return self._sessions_enabled and any(
            isinstance(headers.get(key), str) and 0 < len(headers[key]) <= 512
            for key in ("x-conversation-id", "x-codex-session-id", "x-session-id")
        )

    def session_status(self):
        return {**self.sessions.status(), "enabled": self._sessions_enabled}

    def close(self):
        self.sessions.close()

    def complete(self, body, headers):
        result, requested = self.run(body, headers)
        return completion(result, requested)

    @staticmethod
    def health():
        return probe_codex()

    @staticmethod
    def status():
        return pool_stats()

    def warm_models(self):
        self._discover_models()

    @staticmethod
    def _resolve(requested, requested_effort):
        normalized = requested
        if normalized.startswith("custom-local:"):
            normalized = normalized[len("custom-local:"):]
        model, default_effort = MODEL_MAP.get(normalized, (None, "high"))
        if model is None:
            model = normalized.removeprefix("codex/") or "gpt-5.6-sol"
        return model, requested_effort or default_effort

    def _discover_models(self):
        with self._model_lock:
            if time.time() - self._models_at <= 60:
                return self._models
            if not self._models_refreshing:
                self._models_refreshing = True
                threading.Thread(
                    target=self._refresh_models, daemon=True,
                    name="codex-model-refresh",
                ).start()
            return self._models

    def _refresh_models(self):
        try:
            models = tuple(discover_models())
        except Exception as error:
            self._logger.warning("Codex model discovery skipped: %s", error)
            models = None
        with self._model_lock:
            if models is not None:
                self._models = models
                self._models_at = time.time()
            self._models_refreshing = False


__all__ = ["AppServerError", "CodexProvider"]
