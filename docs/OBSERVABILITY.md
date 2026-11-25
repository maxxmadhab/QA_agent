# Observability: OpenTelemetry + SigNoz

QA Agent sends **live telemetry** about every QA run to **SigNoz Cloud** using
**OpenTelemetry (OTel)**. This guide covers what was built, where it lives,
how to switch it on, how to read the data in SigNoz, and how to demo it.

---

## 1. The big picture (read this first)

Monitoring a program means answering three questions while it runs:

| Question | OTel signal | In QA Agent it tells you… |
|---|---|---|
| *What happened, step by step, and how long did each step take?* | **Traces** (made of **spans**) | One QA job = one trace. Every stage (browser launch, each page, each tester, report generation) is a span with a start, an end and attributes. |
| *How much / how often / how fast, over time?* | **Metrics** | Jobs started/finished, pages tested, findings by severity, page load time, tester duration, LLM latency, plotted as graphs. |
| *What events were written down along the way?* | **Logs** | "QA run started", "Page tested", "Finding: Missing alt text…", each linked to the trace it came from. |

How the data flows:

```
 Dashboard (browser)  --POST /api/run-->  Flask server (qa_agent/web/server.py)
                                               |
                                               v
                               BatchRunner background thread (qa_agent/batch.py)
                                 [root span: qa_agent.job]
                                               |
                                               v
                                  QAAgent.run() (qa_agent/agent.py)
                         [child spans, metrics and log events for every stage]
                                               |
                         OpenTelemetry SDK (qa_agent/observability.py)
                         batches the data and sends it over HTTPS (OTLP)
                                               |
                                               v
                       SigNoz Cloud  https://ingest.in2.signoz.cloud:443
                        /v1/traces     /v1/metrics     /v1/logs
```

The root span lives in the **background job**, not in the Flask request,
because `POST /api/run` returns immediately while the QA run carries on for
seconds or minutes. A span on the HTTP request would end before any testing
happened.

The data arrives in **near-real-time**: spans and logs are sent in batches
every few seconds, and metrics every 10 seconds.

---

## 2. What is in the project

| File | What it does |
|---|---|
| `qa_agent/observability.py` | **The core.** Sets up traces, metrics and logs once per process (`configure_telemetry()`), and provides the helpers the rest of the code uses: `stage_span()`, `record_*()` metric helpers, `log_event()`, `safe_url()`. If SigNoz is not configured, everything silently does nothing. |
| `qa_agent/telemetry_check.py` | **Smoke test command.** Sends one span, one metric and one log, and tells you whether SigNoz accepted each. |
| `qa_agent/batch.py` | Calls `configure_telemetry()` and wraps each background job in the root span `qa_agent.job`. |
| `qa_agent/agent.py` | Child spans for every pipeline stage, page and tester, plus job/page/tester metrics and log events. Also passes the trace context to page-worker threads (`--workers > 1`) so their spans stay in the same trace. |
| `qa_agent/llm_client.py` | `qa_agent.llm.request` span and latency metric around every AI (LLM) HTTP call. Records host, model and status only; prompts and keys are never recorded. |
| `qa_agent/cli.py` | Calls `configure_telemetry()` so plain CLI runs (`qa-agent <url>`) are monitored too. |
| `tests/test_observability.py` | Tests for all of the above, using in-memory exporters (no network). |
| `tests/conftest.py` | Sets `OTEL_SDK_DISABLED=true` so the test suite never sends data to your SigNoz. |
| `pyproject.toml` | Declares `opentelemetry-api`, `opentelemetry-sdk`, `opentelemetry-exporter-otlp-proto-http`. |
| `.env` (**not committed**) | Your SigNoz endpoint and ingestion key. |

---

## 3. Configuration (`.env`)

