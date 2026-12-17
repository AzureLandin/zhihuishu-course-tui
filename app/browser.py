from __future__ import annotations

import os

from concurrent.futures import Future
from queue import Empty, Queue
from threading import Lock, Thread, current_thread
from urllib.parse import parse_qs, unquote, urlsplit

from playwright.sync_api import Error, Page, TimeoutError, sync_playwright

from app.config import (
    ConfigManager, build_direct_env, ensure_writable_temp_env, resolve_browser_channel,
)
from app.direct_proxy import DirectForwardProxy, is_fake_ip_dns_active
from app.events import EventBus
from app.state import AppState


def build_launch_args(browser_cfg: dict, direct_proxy_url: str | None = None) -> list[str]:
    args = ["--disable-features=CalculateNativeWinOcclusion"]
    if direct_proxy_url:
        args.extend([f"--proxy-server={direct_proxy_url}", "--proxy-bypass-list=<-loopback>"])
        return args
    if browser_cfg.get("direct_no_proxy", True):
        args.append("--no-proxy-server")
    if browser_cfg.get("doh_enabled", False):
        template = browser_cfg.get("doh_template") or "https://doh.pub/dns-query"
        args.extend(["--enable-features=DnsOverHttps", f"--dns-over-https-templates={template}"])
    return args


SHARED_HOST = "wisdom-mooc.zhihuishu.com"
FUSION_HOST = "fusioncourseh5.zhihuishu.com"


def shared_course_id(url: str) -> str:
    parts = urlsplit(url)
    if parts.hostname != SHARED_HOST:
        return ""
    return parse_qs(parts.query).get("recruitAndCourseId", [""])[0]


def classify_url(url: str) -> str:
    if not url:
        return "none"
    parts = urlsplit(url)
    if parts.hostname == SHARED_HOST:
        path = parts.path.rstrip("/")
        if path.startswith("/pointOfMastery/"):
            return "shared_result"
        return {
            "/study/index": "shared_course",
            "/study/analysis": "shared_overview",
            "/exam": "shared_quiz",
            "/examAnalysis": "shared_review",
        }.get(path, "other")
    if parts.hostname == FUSION_HOST:
        path = parts.path.rstrip("/")
        if path == "/stuStudy/aiStudy":
            return "fusion_course"
        if path == "/mastery/index":
            return "fusion_overview"
        for prefix, kind in (
            ("/exam/", "fusion_quiz"),
            ("/point/", "fusion_result"),
            ("/examPreview/", "fusion_review"),
        ):
            if path.startswith(prefix) and any(unquote(seg).strip() for seg in path[len(prefix):].split("/")):
                return kind
        return "other"
    for fragment, kind in (
        ("login.zhihuishu", "login"),
        ("/learnPage/", "course"),
        ("/singleCourse/knowledgeStudy/", "overview"),
        ("studentReviewTestOrExam", "quiz"),
    ):
        if fragment in url:
            return kind
    if "zhihuishu" in url and any(route in url for route in ("/point/", "/examPreview/", "/masteryHistory/")):
        return "review"
    return "other"


def is_page_closed_error(exc: Exception) -> bool:
    return isinstance(exc, Error) and (
        type(exc).__name__ == "TargetClosedError"
        or "target page, context or browser has been closed" in str(exc).lower()
    )


def _is_blank(url: str) -> bool:
    return not url or url in {"about:blank", "edge://newtab/", "chrome://newtab/"}


def _page_priority(url: str) -> int:
    if _is_blank(url):
        return 0
    return {
        "course": 6, "overview": 5, "shared_overview": 5, "fusion_overview": 5,
        "shared_course": 4, "fusion_course": 4,
        "quiz": 4, "shared_quiz": 4, "fusion_quiz": 4,
        "review": 3, "shared_result": 3, "shared_review": 3, "fusion_result": 3, "fusion_review": 3,
        "login": 2, "other": 1,
    }[classify_url(url)]


