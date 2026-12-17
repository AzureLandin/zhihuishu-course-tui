from __future__ import annotations

import json
import re
from threading import RLock, Thread
from time import monotonic, sleep

from playwright.sync_api import Error, TimeoutError as PlaywrightTimeout

from app import fusion_mastery, shared_mastery
from app.browser import FUSION_HOST, classify_url, is_page_closed_error, shared_course_id
from app.config import deep_merge
from app.course_engine import ev
from app.quiz_engine import QuizSubmitTimeoutError, QuizUnavailableError, QuizWaitTimeoutError
from app.review_harvester import (
    HISTORY, PERCENT, POINT, PREVIEW, QUESTIONS, RETRY_LINK, on_route, page_tabs, transition_page, visible_text,
)
from app.solver import SolverTransientError


QUIZ = "/studentReviewTestOrExam/"
COURSE = "/learnPage/"
OVERVIEW = "/singleCourse/knowledgeStudy/"
DASHBOARD = "div.el-progress.el-progress--dashboard"
OPEN_COURSE = "请先在 Chrome / 浏览器中打开智慧树课程学习页或掌握度总览页（支持智慧课程、智慧慕课共享课和融合课）"
IMPROVE = re.compile(r"^\s*去提升\s*[>›＞→➜]?\s*$")
CONSECUTIVE_TIMEOUT_LIMIT = 3
UNAVAILABLE_SETTLE_SEC = 4.0
LOADING_SELECTORS = (".el-loading-mask", ".ant-spin-spinning")
UNAVAILABLE_TEXT = re.compile(
    r"(?:题库|题目|测试|试卷|内容|功能|该知识点|当前知识点)?(?:正在)?建设中"
    r"|暂无(?:题目|试题|测试|考题|测验)|暂未开放|尚未开放|敬请期待|没有可用(?:题目|试题)"
)
STRICT_UNAVAILABLE_TEXT = re.compile(
    r"^\s*(?:(?:题库|题目|测试|试卷|内容|功能|该知识点|当前知识点|知识点测试)?\s*(?:正在)?建设中"
    r"|暂无(?:题目|试题|测试|考题|测验)|暂未开放|尚未开放|敬请期待|没有可用(?:题目|试题))\s*[!！。.…]*\s*$"
)
UNAVAILABLE_DIALOG_SELECTORS = (".el-message-box", ".el-dialog", ".ant-modal", ".ant-modal-content")
UNAVAILABLE_POPUP_SELECTORS = (".el-message", ".ant-message", ".el-notification", *UNAVAILABLE_DIALOG_SELECTORS)
DISMISS_BUTTON = re.compile(r"^\s*(?:确定|知道了|我知道了|好的|关闭|取消)\s*$")
IMPROVE_DISABLED = "「去提升」入口不可用（建设中/未开放）"
CARD_TITLE = """card => {
    const walker = document.createTreeWalker(card, NodeFilter.SHOW_TEXT);
    const parts = [];
    while (walker.nextNode()) {
        const node = walker.currentNode;
        const text = node.textContent.trim();
        if (text && !/^(重|难|考|免|掌握度)$/.test(text)
            && !node.parentElement.closest('.item-top-right-svg, .el-progress, .bottom-text')) {
            parts.push(text);
        }
    }
    return parts.join(' ');
}"""
MASTERY = re.compile(r"知识点最高掌握度\s*[:：]?\s*(\d+(?:\.\d+)?)\s*%")
QUIZ_DEFAULTS = {
    "mastery_target_pct": 85, "max_retries_per_node": 3, "auto_submit": True,
    "auto_harvest_review": True,
}


class _Stopped(Exception):
    pass


class _PollTimeout(RuntimeError):
    pass


class _NodeUnavailable(RuntimeError):
    pass


class _UnavailableTracker:
    """Confirm inline/disabled unavailable states only after they persist past SPA loading."""

    def __init__(self, settle_sec: float = UNAVAILABLE_SETTLE_SEC) -> None:
        self.settle_sec = settle_sec
        self._since: float | None = None
        self._reason: str | None = None

    def reset(self) -> None:
        self._since = None
        self._reason = None

    def observe(self, kind: str | None, reason: str | None, *, loading: bool = False) -> None:
        if not reason:
            self.reset()
            return
        if kind == "popup":
            raise _NodeUnavailable(reason)
        if loading:
            self.reset()
            return
        now = monotonic()
        if self._since is None:
            self._since = now
            self._reason = reason
            return
        self._reason = reason
        if now - self._since >= self.settle_sec:
            raise _NodeUnavailable(self._reason)