```dotenv
OTEL_EXPORTER_OTLP_ENDPOINT=https://ingest.in2.signoz.cloud:443
OTEL_EXPORTER_OTLP_PROTOCOL=http/protobuf
OTEL_EXPORTER_OTLP_HEADERS=signoz-ingestion-key=<your key>
OTEL_SERVICE_NAME=qa-agent
# optional
OTEL_METRIC_EXPORT_INTERVAL=10000   # how often metrics are sent, in ms
OTEL_SDK_DISABLED=true              # switch all telemetry off
```

* `.env` is listed in `.gitignore`. **Never commit it and never share the key.**
* If these values are missing, QA Agent runs exactly as before and sends nothing.

---

## 4. Check the connection (1 minute)

Run these in Windows Command Prompt from the project folder:

```cmd
cd /d D:\Projects\QA_Agent
.venv\Scripts\activate
python -m qa_agent.telemetry_check
```

Expected output:

```
Service name : qa-agent
Span name    : qa_agent.telemetry_smoke_test
Trace ID     : 5e373bb9...
traces       : SUCCESS
metrics      : SUCCESS
logs         : SUCCESS
All signals accepted by the backend.
```

`SUCCESS` means SigNoz's server answered "accepted". If you see `FAILURE`,
the lines above it give the HTTP status: `401`/`403` means a wrong key,
a connection error means the network or endpoint is wrong.

---

## 5. Demo script (for presenting)

Use a target you are allowed to test. The project's own fixture site is ideal.

**Before the demo, open two CMD windows.**

Window 1, the safe local target site:

```cmd
cd /d D:\Projects\QA_Agent\tests\fixtures\test-target
..\..\..\.venv\Scripts\python -m http.server 8181
```

Window 2, the QA Agent dashboard:

```cmd
cd /d D:\Projects\QA_Agent
.venv\Scripts\activate
qa-agent-web
```

Open <http://127.0.0.1:5000> in the browser, and SigNoz Cloud in a second tab.

**During the demo:**

1. *"This is QA Agent. I'll start a QA run from the dashboard."* Go to Quick
   Test, enter `http://localhost:8181/index.html`, and start the run.
2. *"The live console is the app's own progress stream (Server-Sent Events).
   Telemetry is additive; it doesn't change this."* Let it finish.
3. Note the **job ID** in the browser address bar: `/run/<job_id>`.
4. Switch to SigNoz, then **Traces → Explorer**. Set the time range to
   *Last 15 minutes* and filter `qa_agent.job_id = '<job_id>'`.
5. Click a row to open the **trace waterfall**. Walk through it:
   * `qa_agent.job` is the whole background job (job_id, domain, findings_count, pages_tested).
   * `qa_agent.run` is the pipeline (mode, browsers, workers).
   * `qa_agent.browser.lifecycle` → `qa_agent.browser.launch` covers starting Chromium.
   * `qa_agent.page.test`, one per page, contains:
     * `qa_agent.page.navigation`: HTTP status, load time.
     * `qa_agent.tester.keyboard / mouse / forms / accessibility / error_detection`: time per tester and findings found.
   * `qa_agent.report.generate` writes the reports.
   * Click a span to show its **attributes** panel.
   * Point out the slowest bar: *"you can see exactly where time goes."*
6. **Logs:** go to Logs → Explorer and filter `service.name = qa-agent`. Show
   "QA run started", "Page tested", and the "Finding: …" lines with
   severity. Open one and click its **trace ID** link to jump to the
   matching trace. That is *correlation*.
7. **Metrics:** open the dashboard you prepared (section 7) showing jobs
   finished, pages tested, findings by severity and p95 page load time.
   Run a second job and watch the numbers update within about 10–20 seconds.
8. *Optional failure demo:* start a run against a URL with nothing behind it,
   e.g. `http://localhost:9999/`. The `qa_agent.page.navigation` span turns
   **red** (error), a "Page could not be loaded" warning log appears, and
   the `qa_agent.pages.tested` metric records `outcome=load_failed`.