class BrowserManager:
    def __init__(self, config_mgr: ConfigManager, bus: EventBus, state: AppState) -> None:
        self.config_mgr = config_mgr
        self.bus = bus
        self.state = state
        self._status = state.snapshot()["browser"]
        self._queue = Queue()
        self._thread_lock = Lock()
        self._thread = None
        self._playwright = None
        self._context = None
        self._active_page = None
        self._direct_proxy: DirectForwardProxy | None = None

    def run_in_thread(self, fn, *args, **kwargs):
        if current_thread() is self._thread:
            return fn(*args, **kwargs)
        with self._thread_lock:
            if self._thread is None:
                self._thread = Thread(target=self._serve, name="playwright-browser", daemon=True)
                self._thread.start()
        result = Future()
        self._queue.put((result, fn, args, kwargs))
        return result.result()

    def _serve(self) -> None:
        while True:
            try:
                result, fn, args, kwargs = self._queue.get(
                    timeout=0.5 if self._context is not None else None
                )
            except Empty:
                # Let Playwright receive browser close events while the engine waits.
                page = self._active_page
                if page is None and self._context is not None and self._context.pages:
                    page = self._context.pages[0]
                if page is not None:
                    try:
                        page.wait_for_timeout(0)
                    except Error:
                        self._detect_active_page()
                continue
            try:
                result.set_result(fn(*args, **kwargs))
            except BaseException as exc:
                result.set_exception(exc)

    def get_status(self) -> dict:
        return self._status.copy()

    def _publish(self, **patch) -> dict:
        updated = {**self._status, **patch}
        if updated != self._status:
            self._status = updated
            self.state.update_browser(updated.copy())
        return updated.copy()

    def _mark_closed(self) -> dict:
        was_open = self._status["open"]
        self._active_page = None
        status = self._publish(open=False, active_url="", page_kind="none", page_title="")
        if was_open:
            self.state.request_stop()
        return status

    def _context_closed(self, context) -> None:
        if self._context is context:
            self._context = None
            self._mark_closed()

    def _page_closed(self, context) -> None:
        if self._context is context and not any(not page.is_closed() for page in context.pages):
            self._mark_closed()

    def build_clean_env(self) -> dict[str, str]:
        return ensure_writable_temp_env(build_direct_env())

    def open(self, cfg: dict) -> dict:
        return self.run_in_thread(self._open, cfg)

    def _open(self, cfg: dict) -> dict:
        if self._context is not None:
            status = self._detect_active_page()
            if status["open"]:
                try:
                    self._active_page.bring_to_front()
                except Error as exc:
                    if not is_page_closed_error(exc):
                        raise
                status = self._detect_active_page()
                if status["open"]:
                    return status
            if self._context is not None:
                self._context.new_page()
                return self._navigate_to_start(cfg.get("browser", {}))

        browser_cfg = cfg.get("browser", {})
        profile_dir = str(self.config_mgr.resolve_profile_dir(cfg))
        direct = bool(browser_cfg.get("direct_no_proxy", True))
        doh = bool(browser_cfg.get("doh_enabled", False))
        direct_proxy_url = None
        if direct and (doh or is_fake_ip_dns_active()):
            if self._direct_proxy is None:
                self._direct_proxy = DirectForwardProxy(force_doh=True)
            direct_proxy_url = self._direct_proxy.start()
            self.bus.log(
                "INFO",
                "browser",
                f"已启用内置国内纯 IP DoH 直连转发器（223.5.5.5 / {direct_proxy_url}），绕过 VPN TUN Fake-IP 劫持",
            )
        self._publish(
            profile_dir=profile_dir,
            direct_no_proxy=direct,
            doh_enabled=doh or bool(direct_proxy_url),
        )
        channel = resolve_browser_channel(browser_cfg)
        try:
            if self._playwright is None:
                self._playwright = sync_playwright().start()
            self.bus.log(
                "INFO", "browser",
                f"正在启动 Chrome / 浏览器（channel={channel or 'chromium'}，用户数据目录 {profile_dir}）",
            )
            context = self._playwright.chromium.launch_persistent_context(
                user_data_dir=profile_dir,
                channel=channel,
                headless=False,
                no_viewport=True,
                args=build_launch_args(browser_cfg, direct_proxy_url=direct_proxy_url),
                env=self.build_clean_env() if direct else ensure_writable_temp_env(dict(os.environ)),
            )
        except Error as exc:
            message = str(exc).lower()
            lock_indicators = (
                "processsingleton", "singletonlock", "profile in use", "profile is in use",
                "already in use", "existing browser session", "exitcode=0",
                "gracefully close", "process did exit: status=0",
            )
            if any(marker in message for marker in lock_indicators):
                raise RuntimeError(
                    "Chrome / 浏览器用户数据目录已被占用。请关闭占用该目录的 Chrome / 浏览器，"
                    "或在配置中改用独立目录 (data/browser-profile)。"
                ) from exc
            raise RuntimeError(f"无法启动 Chrome / 浏览器（channel={channel or 'chromium'}）：{exc}") from exc

        self._context = context
        context.on("close", lambda _: self._context_closed(context))

        def watch_page(page):
            page.on("close", lambda _: self._page_closed(context))

        context.on("page", watch_page)
        for page in context.pages:
            watch_page(page)
        return self._navigate_to_start(browser_cfg)

    def _navigate_to_start(self, browser_cfg: dict) -> dict:
        status = self._detect_active_page()
        start_url = browser_cfg.get("start_url", "https://www.zhihuishu.com/")
        if status["open"] and start_url and _is_blank(status["active_url"]):
            try:
                self._active_page.goto(start_url, wait_until="domcontentloaded", timeout=15000)
            except TimeoutError:
                self.bus.log("WARN", "browser", f"打开起始页超时：{start_url}")
            except Error as exc:
                if not is_page_closed_error(exc):
                    self.bus.log("WARN", "browser", f"无法打开起始页：{exc}")
            status = self._detect_active_page()
        return status

    def close(self) -> dict:
        return self.run_in_thread(self._release)

    def _release(self) -> dict:
        context, self._context = self._context, None
        playwright, self._playwright = self._playwright, None
        direct_proxy, self._direct_proxy = self._direct_proxy, None
        try:
            if context is not None:
                context.close()
        except Error as exc:
            if not is_page_closed_error(exc):
                self.bus.log("WARN", "browser", f"关闭 Chrome / 浏览器时出现错误：{exc}")
        finally:
            try:
                if playwright is not None:
                    playwright.stop()
            finally:
                if direct_proxy is not None:
                    direct_proxy.stop()
                status = self._mark_closed()
        return status

    def detect_active_page(self) -> dict:
        return self.run_in_thread(self._detect_active_page)

    def _detect_active_page(self) -> dict:
        context = self._context
        if context is None:
            return self._mark_closed()
        pages = [page for page in context.pages if not page.is_closed()]
        for page in sorted(pages, key=lambda page: _page_priority(page.url), reverse=True):
            try:
                title = page.title()
            except Error as exc:
                if is_page_closed_error(exc):
                    continue
                title = ""
            if not page.is_closed():
                self._active_page = page
                return self._publish(
                    open=True, active_url=page.url, page_kind=classify_url(page.url), page_title=title,
                )
        return self._mark_closed()

    def get_active_page(self) -> Page | None:
        """Return the locked page for use on the Playwright thread."""
        return self._active_page