class MasteryEngine:
    def __init__(self, browser_manager, quiz_engine, review_harvester, db, bus, state) -> None:
        self.browser = browser_manager
        self.quiz = quiz_engine
        self.review = review_harvester
        self.db = db
        self.bus = bus
        self.state = state
        self._lock = RLock()
        self._worker: Thread | None = None

    def start(self, cfg: dict, overrides: dict | None = None) -> None:
        with self._lock:
            if self._worker is not None or self.state.snapshot()["engine_state"] not in {"IDLE", "ERROR"}:
                raise RuntimeError("当前已有任务正在运行")

            def active_course():
                page = self.browser.get_active_page()
                if page is None or page.is_closed():
                    self.browser.detect_active_page()
                    page = self.browser.get_active_page()
                if page is not None:
                    pages = [tab for tab in page.context.pages if not tab.is_closed()]
                    active_kind = classify_url(page.url)
                    shared_entries = [tab for tab in pages
                                      if classify_url(tab.url) in {"shared_course", "shared_overview"}]
                    if active_kind in {"overview", "course"} and shared_entries:
                        if not page.evaluate("document.visibilityState === 'visible'"):
                            page = next((tab for tab in shared_entries
                                         if tab.evaluate("document.visibilityState === 'visible'")), page)
                            active_kind = classify_url(page.url)
                    if active_kind in {"overview", "course", "shared_overview", "fusion_overview", "fusion_course"}:
                        return page, page.url
                    course_id = shared_course_id(page.url)
                    if course_id:
                        for kind in ("shared_overview", "shared_course"):
                            match = next((tab for tab in pages if classify_url(tab.url) == kind
                                          and shared_course_id(tab.url) == course_id), None)
                            if match is not None:
                                return match, match.url
                        raise RuntimeError(OPEN_COURSE)
                    fusion_cid = fusion_mastery.course_id(page.url)
                    if fusion_cid:
                        for kind in ("fusion_overview", "fusion_course"):
                            match = next((tab for tab in pages if classify_url(tab.url) == kind
                                          and fusion_mastery.course_id(tab.url) == fusion_cid), None)
                            if match is not None:
                                return match, match.url
                        raise RuntimeError(OPEN_COURSE)
                    if active_kind in {"fusion_quiz", "fusion_result", "fusion_review"}:
                        for kind in ("fusion_overview", "fusion_course"):
                            match = next((tab for tab in pages if classify_url(tab.url) == kind), None)
                            if match is not None:
                                return match, match.url
                        raise RuntimeError(OPEN_COURSE)
                    for kind in ("overview", "course", "shared_overview", "shared_course",
                                 "fusion_overview", "fusion_course"):
                        match = next((tab for tab in pages if classify_url(tab.url) == kind), None)
                        if match is not None:
                            return match, match.url
                raise RuntimeError(OPEN_COURSE)

            course_page, course_url = self.browser.run_in_thread(active_course)
            patch = dict(overrides or {})
            flat_quiz = {key: patch.pop(key) for key in (*QUIZ_DEFAULTS, "use_unverified_bank") if key in patch}
            patch["quiz"] = {**patch.get("quiz", {}), **flat_quiz}
            merged = deep_merge(deep_merge({"quiz": QUIZ_DEFAULTS}, cfg), patch)
            target = float(merged["quiz"]["mastery_target_pct"])
            max_attempts = int(merged["quiz"]["max_retries_per_node"])
            if not 0 <= target <= 100 or max_attempts < 1:
                raise ValueError("目标掌握度须为 0–100，单节补刷次数须至少为 1")
            kind = classify_url(course_url)
            if kind in {"shared_course", "shared_overview"}:
                course_id = shared_course_id(course_url)
                if not course_id:
                    raise RuntimeError("共享课地址缺少课程标识，请从课程列表重新进入")
                merged["course_key"] = merged.get("course_key") or f"{course_url.split('/study/', 1)[0]}/study/{course_id}"
                run = self._run_shared
            elif kind in {"fusion_course", "fusion_overview"}:
                course_id = fusion_mastery.course_id(course_url)
                if not course_id:
                    raise RuntimeError("融合课地址缺少课程标识，请从课程列表重新进入")
                merged["course_key"] = merged.get("course_key") or f"https://{FUSION_HOST}/stuStudy/aiStudy?recruitAndCourseId={course_id}"
                run = self._run_fusion
            else:
                merged["course_key"] = merged.get("course_key") or course_url.split("?", 1)[0]
                run = self._run_overview if on_route(course_url, OVERVIEW) else self._run
            self.state.reset_controls_for_start()
            self.state.set_engine_state("RUNNING_MASTERY")
            self._worker = Thread(target=run, args=(course_page, course_url, merged, target, max_attempts),
                                  daemon=True, name="mastery-engine")
            try:
                self._worker.start()
            except RuntimeError:
                self._worker = None
                self.state.set_engine_state("IDLE")
                raise

    def is_active(self) -> bool:
        with self._lock:
            return self._worker is not None

    def pause(self) -> bool:
        with self._lock:
            if self._worker is None or self.state.snapshot()["engine_state"] != "RUNNING_MASTERY":
                return False
            self.quiz.pause()
            if self.state.snapshot()["engine_state"] == "RUNNING_MASTERY":
                self.state.request_pause()
            return True

    def resume(self) -> bool:
        with self._lock:
            if self._worker is None or self.state.snapshot()["engine_state"] not in {"PAUSED", "WAITING_HUMAN"}:
                return False
            self.quiz.resume()
            if self.state.snapshot()["engine_state"] in {"PAUSED", "WAITING_HUMAN"}:
                self.state.request_resume("RUNNING_MASTERY")
            return True

    def stop(self) -> bool:
        with self._lock:
            if self._worker is None:
                return False
            self.state.request_stop()
            self.quiz.stop()
            return True

    def _checkpoint(self) -> None:
        if not self.state.wait_if_paused():
            raise _Stopped

    def _poll(self, read, message: str, timeout: float = 10):
        deadline = monotonic() + timeout
        while True:
            before = monotonic()
            self._checkpoint()
            deadline += monotonic() - before
            try:
                value = read()
            except Error as exc:
                if "execution context was destroyed" not in str(exc).lower():
                    raise
                value = None
            if value:
                return value
            remaining = deadline - monotonic()
            if remaining <= 0:
                raise _PollTimeout(message)
            sleep(min(0.1, remaining))

    def _course_probe(self, page, expression, arg=None):
        script = ("(() => { const reason = zhs.redline(); "
                  f"return reason ? {{reason}} : {{value: ({expression})}}; }})()")
        while True:
            self._checkpoint()
            reading = self.browser.run_in_thread(ev, page, script, arg)
            if not reading.get("reason"):
                return reading.get("value")
            with self._lock:
                if self.state.is_stop_requested():
                    raise _Stopped
                self.state.enter_waiting_human(f"页面需要人工处理（{reading['reason']}）")

    @staticmethod
    def _visible_text(scope, pattern):
        try:
            return visible_text(scope, pattern)
        except (PlaywrightTimeout, Error):
            return None

    @staticmethod
    def _is_disabled(element) -> bool:
        # Text locators may resolve to the span inside an Element or Ant button.
        disabled_classes = {"is-disabled", "disabled", "ant-btn-disabled"}
        try:
            for control in (element, element.locator("xpath=..")):
                if control.count() and (
                    control.get_attribute("disabled", timeout=1000) is not None
                    or control.get_attribute("aria-disabled", timeout=1000) == "true"
                    or not disabled_classes.isdisjoint((control.get_attribute("class", timeout=1000) or "").split())
                ):
                    return True
        except (PlaywrightTimeout, Error):
            pass
        return False

    @staticmethod
    def _is_loading(page) -> bool:
        for selector in LOADING_SELECTORS:
            try:
                spinners = page.locator(selector).all()
            except (PlaywrightTimeout, Error):
                continue
            for spinner in spinners:
                try:
                    if spinner.is_visible():
                        return True
                except (PlaywrightTimeout, Error):
                    continue
        return False

    @classmethod
    def _detect_unavailable_detail(cls, page) -> tuple[str | None, str | None]:
        for selector in UNAVAILABLE_POPUP_SELECTORS:
            try:
                popups = page.locator(selector).all()
            except (PlaywrightTimeout, Error):
                continue
            for popup in popups:
                try:
                    if not popup.is_visible():
                        continue
                    match = UNAVAILABLE_TEXT.search(popup.inner_text(timeout=1000))
                except (PlaywrightTimeout, Error):
                    continue
                if match is None:
                    continue
                if selector in UNAVAILABLE_DIALOG_SELECTORS:
                    button = cls._visible_text(popup, DISMISS_BUTTON)
                    if button is not None:
                        try:
                            button.click(timeout=1000)
                        except (PlaywrightTimeout, Error):
                            pass
                return "popup", match[0]

        if on_route(page.url, HISTORY) or on_route(page.url, QUIZ):
            pattern = UNAVAILABLE_TEXT
        elif on_route(page.url, COURSE):
            pattern = STRICT_UNAVAILABLE_TEXT
        else:
            return None, None
        notice = cls._visible_text(page, pattern)
        if notice is not None:
            try:
                match = pattern.search(notice.inner_text(timeout=1000))
                if match:
                    return "inline", match[0].strip()
            except (PlaywrightTimeout, Error):
                pass
        if on_route(page.url, COURSE):
            button = cls._visible_text(page, IMPROVE)
            if button is not None and cls._is_disabled(button):
                return "inline", IMPROVE_DISABLED
        return None, None

    @classmethod
    def _detect_unavailable(cls, page) -> str | None:
        _, reason = cls._detect_unavailable_detail(page)
        return reason

    def _check_unavailable(self, page, tracker: _UnavailableTracker | None = None) -> bool:
        def inspect():
            kind, reason = self._detect_unavailable_detail(page)
            loading = self._is_loading(page) if kind == "inline" else False
            return kind, reason, loading

        kind, reason, loading = self.browser.run_in_thread(inspect)
        if tracker is None:
            if reason:
                raise _NodeUnavailable(reason)
            return False
        tracker.observe(kind, reason, loading=loading)
        return bool(reason)

    def _open_leaf(self, page, leaf: dict) -> tuple[float | None, bool]:
        title = leaf["title"]
        args = [leaf["module"], leaf["unit"], title, leaf["index"]]

        def open_leaf():
            state = self._course_probe(page, "zhs.openLeaf(...arg)", args)
            if state == "expanded":
                sleep(1.5)
            return state == "clicked"

        self._poll(open_leaf, f"无法切换到小节：{title}", timeout=15)
        # The title can update ahead of the mastery panel or remain the same for duplicate titles.
        sleep(1.5)
        ready_since = None

        def read_mastery():
            nonlocal ready_since
            if not self._course_probe(page, "zhs.leafResources(arg)", title):
                ready_since = None
                return None
            if ready_since is None:
                ready_since = monotonic()

            def read():
                body = page.locator("body").inner_text(timeout=3000)
                mastery = MASTERY.search(body)
                return (float(mastery[1]) if mastery else None, self._visible_text(page, IMPROVE) is not None)

            pct, has_quiz = self.browser.run_in_thread(read)
            if has_quiz or monotonic() - ready_since >= 1.5:
                return pct, has_quiz
            return None

        return self._poll(read_mastery, f"未能读取小节掌握度：{title}", timeout=15)

    def _await_page(
        self, origin, existing, owned, routes, message, expected_url="", *,
        previous_url=None, timeout: float = 15, retry_click=None, match_url=None,
    ):
        blocker_tracker = _UnavailableTracker()
        origin_tracker = _UnavailableTracker()
        retry_at = monotonic() + 4.0
        retried = False
        retry_url = previous_url
        if retry_click is not None and retry_url is None:
            retry_url = self.browser.run_in_thread(lambda: origin.url)

        def maybe_retry():
            nonlocal retried
            if origin.is_closed() or origin.url != retry_url:
                return
            if any(tab is not origin and tab not in existing and not tab.is_closed()
                   for tab in origin.context.pages):
                return
            for selector in (*UNAVAILABLE_POPUP_SELECTORS, '[role="dialog"]'):
                if any(popup.is_visible() for popup in origin.locator(selector).all()):
                    return
            retried = True
            retry_click()

        def find_page():
            page = transition_page(self.browser, origin, existing, routes, expected_url,
                                   previous_url=previous_url, match_url=match_url)
            if page is not None:
                return page, None
            login = next((tab for tab in origin.context.pages
                          if (tab is origin or tab not in existing) and not tab.is_closed()
                          and classify_url(tab.url) == "login"), None)
            return None, login or (origin if not origin.is_closed() else None)

        def read():
            page, possible_blocker = self.browser.run_in_thread(find_page)
            if page is not None:
                if match_url is not None:
                    self._course_probe(page, "true")
                blocker_tracker.reset()
                origin_tracker.reset()
                return page
            if possible_blocker is not None:
                self._course_probe(possible_blocker, "true")
                origin_is_separate = (possible_blocker is not origin
                                      and not self.browser.run_in_thread(origin.is_closed))
                if origin_is_separate:
                    self._course_probe(origin, "true")
                unavailable = self._check_unavailable(possible_blocker, blocker_tracker)
                if origin_is_separate:
                    self._check_unavailable(origin, origin_tracker)
                if (retry_click is not None and not retried and possible_blocker is origin
                        and not unavailable and monotonic() >= retry_at):
                    try:
                        self.browser.run_in_thread(maybe_retry)
                    except (PlaywrightTimeout, Error):
                        pass
            return page

        page = self._poll(read, message, timeout=timeout)
        if page not in existing:
            owned.add(page)
        return page

    def _click_retry(self, page, tracker: _UnavailableTracker | None = None):
        def click():
            existing, previous_url = page_tabs(page), page.url
            kind, reason = self._detect_unavailable_detail(page)
            if kind == "popup" and reason:
                return None, "popup", reason, False
            button = self._visible_text(page, RETRY_LINK)
            if button is not None:
                if self._is_disabled(button):
                    return None, "inline", "补刷入口不可用（建设中/未开放）", self._is_loading(page)
                if self.review.click_retry_button(page):
                    return (existing, previous_url), None, None, False
            elif self.review.click_retry_button(page):
                return (existing, previous_url), None, None, False
            loading = self._is_loading(page) if reason else False
            return None, kind, reason, loading

        self._course_probe(page, "true")
        transition, kind, reason, loading = self.browser.run_in_thread(click)
        if transition is not None:
            if tracker is not None:
                tracker.reset()
            return transition
        if tracker is not None:
            tracker.observe(kind, reason, loading=loading)
        elif reason:
            raise _NodeUnavailable(reason)
        return None

    def _retry_entry(self, page, pattern) -> None:
        button = self._visible_text(page, pattern)
        if button is not None and not self._is_disabled(button):
            button.click(timeout=3000)

    def _enter_quiz(self, origin, existing, owned, *, previous_url=None, retry_click=None):
        for hop in range(4):
            page = self._await_page(origin, existing, owned, (QUIZ, HISTORY, POINT),
                                    "未能进入答题页", previous_url=previous_url,
                                    retry_click=retry_click)
            if self.browser.run_in_thread(lambda: on_route(page.url, QUIZ)):
                return page
            if hop == 3:
                break
            retry_tracker = _UnavailableTracker()
            existing, previous_url = self._poll(lambda: self._click_retry(page, retry_tracker),
                                                "中间页未找到补刷入口")
            origin = page
            retry_click = lambda page=page: self._retry_entry(page, RETRY_LINK)
        raise RuntimeError("通过 3 次中间页后仍未进入答题页")

    def _run_quiz(self, page, cfg: dict) -> dict:
        def lock_quiz_page():
            # BrowserManager's discovery prefers a course tab. QuizEngine consumes this slot.
            self.browser._active_page = page
            self.state.update_browser({"active_url": page.url, "page_kind": classify_url(page.url)})

        while True:
            self._checkpoint()
            self.browser.run_in_thread(lock_quiz_page)
            try:
                return self.quiz.run_current_quiz_blocking(cfg, mode="mastery")
            except RuntimeError as exc:
                if str(exc) != "当前已有任务正在运行" or self.state.snapshot()["engine_state"] != "PAUSED":
                    raise

    def _record_progress(self, course_key: str, leaf: dict, pct: float | None, done: bool) -> None:
        self.db.upsert_leaf_progress(
            course_key=course_key, module_name=leaf["module"], unit_name=leaf["unit"],
            leaf_title=leaf["title"], leaf_index=leaf["index"],
            status="done" if done else "pending", mastery_pct=pct,
        )

    def _read_score(self, page):
        if on_route(page.url, POINT):
            return self.review.wait_point_score(page)
        questions = page.locator(QUESTIONS)
        questions.first.wait_for(state="attached", timeout=10000)
        correct = sum("回答正确" in item.locator(".question-result").first.inner_text(timeout=3000)
                      for item in questions.all() if item.locator(".question-result").count())
        return {"mastery_pct": None, "total_questions": questions.count(), "correct_count": correct}

    def _practice(self, course, leaf, best, cfg, target, max_attempts, owned) -> tuple[bool, object | None]:
        title = leaf["title"]
        course_key = cfg["course_key"]

        improve_tracker = _UnavailableTracker()

        def open_improve():
            self._course_probe(course, "true")

            def click():
                kind, reason = self._detect_unavailable_detail(course)
                if kind == "popup" and reason:
                    return None, kind, reason, False
                button = self._visible_text(course, IMPROVE)
                if button is not None and not self._is_disabled(button):
                    existing, previous_url = page_tabs(course), course.url
                    try:
                        button.click(timeout=3000)
                    except (PlaywrightTimeout, Error):
                        pass  # The click may have dispatched before the DOM changed.
                    return (existing, previous_url), None, None, False
                return None, kind, reason, self._is_loading(course) if reason else False

            transition, kind, reason, loading = self.browser.run_in_thread(click)
            if transition is None:
                improve_tracker.observe(kind, reason, loading=loading)
            return transition

        existing, previous_url = self._poll(open_improve, f"未找到「去提升」入口：{title}", timeout=15)
        quiz_page = self._enter_quiz(course, existing, owned, previous_url=previous_url,
                                     retry_click=lambda: self._retry_entry(course, IMPROVE))
        review_page = None
        for attempt in range(1, max_attempts + 1):
            self._checkpoint()
            self.state.update_quiz({"attempt_no": attempt - 1, "max_attempts": max_attempts,
                                    "node_name": title, "mastery_pct": best})
            existing = self.browser.run_in_thread(page_tabs, quiz_page)
            result = self._run_quiz(quiz_page, cfg)
            if result.get("submitted"):
                self.state.update_quiz({"attempt_no": attempt})
            self._checkpoint()
            if not result.get("submitted"):
                self.bus.log("WARN", "mastery", f"未交卷，跳过小节：{title}")
                return False, review_page

            review_page = self._await_page(quiz_page, existing, owned, (POINT, PREVIEW),
                                           "已交卷，未找到掌握度或解析页", result.get("final_url", ""))
            self._course_probe(review_page, "true")
            existing = self.browser.run_in_thread(page_tabs, review_page)
            if cfg["quiz"]["auto_harvest_review"]:
                score = self.review.harvest_current_review(course_key, title, page=review_page)
                review_page = self._await_page(review_page, existing, owned, (PREVIEW,),
                                               "解析页已离开", score.get("review_url", ""))
            else:
                def read_score():
                    reading = self.browser.run_in_thread(self._read_score, review_page)
                    return reading if reading["mastery_pct"] is not None or reading["total_questions"] else None

                score = self._poll(read_score, "未能读取交卷后的掌握度")

            total = score.get("total_questions")
            correct = score.get("correct_count")
            pct = score.get("mastery_pct")
            if pct is None and total and correct is not None:
                pct = 100.0 * correct / total
            if result.get("attempt_id") is not None:
                self.db.update_quiz_attempt(result["attempt_id"], score_pct=pct, correct_count=correct,
                                            harvested_count=score.get("harvested_count", 0),
                                            status="submitted", finished=True)
            if pct is not None:
                best = pct if best is None else max(best, pct)
            done = (best >= target) if best is not None else bool(total and correct == total)
            self._record_progress(course_key, leaf, best, done)
            self.state.update_quiz({"mastery_pct": best, "node_name": title})
            if done:
                return True, review_page
            self._checkpoint()
            if attempt < max_attempts:
                transition = self._click_retry(review_page)
                if transition is None:
                    self.bus.log("WARN", "mastery", f"未找到重新答题入口，跳过小节：{title}")
                    return False, review_page
                existing, previous_url = transition
                quiz_page = self._enter_quiz(review_page, existing, owned, previous_url=previous_url,
                                             retry_click=lambda: self._retry_entry(review_page, RETRY_LINK))

        self.bus.log("INFO", "mastery", f"已达到 {max_attempts} 次补刷上限：{title}")
        return False, review_page

    @staticmethod
    def _overview_tabs(page):
        tabs = []
        for tab in page.locator(".ant-tabs-tab").all():
            button = tab.locator(".ant-tabs-tab-btn").first
            if not button.count():
                continue
            label = button.locator("span[title]").first
            name = (label.get_attribute("title") if label.count() else None) or button.inner_text().strip()
            active = ("ant-tabs-tab-active" in (tab.get_attribute("class") or "").split()
                      or button.get_attribute("aria-selected") == "true")
            button_id = button.get_attribute("id") or ""
            key = re.sub(r"^rc-tabs-\d+-tab-", "", button_id)
            panel_id = button.get_attribute("aria-controls")
            panel_ids = (panel_id, button_id.replace("-tab-", "-panel-", 1), key)
            tabs.append((name, active, button, panel_ids))
        return tabs

    @staticmethod
    def _overview_cards(page, module_name, panel_ids):
        scope = None
        for panel_id in dict.fromkeys(filter(None, panel_ids)):
            panel = page.locator(f"[id={json.dumps(panel_id, ensure_ascii=False)}]").first
            if panel.is_visible() and panel.locator(DASHBOARD).count():
                scope = panel
                break
        if scope is None:
            scope = next((pane for pane in page.locator(".ant-tabs-tabpane-active").all()
                          if pane.is_visible()), page.locator("body"))

        cards = []
        for index, ring in enumerate(scope.locator(DASHBOARD).all()):
            if not ring.is_visible():
                continue
            card = ring.locator("xpath=..")
            while card.count() and card.locator(".el-progress--dashboard").count() == 1:
                if card.locator(".bottom-text").count() or "学习进度" in card.inner_text(timeout=3000):
                    text = ring.locator(".el-progress__text").first
                    match = re.search(PERCENT, text.inner_text(timeout=3000)) if text.count() else None
                    pct = float(match[1]) if match else None
                    title = card.evaluate(CARD_TITLE, timeout=3000) or f"知识点 {index + 1}"
                    leaf = {"module": module_name, "unit": "", "title": title, "index": index}
                    key = f"{module_name}||{title}||{index}"
                    cards.append((key, leaf, pct, card))
                    break
                card = card.locator("xpath=..")
        return cards

    @staticmethod
    def _activate_overview_tab(page, button, name: str, attempt: int) -> None:
        try:
            button.evaluate("el => el.scrollIntoView({block: 'nearest', inline: 'center'})", timeout=1500)
        except (PlaywrightTimeout, Error):
            pass
        if attempt <= 1:
            try:
                button.click(timeout=2000)
                return
            except (PlaywrightTimeout, Error):
                pass
        try:
            button.evaluate("el => el.click()", timeout=1500)
            return
        except (PlaywrightTimeout, Error):
            pass
        try:
            more = page.locator(".ant-tabs-nav-more").first
            if more.count() and more.is_visible():
                more.click(timeout=1500)
                item = page.locator(".ant-tabs-dropdown-menu-item").filter(
                    has_text=re.compile(rf"^\s*{re.escape(name)}\s*$")
                ).first
                if item.count() and item.is_visible():
                    item.click(timeout=1500)
        except (PlaywrightTimeout, Error):
            pass

    def _overview_module_cards(self, page, index, name):
        ready_since = None
        last_cards = None
        last_select_at = -999.0
        select_attempts = 0

        def read():
            nonlocal ready_since, last_cards, last_select_at, select_attempts
            self._course_probe(page, "true")

            def scan():
                nonlocal last_select_at, select_attempts
                tabs = self._overview_tabs(page)
                if index is None:
                    panel_ids = ()
                else:
                    target_tab = (
                        tabs[index]
                        if index < len(tabs) and tabs[index][0] == name
                        else next((tab for tab in tabs if tab[0] == name), None)
                    )
                    if target_tab is None:
                        return None
                    _, active, button, panel_ids = target_tab
                    if not active:
                        now = monotonic()
                        if now - last_select_at >= 1.0:
                            select_attempts += 1
                            last_select_at = now
                            self._activate_overview_tab(page, button, name, select_attempts)
                        return None
                    last_select_at = -999.0
                    select_attempts = 0
                if any(spinner.is_visible() for spinner in page.locator(".ant-spin-spinning").all()):
                    return None
                return self._overview_cards(page, name, panel_ids)

            cards = self.browser.run_in_thread(scan)
            if cards is None:
                ready_since = None
                return None
            snapshot = [(key, pct) for key, _, pct, _ in cards]
            if ready_since is None or last_cards != snapshot:
                ready_since = monotonic()
                last_cards = snapshot
            # Wait for the active panel to settle, including panels with only exempt cards.
            delay = 0.3 if cards and all(pct is not None for _, _, pct, _ in cards) else 1.5
            return (cards,) if monotonic() - ready_since >= delay else None

        cards, = self._poll(read, f"模块未能加载：{name}", timeout=20)
        return cards

    @staticmethod
    def _click_course_back(page) -> bool:
        for selector in ('[class*="goback"]', ".back-btn", ".header-left-back"):
            for button in page.locator(selector).all():
                if button.is_visible():
                    button.click(timeout=3000)
                    return True
        for button in page.get_by_text(re.compile("<")).all():
            if not button.is_visible():
                continue
            box = button.bounding_box(timeout=1000)
            if box and 0 <= box["x"] <= 180 and 0 <= box["y"] <= 140 and box["width"] <= 180:
                button.click(timeout=3000)
                return True
        return False

    def _return_to_overview(self, main_page, overview_url, owned, last_review_page):
        def close_popups():
            for tab in sorted(owned, key=lambda tab: tab is not last_review_page):
                if tab is not main_page and not tab.is_closed():
                    tab.close()

        def at(route):
            return self.browser.run_in_thread(lambda: on_route(main_page.url, route))

        def navigate(click, routes, timeout):
            self._course_probe(main_page, "true")

            def read():
                self._course_probe(main_page, "true")
                return any(at(route) for route in routes)

            try:
                if self.browser.run_in_thread(click, main_page):
                    self._poll(read, "等待返回超时", timeout)
            except (_PollTimeout, PlaywrightTimeout):
                pass

        self._checkpoint()
        self.browser.run_in_thread(close_popups)
        if at(PREVIEW):
            navigate(self.review.click_close_preview, (HISTORY, COURSE, OVERVIEW), 5)
        if at(HISTORY):
            navigate(self._click_course_back, (COURSE, OVERVIEW), 4)
        if at(COURSE):
            navigate(self._click_course_back, (OVERVIEW,), 4)
        self._course_probe(main_page, "true")
        self._checkpoint()
        if not at(OVERVIEW):
            self.browser.run_in_thread(main_page.goto, overview_url, wait_until="domcontentloaded", timeout=12000)
        self.browser.run_in_thread(main_page.bring_to_front)
        self.browser.detect_active_page()

    def _await_course(self, origin, existing, owned, course_id, kinds, message, *, prefix: str, **kwargs):
        def match(url: str) -> bool:
            if classify_url(url) not in kinds:
                return False
            if prefix == "shared":
                return shared_course_id(url) == course_id
            cid = fusion_mastery.course_id(url)
            if kinds <= {"fusion_course", "fusion_overview", "fusion_result"}:
                return cid == course_id
            return not cid or cid == course_id

        return self._await_page(origin, existing, owned, (), message, match_url=match, **kwargs)

    def _await_shared(self, origin, existing, owned, course_id, kinds, message, **kwargs):
        return self._await_course(origin, existing, owned, course_id, kinds, message, prefix="shared", **kwargs)

    def _await_fusion(self, origin, existing, owned, course_id, kinds, message, **kwargs):
        return self._await_course(origin, existing, owned, course_id, kinds, message, prefix="fusion", **kwargs)

    def _follow_course(self, page, course_id, kinds, owned, control, message, *, prefix: str, timeout=15):
        self._course_probe(page, "true")

        def click():
            existing, previous = page_tabs(page), page.url
            try:
                control().click(timeout=3000)
            except PlaywrightTimeout:
                pass  # A navigation may detach the control after the click was dispatched.
            return existing, previous

        existing, previous = self.browser.run_in_thread(click)
        return self._await_course(page, existing, owned, course_id, kinds, message,
                                  prefix=prefix, previous_url=previous, timeout=timeout)

    def _shared_follow(self, page, course_id, kinds, owned, control, message, *, timeout=15):
        return self._follow_course(page, course_id, kinds, owned, control, message, prefix="shared", timeout=timeout)

    def _shared_preview(self, page, course_id, owned):
        return self._shared_follow(
            page, course_id, {"shared_review"}, owned,
            lambda: page.get_by_text(shared_mastery.OPEN_REVIEW).first,
            "未能打开共享课作答解析",
        )

    def _shared_retry(self, page, course_id, owned):
        return self._shared_follow(
            page, course_id, {"shared_quiz"}, owned,
            lambda: page.locator(".exam-preview .header .right .submit").filter(has_text=shared_mastery.RETRY).first,
            "未能进入共享课重新答题页",
        )

    def _heatmap_practice(self, overview, leaf, cfg, course_id, target, max_attempts, owned, *, prefix: str):
        is_fusion = prefix == "fusion"
        mod = fusion_mastery if is_fusion else shared_mastery
        label = "融合课" if is_fusion else "共享课"
        title = leaf["title"]
        course_key = cfg["course_key"]
        last_click = monotonic()
        extra_clicks = 0

        def get_tooltip(card=None):
            return mod.card_tooltip(overview, title, card=card) if is_fusion else mod.card_tooltip(overview, title)

        def trigger_card(card, *, click_fallback: bool) -> None:
            if is_fusion:
                card.scroll_into_view_if_needed(timeout=1500)
                try:
                    card.hover(timeout=2000)
                except PlaywrightTimeout:
                    pass
                if click_fallback or not get_tooltip(card).count():
                    name = card.locator(".item-box-name").first
                    (name if name.count() else card).click(timeout=1500)
                return
            if click_fallback:
                card.scroll_into_view_if_needed(timeout=1500)
            card.locator(".item-box-name").click(timeout=1500 if click_fallback else 3000)

        def reveal():
            nonlocal last_click
            card = mod.card_locator(overview, leaf)
            if card is None or not card.is_visible():
                return None
            if target <= mod.GREEN_MIN_MASTERY and card.evaluate("card => card.classList.contains('green')"):
                return "mastered"
            tooltip = get_tooltip(card)
            if not tooltip.count():
                trigger_card(card, click_fallback=False)
                last_click = monotonic()
            return "revealed"

        def open_card():
            self._course_probe(overview, "true")
            return self.browser.run_in_thread(reveal)

        if self._poll(open_card, f"未能在热力图找到{label}知识点：{title}", timeout=15) == "mastered":
            self._record_progress(course_key, leaf, None, True)
            return True

        def inspect_tooltip():
            nonlocal extra_clicks, last_click
            card = mod.card_locator(overview, leaf) if is_fusion else None
            tooltip = get_tooltip(card)
            if tooltip.count():
                return mod.card_mastery(tooltip)
            if extra_clicks < 2 and monotonic() - last_click >= 1.5:
                if card is None:
                    card = mod.card_locator(overview, leaf)
                if card is not None and card.is_visible():
                    extra_clicks += 1
                    try:
                        trigger_card(card, click_fallback=True)
                    except PlaywrightTimeout:
                        pass
                    finally:
                        last_click = monotonic()
            return None

        def read_card():
            self._course_probe(overview, "true")
            self._check_unavailable(overview)
            pct = self.browser.run_in_thread(inspect_tooltip)
            return (pct,) if pct is not None else None

        best, = self._poll(read_card, f"未能读取{label}知识点掌握度：{title}")
        self._record_progress(course_key, leaf, best, best >= target)
        if best >= target:
            return True

        def improve_ctrl():
            card = mod.card_locator(overview, leaf) if is_fusion else None
            tooltip = get_tooltip(card)
            return mod.improve_button(tooltip) if is_fusion else tooltip.get_by_role("button", name=IMPROVE).first

        quiz_kind, result_kind, review_kind = f"{prefix}_quiz", f"{prefix}_result", f"{prefix}_review"
        quiz_page = self._follow_course(
            overview, course_id, {quiz_kind, result_kind, review_kind}, owned,
            improve_ctrl, f"未能进入{label}知识点练习：{title}", prefix=prefix,
        )
        start_kind = self.browser.run_in_thread(lambda: classify_url(quiz_page.url))
        if start_kind == result_kind:
            quiz_page = self._follow_course(
                quiz_page, course_id, {review_kind}, owned,
                lambda: quiz_page.get_by_text(mod.OPEN_REVIEW).first,
                f"未能打开{label}作答解析", prefix=prefix,
            )
        if start_kind != quiz_kind:
            quiz_page = self._follow_course(
                quiz_page, course_id, {quiz_kind}, owned,
                lambda: quiz_page.locator(".exam-preview .header .right .submit").filter(has_text=mod.RETRY).first,
                f"未能进入{label}重新答题页", prefix=prefix,
            )

        for attempt in range(1, max_attempts + 1):
            self._checkpoint()
            self.state.update_quiz({"attempt_no": attempt - 1, "max_attempts": max_attempts,
                                    "node_name": title, "mastery_pct": best})
            existing = self.browser.run_in_thread(page_tabs, quiz_page)
            submitted = self._run_quiz(quiz_page, cfg)
            if submitted.get("submitted"):
                self.state.update_quiz({"attempt_no": attempt})
            self._checkpoint()
            if not submitted.get("submitted"):
                self.bus.log("WARN", "mastery", f"未交卷，跳过{label}知识点：{title}")
                return False

            result = self._await_course(quiz_page, existing, owned, course_id, {result_kind},
                                        f"已交卷，未找到{label}掌握度结果页", prefix=prefix)
            self._course_probe(result, "true")
            score = mod.wait_for_result(
                result, lambda read: self._poll(lambda: self.browser.run_in_thread(read),
                                                f"未能读取{label}交卷结果", timeout=25),
            )
            best = max(best, score["mastery_pct"])
            done = best >= target
            self._record_progress(course_key, leaf, best, done)
            self.state.update_quiz({"mastery_pct": best, "node_name": title})
            attempt_id = submitted.get("attempt_id")
            if attempt_id is not None:
                self.db.update_quiz_attempt(attempt_id, score_pct=score["mastery_pct"],
                                            correct_count=score["correct_count"], status="submitted", finished=True)

            preview = None
            if cfg["quiz"]["auto_harvest_review"] or (not done and attempt < max_attempts):
                preview = self._follow_course(
                    result, course_id, {review_kind}, owned,
                    lambda: result.get_by_text(mod.OPEN_REVIEW).first,
                    f"未能打开{label}作答解析", prefix=prefix,
                )
            if cfg["quiz"]["auto_harvest_review"]:
                total = score["total_questions"]
                saved, = self._poll(
                    lambda: self.browser.run_in_thread(self._harvest_heatmap, mod, label, preview, course_key, title, total),
                    f"{label}解析页未加载完整题目",
                )
                if attempt_id is not None:
                    self.db.update_quiz_attempt(attempt_id, harvested_count=saved)
            if done:
                return True
            if preview is not None and attempt < max_attempts:
                quiz_page = self._follow_course(
                    preview, course_id, {quiz_kind}, owned,
                    lambda: preview.locator(".exam-preview .header .right .submit").filter(has_text=mod.RETRY).first,
                    f"未能进入{label}重新答题页", prefix=prefix,
                )

        self.bus.log("INFO", "mastery", f"{label}知识点已达到 {max_attempts} 次补刷上限：{title}")
        return False

    def _harvest_heatmap(self, mod, label: str, page, course_key: str, title: str, total: int):
        saved = mod.harvest(page, self.db, course_key, title, total)
        if saved is not None:
            self.bus.log("INFO", "review", f"{label}解析确认入库：{saved}/{total} 题")
            return (saved,)
        return None

    def _shared_practice(self, overview, leaf, cfg, course_id, target, max_attempts, owned):
        return self._heatmap_practice(overview, leaf, cfg, course_id, target, max_attempts, owned, prefix="shared")

    def _fusion_practice(self, overview, leaf, cfg, course_id, target, max_attempts, owned):
        return self._heatmap_practice(overview, leaf, cfg, course_id, target, max_attempts, owned, prefix="fusion")

    def _shared_harvest(self, page, course_key, title, total):
        return self._harvest_heatmap(shared_mastery, "共享课", page, course_key, title, total)

    def _heatmap_return(self, page, overview_url, course_id, owned, *, prefix: str):
        def close_popups():
            for tab in owned:
                if tab is not page and not tab.is_closed():
                    tab.close()

        self.browser.run_in_thread(close_popups)
        overview_kind, result_kind, review_kind = f"{prefix}_overview", f"{prefix}_result", f"{prefix}_review"
        id_fn = fusion_mastery.course_id if prefix == "fusion" else shared_course_id
        label = "融合课掌握度总览" if prefix == "fusion" else "共享课掌握度热力图"
        steps = (
            (review_kind, ".exam-preview .header .right .close-btn", {result_kind, overview_kind}),
            (result_kind, ".backup-icon", {overview_kind}),
        )
        for kind, selector, expected in steps:
            if self.browser.run_in_thread(lambda: classify_url(page.url)) != kind:
                continue
            try:
                self._follow_course(page, course_id, expected, owned, lambda: page.locator(selector).first,
                                    f"未能返回{label}", prefix=prefix, timeout=4)
            except _PollTimeout:
                break
        if not self.browser.run_in_thread(lambda: classify_url(page.url) == overview_kind
                                         and id_fn(page.url) == course_id):
            self._checkpoint()
            self.browser.run_in_thread(page.goto, overview_url, wait_until="domcontentloaded", timeout=12000)
        self.browser.run_in_thread(page.bring_to_front)
        self.browser.detect_active_page()

    def _shared_return(self, page, overview_url, course_id, owned):
        self._heatmap_return(page, overview_url, course_id, owned, prefix="shared")

    def _fusion_return(self, page, overview_url, course_id, owned):
        self._heatmap_return(page, overview_url, course_id, owned, prefix="fusion")

    def _run_heatmap(self, page, start_url, cfg, target, max_attempts, *, prefix: str) -> None:
        final_state = "IDLE"
        is_fusion = prefix == "fusion"
        mod = fusion_mastery if is_fusion else shared_mastery
        label = "融合课" if is_fusion else "共享课"
        try:
            course_id = mod.course_id(start_url) if is_fusion else shared_course_id(start_url)
            if classify_url(start_url) == f"{prefix}_course":
                self._course_probe(page, "true")
                if is_fusion:
                    def open_sidebar():
                        item = page.locator(".layout-sidebar .side-name").filter(has_text=fusion_mastery.MASTERY_SIDEBAR).first
                        return item if item.count() else page.locator(".layout-sidebar .side-name").filter(has_text="掌握度").first

                    page = self._follow_course(page, course_id, {"fusion_overview"}, set(),
                                               open_sidebar, "未能从融合课侧边栏打开掌握度总览", prefix="fusion")
                else:
                    self.browser.run_in_thread(lambda: page.get_by_text(shared_mastery.OPEN_MENU).first.click(timeout=5000))
                    page = self._follow_course(page, course_id, {"shared_overview"}, set(),
                                               lambda: page.get_by_text(shared_mastery.MASTERY_MENU).first,
                                               "未能从共享课菜单打开掌握度分析", prefix="shared")
            overview_url = self.browser.run_in_thread(lambda: page.url)
            self._course_probe(page, "true")
            leaves = self._poll(lambda: self.browser.run_in_thread(mod.list_cards, page),
                                f"未能读取{label}掌握度总览", timeout=15)
            self.state.update_course({"course_key": cfg["course_key"], "total_leaves": len(leaves),
                                      "scanned_leaves": 0, "done_leaves": 0})
            practice_fn = self._fusion_practice if is_fusion else self._shared_practice
            return_fn = self._fusion_return if is_fusion else self._shared_return
            done_count = consecutive_timeouts = exempt_count = 0
            for position, leaf in enumerate(leaves, start=1):
                self._checkpoint()
                title = leaf["title"]
                self.state.update_course({"scanned_leaves": position, "current_leaf": title})
                if leaf["exempt"]:
                    exempt_count += 1
                    continue
                owned = set()
                timeout_error = None
                try:
                    done_count += practice_fn(page, leaf, cfg, course_id, target, max_attempts, owned)
                except (_NodeUnavailable, QuizUnavailableError) as exc:
                    consecutive_timeouts = 0
                    self.bus.log("WARN", "mastery", f"跳过不可练习的{label}知识点：{title}（{exc}）")
                except (_PollTimeout, PlaywrightTimeout, SolverTransientError,
                        QuizSubmitTimeoutError, QuizWaitTimeoutError) as exc:
                    consecutive_timeouts += 1
                    timeout_error = exc
                    self.bus.log("WARN", "mastery", f"{label}知识点超时，已跳过：{title}（{exc}）")
                else:
                    consecutive_timeouts = 0
                self._checkpoint()
                return_fn(page, overview_url, course_id, owned)
                self.state.update_course({"done_leaves": done_count})
                self._break_on_timeouts(consecutive_timeouts, f"{label}知识点", timeout_error)
            self.bus.log("INFO", "mastery", f"{label}扫描完成：{done_count} 个达标，{exempt_count} 个免考")
        except _Stopped:
            pass
        except Exception as exc:
            if not self.state.is_stop_requested() and not is_page_closed_error(exc):
                final_state = "ERROR"
                self.bus.log("ERROR", "mastery", f"{label}掌握度批量练习失败：{exc}")
        finally:
            with self._lock:
                self.state.update_course({"current_leaf": ""})
                self.state.set_engine_state(final_state)
                self._worker = None

    def _run_shared(self, page, start_url, cfg, target, max_attempts) -> None:
        self._run_heatmap(page, start_url, cfg, target, max_attempts, prefix="shared")

    def _run_fusion(self, page, start_url, cfg, target, max_attempts) -> None:
        self._run_heatmap(page, start_url, cfg, target, max_attempts, prefix="fusion")

    def _run_overview(self, page, overview_url, cfg, target, max_attempts) -> None:
        final_state = "IDLE"
        try:
            course_key = cfg["course_key"]
            self.state.update_course({"course_key": course_key, "total_leaves": 0,
                                      "scanned_leaves": 0, "done_leaves": 0})
            start = monotonic()

            def read_tabs():
                self._course_probe(page, "true")
                tabs = self.browser.run_in_thread(self._overview_tabs, page)
                if any(active for _, active, _, _ in tabs):
                    return (tabs,)
                if self.browser.run_in_thread(self._is_loading, page):
                    return None
                if tabs and monotonic() - start >= 2:
                    return (tabs,)
                has_cards = self.browser.run_in_thread(lambda: page.locator(DASHBOARD).count() > 0)
                if has_cards or monotonic() - start >= 5:
                    return (tabs,)
                return None

            tabs, = self._poll(read_tabs, "未能读取总览页的模块标签")
            start_idx = next((i for i, (_, active, _, _) in enumerate(tabs) if active), 0)
            modules = [(i, tabs[i][0]) for i in range(start_idx, len(tabs))] if tabs else [(None, "全部知识点")]
            seen_keys, done_keys, exhausted_keys = set(), set(), set()
            consecutive_timeouts = 0
            for index, name in modules:
                while True:
                    cards = self._overview_module_cards(page, index, name)
                    pending = None
                    for key, leaf, pct, card in cards:
                        self._checkpoint()
                        if key not in seen_keys:
                            seen_keys.add(key)
                            done = pct is not None and pct >= target
                            self._record_progress(course_key, leaf, pct, done)
                            if done:
                                done_keys.add(key)
                        eligible = (pct is not None and pct < target
                                    and key not in done_keys and key not in exhausted_keys)
                        if pending is None and eligible:
                            pending = (key, leaf, pct, card)
                    self.state.update_course({"total_leaves": len(seen_keys), "scanned_leaves": len(seen_keys),
                                              "done_leaves": len(done_keys),
                                              "current_leaf": pending[1]["title"] if pending else ""})
                    if pending is None:
                        if index is None and not seen_keys:
                            self.bus.log("WARN", "mastery", "总览页未检测到模块标签或知识点卡片，请确认停留在课程掌握度总览视图")
                        else:
                            self.bus.log("INFO", "mastery", f"模块已扫描完毕：{name}")
                        break

                    key, leaf, pct, card = pending
                    owned = set()
                    review_page = None

                    def open_card():
                        existing = page_tabs(page)
                        card.evaluate("el => el.scrollIntoView({block: 'center', inline: 'nearest'})", timeout=3000)
                        card.click(timeout=3000)
                        return existing

                    timeout_error = None
                    try:
                        self._course_probe(page, "true")
                        existing = self.browser.run_in_thread(open_card)
                        course = self._await_page(page, existing, owned, (COURSE,),
                                                  f"未能进入知识点学习页：{leaf['title']}")

                        done, review_page = self._practice(course, leaf, pct, cfg, target, max_attempts, owned)
                    except (_NodeUnavailable, QuizUnavailableError) as exc:
                        consecutive_timeouts = 0
                        exhausted_keys.add(key)
                        self._record_progress(course_key, leaf, pct, False)
                        self.bus.log("WARN", "mastery", f"跳过建设中/无题库知识点：{leaf['title']}（{exc}）")
                    except (_PollTimeout, SolverTransientError, QuizSubmitTimeoutError) as exc:
                        consecutive_timeouts += 1
                        timeout_error = exc
                        exhausted_keys.add(key)
                        self._record_progress(course_key, leaf, pct, False)
                        stage = "进入" if isinstance(exc, _PollTimeout) else "执行"
                        self.bus.log("WARN", "mastery", f"知识点{stage}超时，已跳过：{leaf['title']}（{exc}）")
                    else:
                        consecutive_timeouts = 0
                        (done_keys if done else exhausted_keys).add(key)
                        self.state.update_course({"done_leaves": len(done_keys)})

                    self._checkpoint()
                    if self.browser.run_in_thread(page.is_closed):
                        raise _Stopped
                    self._return_to_overview(page, overview_url, owned, review_page)
                    self._break_on_timeouts(consecutive_timeouts, "知识点", timeout_error)
        except _Stopped:
            pass
        except Exception as exc:
            if not self.state.is_stop_requested() and not is_page_closed_error(exc):
                final_state = "ERROR"
                self.bus.log("ERROR", "mastery", f"总览页补刷失败：{exc}")
        finally:
            with self._lock:
                self.state.update_course({"current_leaf": ""})
                self.state.set_engine_state(final_state)
                self._worker = None

    def _return_to_course(self, course, learn_url: str, owned: set) -> None:
        for tab in owned:
            if tab is not course and not tab.is_closed():
                tab.close()
        if course.is_closed():
            raise RuntimeError("原课程标签页已关闭")
        if not on_route(course.url, COURSE):
            course.goto(learn_url, wait_until="domcontentloaded", timeout=10000)
        course.bring_to_front()
        self.browser.detect_active_page()

    @staticmethod
    def _break_on_timeouts(count: int, item: str, exc: RuntimeError | None) -> None:
        if count >= CONSECUTIVE_TIMEOUT_LIMIT:
            stage = "进入" if isinstance(exc, _PollTimeout) else "执行"
            raise RuntimeError(f"连续 {count} 个{item}{stage}超时，已中止批量刷题，请检查网络或页面状态") from exc

    def _run(self, course, learn_url: str, cfg: dict, target: float, max_attempts: int) -> None:
        final_state = "IDLE"
        try:
            leaves = self._poll(lambda: self._course_probe(course, "zhs.catalog()"), "未能读取左侧课程目录", 15)
            course_key = cfg["course_key"]
            self.state.update_course({"course_key": course_key, "total_leaves": len(leaves),
                                      "scanned_leaves": 0, "done_leaves": 0})
            done_count = 0
            consecutive_timeouts = 0
            for position, leaf in enumerate(leaves, start=1):
                self._checkpoint()
                title = leaf["title"]
                self.state.update_course({"scanned_leaves": position, "current_leaf": title})
                pct, done = None, False
                owned = set()
                needs_return = False
                timeout_error = None
                try:
                    pct, has_quiz = self._open_leaf(course, leaf)
                    done = pct is not None and pct >= target
                    self._record_progress(course_key, leaf, pct, done)
                    if done:
                        self.bus.log("INFO", "mastery", f"掌握度 {pct:g}%，跳过已达标小节：{title}")
                    elif not has_quiz:
                        self._course_probe(course, "true")
                        self._check_unavailable(course)
                        self.bus.log("INFO", "mastery", f"无可用测试，跳过小节：{title}")
                    else:
                        needs_return = True
                        done, _ = self._practice(course, leaf, pct, cfg, target, max_attempts, owned)
                except _Stopped:
                    if needs_return and not self.browser.run_in_thread(course.is_closed):
                        self.browser.run_in_thread(self._return_to_course, course, learn_url, owned)
                    raise
                except (_NodeUnavailable, QuizUnavailableError) as exc:
                    consecutive_timeouts = 0
                    needs_return = True
                    self._record_progress(course_key, leaf, pct, False)
                    self.bus.log("WARN", "mastery", f"跳过建设中/无题库小节：{title}（{exc}）")
                except (_PollTimeout, SolverTransientError, QuizSubmitTimeoutError) as exc:
                    consecutive_timeouts += 1
                    timeout_error = exc
                    needs_return = True
                    self._record_progress(course_key, leaf, pct, False)
                    stage = "进入" if isinstance(exc, _PollTimeout) else "执行"
                    self.bus.log("WARN", "mastery", f"小节{stage}超时，已跳过：{title}（{exc}）")
                else:
                    consecutive_timeouts = 0

                self._checkpoint()
                if needs_return:
                    if self.browser.run_in_thread(course.is_closed):
                        raise _Stopped
                    self.browser.run_in_thread(self._return_to_course, course, learn_url, owned)
                self._break_on_timeouts(consecutive_timeouts, "小节", timeout_error)
                done_count += done
                self.state.update_course({"done_leaves": done_count})
        except _Stopped:
            pass
        except Exception as exc:
            if not self.state.is_stop_requested() and not is_page_closed_error(exc):
                final_state = "ERROR"
                self.bus.log("ERROR", "mastery", f"目录补刷失败：{exc}")
        finally:
            with self._lock:
                self.state.update_course({"current_leaf": ""})
                self.state.set_engine_state(final_state)
                self._worker = None
