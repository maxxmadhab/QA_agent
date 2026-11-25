"""Send one harmless span, metric and log to the configured OTLP backend (SigNoz).

Run from the activated venv::

    python -m qa_agent.telemetry_check

Exit code 0 means SigNoz accepted all three signals. The trace ID is printed so
the span (and its correlated log line) can be looked up in SigNoz.
Credentials are read from .env and are never printed.
"""

from __future__ import annotations

import logging
import os
import sys

from .observability import (
    configure_telemetry,
    flush_telemetry,
    last_export_results,
    log_event,
    record_job_finished,
    record_job_started,
    stage_span,
)


def main() -> int:
    """Send one of each signal and report whether the backend accepted them."""
    logging.basicConfig(level=logging.WARNING, format="%(levelname)s %(name)s: %(message)s")

    if not configure_telemetry():
        print("Telemetry is NOT configured (check OTEL_* values in .env). Nothing sent.")
        return 2

    with stage_span("qa_agent.telemetry_smoke_test", {"test.environment": "local"}) as span:
        trace_id = format(span.get_span_context().trace_id, "032x")
        log_event("Telemetry smoke test", environment="local")
        record_job_started("smoke_test")
        record_job_finished("smoke_test", "success", 0.01)

    flush_telemetry(15000)
    results = last_export_results()

    print(f"Service name : {os.getenv('OTEL_SERVICE_NAME', 'qa-agent')}")
    print("Span name    : qa_agent.telemetry_smoke_test")
    print(f"Trace ID     : {trace_id}")
    for signal in ("traces", "metrics", "logs"):
        print(f"{signal:<12} : {results[signal] or 'NOT SENT'}")

    if all(results[s] == "SUCCESS" for s in ("traces", "metrics", "logs")):
        print("All signals accepted by the backend.")
        return 0
    print("Some signals were not accepted - see warning lines above for details.")
    return 1


if __name__ == "__main__":
    sys.exit(main())
