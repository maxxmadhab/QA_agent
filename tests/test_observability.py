"""Tests for qa_agent.observability and the spans emitted by BatchRunner/QAAgent.

Spans are captured with an in-memory exporter on a private TracerProvider;
nothing is ever sent over the network.
"""

from __future__ import annotations

import pytest
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from opentelemetry.trace import StatusCode

from qa_agent import observability


@pytest.fixture
def spans(monkeypatch):
    """Route qa_agent spans into an in-memory exporter for one test."""
    # conftest disables the SDK globally (no real export); the SDK provider
    # would then hand out no-op tracers, so re-enable it for this local one.
    monkeypatch.delenv("OTEL_SDK_DISABLED", raising=False)
    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    monkeypatch.setattr(
        observability, "get_tracer", lambda: provider.get_tracer(observability.TRACER_NAME)
    )
    yield exporter
    provider.shutdown()


def _by_name(exporter: InMemorySpanExporter) -> dict:
    return {s.name: s for s in exporter.get_finished_spans()}


class TestSafeUrl:
    def test_strips_query_fragment_and_credentials(self):
        url = "https://user:pw@example.com:8443/a/b?token=secret#frag"
        assert observability.safe_url(url) == "https://example.com:8443/a/b"

    def test_empty(self):
        assert observability.safe_url(None) == ""
        assert observability.safe_url("") == ""


class TestConfigureTracing:
    def test_disabled_by_env(self, monkeypatch):
        monkeypatch.setattr(observability, "_configured", False)
        monkeypatch.setenv("OTEL_SDK_DISABLED", "true")
        assert observability.configure_telemetry() is False

    def test_missing_credentials_skips_export(self, monkeypatch):
        monkeypatch.setattr(observability, "_configured", False)
        monkeypatch.delenv("OTEL_SDK_DISABLED", raising=False)
        monkeypatch.setattr(observability, "load_dotenv", lambda: {})
        monkeypatch.delenv("OTEL_EXPORTER_OTLP_ENDPOINT", raising=False)
        monkeypatch.delenv("OTEL_EXPORTER_OTLP_HEADERS", raising=False)
        assert observability.configure_telemetry() is False

    def test_placeholder_key_skips_export(self, monkeypatch):
        monkeypatch.setattr(observability, "_configured", False)
        monkeypatch.delenv("OTEL_SDK_DISABLED", raising=False)
        monkeypatch.setattr(observability, "load_dotenv", lambda: {})
        monkeypatch.setenv("OTEL_EXPORTER_OTLP_ENDPOINT", "https://ingest.example:443")
        monkeypatch.setenv("OTEL_EXPORTER_OTLP_HEADERS", "signoz-ingestion-key=YOUR_SIGNOZ_KEY")
        assert observability.configure_telemetry() is False

    def test_flush_and_shutdown_safe_when_unconfigured(self, monkeypatch):
        monkeypatch.setattr(observability, "_tracer_provider", None)
        assert observability.flush_telemetry() is False
        observability.shutdown_telemetry()  # must not raise


class TestTrackingExporter:
    def test_records_success_and_failure(self):
        from opentelemetry.sdk.trace.export import SpanExportResult

        inner = InMemorySpanExporter()
        tracking = observability._TrackingExporter(inner)
        assert tracking.export([]) is SpanExportResult.SUCCESS
        assert tracking.last_result is SpanExportResult.SUCCESS

        class Boom(InMemorySpanExporter):
            def export(self, spans):
                raise RuntimeError("network down")

        failing = observability._TrackingExporter(Boom())
        assert failing.export([]) is SpanExportResult.FAILURE  # swallowed, not raised


class TestStageSpan:
    def test_nested_spans_are_parented(self, spans):
        with observability.stage_span("outer", {"a": 1, "skip": None}):
            with observability.stage_span("inner"):
                pass
        found = _by_name(spans)
        assert found["inner"].parent.span_id == found["outer"].context.span_id
        assert "skip" not in found["outer"].attributes

    def test_exception_marks_error_without_message(self, spans):
        with pytest.raises(ValueError):
            with observability.stage_span("boom"):
                raise ValueError("password=hunter2")
        span = _by_name(spans)["boom"]
        assert span.status.status_code is StatusCode.ERROR
        assert span.attributes["error.type"] == "ValueError"
        assert "hunter2" not in (span.status.description or "")
        assert not span.events  # no exception event with the message