**One-sentence summary for the audience:** *"Every QA run is traced end to
end, measured with metrics and logged with correlated events, all exported
with the open OpenTelemetry standard to SigNoz, without changing the app's
behaviour, and without secrets ever leaving the machine."*

---

## 6. Viewing and inspecting traces

**Traces → Explorer**

* **List View** shows one row per span; **Trace View** shows one row per trace.
* Useful filters (type in the search bar):
  * `name = 'qa_agent.job'`: all QA jobs.
  * `qa_agent.job_id = '46d7a0c9'`: one specific job.
  * `name = 'qa_agent.page.test'`: every page tested.
  * `hasError = true` (or the **Has Error** facet on the left): only failed spans.
  * `qa_agent.tester = 'accessibility'`: one tester.
* Click any row to open the **waterfall**. Each bar is a span, and its length
  is its duration. Indentation means "happened inside". Red means error.

**Questions you can answer:**

* *Why was this run slow?* Find the longest bar. Is it a page navigation
  (slow site), a tester, or the LLM call?
* *Which pages had problems?* Look at `qa_agent.findings_count` on each
  `qa_agent.page.test` span.
* *Did the AI planner run, and how long did the LLM take?* Look at
  `qa_agent.test_plan.generate` → `qa_agent.llm.request`.
* *Did it fail, and where?* Red spans carry `error.type` (e.g. `TimeoutError`).

**Services tab → qa-agent** shows latency (P50/P95/P99), error rate and
operations per second, calculated from spans. A high P99 is expected,
because a whole QA job can take many seconds.

---

## 7. Viewing and analysing metrics

**Metrics → Explorer** (or *Dashboards → New dashboard → Add panel*).
Search for `qa_agent`. SigNoz may display the names with underscores, e.g.
`qa_agent_pages_tested`.

| Metric | Type | Labels (attributes) | Good panel |
|---|---|---|---|
| `qa_agent.jobs.started` | counter | `qa_agent.mode` | Sum / rate: how many runs |
| `qa_agent.jobs.finished` | counter | `qa_agent.mode`, `qa_agent.outcome` (success/error) | Group by outcome: success vs failure |
| `qa_agent.jobs.active` | up-down counter | `qa_agent.mode` | Runs in progress right now |
| `qa_agent.job.duration` | histogram, seconds | `qa_agent.mode`, `qa_agent.outcome` | P50 / P95 run duration |
| `qa_agent.pages.tested` | counter | `qa_agent.browser`, `qa_agent.outcome` (tested/load_failed) | Pages per minute; failures |
| `qa_agent.page.load_time` | histogram, ms | `qa_agent.browser` | P95 page load time |
| `qa_agent.findings` | counter | `qa_agent.severity` (critical/high/medium/low/info) | Stacked bar by severity |
| `qa_agent.tester.duration` | histogram, seconds | `qa_agent.tester`, `qa_agent.outcome` | Which tester is slowest |
| `qa_agent.llm.request.duration` | histogram, seconds | `server.address`, `qa_agent.outcome` | AI latency and error rate |

**Suggested demo dashboard (4 panels):**

1. *QA jobs finished*: `qa_agent.jobs.finished`, aggregate **Sum**, group by `qa_agent.outcome`.
2. *Findings by severity*: `qa_agent.findings`, **Sum**, group by `qa_agent.severity`, bar chart.
3. *Page load time P95*: `qa_agent.page.load_time`, aggregate **P95**.
4. *Slowest testers*: `qa_agent.tester.duration`, **P95**, group by `qa_agent.tester`.

**How histograms appear in SigNoz:** the Metrics *Summary* page lists each
histogram as several rows (`.bucket`, `.count`, `.sum`, `.min`, `.max`).
That is just its storage format. In the *Explorer*, pick the metric (the
`.bucket` row is fine), choose a percentile such as **P95** in the
aggregation box, and set **by** to a label such as `qa_agent.tester`. Each
histogram has bucket boundaries sized to its range (see `_TESTER_BUCKETS_S`
etc. in `observability.py`), so the percentiles are accurate.

