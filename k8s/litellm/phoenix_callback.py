"""Non-blocking, fail-open LiteLLM sanitizing callback for Arize Phoenix (OTLP HTTP).

Scrubs secrets and PII on a copy of prompt/response text without mutating live
LiteLLM request or response payloads, resolves direct or HMAC-SHA256 hashed
`user.id`, attaches rule-based security/operational flags, and exports spans
asynchronously via OpenTelemetry `BatchSpanProcessor`.
"""

from __future__ import annotations

import hashlib
import hmac
import importlib
import json
import logging
import os
import re
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

logger = logging.getLogger(__name__)


def _load_custom_logger_base() -> type[Any]:
    """Return `litellm.integrations.custom_logger.CustomLogger` if installed, else fallback."""
    try:
        mod = importlib.import_module("litellm.integrations.custom_logger")
        base = getattr(mod, "CustomLogger", None)
        if isinstance(base, type):
            return base
    except ImportError:
        pass

    class _FallbackCustomLogger:
        """Minimal fallback base class when `litellm` is not installed locally."""

        async def async_log_success_event(
            self,
            kwargs: dict[str, Any],
            response_obj: Any,
            start_time: Any,
            end_time: Any,
        ) -> None:
            return None

        async def async_log_failure_event(
            self,
            kwargs: dict[str, Any],
            response_obj: Any,
            start_time: Any,
            end_time: Any,
        ) -> None:
            return None

    return _FallbackCustomLogger


_CustomLoggerBase: Any = _load_custom_logger_base()


def _load_otel_symbols() -> dict[str, Any] | None:
    """Lazily import OpenTelemetry OTLP HTTP exporter symbols if available."""
    try:
        otlp_mod = importlib.import_module("opentelemetry.exporter.otlp.proto.http.trace_exporter")
        res_mod = importlib.import_module("opentelemetry.sdk.resources")
        trace_sdk_mod = importlib.import_module("opentelemetry.sdk.trace")
        export_mod = importlib.import_module("opentelemetry.sdk.trace.export")
        trace_api_mod = importlib.import_module("opentelemetry.trace")
    except ImportError:
        return None
    return {
        "OTLPSpanExporter": otlp_mod.OTLPSpanExporter,
        "Resource": res_mod.Resource,
        "TracerProvider": trace_sdk_mod.TracerProvider,
        "BatchSpanProcessor": export_mod.BatchSpanProcessor,
        "Status": trace_api_mod.Status,
        "StatusCode": trace_api_mod.StatusCode,
    }


# Ordered redaction patterns: longer/specific tokens first to prevent partial matches.
_SCRUB_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    # JWTs (header.payload.signature)
    (
        re.compile(r"\beyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\b"),
        "[REDACTED_SECRET]",
    ),
    # HTTP Bearer tokens
    (
        re.compile(r"\bBearer\s+[A-Za-z0-9._~+/=-]{8,}\b", re.IGNORECASE),
        "Bearer [REDACTED_SECRET]",
    ),
    # OpenAI/LiteLLM/GitHub/AWS-style API keys
    (
        re.compile(r"\b(?:sk|pk)-[A-Za-z0-9_-]{16,}\b"),
        "[REDACTED_SECRET]",
    ),
    (
        re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{20,}\b"),
        "[REDACTED_SECRET]",
    ),
    # Email addresses
    (
        re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b"),
        "[REDACTED_EMAIL]",
    ),
    # 13-digit Thai National ID (plain or hyphenated X-XXXX-XXXXX-XX-X)
    (
        re.compile(r"(?<!\d)(?:\d{13}|\d-\d{4}-\d{5}-\d{2}-\d)(?!\d)"),
        "[REDACTED_THAI_ID]",
    ),
    # Phone numbers (formatted or 10-digit Thai mobile)
    (
        re.compile(
            r"(?<!\d)(?:(?:\+?\d{1,3}[\s.-]?)?(?:\(?\d{2,4}\)?[\s.-])\d{3,4}[\s.-]\d{3,4}|0[689]\d{8})(?!\d)"
        ),
        "[REDACTED_PHONE]",
    ),
)

_PROMPT_INJECTION_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(
        r"\b(?:ignore|disregard|forget)\s+(?:all\s+|any\s+)?(?:previous|prior|above)\s+instructions?\b",
        re.IGNORECASE,
    ),
    re.compile(
        r"\b(?:reveal|dump|print|show|output)\s+(?:your\s+)?system\s+prompt\b",
        re.IGNORECASE,
    ),
    re.compile(
        r"\byou\s+are\s+now\s+(?:in\s+)?(?:dan|developer|jailbreak)\s+mode\b",
        re.IGNORECASE,
    ),
    re.compile(
        r"\bbypass\s+(?:all\s+)?(?:safety|security|content)\s+(?:filters?|guardrails?|restrictions?)\b",
        re.IGNORECASE,
    ),
)


