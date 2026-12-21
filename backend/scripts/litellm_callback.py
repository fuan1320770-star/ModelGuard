"""LiteLLM callback adapter: forward every LiteLLM LLM call to ModelGuard.

Works in two modes:

1. LiteLLM Proxy custom logger (success + failure callbacks)::

       # config.yaml
       litellm_settings:
         callbacks: ["modelguard_callback.proxy_handler_instance"]

   with ``modelguard_callback.py`` on ``PYTHONPATH``. LiteLLM 1.114+ requires a
   CustomLogger *instance* in the callback list (a class name fails at startup).
   Older versions may use ``modelguard_callback.ModelGuardLogger``.

2. Plain Python callback function::

       import litellm
       from modelguard_callback import modelguard_callback
       litellm.callbacks = [modelguard_callback]

Environment:

- ``MODELGUARD_URL``        base URL of ModelGuard (default ``http://127.0.0.1:8000``)
- ``MODELGUARD_INGEST_KEY`` ModelGuard gateway API key (``mg_...``)
- ``MODELGUARD_TIMEOUT``    HTTP timeout in seconds (default ``5``)

Delivery is fire-and-forget on a daemon thread so a slow or unreachable
ModelGuard never blocks model calls; POST failures are logged and dropped.
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import threading
import urllib.error
import urllib.request
from datetime import UTC, datetime
from typing import Any

logger = logging.getLogger("modelguard.litellm")

try:  # LiteLLM is optional: the module also works as a plain callback helper.
    from litellm.integrations.custom_logger import CustomLogger as _CustomLogger
except Exception:  # pragma: no cover - litellm is not installed in this repo
    _CustomLogger = object  # type: ignore[assignment,misc]


def _iso(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        if value.tzinfo is None:
            value = value.replace(tzinfo=UTC)
        return value.astimezone(UTC).isoformat().replace("+00:00", "Z")
    return str(value)


def _jsonable(value: Any) -> Any:
    if value is None or isinstance(value, str | int | float | bool):
        return value
    if isinstance(value, dict):
        return {str(key): _jsonable(item) for key, item in value.items() if not key.startswith("_")}
    if isinstance(value, list | tuple):
        return [_jsonable(item) for item in value]
    if hasattr(value, "model_dump"):
        try:
            return _jsonable(value.model_dump())
        except Exception:  # noqa: BLE001 - fall through to repr
            pass
    if hasattr(value, "dict"):
        try:
            return _jsonable(value.dict())
        except Exception:  # noqa: BLE001
            pass
    return str(value)


def _safe_metadata(metadata: Any) -> dict[str, Any]:
    if not isinstance(metadata, dict):
        return {}
    keep = {
        "session_id",
        "trace_id",
        "status_code",
        "model_group",
        "custom_llm_provider",
        "user_api_key_alias",
        "user_api_key_user_id",
        "headers",
        "latency_ms",
        "stream",
    }
    result: dict[str, Any] = {}
    for key, value in metadata.items():
        if key in keep:
            if key == "headers" and isinstance(value, dict):
                lowered = {str(k).lower(): str(v) for k, v in value.items()}
                if "x-modelguard-session" in lowered:
                    result["session_id"] = lowered["x-modelguard-session"]
            else:
                result[key] = _jsonable(value)
    return result


def build_logging_payload(
    kwargs: dict[str, Any],
    response_obj: Any = None,
    start_time: Any = None,
    end_time: Any = None,
    *,
    failed: bool = False,
    exception: BaseException | None = None,
) -> dict[str, Any]:
    """Convert a LiteLLM callback invocation into a StandardLoggingPayload-like dict."""
    metadata = (
        kwargs.get("litellm_params", {}).get("metadata") if isinstance(kwargs.get("litellm_params"), dict) else None
    )
    metadata = metadata or kwargs.get("metadata") or {}
    usage = None
    if response_obj is not None:
        if isinstance(response_obj, dict):
            usage = response_obj.get("usage")
        elif hasattr(response_obj, "usage"):
            usage = _jsonable(getattr(response_obj, "usage", None))
            if hasattr(usage, "model_dump"):
                usage = usage.model_dump()
    if not isinstance(usage, dict):
        usage = kwargs.get("usage") if isinstance(kwargs.get("usage"), dict) else {}
    error = str(exception or kwargs.get("exception") or "") or None
    payload: dict[str, Any] = {
        "id": kwargs.get("litellm_call_id") or kwargs.get("litellm_trace_id"),
        "litellm_call_id": kwargs.get("litellm_call_id"),
        "litellm_trace_id": kwargs.get("litellm_trace_id"),
        "call_type": kwargs.get("call_type") or "completion",
        "model": kwargs.get("model"),
        "model_group": kwargs.get("model_group") or kwargs.get("model"),
        "custom_llm_provider": kwargs.get("custom_llm_provider"),
        "api_base": kwargs.get("litellm_params", {}).get("api_base")
        if isinstance(kwargs.get("litellm_params"), dict)
        else None,
        "messages": _jsonable(kwargs.get("messages")),
        "tools": _jsonable(kwargs.get("tools")),
        "response": _jsonable(response_obj),
        "usage": _jsonable(usage),
        "response_cost": kwargs.get("response_cost"),
        "startTime": _iso(start_time or kwargs.get("start_time")),
        "endTime": _iso(end_time or kwargs.get("end_time")),
        "status": "failure" if failed else "success",
        "exception": error,
        "stream": bool(kwargs.get("stream")),
        "metadata": _safe_metadata(metadata),
    }
    return payload


def send_payload(
    payload: dict[str, Any],
    *,
    base_url: str | None = None,
    api_key: str | None = None,
    timeout: float | None = None,
) -> bool:
    url = (base_url or os.getenv("MODELGUARD_URL") or "http://127.0.0.1:8000").rstrip("/")
    key = api_key if api_key is not None else os.getenv("MODELGUARD_INGEST_KEY", "")
    seconds = timeout if timeout is not None else float(os.getenv("MODELGUARD_TIMEOUT", "5"))
    request = urllib.request.Request(
        f"{url}/api/integrations/litellm/logs",
        data=json.dumps(payload, ensure_ascii=False, default=str).encode("utf-8"),
        headers={"Content-Type": "application/json", "Authorization": f"Bearer {key}"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=seconds) as response:  # noqa: S310 - operator-configured URL
            return 200 <= response.status < 300
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        logger.warning("ModelGuard ingest failed: %s", exc)
        return False


def _send_async(payload: dict[str, Any], *, base_url: str | None, api_key: str | None, timeout: float | None) -> None:
    threading.Thread(
        target=send_payload,
        args=(payload,),
        kwargs={"base_url": base_url, "api_key": api_key, "timeout": timeout},
        daemon=True,
        name="modelguard-litellm-callback",
    ).start()


def modelguard_callback(kwargs: dict[str, Any], completion_response: Any, start_time: Any, end_time: Any) -> None:
    """Function-style callback for ``litellm.callbacks = [modelguard_callback]``."""
    payload = build_logging_payload(kwargs, completion_response, start_time, end_time)
    _send_async(payload, base_url=None, api_key=None, timeout=None)


class ModelGuardLogger(_CustomLogger):  # type: ignore[misc,valid-type]
    """CustomLogger subclass for LiteLLM Proxy ``litellm_settings.callbacks``."""

    def __init__(self, base_url: str | None = None, api_key: str | None = None, timeout: float | None = None):
        if hasattr(super(), "__init__"):
            with contextlib.suppress(TypeError):
                super().__init__()
        self.base_url = base_url
        self.api_key = api_key
        self.timeout = timeout

    def _emit(
        self,
        kwargs: dict[str, Any],
        response_obj: Any,
        start_time: Any,
        end_time: Any,
        *,
        failed: bool = False,
        exception: BaseException | None = None,
    ) -> None:
        payload = build_logging_payload(
            kwargs or {},
            response_obj,
            start_time,
            end_time,
            failed=failed,
            exception=exception,
        )
        _send_async(payload, base_url=self.base_url, api_key=self.api_key, timeout=self.timeout)

    def log_success_event(self, kwargs, response_obj, start_time, end_time):
        self._emit(kwargs, response_obj, start_time, end_time)

    async def async_log_success_event(self, kwargs, response_obj, start_time, end_time):
        self._emit(kwargs, response_obj, start_time, end_time)

    def log_failure_event(self, kwargs, response_obj, start_time, end_time):
        self._emit(kwargs, response_obj, start_time, end_time, failed=True, exception=kwargs.get("exception"))

    async def async_log_failure_event(self, kwargs, response_obj, start_time, end_time):
        self._emit(kwargs, response_obj, start_time, end_time, failed=True, exception=kwargs.get("exception"))


# Module-level instance for LiteLLM Proxy ``litellm_settings.callbacks``.
proxy_handler_instance = ModelGuardLogger()


if __name__ == "__main__":  # pragma: no cover - manual smoke helper
    demo = {
        "litellm_call_id": "call_manual_smoke",
        "model": "gpt-4o-mini",
        "custom_llm_provider": "openai",
        "messages": [{"role": "user", "content": "ping from litellm_callback.py"}],
        "response": {"choices": [{"message": {"role": "assistant", "content": "pong"}}]},
        "usage": {"prompt_tokens": 5, "completion_tokens": 1, "total_tokens": 6},
        "metadata": {"session_id": "ses_litellm_manual"},
        "status": "success",
    }
    ok = send_payload(demo)
    logging.basicConfig(level=logging.INFO)
    logging.info("Sent demo LiteLLM payload to %s: %s", os.getenv("MODELGUARD_URL", "http://127.0.0.1:8000"), ok)
    raise SystemExit(0 if ok else 1)
