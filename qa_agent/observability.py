"""OpenTelemetry observability for QA Agent: traces, metrics and logs -> SigNoz (OTLP/HTTP).

Observability is strictly optional and additive:

* With no ``OTEL_EXPORTER_OTLP_ENDPOINT`` / ``OTEL_EXPORTER_OTLP_HEADERS`` (or
  with ``OTEL_SDK_DISABLED=true``) nothing is exported; every helper below then
  degrades to the OpenTelemetry API's built-in no-op implementations.
* Exporter / network failures are logged by the SDK and never raise into a
  QA run.
* Telemetry must never carry secrets, prompts, page content or full URLs with
  query strings — use :func:`safe_url` for URLs. Metric attributes must stay
  low-cardinality (outcome, browser, tester, severity — never IDs or URLs).

The OTLP exporters read the standard OTEL env vars themselves:
``OTEL_EXPORTER_OTLP_ENDPOINT`` gets ``/v1/traces``, ``/v1/metrics`` or
``/v1/logs`` appended, and ``OTEL_EXPORTER_OTLP_HEADERS`` supplies the
``signoz-ingestion-key`` header.

Signals:

* **Traces** — :func:`stage_span` around each pipeline stage.
* **Metrics** — ``record_*`` helpers (counters/histograms, exported every
  ``OTEL_METRIC_EXPORT_INTERVAL`` ms, default 10 s).
* **Logs** — :func:`log_event` writes to the ``qa_agent.events`` logger, which
  is shipped to SigNoz with the active trace/span id attached. It does not
  propagate, so console output and the dashboard's SSE stream are unchanged.

Smoke test (sends one span, metric and log and reports whether SigNoz accepted them)::

    python -m qa_agent.telemetry_check
"""

from __future__ import annotations

import logging
import os
import threading
import time
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from functools import lru_cache
from typing import Any
from urllib.parse import urlsplit

from opentelemetry import metrics, trace
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import ReadableSpan, TracerProvider
from opentelemetry.sdk.trace.export import (
    BatchSpanProcessor,
    SpanExporter,
    SpanExportResult,
)
from opentelemetry.trace import Span, Status, StatusCode

from .env_loader import load_dotenv

logger = logging.getLogger(__name__)

TRACER_NAME = "qa_agent"
METER_NAME = "qa_agent"
EVENT_LOGGER_NAME = "qa_agent.events"

# Structured events for SigNoz Logs. propagate=False keeps them off the root
# logger, so enabling export never changes what the console / SSE shows.
event_logger = logging.getLogger(EVENT_LOGGER_NAME)
event_logger.propagate = False
event_logger.setLevel(logging.INFO)
event_logger.addHandler(logging.NullHandler())

_lock = threading.Lock()
_configured = False
_tracer_provider: TracerProvider | None = None
_meter_provider: Any = None
_logger_provider: Any = None
_tracking_exporter: _TrackingExporter | None = None
_metric_exporter: Any = None
_log_exporter: Any = None


class _TrackingExporter(SpanExporter):
    """Delegating span exporter that remembers the outcome of the last export.

    Lets the smoke test report whether the backend actually accepted spans,
    rather than only whether the SDK was configured.
    """

    def __init__(self, inner: SpanExporter) -> None:
        self._inner = inner
        self.last_result: SpanExportResult | None = None
        self.exported_spans = 0

    def export(self, spans: Sequence[ReadableSpan]) -> SpanExportResult:
        try:
            result = self._inner.export(spans)
        except Exception:  # noqa: BLE001 - telemetry must never break the app
            logger.warning("OpenTelemetry span export raised.", exc_info=True)
            result = SpanExportResult.FAILURE
        self.last_result = result
        if result is SpanExportResult.SUCCESS:
            self.exported_spans += len(spans)
        return result

    def shutdown(self) -> None:
        self._inner.shutdown()

    def force_flush(self, timeout_millis: int = 30000) -> bool:
        return self._inner.force_flush(timeout_millis)


def _sdk_disabled() -> bool:
    return os.getenv("OTEL_SDK_DISABLED", "").strip().lower() == "true"