**Metric terms:** a *counter* only goes up, so you look at its sum or rate.
A *histogram* records many measurements, so you look at percentiles. P95
means "95% of measurements were faster than this". Labels are deliberately
few (never job IDs or URLs), because each unique label value creates a new
time series and too many make metrics slow and expensive ("high
cardinality"). Per-job detail belongs in traces.

---

## 8. Viewing logs

**Logs → Explorer**, filter `service.name = qa-agent`.

| Message | Level | Attributes |
|---|---|---|
| `QA run started` | INFO | `qa_agent.session_id`, `qa_agent.mode` |
| `Page tested` | INFO | `qa_agent.url`, `qa_agent.browser`, `qa_agent.findings_count`, `qa_agent.load_time_ms` |
| `Finding: <title>` | WARN | `qa_agent.severity`, `qa_agent.category`, `qa_agent.url`, `qa_agent.browser` |
| `Page could not be loaded` | WARN | `qa_agent.url`, `qa_agent.browser` |
| `QA run finished` | INFO | `qa_agent.pages_tested`, `qa_agent.findings_count`, `qa_agent.duration_s` |
| `QA run failed` | ERROR | `qa_agent.error_type` |

Each log record carries the **trace_id** and **span_id** of the span that
was active when it was written. Open a log line and use its trace link to
jump straight to the waterfall. That link is what makes logs useful for
debugging.

The dashboard's own live console is unchanged. These events go to a
separate logger (`qa_agent.events`) that only sends to SigNoz.

---

## 9. Privacy and safety rules built into the code

* The ingestion key lives only in `.env`. It is never printed, logged or committed.
* URLs go through `safe_url()`, which drops `?query`, `#fragment` and `user:password@`.
* Errors record only the exception **type** (e.g. `TimeoutError`), never
  the message, which could contain sensitive data.
* LLM spans record host, model and HTTP status, never prompts, responses or API keys.
* If SigNoz is down or the key is wrong, QA runs still work normally. Export
  failures only produce a warning.
* The test suite cannot send data to SigNoz (`OTEL_SDK_DISABLED=true` in `tests/conftest.py`).

---

## 10. Troubleshooting

| Symptom | Check |
|---|---|
| `telemetry_check` says *NOT configured* | `.env` is in the project root and the four `OTEL_*` lines are present. Run from the project folder. |
| `FAILURE` with 401/403 | Ingestion key wrong or expired. Regenerate it in SigNoz → Settings → Ingestion. |
| `FAILURE` with a connection error | Internet/firewall; endpoint region (`in2`) matches your SigNoz workspace. |
| Nothing in SigNoz after a dashboard run | Widen the time range; wait 10–30 s. Restart `qa-agent-web` after editing `.env`. |
| Spans present, metrics missing | Metrics are sent every 10 s; wait, or lower `OTEL_METRIC_EXPORT_INTERVAL`. |
| Want telemetry off | Set `OTEL_SDK_DISABLED=true` in `.env` or the shell. |

---

## 11. Glossary

* **OpenTelemetry (OTel):** the vendor-neutral standard and SDK for producing telemetry. The same code could send to Jaeger, Grafana or Datadog by changing only `.env`.
* **OTLP:** the OpenTelemetry wire protocol. Here it is HTTP + protobuf.
* **SigNoz:** the backend that stores the telemetry and provides the UI.
* **Trace / span:** a trace is one end-to-end operation. Spans are the timed steps inside it, nested parent → child.
* **Attribute:** a key/value label on a span, metric point or log (e.g. `qa_agent.browser=chromium`).
* **Context propagation:** carrying the "current span" into other threads so child spans attach to the right parent (done for page-worker threads in `agent.py`).
* **Exporter / batch processor:** the parts of the SDK that buffer telemetry and send it in the background, so the app is never slowed down by the network.