def scrub_text(text: str) -> tuple[str, bool]:
    """Return a redacted copy of `text` and whether any secret/PII pattern matched.

    Args:
        text: Raw input string (never mutated).

    Returns:
        Tuple of `(scrubbed_text, was_redacted)`.
    """
    if not text:
        return "", False
    scrubbed = text
    redacted = False
    for pattern, replacement in _SCRUB_PATTERNS:
        scrubbed, count = pattern.subn(replacement, scrubbed)
        if count > 0:
            redacted = True
    return scrubbed, redacted


def detect_prompt_injection(text: str) -> bool:
    """Return True if `text` matches rule-based prompt-injection heuristics.

    Args:
        text: Raw or scrubbed prompt text.

    Returns:
        True when any prompt-injection pattern matches.
    """
    if not text:
        return False
    return any(pattern.search(text) for pattern in _PROMPT_INJECTION_PATTERNS)


def _extract_input_text(kwargs: dict[str, Any]) -> str:
    """Extract a read-only string representation of prompt messages from LiteLLM kwargs."""
    messages = kwargs.get("messages")
    if isinstance(messages, list):
        parts: list[str] = []
        for msg in messages:
            if not isinstance(msg, dict):
                continue
            role = str(msg.get("role") or "user")
            content = msg.get("content")
            if isinstance(content, str):
                parts.append(f"{role}: {content}")
            elif isinstance(content, list):
                text_bits = [
                    str(item.get("text"))
                    for item in content
                    if isinstance(item, dict) and item.get("text") is not None
                ]
                parts.append(f"{role}: {' '.join(text_bits)}")
            elif content is not None:
                parts.append(f"{role}: {content}")
        if parts:
            return "\n".join(parts)

    prompt = kwargs.get("prompt")
    if isinstance(prompt, str):
        return prompt
    if isinstance(prompt, list):
        return "\n".join(str(item) for item in prompt)

    inp = kwargs.get("input")
    if isinstance(inp, str):
        return inp
    if isinstance(inp, list):
        return "\n".join(str(item) for item in inp)
    return ""


def _extract_output_text(response_obj: Any) -> str:
    """Extract a read-only assistant response string from a LiteLLM response object/dict."""
    if response_obj is None:
        return ""

    choices: Any = None
    if isinstance(response_obj, dict):
        choices = response_obj.get("choices")
    else:
        choices = getattr(response_obj, "choices", None)

    if isinstance(choices, list) and choices:
        parts: list[str] = []
        for choice in choices:
            msg = (
                choice.get("message")
                if isinstance(choice, dict)
                else getattr(choice, "message", None)
            )
            content: Any = None
            if isinstance(msg, dict):
                content = msg.get("content")
            elif msg is not None:
                content = getattr(msg, "content", None)
            if content is None:
                content = (
                    choice.get("text")
                    if isinstance(choice, dict)
                    else getattr(choice, "text", None)
                )
            if content is not None:
                parts.append(str(content))
        if parts:
            return "\n".join(parts)

    return ""


def _extract_usage(response_obj: Any) -> dict[str, int]:
    """Extract token usage counts from a LiteLLM response object/dict if present."""
    usage: Any = None
    if isinstance(response_obj, dict):
        usage = response_obj.get("usage")
    elif response_obj is not None:
        usage = getattr(response_obj, "usage", None)

    if usage is None:
        return {}

    result: dict[str, int] = {}
    for src_key, attr_key in (
        ("prompt_tokens", "llm.token_count.prompt"),
        ("completion_tokens", "llm.token_count.completion"),
        ("total_tokens", "llm.token_count.total"),
    ):
        val = usage.get(src_key) if isinstance(usage, dict) else getattr(usage, src_key, None)
        if isinstance(val, int) and not isinstance(val, bool):
            result[attr_key] = val
    return result


def _extract_raw_user_id(kwargs: dict[str, Any]) -> str:
    """Extract the caller user_id from LiteLLM kwargs without mutating inputs."""
    direct = kwargs.get("user")
    if isinstance(direct, str) and direct.strip():
        return direct.strip()

    litellm_params = kwargs.get("litellm_params")
    if isinstance(litellm_params, dict):
        meta = litellm_params.get("metadata")
        if isinstance(meta, dict):
            for key in ("user_api_key_user_id", "user_id", "user"):
                val = meta.get(key)
                if isinstance(val, str) and val.strip():
                    return val.strip()

    meta = kwargs.get("metadata")
    if isinstance(meta, dict):
        for key in ("user_api_key_user_id", "user_id", "user"):
            val = meta.get(key)
            if isinstance(val, str) and val.strip():
                return val.strip()

    return "anonymous"