def _setup_metrics(resource: Resource) -> None:
    """Install a MeterProvider exporting over OTLP/HTTP (failures are non-fatal)."""
    global _meter_provider, _metric_exporter
    try:
        from opentelemetry.exporter.otlp.proto.http.metric_exporter import (
            OTLPMetricExporter,
        )
        from opentelemetry.sdk.metrics import MeterProvider
        from opentelemetry.sdk.metrics.export import PeriodicExportingMetricReader

        class _TrackedMetricExporter(OTLPMetricExporter):
            last_result: Any = None

            def export(self, metrics_data, timeout_millis: float | None = 10_000, **kwargs):
                result = super().export(metrics_data, timeout_millis=timeout_millis, **kwargs)
                self.last_result = result
                return result

        exporter = _TrackedMetricExporter()
        interval = int(os.getenv("OTEL_METRIC_EXPORT_INTERVAL", "10000"))
        reader = PeriodicExportingMetricReader(exporter, export_interval_millis=interval)
        provider = MeterProvider(resource=resource, metric_readers=[reader])
        metrics.set_meter_provider(provider)
        _meter_provider, _metric_exporter = provider, exporter
    except Exception:  # noqa: BLE001
        logger.warning("OpenTelemetry metrics setup failed; continuing.", exc_info=True)


def _setup_logs(resource: Resource) -> None:
    """Ship ``qa_agent.events`` records to SigNoz with trace correlation."""
    global _logger_provider, _log_exporter
    try:
        from opentelemetry.exporter.otlp.proto.http._log_exporter import OTLPLogExporter
        from opentelemetry.sdk._logs import LoggerProvider, LoggingHandler
        from opentelemetry.sdk._logs.export import BatchLogRecordProcessor

        class _TrackedLogExporter(OTLPLogExporter):
            last_result: Any = None

            def export(self, batch, *args, **kwargs):
                result = super().export(batch, *args, **kwargs)
                self.last_result = result
                return result

        exporter = _TrackedLogExporter()
        provider = LoggerProvider(resource=resource)
        provider.add_log_record_processor(BatchLogRecordProcessor(exporter))
        event_logger.addHandler(LoggingHandler(level=logging.INFO, logger_provider=provider))
        _logger_provider, _log_exporter = provider, exporter
    except Exception:  # noqa: BLE001
        logger.warning("OpenTelemetry log export setup failed; continuing.", exc_info=True)


def configure_telemetry(exporter: SpanExporter | None = None) -> bool:
    """Install tracing (and, for real OTLP export, metrics + logs) once.

    Returns True if export is active. ``exporter`` overrides the OTLP span
    exporter (used by tests); in that case metrics and logs are not wired up.
    """
    global _configured, _tracer_provider, _tracking_exporter

    with _lock:
        if _configured:
            return True

        load_dotenv()

        if _sdk_disabled():
            logger.info("OTEL_SDK_DISABLED=true; telemetry export is off.")
            return False

        use_otlp = exporter is None
        if use_otlp:
            endpoint = os.getenv("OTEL_EXPORTER_OTLP_ENDPOINT", "").strip()
            headers = os.getenv("OTEL_EXPORTER_OTLP_HEADERS", "").strip()
            if not endpoint or not headers or "YOUR_SIGNOZ" in headers:
                logger.info("SigNoz telemetry is not configured; skipping export.")
                return False

        try:
            if exporter is None:
                from opentelemetry.exporter.otlp.proto.http.trace_exporter import (
                    OTLPSpanExporter,
                )

                exporter = OTLPSpanExporter()

            resource = Resource.create(
                {"service.name": os.getenv("OTEL_SERVICE_NAME", "qa-agent")}
            )
            provider = TracerProvider(resource=resource)
            tracking = _TrackingExporter(exporter)
            provider.add_span_processor(BatchSpanProcessor(tracking))
            trace.set_tracer_provider(provider)
            _tracer_provider, _tracking_exporter = provider, tracking

            if use_otlp:
                _setup_metrics(resource)
                _setup_logs(resource)

            _configured = True
            logger.info("OpenTelemetry telemetry configured.")
            return True
        except Exception:  # noqa: BLE001
            logger.warning(
                "OpenTelemetry configuration failed; continuing without telemetry.",
                exc_info=True,
            )
            return False


def flush_telemetry(timeout_millis: int = 10000) -> bool:
    """Push buffered spans, metrics and logs now. Safe to call when unconfigured."""
    if _tracer_provider is None:
        return False
    ok = True
    for provider in (_tracer_provider, _meter_provider, _logger_provider):
        if provider is None:
            continue
        try:
            ok = bool(provider.force_flush(timeout_millis)) and ok
        except Exception:  # noqa: BLE001
            logger.warning("OpenTelemetry flush failed.", exc_info=True)
            ok = False
    return ok