class TestBatchRunnerSpans:
    def test_job_span_wraps_agent_run(self, spans, monkeypatch):
        from qa_agent import batch
        from qa_agent.config import TestConfig

        monkeypatch.setattr(batch, "configure_telemetry", lambda: False)

        class FakeSession:
            total_findings = 3
            pages_tested = [1, 2]

        class FakeAgent:
            def __init__(self, *a, **k):
                self.session_id = "abc12345"

            def run(self):
                with observability.stage_span("qa_agent.run"):
                    return FakeSession()

        monkeypatch.setattr(batch, "QAAgent", FakeAgent)
        runner = batch.BatchRunner(pool_size=1)
        try:
            runner.submit(TestConfig(urls=["https://example.com/x?q=1"])).result()
        finally:
            runner.shutdown()

        found = _by_name(spans)
        job = found["qa_agent.job"]
        assert job.attributes["qa_agent.findings_count"] == 3
        assert job.attributes["qa_agent.pages_tested"] == 2
        assert job.status.status_code is StatusCode.OK
        assert found["qa_agent.run"].parent.span_id == job.context.span_id

    def test_job_span_error_status(self, spans, monkeypatch):
        from qa_agent import batch
        from qa_agent.config import TestConfig

        monkeypatch.setattr(batch, "configure_telemetry", lambda: False)

        class FailingAgent:
            def __init__(self, *a, **k):
                self.session_id = "deadbeef"

            def run(self):
                raise RuntimeError("secret detail")

        monkeypatch.setattr(batch, "QAAgent", FailingAgent)
        runner = batch.BatchRunner(pool_size=1)
        try:
            with pytest.raises(RuntimeError):
                runner.submit(TestConfig(urls=["https://example.com"])).result()
        finally:
            runner.shutdown()

        job = _by_name(spans)["qa_agent.job"]
        assert job.status.status_code is StatusCode.ERROR
        assert job.attributes["error.type"] == "RuntimeError"


class TestAgentSpans:
    """QAAgent emits a correctly-parented span tree (sequential and concurrent)."""

    def _config(self, tmp_path, **overrides):
        from qa_agent.config import TestConfig, TestMode

        cfg = TestConfig(
            urls=["https://example.com/a?token=secret"],
            mode=TestMode.FOCUSED,
            output_dir=str(tmp_path),
            output_formats=[],
            test_keyboard=False,
            test_mouse=False,
            test_forms=False,
            test_accessibility=True,
            test_console_errors=False,
            test_network_errors=False,
        )
        cfg.screenshots.enabled = False
        for k, v in overrides.items():
            setattr(cfg, k, v)
        cfg.__post_init__()
        return cfg

    def _run(self, config, factory, monkeypatch):
        from qa_agent.agent import QAAgent
        from qa_agent.testers import AccessibilityTester
        from tests.conftest import make_finding

        monkeypatch.setattr(AccessibilityTester, "run", lambda self: [make_finding()])
        return QAAgent(config, playwright_factory=factory).run()

    def test_sequential_span_tree(self, spans, tmp_path, monkeypatch):
        from tests.conftest import make_mock_playwright_factory

        factory, *_ = make_mock_playwright_factory()
        session = self._run(self._config(tmp_path), factory, monkeypatch)
        assert session.total_findings == 1

        found = _by_name(spans)
        run, life = found["qa_agent.run"], found["qa_agent.browser.lifecycle"]
        page, nav = found["qa_agent.page.test"], found["qa_agent.page.navigation"]
        tester = found["qa_agent.tester.accessibility"]

        assert run.parent is None
        assert life.parent.span_id == run.context.span_id
        assert found["qa_agent.browser.launch"].parent.span_id == life.context.span_id
        assert page.parent.span_id == life.context.span_id
        assert nav.parent.span_id == page.context.span_id
        assert tester.parent.span_id == page.context.span_id
        assert found["qa_agent.report.generate"].parent.span_id == run.context.span_id

        assert run.attributes["qa_agent.findings_count"] == 1
        assert tester.attributes["qa_agent.findings_count"] == 1
        # Query strings (possible secrets) never reach telemetry.
        assert page.attributes["url.full"] == "https://example.com/a"
        assert all(
            "secret" not in str(v) for s in spans.get_finished_spans() for v in s.attributes.values()
        )

    def test_concurrent_workers_keep_parent(self, spans, tmp_path, monkeypatch):
        from tests.conftest import make_multi_mock_playwright_factory

        factory, _pages = make_multi_mock_playwright_factory()
        config = self._config(
            tmp_path, urls=["https://example.com/a", "https://example.com/b"], workers=2
        )
        session = self._run(config, factory, monkeypatch)
        assert session.total_findings == 2

        finished = spans.get_finished_spans()
        life = next(s for s in finished if s.name == "qa_agent.browser.lifecycle")
        pages = [s for s in finished if s.name == "qa_agent.page.test"]
        assert len(pages) == 2
        assert all(p.parent.span_id == life.context.span_id for p in pages)
        assert len({s.context.trace_id for s in finished}) == 1


