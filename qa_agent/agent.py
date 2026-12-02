"""Core QA Agent implementation."""

import contextvars
import copy
import logging
import os
import re
import threading
import time
import uuid
from datetime import datetime
from typing import Any, cast
from urllib.parse import urlparse

from opentelemetry.trace import Status, StatusCode
from playwright.sync_api import Browser, BrowserContext, Page, Playwright, sync_playwright
from playwright.sync_api import TimeoutError as PlaywrightTimeoutError

from .concurrency import Frontier, PageIndexer
from .config import OutputFormat, TestConfig, TestMode
from .models import (
    BrowserResult,
    Finding,
    FindingCategory,
    PageAnalysis,
    Severity,
    TestPlan,
    TestSession,
)
from .observability import (
    log_event,
    mark_error,
    record_job_finished,
    record_job_started,
    record_page,
    record_tester,
    safe_url,
    stage_span,
    timed,
)
from .rate_limiter import HostRateLimiter
from .reporters import ConsoleReporter, JSONReporter, MarkdownReporter, PDFReporter
from .reporters.base import BaseReporter
from .testers import (
    AccessibilityTester,
    CustomTester,
    ErrorDetector,
    FormTester,
    KeyboardTester,
    MouseTester,
    WCAGComplianceTester,
)
from .testers.base import BaseTester


def _extract_domain(url: str) -> str:
    """Return a filesystem-safe domain (including subdomain) from a URL.

    e.g. ``https://www.example.com/path`` → ``www.example.com``
    """
    netloc = urlparse(url).netloc
    # Strip port number if present
    netloc = netloc.split(":")[0]
    # Sanitise: keep alphanumerics, dots, and hyphens; replace anything else
    safe = re.sub(r"[^\w.\-]", "_", netloc)
    return safe or "unknown"


def _hostname(url: str) -> str:
    """Return the bare hostname (no port) from a URL, for rate-limiter keys."""
    return urlparse(url).netloc.split(":")[0]