def shutdown_telemetry() -> None:
    """Flush and shut down all providers (also runs automatically at exit)."""
    for provider in (_tracer_provider, _meter_provider, _logger_provider):
        if provider is None:
            continue
        try:
            provider.shutdown()
        except Exception:  # noqa: BLE001
            logger.warning("OpenTelemetry shutdown failed.", exc_info=True)


def last_export_results() -> dict[str, str | None]:
    """Outcome name ('SUCCESS'/'FAILURE') of the latest export per signal, or None."""

    def _name(result: Any) -> str | None:
        return getattr(result, "name", None) if result is not None else None

    return {
        "traces": _name(_tracking_exporter.last_result if _tracking_exporter else None),
        "metrics": _name(getattr(_metric_exporter, "last_result", None)),
        "logs": _name(getattr(_log_exporter, "last_result", None)),
    }


# ---------------------------------------------------------------------------
# Traces
# ---------------------------------------------------------------------------


def get_tracer() -> trace.Tracer:
    """Return the QA Agent tracer (a no-op tracer when telemetry is not configured)."""
    return trace.get_tracer(TRACER_NAME)


def safe_url(url: str | None) -> str:
    """Strip credentials, query string and fragment from a URL for telemetry."""
    if not url:
        return ""
    try:
        parts = urlsplit(url)
        host = parts.hostname or ""
        if parts.port:
            host = f"{host}:{parts.port}"
    except ValueError:
        return ""
    return f"{parts.scheme}://{host}{parts.path}" if parts.scheme else parts.path


def mark_error(span: Span, exc: BaseException) -> None:
    """Flag a span as failed using only the exception *type* (messages may be sensitive)."""
    span.set_attribute("error.type", type(exc).__name__)
    span.set_status(Status(StatusCode.ERROR, type(exc).__name__))


def _clean(attributes: Mapping[str, Any] | None) -> dict[str, Any]:
    return {k: v for k, v in (attributes or {}).items() if v is not None}


@contextmanager
def stage_span(
    name: str,
    attributes: Mapping[str, Any] | None = None,
    kind: trace.SpanKind = trace.SpanKind.INTERNAL,
) -> Iterator[Span]:
    """Start a child span of whatever span is current; mark it failed on exception.

    Unlike the SDK default, exception messages/stack traces are *not* recorded,
    only the exception type, so nothing sensitive leaks into telemetry.
    """
    with get_tracer().start_as_current_span(
        name,
        kind=kind,
        attributes=_clean(attributes),
        record_exception=False,
        set_status_on_exception=False,
    ) as span:
        try:
            yield span
        except BaseException as exc:
            mark_error(span, exc)
            raise


# ---------------------------------------------------------------------------
# Metrics
# ---------------------------------------------------------------------------


# Histogram bucket boundaries sized to each metric's real range. The SDK default
# (0, 5, 10, 25, ... 10000) suits milliseconds; for second-based durations it
# would put almost everything into the 0-5 bucket and make percentiles useless.
_TESTER_BUCKETS_S = (0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1, 2, 3, 5, 7.5, 10, 20, 30, 60)
_JOB_BUCKETS_S = (5, 10, 15, 20, 30, 45, 60, 90, 120, 180, 300, 600, 1200, 1800, 3600)
_LLM_BUCKETS_S = (0.25, 0.5, 1, 2, 3, 5, 7.5, 10, 15, 20, 30, 45, 60, 120)
_PAGE_LOAD_BUCKETS_MS = (
    50, 100, 200, 300, 500, 750, 1000, 1500, 2000, 3000, 5000, 7500, 10000, 20000, 30000,
)