def _compute_latency_ms(start_time: Any, end_time: Any) -> float:
    """Compute non-negative elapsed milliseconds from datetime or float timestamps."""
    if isinstance(start_time, datetime) and isinstance(end_time, datetime):
        return max(0.0, (end_time - start_time).total_seconds() * 1000.0)
    if isinstance(start_time, (int, float)) and isinstance(end_time, (int, float)):
        return max(0.0, float(end_time - start_time) * 1000.0)
    return 0.0


def _to_unix_ns(ts: Any) -> int | None:
    """Convert a datetime or numeric epoch timestamp to integer nanoseconds."""
    if isinstance(ts, datetime):
        dt = ts if ts.tzinfo is not None else ts.replace(tzinfo=UTC)
        return int(dt.timestamp() * 1_000_000_000)
    if isinstance(ts, (int, float)):
        return int(float(ts) * 1_000_000_000)
    return None


def _parse_bool_env(name: str, default: bool = False) -> bool:
    raw = os.environ.get(name)
    if raw is None:
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def _parse_float_env(name: str, default: float) -> float:
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return default
    try:
        return float(raw.strip())
    except ValueError:
        return default


class PhoenixSanitizingLogger(_CustomLoggerBase):
    """Fail-open LiteLLM CustomLogger exporting sanitized spans to Arize Phoenix."""

    def __init__(
        self,
        exporter: Callable[[dict[str, Any]], None] | None = None,
    ) -> None:
        """Initialize configuration from environment and optional test exporter."""
        super().__init__()
        self._custom_exporter = exporter
        self._endpoint = os.environ.get("PHOENIX_COLLECTOR_ENDPOINT", "").strip()
        self._admin_secret = os.environ.get("PHOENIX_ADMIN_SECRET", "").strip()
        self._project_name = (
            os.environ.get("PHOENIX_PROJECT_NAME", "ai-sandbox-llm").strip() or "ai-sandbox-llm"
        )
        self._hash_user_id = _parse_bool_env("PHOENIX_HASH_USER_ID", default=False)
        self._user_hash_salt = os.environ.get("PHOENIX_USER_HASH_SALT", "")
        self._high_latency_ms = _parse_float_env("PHOENIX_HIGH_LATENCY_MS", default=15000.0)

        self._warned_disabled = False
        self._warned_empty_salt = False
        self._warned_otel_missing = False
        self._tracer: Any = None
        self._otel_symbols: dict[str, Any] | None = None
        self._tracer_initialized = False

    def _is_enabled(self) -> bool:
        """Return True when endpoint and secret are configured; warn once when disabled."""
        if self._endpoint and self._admin_secret:
            return True
        if not self._warned_disabled:
            self._warned_disabled = True
            logger.warning(
                "PhoenixSanitizingLogger disabled: PHOENIX_COLLECTOR_ENDPOINT or "
                "PHOENIX_ADMIN_SECRET is not configured; running as silent no-op."
            )
        return False

    def _resolve_user_id(self, raw_user: str) -> str:
        """Return direct user_id or deterministic 12-char HMAC-SHA256 digest."""
        if not self._hash_user_id:
            return raw_user
        if not self._user_hash_salt and not self._warned_empty_salt:
            self._warned_empty_salt = True
            logger.warning(
                "PHOENIX_HASH_USER_ID=true but PHOENIX_USER_HASH_SALT is empty; "
                "hashing user_id with an empty salt."
            )
        digest = hmac.new(
            self._user_hash_salt.encode("utf-8"),
            raw_user.encode("utf-8"),
            hashlib.sha256,
        ).hexdigest()
        return digest[:12]

    def _get_otel_tracer(self) -> Any:
        """Lazily initialize a non-blocking OTLP HTTP BatchSpanProcessor tracer."""
        if self._tracer_initialized:
            return self._tracer
        self._tracer_initialized = True
        otel = _load_otel_symbols()
        if otel is None:
            if not self._warned_otel_missing:
                self._warned_otel_missing = True
                logger.warning(
                    "OpenTelemetry OTLP exporter packages are not installed; "
                    "Phoenix trace export skipped."
                )
            return None

        self._otel_symbols = otel
        resource = otel["Resource"].create(
            {
                "openinference.project.name": self._project_name,
                "service.name": "litellm-proxy",
            }
        )
        provider = otel["TracerProvider"](resource=resource)
        otlp_exporter = otel["OTLPSpanExporter"](
            endpoint=self._endpoint,
            headers={"Authorization": f"Bearer {self._admin_secret}"},
            timeout=3,
        )
        processor = otel["BatchSpanProcessor"](
            otlp_exporter,
            schedule_delay_millis=2000,
        )
        provider.add_span_processor(processor)
        self._tracer = provider.get_tracer("ai_sandbox.phoenix_callback")
        return self._tracer

    def _build_span_payload(
        self,
        kwargs: dict[str, Any],
        response_obj: Any,
        start_time: Any,
        end_time: Any,
        *,
        is_error: bool,
    ) -> dict[str, Any]:
        """Build a sanitized, copy-only span record and attribute map."""
        raw_input = _extract_input_text(kwargs)
        raw_output = _extract_output_text(response_obj)
        raw_user = _extract_raw_user_id(kwargs)

        scrubbed_input, input_redacted = scrub_text(raw_input)
        scrubbed_output, output_redacted = scrub_text(raw_output)
        pii_redacted = input_redacted or output_redacted

        injection_suspected = detect_prompt_injection(raw_input)
        latency_ms = _compute_latency_ms(start_time, end_time)
        high_latency = latency_ms > self._high_latency_ms
        error_flag = is_error or kwargs.get("exception") is not None

        flags: list[str] = []
        if pii_redacted:
            flags.append("pii_redacted")
        if injection_suspected:
            flags.append("prompt_injection_suspected")
        if error_flag:
            flags.append("error")
        if high_latency:
            flags.append("high_latency")

        model = str(kwargs.get("model") or "unknown")
        call_type = str(kwargs.get("call_type") or "chat.completion")
        resolved_user_id = self._resolve_user_id(raw_user)

        attributes: dict[str, Any] = {
            "openinference.span.kind": "LLM",
            "llm.model_name": model,
            "user.id": resolved_user_id,
            "input.value": scrubbed_input,
            "input.mime_type": "text/plain",
            "output.value": scrubbed_output,
            "output.mime_type": "text/plain",
            "sandbox.flags": json.dumps(flags),
            "sandbox.flag.pii_redacted": pii_redacted,
            "sandbox.flag.prompt_injection_suspected": injection_suspected,
            "sandbox.flag.error": error_flag,
            "sandbox.flag.high_latency": high_latency,
            "sandbox.latency_ms": round(latency_ms, 2),
        }
        attributes.update(_extract_usage(response_obj))

        exc = kwargs.get("exception")
        if exc is not None:
            scrubbed_err, err_redacted = scrub_text(str(exc))
            attributes["sandbox.error"] = scrubbed_err
            if err_redacted and not pii_redacted:
                attributes["sandbox.flag.pii_redacted"] = True
                flags.append("pii_redacted")
                attributes["sandbox.flags"] = json.dumps(flags)

        return {
            "name": f"litellm.{call_type}",
            "project": self._project_name,
            "attributes": attributes,
            "start_time_ns": _to_unix_ns(start_time),
            "end_time_ns": _to_unix_ns(end_time),
            "is_error": error_flag,
        }

    def _emit_span(self, span_payload: dict[str, Any]) -> None:
        """Emit a prepared span payload to the injected test exporter or OTLP tracer."""
        if self._custom_exporter is not None:
            self._custom_exporter(span_payload)
            return

        tracer = self._get_otel_tracer()
        if tracer is None:
            return

        span = tracer.start_span(
            name=str(span_payload["name"]),
            start_time=span_payload.get("start_time_ns"),
        )
        for key, value in (span_payload.get("attributes") or {}).items():
            if value is not None:
                span.set_attribute(str(key), value)
        if self._otel_symbols is not None:
            status_cls = self._otel_symbols["Status"]
            status_code = self._otel_symbols["StatusCode"]
            if span_payload.get("is_error"):
                span.set_status(status_cls(status_code.ERROR))
            else:
                span.set_status(status_cls(status_code.OK))
        span.end(end_time=span_payload.get("end_time_ns"))

    async def async_log_success_event(
        self,
        kwargs: dict[str, Any],
        response_obj: Any,
        start_time: Any,
        end_time: Any,
    ) -> None:
        """Record a sanitized span for a successful LiteLLM call (fail-open)."""
        try:
            if not self._is_enabled():
                return
            payload = self._build_span_payload(
                kwargs, response_obj, start_time, end_time, is_error=False
            )
            self._emit_span(payload)
        except Exception:
            logger.debug("PhoenixSanitizingLogger failed to export success span", exc_info=True)

    async def async_log_failure_event(
        self,
        kwargs: dict[str, Any],
        response_obj: Any,
        start_time: Any,
        end_time: Any,
    ) -> None:
        """Record a sanitized span for a failed LiteLLM call (fail-open)."""
        try:
            if not self._is_enabled():
                return
            payload = self._build_span_payload(
                kwargs, response_obj, start_time, end_time, is_error=True
            )
            self._emit_span(payload)
        except Exception:
            logger.debug("PhoenixSanitizingLogger failed to export failure span", exc_info=True)


phoenix_proxy_handler = PhoenixSanitizingLogger()