class QAAgent:
    """Main QA Agent that orchestrates exploratory testing."""

    def __init__(
        self,
        config: TestConfig,
        playwright_factory=None,
        worker_thread_init=None,
        rate_limiter: HostRateLimiter | None = None,
    ):
        # Deep-copy so per-session output-dir derivation below never mutates the
        # caller's config — essential when the same TestConfig template is handed
        # to several concurrent agents (e.g. by BatchRunner).
        self.config = copy.deepcopy(config)
        config = self.config
        self.session: TestSession | None = None
        self.browser: Browser | None = None
        self.context: BrowserContext | None = None
        self.page: Page | None = None
        self.error_detector: ErrorDetector | None = None
        self.visited_urls: set[str] = set()
        self.urls_to_visit: list[str] = []
        self.test_plan: TestPlan | None = None
        self.stop_event: threading.Event | None = None  # Set by web server to request graceful stop
        self._reauth_count: int = 0  # Guards against infinite re-auth loops on bad credentials
        self._active_browser_version: str | None = None

        # If instructions explicitly mention logout/destructive flows, honour the user's intent
        # and disable the default destructive-link heuristic in explore mode.
        _instruction_text = (config.instructions or "").lower()
        _destructive_keywords = ["logout", "log out", "sign out", "signout", "log-out", "sign-out"]
        self._allow_destructive_urls: bool = any(kw in _instruction_text for kw in _destructive_keywords)

        # Optional factory callable that returns a sync_playwright() context manager.
        # Used by tests to inject a mock playwright without touching the network.
        self._playwright_factory = playwright_factory

        # Optional callable run at the very start of each worker thread. The web
        # layer uses this to route the worker's stdout to the right job queue.
        self._worker_thread_init = worker_thread_init

        # Concurrency state (used only when config.workers > 1).
        self._session_lock = threading.Lock()  # guards session aggregation
        self._page_indexer = PageIndexer()      # worker-safe screenshot indices
        self._recording_paths: list[str] = []   # one video per worker context

        # Shared per-host navigation rate limiter. One instance per QAAgent run
        # so all page-workers throttle against the same per-host budget.
        # BatchRunner may pass a shared instance so concurrent sessions hitting
        # the same host also share the budget; otherwise each agent builds its
        # own from config.rate_limit.
        self._rate_limiter = (
            rate_limiter if rate_limiter is not None else HostRateLimiter(config.rate_limit)
        )

        # Generate the session ID here so all output paths can be organized
        # under a session-specific subdirectory before reporters are created.
        self.session_id = str(uuid.uuid4())[:8]

        # Build the session base: output/{domain}/{session_id}/
        domain = _extract_domain(config.urls[0]) if config.urls else "unknown"
        session_base = os.path.join(config.output_dir, domain, self.session_id)
        config.output_dir = os.path.join(session_base, "qa_reports")
        config.screenshots.output_dir = os.path.join(session_base, "screenshots")
        config.recording.output_dir = os.path.join(session_base, "recordings")

        # Initialize reporters
        self.reporters: list[BaseReporter] = []
        if OutputFormat.CONSOLE in config.output_formats:
            self.reporters.append(ConsoleReporter(config.output_dir))
        if OutputFormat.MARKDOWN in config.output_formats:
            self.reporters.append(MarkdownReporter(config.output_dir))
        if OutputFormat.JSON in config.output_formats:
            self.reporters.append(JSONReporter(config.output_dir))
        if OutputFormat.PDF in config.output_formats:
            self.reporters.append(PDFReporter(config.output_dir))

        self.console = next(
            (r for r in self.reporters if isinstance(r, ConsoleReporter)),
            ConsoleReporter(config.output_dir)
        )

    def run(self) -> TestSession:
        """Run the complete QA test session."""
        with stage_span(
            "qa_agent.run",
            {
                "qa_agent.session_id": self.session_id,
                "qa_agent.mode": self.config.mode.value,
                "qa_agent.browsers": ",".join(self.config.browsers or ["chromium"]),
                "qa_agent.workers": self.config.workers,
                "qa_agent.ai_planning": bool(self.config.instructions),
            },
        ) as span:
            mode = self.config.mode.value
            record_job_started(mode)
            log_event("QA run started", session_id=self.session_id, mode=mode)
            with timed() as t:
                try:
                    session = self._run_session()
                except BaseException as exc:
                    record_job_finished(mode, "error", time.perf_counter() - t["start"])
                    log_event(
                        "QA run failed",
                        logging.ERROR,
                        session_id=self.session_id,
                        error_type=type(exc).__name__,
                    )
                    raise
            span.set_attribute("qa_agent.findings_count", session.total_findings)
            span.set_attribute("qa_agent.pages_tested", len(session.pages_tested))
            record_job_finished(
                mode, "success", t["seconds"], dict(session.findings_by_severity)
            )
            log_event(
                "QA run finished",
                session_id=self.session_id,
                mode=mode,
                pages_tested=len(session.pages_tested),
                findings_count=session.total_findings,
                duration_s=round(t["seconds"], 2),
            )
            return session

    def _run_session(self) -> TestSession:
        self.session = TestSession(
            session_id=self.session_id,
            start_time=datetime.now(),
            config_summary={
                "mode": self.config.mode.value,
                "urls": self.config.urls,
                "headless": self.config.headless,
                "max_depth": self.config.max_depth if self.config.mode == TestMode.EXPLORE else None,
                "max_pages": self.config.max_pages if self.config.mode == TestMode.EXPLORE else None,
            }
        )

        # Generate AI test plan if instructions were provided
        if self.config.instructions:
            with stage_span("qa_agent.test_plan.generate") as span:
                self._generate_test_plan()
                span.set_attribute("qa_agent.plan.generated", self.test_plan is not None)
                if self.test_plan is not None:
                    span.set_attribute(
                        "qa_agent.plan.custom_steps", len(self.test_plan.custom_steps)
                    )

        if len(self.config.browsers) > 1:
            self._run_cross_browser()
        else:
            browser_name = self.config.browsers[0] if self.config.browsers else "chromium"
            self._run_single_browser_lifecycle(browser_name)

        # Run Part 1 DevOps & API Testers
        findings_before = self.session.total_findings
        with stage_span("qa_agent.devops_testers") as span:
            self._run_devops_testers()
            span.set_attribute(
                "qa_agent.findings_count", self.session.total_findings - findings_before
            )

        self.session.end_time = datetime.now()

        # Post-run LLM summary (opt-in)
        if self.config.generate_summary:
            with stage_span("qa_agent.summary.generate") as span:
                self._generate_summary()
                span.set_attribute("qa_agent.summary.generated", bool(self.session.summary))

        # Generate reports
        with stage_span(
            "qa_agent.report.generate",
            {"qa_agent.report.formats": ",".join(f.value for f in self.config.output_formats)},
        ):
            self._generate_reports()

        return self.session

    def _run_cross_browser(self):
        """Execute test run across all selected browsers, saving separate results."""
        self.console.print_progress(
            f"Starting cross-browser testing across: {', '.join(self.config.browsers)}"
        )
        for browser_name in self.config.browsers:
            self.console.print_progress(f"\n--- Testing in Browser: {browser_name.upper()} ---")
            self._run_single_browser_lifecycle(browser_name)

    def _run_single_browser_lifecycle(self, browser_name: str):
        """Run the testing lifecycle for one specific browser engine."""
        with stage_span(
            "qa_agent.browser.lifecycle", {"qa_agent.browser": browser_name}
        ) as span:
            self._run_single_browser_lifecycle_inner(browser_name)
            assert self.session is not None
            b_result = self.session.browser_results.get(browser_name)
            if b_result is not None:
                span.set_attribute("qa_agent.browser.status", b_result.status)
                span.set_attribute("qa_agent.pages_tested", len(b_result.pages_tested))
                span.set_attribute("qa_agent.findings_count", b_result.total_findings)
                if b_result.status in ("error", "unavailable"):
                    span.set_status(Status(StatusCode.ERROR, f"browser {b_result.status}"))

    def _run_single_browser_lifecycle_inner(self, browser_name: str):
        assert self.session is not None
        b_start = datetime.now()
        b_result = BrowserResult(
            browser=browser_name,
            start_time=b_start,
            status="passed",
        )

        prev_browser_type = self.config.browser_type
        prev_screenshot_dir = self.config.screenshots.output_dir
        self.config.browser_type = browser_name

        if len(self.config.browsers) > 1:
            self.config.screenshots.output_dir = os.path.join(prev_screenshot_dir, browser_name)
            os.makedirs(self.config.screenshots.output_dir, exist_ok=True)

        self.visited_urls.clear()
        self.urls_to_visit.clear()

        pages_before = len(self.session.pages_tested)

        try:
            if self.config.workers > 1:
                self._run_concurrent()
            else:
                with self._factory()() as playwright:
                    try:
                        self._setup_browser(playwright, browser_name=browser_name)
                    except Exception as launch_err:
                        error_str = str(launch_err)
                        self.console.print_error(
                            f"Browser '{browser_name}' failed to launch: {error_str}"
                        )
                        is_unavail = "executable" in error_str.lower() or "not found" in error_str.lower()
                        b_result.status = "unavailable" if is_unavail else "error"
                        b_result.error_message = error_str
                        b_result.end_time = datetime.now()
                        b_result.duration_seconds = (b_result.end_time - b_start).total_seconds()
                        self.session.browser_results[browser_name] = b_result
                        return

                    try:
                        if self.config.auth:
                            self._authenticate()

                        if self.config.mode == TestMode.FOCUSED:
                            self._run_focused_mode()
                        else:
                            self._run_explore_mode()
                    finally:
                        self._cleanup()

            b_result.end_time = datetime.now()
            b_result.duration_seconds = (b_result.end_time - b_start).total_seconds()
            b_result.browser_version = self._active_browser_version

            new_pages = self.session.pages_tested[pages_before:]
            b_result.pages_tested = [p.url for p in new_pages]

            new_findings: list[Finding] = []
            for p in new_pages:
                new_findings.extend(p.findings)

            b_result.findings = new_findings
            b_result.total_findings = len(new_findings)
            b_result.status = "issues_found" if new_findings else "passed"
            b_result.screenshot_paths = [
                f.screenshot_path for f in new_findings if f.screenshot_path
            ]
            self.session.browser_results[browser_name] = b_result

        except Exception as exc:
            self.console.print_error(f"Error during testing in {browser_name}: {exc}")
            b_result.status = "error"
            b_result.error_message = str(exc)
            b_result.end_time = datetime.now()
            b_result.duration_seconds = (b_result.end_time - b_start).total_seconds()
            self.session.browser_results[browser_name] = b_result
        finally:
            self.config.browser_type = prev_browser_type
            self.config.screenshots.output_dir = prev_screenshot_dir

    def _run_devops_testers(self):
        """Execute Part 1 DevOps testers (API, Newman, Code Quality, Security, Health) if enabled."""
        if self.config.enable_api_tests and self.config.urls:
            from .testers.api_tester import APITester
            for url in self.config.urls:
                api_tester = APITester()
                findings = api_tester.test_endpoint("GET", url)
                for f in findings:
                    self.session.add_finding(f)

        if self.config.postman_collection:
            from .testers.newman_tester import NewmanTester
            newman_tester = NewmanTester(self.config.postman_collection)
            for f in newman_tester.run():
                self.session.add_finding(f)

        if self.config.enable_code_quality:
            from .testers.code_quality import CodeQualityTester
            cq_tester = CodeQualityTester()
            for f in cq_tester.run_all():
                self.session.add_finding(f)

        if self.config.enable_security_checks:
            from .testers.security_checks import SecurityTester
            sec_tester = SecurityTester()
            for f in sec_tester.run_all():
                self.session.add_finding(f)

        if self.config.enable_project_health:
            from .testers.project_health import ProjectHealthTester
            health_tester = ProjectHealthTester()
            for f in health_tester.run_all():
                self.session.add_finding(f)

        if self.config.enable_docker_tests:
            from .testers.docker_tester import DockerTester
            docker_tester = DockerTester()
            for f in docker_tester.run_all():
                self.session.add_finding(f)

        if self.config.enable_container_security:
            from .testers.container_security import ContainerSecurityTester
            csec_tester = ContainerSecurityTester()
            for f in csec_tester.run_trivy_scan():
                self.session.add_finding(f)

        if self.config.enable_web_security and self.config.urls:
            from .testers.zap_tester import ZAPTester
            for url in self.config.urls:
                zap_tester = ZAPTester(target_url=url)
                for f in zap_tester.run():
                    self.session.add_finding(f)

        if self.config.enable_performance_tests and self.config.urls:
            from .testers.performance_tester import PerformanceTester
            for url in self.config.urls:
                perf_tester = PerformanceTester(
                    target_url=url,
                    users=self.config.locust_users,
                    spawn_rate=self.config.locust_spawn_rate,
                    duration=self.config.locust_duration,
                    max_error_rate=self.config.max_error_rate,
                    max_p95_ms=self.config.max_p95_ms,
                )
                for f in perf_tester.run():
                    self.session.add_finding(f)

    def _generate_test_plan(self):
        """Call the AI planner to interpret instructions and build a TestPlan.

        Results are stored in a filesystem cache (keyed by instructions + URLs)
        and reused on subsequent runs with identical inputs unless
        ``config.use_plan_cache`` is False.
        """
        from .ai_planner import AIPlannerClient, effective_model
        from .llm_client import LLMError, LLMProvider
        from .plan_cache import PlanCache

        assert self.session is not None
        assert self.config.instructions is not None

        cache = PlanCache() if self.config.use_plan_cache else None
        cache_key = PlanCache.make_key(self.config.instructions, self.config.urls) if cache else None

        # Try cache first
        if cache and cache_key:
            cached = cache.get(cache_key)
            if cached is not None:
                self.console.print_progress("Using cached AI test plan (pass --no-cache to regenerate).")
                self.test_plan = cached
                self._apply_test_plan()
                if self.test_plan and self.test_plan.warnings:
                    self.session.config_summary["plan_warnings"] = self.test_plan.warnings
                return

        provider = self.config.llm_provider
        # Seamlessly fall back to OmniKey if Anthropic key is absent but OmniKey is configured
        if (
            provider == LLMProvider.ANTHROPIC
            and not os.environ.get("ANTHROPIC_API_KEY")
            and os.environ.get("OMNIKEY_API_KEY")
        ):
            provider = LLMProvider.OMNIKEY

        model_name = effective_model(provider, self.config.ai_model)
        self.console.print_progress(
            f"Generating AI test plan using {provider.value}/{model_name}…"
        )
        try:
            planner = AIPlannerClient(
                provider=provider,
                model=self.config.ai_model,
            )
            base_url = self.config.urls[0] if self.config.urls else ""
            self.test_plan = planner.plan(self.config.instructions, base_url)

            if cache and cache_key:
                cache.set(cache_key, self.test_plan)

            self._apply_test_plan()
            if self.test_plan and self.test_plan.warnings:
                self.session.config_summary["plan_warnings"] = self.test_plan.warnings
            if self.test_plan and hasattr(self.test_plan, "nl_test_cases") and self.test_plan.nl_test_cases:
                self.session.nl_test_cases = self.test_plan.nl_test_cases


        except LLMError as exc:
            self.console.print_progress(
                f"Warning: AI planning failed — {exc}\nContinuing with standard tests only."
            )
            self.test_plan = None
        except Exception as exc:
            self.console.print_progress(
                f"Warning: AI planning failed ({exc}). Continuing with standard tests only."
            )
            self.test_plan = None

    def _apply_test_plan(self):
        """Print the test plan summary and enqueue any suggested URLs."""
        assert self.test_plan is not None
        self.console.print_progress(f"Test plan: {self.test_plan.summary}")
        if self.test_plan.focus_areas:
            self.console.print_progress(
                "Focus areas: " + ", ".join(self.test_plan.focus_areas)
            )
        if self.test_plan.warnings:
            for warning in self.test_plan.warnings:
                self.console.print_warning(warning)
        self.console.print_progress(
            f"Custom test steps: {len(self.test_plan.custom_steps)}"
        )

        existing = set(self.config.urls)
        added: list[str] = []
        for url in self.test_plan.suggested_urls:
            if url and url not in existing:
                self.config.urls.append(url)
                existing.add(url)
                added.append(url)
        if added:
            self.console.print_progress(
                "AI suggested additional URL(s) to test: " + ", ".join(added)
            )

        if self.test_plan.notes:
            self.console.print_progress(f"Notes: {self.test_plan.notes}")

    def _generate_summary(self):
        """Call the LLM post-run to produce a narrative summary of findings."""
        from .summarizer import generate_summary

        assert self.session is not None
        self.console.print_progress("Generating results summary with AI...")
        result = generate_summary(
            session=self.session,
            provider=self.config.llm_provider,
            model=self.config.ai_model,
        )
        if result:
            self.session.summary = result
            self.console.print_progress("AI summary complete.")
        else:
            self.console.print_progress(
                "Warning: AI summary generation failed — continuing without it."
            )

    def _factory(self):
        """Return the playwright context-manager factory (real or injected mock)."""
        return self._playwright_factory if self._playwright_factory is not None else sync_playwright

    def _launch_browser(self, playwright: Playwright, browser_name: str | None = None) -> Browser:
        """Launch a browser engine with the configured options."""
        name = (browser_name or self.config.browser_type or "chromium").lower()
        if name == "firefox":
            engine = playwright.firefox
        elif name == "webkit":
            engine = playwright.webkit
        else:
            engine = playwright.chromium
        with stage_span(
            "qa_agent.browser.launch",
            {"qa_agent.browser": name, "qa_agent.headless": self.config.headless},
        ):
            browser = engine.launch(headless=self.config.headless)
        self._active_browser_version = getattr(browser, "version", None)
        return browser

    def _new_context_page(self, browser: Browser, storage_state=None) -> tuple[BrowserContext, Page]:
        """Create a browser context + page with the configured options.

        ``storage_state`` (a dict exported from a previously authenticated
        context) seeds cookies/localStorage so per-worker contexts inherit the
        logged-in session without each repeating the login flow.
        """
        context_options: dict = {
            "viewport": {
                "width": self.config.viewport_width,
                "height": self.config.viewport_height,
            },
        }

        # Set up recording if enabled
        if self.config.recording.enabled:
            os.makedirs(self.config.recording.output_dir, exist_ok=True)
            context_options["record_video_dir"] = self.config.recording.output_dir
            context_options["record_video_size"] = self.config.recording.video_size

        # Add custom headers if provided in auth
        if self.config.auth and self.config.auth.headers:
            context_options["extra_http_headers"] = self.config.auth.headers

        if storage_state is not None:
            context_options["storage_state"] = storage_state

        context = browser.new_context(**context_options)
        context.set_default_timeout(self.config.timeout)
        page = context.new_page()
        return context, page

    def _setup_browser(self, playwright, browser_name: str | None = None):
        """Set up the shared browser/context/page for the sequential code path."""
        self.browser = self._launch_browser(playwright, browser_name=browser_name)
        self.context, self.page = self._new_context_page(self.browser)

        # Set up error detector
        self.error_detector = ErrorDetector(self.page, self.config)
        self.error_detector.attach_listeners()

    def _authenticate(self, page: Page | None = None, context: BrowserContext | None = None):
        """Perform authentication if configured.

        Operates on the given ``page``/``context`` when supplied (used by
        concurrent workers re-authenticating on their own browser), otherwise
        falls back to the agent's shared ``self.page``/``self.context``.
        """
        auth = self.config.auth
        if auth is None:
            return
        context = context if context is not None else self.context
        assert context is not None

        # Handle cookies (no page needed). Cookies are user-supplied dicts that
        # match Playwright's SetCookieParam shape at runtime; cast for the typer.
        if auth.cookies:
            cookies = [auth.cookies] if isinstance(auth.cookies, dict) else auth.cookies
            context.add_cookies(cast("Any", cookies))
            return

        # Handle form-based auth
        page = page if page is not None else self.page
        assert page is not None
        if auth.auth_url and auth.username and auth.password:
            self.console.print_progress(f"Authenticating at {auth.auth_url}")
            self._rate_limiter.acquire(_hostname(auth.auth_url))
            page.goto(auth.auth_url)

            ctx = self.config.invocation_context
            if ctx == "cli":
                _selector_hint = (
                    'Tip: use --auth-file with a JSON file, e.g.:\n'
                    '  {\n'
                    '    "auth_url": "https://example.com/login",\n'
                    '    "username": "user@example.com",\n'
                    '    "password": "yourpassword",\n'
                    '    "username_selector": "input#email",\n'
                    '    "password_selector": "input#password",\n'
                    '    "submit_selector": "button[type=\'submit\']"\n'
                    '  }'
                )
            elif ctx == "web":
                _selector_hint = (
                    "Tip: expand the Advanced section under Authentication and "
                    "enter custom CSS selectors for the username, password, and submit fields."
                )
            else:
                _selector_hint = (
                    "Tip: set username_selector, password_selector, and submit_selector "
                    "on AuthConfig to target the correct form fields."
                )

            # Find and fill username
            username_selector = auth.username_selector or 'input[type="email"], input[type="text"][name*="user"], input[name*="email"], input#username, input#email'
            try:
                page.fill(username_selector, auth.username)
            except Exception as e:
                msg = f"Could not fill username field: {e}"
                if isinstance(e, PlaywrightTimeoutError) and not auth.username_selector:
                    msg += f"\n  {_selector_hint}"
                self.console.print_error(msg)

            # Find and fill password
            password_selector = auth.password_selector or 'input[type="password"]'
            try:
                page.fill(password_selector, auth.password)
            except Exception as e:
                msg = f"Could not fill password field: {e}"
                if isinstance(e, PlaywrightTimeoutError) and not auth.password_selector:
                    msg += f"\n  {_selector_hint}"
                self.console.print_error(msg)

            # Submit
            submit_selector = auth.submit_selector or 'button[type="submit"], input[type="submit"], button:has-text("Login"), button:has-text("Sign in")'
            try:
                page.click(submit_selector)
                page.wait_for_load_state("networkidle", timeout=10000)
            except Exception as e:
                msg = f"Could not submit login form: {e}"
                if isinstance(e, PlaywrightTimeoutError) and not auth.submit_selector:
                    msg += f"\n  {_selector_hint}"
                self.console.print_error(msg)

    def _run_focused_mode(self):
        """Run tests on specific URLs only."""
        for url in self.config.urls:
            if self.stop_event and self.stop_event.is_set():
                break
            if url in self.visited_urls:
                continue

            self._test_page(url)
            self.visited_urls.add(url)

    def _run_explore_mode(self):
        """Explore and test pages, following links (sequential path)."""
        # Initialize with seed URLs
        self.urls_to_visit = list(self.config.urls)
        depth_map = {url: 0 for url in self.urls_to_visit}

        while self.urls_to_visit and len(self.visited_urls) < self.config.max_pages:
            if self.stop_event and self.stop_event.is_set():
                break
            url = self.urls_to_visit.pop(0)

            if url in self.visited_urls:
                continue

            current_depth = depth_map.get(url, 0)

            if current_depth > self.config.max_depth:
                continue

            self._test_page(url)
            self.visited_urls.add(url)

            # Discover new links
            if current_depth < self.config.max_depth:
                assert self.page is not None
                new_links = self._discover_links(self.page, url)
                for link in new_links:
                    new_url = link['href']
                    if new_url not in self.visited_urls and new_url not in self.urls_to_visit:
                        if not self._should_skip_url(new_url, link.get('text', '')):
                            self.urls_to_visit.append(new_url)
                            depth_map[new_url] = current_depth + 1

    # -- concurrent (multi-worker) path --------------------------------------

    def _run_concurrent(self):
        """Test pages with ``config.workers`` cooperating worker threads.

        Each worker owns its own browser/context/page and pulls URLs from a
        shared thread-safe :class:`Frontier`. Authentication, when configured,
        is performed once on a bootstrap context and exported as a
        ``storage_state`` dict that seeds every worker context.
        """
        assert self.session is not None
        storage_state = self._bootstrap_auth()

        if self.config.mode == TestMode.FOCUSED:
            frontier = Frontier(
                max_pages=max(1, len(self.config.urls)),
                max_depth=0,  # focused mode never discovers links
                stop_event=self.stop_event,
            )
            num_workers = min(self.config.workers, max(1, len(self.config.urls)))
        else:
            frontier = Frontier(
                max_pages=self.config.max_pages,
                max_depth=self.config.max_depth,
                stop_event=self.stop_event,
            )
            num_workers = self.config.workers

        frontier.seed(self.config.urls, depth=0)

        threads = [
            threading.Thread(
                # Each worker runs in its own copy of this thread's context so
                # its page spans stay children of the browser-lifecycle span.
                target=contextvars.copy_context().run,
                args=(self._worker_loop, frontier, storage_state),
                name=f"qa-worker-{i}",
                daemon=True,
            )
            for i in range(num_workers)
        ]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        # Surface collected recordings (one video per worker context).
        if self._recording_paths:
            self.session.recording_path = self._recording_paths[0]
            if len(self._recording_paths) > 1:
                self.session.config_summary["recording_paths"] = list(self._recording_paths)

    def _bootstrap_auth(self):
        """Authenticate once and return an exported ``storage_state`` (or None)."""
        if not self.config.auth:
            return None
        storage_state = None
        with self._factory()() as playwright:
            browser = self._launch_browser(playwright)
            context, page = self._new_context_page(browser)
            # Temporarily expose on self so _authenticate's fallbacks work.
            self.context, self.page = context, page
            try:
                self._authenticate(page=page, context=context)
                storage_state = context.storage_state()
            except Exception as exc:
                self.console.print_error(f"Bootstrap authentication failed: {exc}")
            finally:
                context.close()
                browser.close()
        return storage_state

    def _worker_loop(self, frontier: Frontier, storage_state):
        """Worker thread: own a browser, drain the frontier until exhausted."""
        if self._worker_thread_init is not None:
            try:
                self._worker_thread_init()
            except Exception as exc:
                self.console.print_error(f"worker_thread_init failed: {exc}")

        with self._factory()() as playwright:
            browser = self._launch_browser(playwright)
            context, page = self._new_context_page(browser, storage_state=storage_state)
            error_detector = ErrorDetector(page, self.config)
            if self.config.test_console_errors or self.config.test_network_errors:
                error_detector.attach_listeners()

            try:
                while True:
                    claimed = frontier.claim()
                    if claimed is None:
                        break
                    url, depth = claimed
                    try:
                        self._test_page_on(page, error_detector, url, self._page_indexer.next())
                        if self.config.mode == TestMode.EXPLORE and depth < self.config.max_depth:
                            links = self._discover_links(page, url)
                            new_urls = [
                                link['href'] for link in links
                                if not self._should_skip_url(link['href'], link.get('text', ''))
                            ]
                            frontier.add_links(new_urls, depth)
                    except Exception as exc:
                        self.console.print_error(f"Worker error on {url}: {exc}")
                    finally:
                        frontier.complete_one()
            finally:
                self._capture_recording(page)
                try:
                    context.close()
                    browser.close()
                except Exception:
                    pass

    def _capture_recording(self, page: Page) -> None:
        """Record a worker context's video path, if recording is enabled."""
        if not self.config.recording.enabled:
            return
        try:
            video = page.video
            if video:
                path = video.path()
                if path:
                    with self._session_lock:
                        self._recording_paths.append(str(path))
        except Exception:
            pass

    def _add_page_analysis(self, page_analysis: PageAnalysis) -> None:
        """Thread-safe aggregation of a page result into the session."""
        assert self.session is not None
        with self._session_lock:
            self.session.add_page_analysis(page_analysis)

    def _test_page(self, url: str):
        """Test a single page on the agent's shared browser (sequential path)."""
        assert self.page is not None
        assert self.error_detector is not None
        self._test_page_on(self.page, self.error_detector, url, self._page_indexer.next())

    def _test_page_on(self, page: Page, error_detector: "ErrorDetector", url: str, page_index: int):
        """Test a single page on the given page/error_detector.

        ``page_index`` is a globally unique, worker-safe counter used to name
        screenshots so concurrent workers never collide.
        """
        assert self.session is not None
        with stage_span(
            "qa_agent.page.test",
            {
                "url.full": safe_url(url),
                "qa_agent.page_index": page_index,
                "qa_agent.browser": self.config.browser_type,
            },
        ) as span:
            pages_before = len(self.session.pages_tested)
            self._test_page_on_inner(page, error_detector, url, page_index)
            new_pages = self.session.pages_tested[pages_before:]
            span.set_attribute("qa_agent.page.tested", bool(new_pages))
            browser = self.config.browser_type
            if not new_pages:
                record_page(browser, "load_failed")
                log_event("Page could not be loaded", logging.WARNING,
                          url=safe_url(url), browser=browser)
                return
            analysis = new_pages[0]
            span.set_attribute("qa_agent.findings_count", len(analysis.findings))
            record_page(browser, "tested", analysis.load_time_ms)
            log_event(
                "Page tested",
                url=safe_url(url),
                browser=browser,
                findings_count=len(analysis.findings),
                load_time_ms=round(analysis.load_time_ms or 0.0, 1),
            )
            for finding in analysis.findings:
                log_event(
                    f"Finding: {finding.title}",
                    logging.WARNING,
                    severity=finding.severity.value,
                    category=finding.category.value,
                    url=safe_url(finding.url),
                    browser=browser,
                )

    def _test_page_on_inner(
        self, page: Page, error_detector: "ErrorDetector", url: str, page_index: int
    ):
        assert page is not None
        assert self.session is not None
        self.console.print_page_start(url)

        with stage_span("qa_agent.page.navigation", {"url.full": safe_url(url)}) as nav_span:
            try:
                start_time = time.time()
                self._rate_limiter.acquire(_hostname(url))
                response = page.goto(url, wait_until="domcontentloaded", timeout=self.config.timeout)
                if response is None or response.status < 400:
                    try:
                        page.wait_for_load_state("networkidle", timeout=10000)
                    except Exception:
                        # networkidle timeout is common on sites with background analytics/streaming;
                        # domcontentloaded succeeded, so the page is ready for interaction and testing
                        pass
                load_time = (time.time() - start_time) * 1000
                nav_span.set_attribute("qa_agent.page.load_time_ms", round(load_time, 1))
                status = getattr(response, "status", None)
                if isinstance(status, int):
                    nav_span.set_attribute("http.response.status_code", status)
                    if status >= 400:
                        nav_span.set_status(Status(StatusCode.ERROR, f"HTTP {status}"))
                if self.config.screenshots.enabled:
                    self._take_screenshot(page, f"page_{page_index}_preview")
            except Exception as e:
                mark_error(nav_span, e)
                self.console.print_error(f"Error loading page: {e}")
                return


        # If we were redirected to the login page, re-authenticate once and continue.
        # Guard against infinite loops when credentials are wrong.
        auth = self.config.auth
        if auth and auth.auth_url and page.url != url:
            auth_path = urlparse(auth.auth_url).path.rstrip('/')
            current_path = urlparse(page.url).path.rstrip('/')
            if auth_path and current_path == auth_path:
                if self._reauth_count < 1:
                    self._reauth_count += 1
                    self.console.print_progress("Detected redirect to login page, re-authenticating...")
                    self._authenticate(page=page, context=page.context)
                else:
                    self.console.print_error(
                        "Re-authentication attempted but still redirected to login page — "
                        "check credentials. Skipping further re-auth attempts."
                    )
                    return

        # Fail fast on page-level HTTP errors — report one finding, skip all testers
        if response is not None and response.status >= 400:
            status = response.status
            severity = Severity.CRITICAL if status >= 500 else Severity.HIGH
            finding = Finding(
                title=f"HTTP {status} – page not available",
                description=f"Page returned HTTP {status} ({response.status_text}). No further tests were run.",
                category=FindingCategory.NETWORK_ERROR,
                severity=severity,
                url=url,
                metadata={"status": status, "status_text": response.status_text},
                browser=self.config.browser_type,
                browser_version=self._active_browser_version,
            )
            self.console.print_finding(finding)
            page_analysis = PageAnalysis(
                url=url,
                title=f"HTTP {status}",
                load_time_ms=load_time,
                interactive_elements=0,
                forms_count=0,
                links_count=0,
                images_count=0,
                findings=[finding],
            )
            self._add_page_analysis(page_analysis)
            if error_detector is not None:
                error_detector.console_messages = []
                error_detector.network_errors = []
                error_detector.js_errors = []
            return

        # Gather page info
        page_info = self._analyze_page_structure(page)

        page_analysis = PageAnalysis(
            url=url,
            title=page.title(),
            load_time_ms=load_time,
            interactive_elements=page_info["interactive_elements"],
            forms_count=page_info["forms_count"],
            links_count=page_info["links_count"],
            images_count=page_info["images_count"],
        )

        # Run testers
        all_findings: list[Finding] = []
        tester: BaseTester

        if self.config.test_keyboard:
            self.console.print_test_category("keyboard navigation")
            tester = KeyboardTester(page, self.config)
            findings = self._run_tester("keyboard", tester)
            all_findings.extend(findings)
            for f in findings:
                self.console.print_finding(f)

        if self.config.test_mouse:
            self.console.print_test_category("mouse interaction")
            tester = MouseTester(page, self.config)
            findings = self._run_tester("mouse", tester)
            all_findings.extend(findings)
            for f in findings:
                self.console.print_finding(f)

        if self.config.test_forms:
            self.console.print_test_category("form handling")
            tester = FormTester(page, self.config)
            findings = self._run_tester("forms", tester)
            all_findings.extend(findings)
            for f in findings:
                self.console.print_finding(f)

        if self.config.test_accessibility:
            self.console.print_test_category("accessibility")
            tester = AccessibilityTester(page, self.config)
            findings = self._run_tester("accessibility", tester)
            all_findings.extend(findings)
            for f in findings:
                self.console.print_finding(f)

        if self.config.test_wcag_compliance:
            self.console.print_test_category("WCAG 2.1 AA compliance")
            tester = WCAGComplianceTester(page, self.config)
            findings = self._run_tester("wcag_compliance", tester)
            all_findings.extend(findings)
            for f in findings:
                self.console.print_finding(f)

        if self.config.test_console_errors or self.config.test_network_errors:
            assert error_detector is not None
            self.console.print_test_category("error detection")
            findings = self._run_tester("error_detection", error_detector)
            all_findings.extend(findings)
            for f in findings:
                self.console.print_finding(f)

            error_detector.get_summary()
            page_analysis.console_errors = [
                m["text"] for m in error_detector.console_messages
                if m["type"] == "error"
            ]
            page_analysis.network_errors = error_detector.network_errors

        if self.test_plan and self.test_plan.custom_steps:
            self.console.print_test_category("custom AI steps")
            tester = CustomTester(page, self.config, self.test_plan)
            findings = self._run_tester("custom_ai_steps", tester)
            all_findings.extend(findings)
            for f in findings:
                self.console.print_finding(f)
            if self.session is not None:
                self.session.nl_execution_results.extend(tester.execution_results)
                if hasattr(self.test_plan, "nl_test_cases") and self.test_plan.nl_test_cases and not self.session.nl_test_cases:
                    self.session.nl_test_cases = self.test_plan.nl_test_cases


        # Attach browser context metadata to all findings
        for finding in all_findings:
            if not finding.browser:
                finding.browser = self.config.browser_type
            if not finding.browser_version:
                finding.browser_version = self._active_browser_version

        # Take screenshot if there were errors
        if all_findings and self.config.screenshots.on_error:
            screenshot_path = self._take_screenshot(page, f"page_{page_index}")
            if screenshot_path:
                for finding in all_findings:
                    if not finding.screenshot_path:
                        finding.screenshot_path = screenshot_path

        page_analysis.findings = all_findings
        self._add_page_analysis(page_analysis)

        # Reset error detector for next page
        if error_detector is not None:
            error_detector.console_messages = []
            error_detector.network_errors = []
            error_detector.js_errors = []

    def _run_tester(self, name: str, tester: BaseTester) -> list[Finding]:
        """Run one tester inside a ``qa_agent.tester.<name>`` span."""
        with stage_span(f"qa_agent.tester.{name}", {"qa_agent.tester": name}) as span:
            with timed() as t:
                try:
                    findings = tester.run()
                except Exception:
                    record_tester(name, time.perf_counter() - t["start"], "error")
                    raise
            record_tester(name, t["seconds"], "success")
            span.set_attribute("qa_agent.findings_count", len(findings))
            return findings

    def _analyze_page_structure(self, page: Page) -> dict:
        """Analyze the structure of the current page."""
        assert page is not None
        try:
            return dict(page.evaluate("""() => ({
                interactive_elements: document.querySelectorAll('a, button, input, select, textarea, [onclick], [role="button"]').length,
                forms_count: document.querySelectorAll('form').length,
                links_count: document.querySelectorAll('a[href]').length,
                images_count: document.querySelectorAll('img').length,
            })"""))
        except Exception:
            return {
                "interactive_elements": 0,
                "forms_count": 0,
                "links_count": 0,
                "images_count": 0,
            }

    _DESTRUCTIVE_URL_PATTERNS = [
        r'/logout', r'/log-out', r'/sign-out', r'/signout',
        r'/delete-account', r'/deactivate',
    ]
    _DESTRUCTIVE_LINK_TEXT = [
        'log out', 'logout', 'sign out', 'signout', 'delete account', 'deactivate account',
    ]

    def _discover_links(self, page: Page, current_url: str) -> list[dict]:
        """Discover links on the current page for exploration."""
        assert page is not None
        try:
            raw = page.evaluate("""() => {
                const links = document.querySelectorAll('a[href]');
                return Array.from(links).map(a => ({
                    href: a.href,
                    text: (a.textContent || '').trim().toLowerCase()
                })).filter(item =>
                    item.href &&
                    !item.href.startsWith('javascript:') &&
                    !item.href.startsWith('mailto:') &&
                    !item.href.startsWith('tel:') &&
                    !item.href.startsWith('#')
                );
            }""")

            seen: set[str] = set()
            valid_links: list[dict] = []
            current_domain = urlparse(current_url).netloc

            for item in raw:
                parsed = urlparse(item['href'])

                if self.config.same_domain_only and parsed.netloc != current_domain:
                    continue

                normalized = f"{parsed.scheme}://{parsed.netloc}{parsed.path}"
                if normalized.endswith('/'):
                    normalized = normalized[:-1]

                if normalized not in seen:
                    seen.add(normalized)
                    valid_links.append({'href': normalized, 'text': item['text']})

            return valid_links

        except Exception:
            return []

    def _should_skip_url(self, url: str, link_text: str = "") -> bool:
        """Check if URL should be skipped based on ignore patterns or destructive heuristics."""
        for pattern in self.config.ignore_patterns:
            if re.search(pattern, url):
                return True

        # Skip common non-page resources
        skip_extensions = ['.pdf', '.zip', '.jpg', '.png', '.gif', '.svg', '.css', '.js', '.ico']
        for ext in skip_extensions:
            if url.lower().endswith(ext):
                return True

        # Skip destructive/logout URLs — bypassed when AI instructions explicitly request it
        if not self._allow_destructive_urls:
            for pattern in self._DESTRUCTIVE_URL_PATTERNS:
                if re.search(pattern, url, re.IGNORECASE):
                    self.console.print_progress(f"Skipping destructive link: {url}")
                    return True

            if link_text and any(t in link_text for t in self._DESTRUCTIVE_LINK_TEXT):
                self.console.print_progress(f"Skipping logout link (text match): {url}")
                return True

        return False

    def _take_screenshot(self, page: Page, name: str) -> str | None:
        """Take a screenshot and return the path."""
        if not self.config.screenshots.enabled:
            return None

        assert page is not None
        os.makedirs(self.config.screenshots.output_dir, exist_ok=True)
        # Microsecond precision so concurrent workers never produce the same filename.
        timestamp = datetime.now().strftime("%Y%m%d_%H%M%S_%f")
        filename = f"{name}_{timestamp}.png"
        filepath = os.path.join(self.config.screenshots.output_dir, filename)

        try:
            page.screenshot(
                path=filepath,
                full_page=self.config.screenshots.full_page
            )
            print(f"[SCREENSHOT] {filepath}")
            return filepath
        except Exception:
            return None

    def _cleanup(self):
        """Clean up browser resources."""
        if self.config.recording.enabled and self.context and self.page:
            # Get video path
            try:
                video = self.page.video
                if video:
                    video_path = video.path()
                    assert self.session is not None
                    self.session.recording_path = str(video_path)
            except Exception:
                pass

        if self.context:
            self.context.close()
        if self.browser:
            self.browser.close()

    def _generate_reports(self):
        """Generate all configured reports."""
        assert self.session is not None
        for reporter in self.reporters:
            if isinstance(reporter, ConsoleReporter):
                reporter.generate(self.session)
            elif isinstance(reporter, MarkdownReporter):
                filepath = reporter.generate(self.session)
                self.console.print_progress(f"Markdown report saved: {filepath}")
            elif isinstance(reporter, JSONReporter):
                filepath = reporter.generate(self.session)
                self.console.print_progress(f"JSON report saved: {filepath}")
            elif isinstance(reporter, PDFReporter):
                try:
                    filepath = reporter.generate(self.session)
                    self.console.print_progress(f"PDF report saved: {filepath}")
                except ImportError as e:
                    self.console.print_progress(f"PDF not available ({e}), falling back to Markdown")
                    fallback = MarkdownReporter(reporter.output_dir)
                    filepath = fallback.generate(self.session)
                    self.console.print_progress(f"Markdown report saved: {filepath}")