@lru_cache(maxsize=1)
def _instruments() -> dict[str, Any]:
    """Create the metric instruments once (no-op instruments when unconfigured)."""
    meter = metrics.get_meter(METER_NAME)
    return {
        "jobs_started": meter.create_counter(
            "qa_agent.jobs.started", unit="{job}", description="QA runs started"
        ),
        "jobs_finished": meter.create_counter(
            "qa_agent.jobs.finished", unit="{job}", description="QA runs finished, by outcome"
        ),
        "jobs_active": meter.create_up_down_counter(
            "qa_agent.jobs.active", unit="{job}", description="QA runs currently executing"
        ),
        "job_duration": meter.create_histogram(
            "qa_agent.job.duration",
            unit="s",
            description="Wall-clock duration of a QA run",
            explicit_bucket_boundaries_advisory=_JOB_BUCKETS_S,
        ),
        "pages_tested": meter.create_counter(
            "qa_agent.pages.tested", unit="{page}", description="Pages tested, by outcome"
        ),
        "page_load": meter.create_histogram(
            "qa_agent.page.load_time",
            unit="ms",
            description="Page navigation/load time",
            explicit_bucket_boundaries_advisory=_PAGE_LOAD_BUCKETS_MS,
        ),
        "findings": meter.create_counter(
            "qa_agent.findings", unit="{finding}", description="Findings reported, by severity"
        ),
        "tester_duration": meter.create_histogram(
            "qa_agent.tester.duration",
            unit="s",
            description="Time spent in each tester",
            explicit_bucket_boundaries_advisory=_TESTER_BUCKETS_S,
        ),
        "llm_duration": meter.create_histogram(
            "qa_agent.llm.request.duration",
            unit="s",
            description="LLM API request latency",
            explicit_bucket_boundaries_advisory=_LLM_BUCKETS_S,
        ),
    }


def _safe_metric(fn) -> None:
    try:
        fn(_instruments())
    except Exception:  # noqa: BLE001 - telemetry must never break the app
        logger.debug("Metric recording failed.", exc_info=True)


def record_job_started(mode: str) -> None:
    def _rec(m: dict[str, Any]) -> None:
        m["jobs_started"].add(1, {"qa_agent.mode": mode})
        m["jobs_active"].add(1, {"qa_agent.mode": mode})

    _safe_metric(_rec)


def record_job_finished(
    mode: str,
    outcome: str,
    duration_s: float,
    findings_by_severity: Mapping[str, int] | None = None,
) -> None:
    def _rec(m: dict[str, Any]) -> None:
        attrs = {"qa_agent.mode": mode, "qa_agent.outcome": outcome}
        m["jobs_active"].add(-1, {"qa_agent.mode": mode})
        m["jobs_finished"].add(1, attrs)
        m["job_duration"].record(duration_s, attrs)
        for severity, count in (findings_by_severity or {}).items():
            if count:
                m["findings"].add(count, {"qa_agent.severity": str(severity)})

    _safe_metric(_rec)


def record_page(browser: str | None, outcome: str, load_time_ms: float | None = None) -> None:
    def _rec(m: dict[str, Any]) -> None:
        attrs = {"qa_agent.browser": browser or "unknown", "qa_agent.outcome": outcome}
        m["pages_tested"].add(1, attrs)
        if load_time_ms is not None:
            m["page_load"].record(load_time_ms, {"qa_agent.browser": browser or "unknown"})

    _safe_metric(_rec)


def record_tester(tester: str, duration_s: float, outcome: str) -> None:
    _safe_metric(
        lambda m: m["tester_duration"].record(
            duration_s, {"qa_agent.tester": tester, "qa_agent.outcome": outcome}
        )
    )


def record_llm_request(server: str | None, duration_s: float, outcome: str) -> None:
    _safe_metric(
        lambda m: m["llm_duration"].record(
            duration_s, {"server.address": server or "unknown", "qa_agent.outcome": outcome}
        )
    )


@contextmanager
def timed() -> Iterator[dict[str, float]]:
    """Measure elapsed seconds: ``with timed() as t: ...; t["seconds"]``.

    ``t["start"]`` (a ``time.perf_counter()`` value) is available inside the
    block for computing elapsed time on an error path.
    """
    start = time.perf_counter()
    box = {"seconds": 0.0, "start": start}
    try:
        yield box
    finally:
        box["seconds"] = time.perf_counter() - start


# ---------------------------------------------------------------------------
# Logs
# ---------------------------------------------------------------------------


def log_event(message: str, level: int = logging.INFO, **attributes: Any) -> None:
    """Emit a structured event to SigNoz Logs (correlated with the current span).

    Attribute names are prefixed with ``qa_agent.``; values must be safe
    (no secrets, prompts or page content). No-op when export is not configured.
    """
    try:
        extra = {f"qa_agent.{k}": v for k, v in attributes.items() if v is not None}
        event_logger.log(level, message, extra=extra)
    except Exception:  # noqa: BLE001
        logger.debug("Event logging failed.", exc_info=True)