class TestMetrics:
    """Metric helpers record low-cardinality data and never raise."""

    @pytest.fixture
    def reader(self, monkeypatch):
        from opentelemetry.sdk.metrics import MeterProvider
        from opentelemetry.sdk.metrics.export import InMemoryMetricReader

        monkeypatch.delenv("OTEL_SDK_DISABLED", raising=False)
        reader = InMemoryMetricReader()
        provider = MeterProvider(metric_readers=[reader])
        meter = provider.get_meter(observability.METER_NAME)
        observability._instruments.cache_clear()
        monkeypatch.setattr(observability.metrics, "get_meter", lambda name: meter)
        yield reader
        observability._instruments.cache_clear()
        provider.shutdown()

    @staticmethod
    def _points(reader) -> dict:
        out: dict = {}
        data = reader.get_metrics_data()
        for rm in data.resource_metrics:
            for sm in rm.scope_metrics:
                for metric in sm.metrics:
                    out[metric.name] = list(metric.data.data_points)
        return out

    def test_job_lifecycle_metrics(self, reader):
        observability.record_job_started("explore")
        observability.record_job_finished("explore", "success", 2.5, {"high": 2, "low": 0})
        pts = self._points(reader)
        assert pts["qa_agent.jobs.started"][0].value == 1
        assert pts["qa_agent.jobs.active"][0].value == 0
        assert pts["qa_agent.jobs.finished"][0].attributes["qa_agent.outcome"] == "success"
        assert pts["qa_agent.job.duration"][0].sum == 2.5
        findings = pts["qa_agent.findings"]
        assert [(p.attributes["qa_agent.severity"], p.value) for p in findings] == [("high", 2)]

    def test_page_tester_llm_metrics(self, reader):
        observability.record_page("chromium", "tested", 120.0)
        observability.record_tester("forms", 0.2, "success")
        observability.record_llm_request("api.example.com", 1.5, "error")
        pts = self._points(reader)
        assert pts["qa_agent.pages.tested"][0].attributes == {
            "qa_agent.browser": "chromium",
            "qa_agent.outcome": "tested",
        }
        assert pts["qa_agent.page.load_time"][0].sum == 120.0
        assert pts["qa_agent.tester.duration"][0].attributes["qa_agent.tester"] == "forms"
        assert pts["qa_agent.llm.request.duration"][0].attributes["qa_agent.outcome"] == "error"

    def test_second_histograms_use_fine_buckets(self, reader):
        # 0.7 s and 3.8 s must land in different buckets (SDK default would not).
        observability.record_tester("mouse", 3.8, "success")
        observability.record_tester("forms", 0.07, "success")
        points = self._points(reader)["qa_agent.tester.duration"]
        for point in points:
            assert list(point.explicit_bounds) == list(observability._TESTER_BUCKETS_S)
        mouse = next(p for p in points if p.attributes["qa_agent.tester"] == "mouse")
        assert mouse.bucket_counts[list(observability._TESTER_BUCKETS_S).index(3) + 1] == 1

    def test_recording_never_raises(self, monkeypatch):
        def boom():
            raise RuntimeError("meter broken")

        monkeypatch.setattr(observability, "_instruments", boom)
        observability.record_page("chromium", "tested", 1.0)  # must not raise


class TestLogEvents:
    def test_event_logger_does_not_propagate(self):
        assert observability.event_logger.propagate is False

    def test_log_event_carries_attributes_and_trace(self, spans):
        import logging

        records: list[logging.LogRecord] = []

        class Capture(logging.Handler):
            def emit(self, record):
                records.append(record)

        handler = Capture()
        observability.event_logger.addHandler(handler)
        try:
            with observability.stage_span("parent"):
                observability.log_event("Page tested", url="https://e.com/a", skip=None)
        finally:
            observability.event_logger.removeHandler(handler)

        (record,) = records
        assert record.getMessage() == "Page tested"
        assert getattr(record, "qa_agent.url") == "https://e.com/a"
        assert not hasattr(record, "qa_agent.skip")
