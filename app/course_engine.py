from __future__ import annotations

import json
from threading import Lock, Thread
from time import monotonic, sleep
from urllib.parse import urlencode, urlsplit

from playwright.sync_api import Error, Page, TimeoutError as PlaywrightTimeout

from app.browser import BrowserManager, FUSION_HOST, SHARED_HOST, classify_url, is_page_closed_error, shared_course_id
from app.browser_security import SHARED_CHALLENGE
from app.db import Database, make_leaf_key
from app.events import EventBus
from app.fusion_course import (
    find_fusion_course_page,
    fusion_course_id,
    fusion_course_key,
    run_fusion_course,
)
from app.popup_quiz import POPUP_QUIZ_FIND, PopupQuizStopped, handle_popup_quiz
from app.state import AppState


_SHARED_LESSONS = (
    ".course-catalog .chapter-content > .chapter-item:not(:has(> .chapter-content-second)), "
    ".course-catalog .chapter-content > .chapter-item > .chapter-content-second"
)


_PROBE = r"""
() => {
    const headerSelector = ':scope > .el-collapse-item__header';
    const leafSelector = '.left-section .section-item-collapse-info';
    const sectionSelector = '.resources-section';
    const headingSelector = '.resources-detail-title';
    const cardSelector = '.basic-info-video-card-container';
    const textOf = el => (el?.textContent || '').trim();
    const visible = el => {
        const style = getComputedStyle(el);
        const rect = el.getBoundingClientRect();
        return style.display !== 'none' && style.visibility !== 'hidden'
            && rect.width > 0 && rect.height > 0;
    };

    function leafRows() {
        return Array.from(document.querySelectorAll(leafSelector), (el, index) => {
            const unitEl = el.closest('.collapse-item-sub');
            const moduleEl = el.closest('.section-item-collapse > .el-collapse > .el-collapse-item');
            const unitHeader = unitEl?.querySelector(headerSelector);
            const moduleHeader = moduleEl?.querySelector(headerSelector);
            const unit = textOf(unitHeader?.querySelector('.sub-theme-name .title-text'))
                .replace(/^知识单元[:：]?\s*/, '');
            const module = textOf(moduleHeader?.querySelector('.theme-name .title-text'))
                .replace(/^知识模块\s*[:：]?\s*/, '');
            const title = textOf(el.querySelector('.section-item-collapse-title'));
            const leafText = el.innerText || el.textContent || '';
            const match = leafText.match(/必学\s*(\d+)\s*[/／]\s*(\d+)/);
            const doneCount = match ? Number(match[1]) : 0;
            const totalCount = match ? Number(match[2]) : 0;
            const data = {
                index, module, unit, title, badge: match?.[0] || '',
                hasRequired: leafText.includes('必学'), doneCount, totalCount,
                complete: Boolean(match) && doneCount >= totalCount, visible: visible(el),
            };
            return {el, moduleEl, moduleHeader, unitEl, unitHeader, data};
        });
    }

    let lastLeafIndex;
    let previousLeafCards;
    let previousLeafUrl;

    function openLeaf(module, unit, title, index) {
        const rows = leafRows();
        const indexed = rows[index];
        const exact = rows.filter(({data}) =>
            data.module === module && data.unit === unit && data.title === title);
        const sameTitle = rows.filter(({data}) => data.title === title);
        const row = indexed?.data.title === title
            && (indexed.data.module === module && indexed.data.unit === unit || !exact.length)
            ? indexed : exact[0] || (sameTitle.length === 1 ? sameTitle[0] : null);
        if (!row) return 'pending';
        for (const [group, header] of [
            [row.moduleEl, row.moduleHeader], [row.unitEl, row.unitHeader],
        ]) {
            if (header && !group.classList.contains('is-active')
                    && !header.classList.contains('is-active')) {
                if (!visible(header)) return 'pending';
                header.scrollIntoView?.({block: 'center'});
                header.click();
                return 'expanded';
            }
        }
        if (!row.data.visible) return 'pending';
        if (lastLeafIndex !== undefined && lastLeafIndex !== row.data.index
                && textOf(document.querySelector('.point-title-text')) === title) {
            previousLeafCards = new Map(requiredCards().map(card => [card, resourceName(card)]));
            previousLeafUrl = location.href;
        } else {
            previousLeafCards = undefined;
        }
        lastLeafIndex = row.data.index;
        previousVideo = null;
        previousSrc = '';
        previousVideoUntil = 0;
        row.el.scrollIntoView?.({block: 'center'});
        row.el.click();
        return 'clicked';
    }

    function requiredCards() {
        const cards = [];
        for (const section of document.querySelectorAll(sectionSelector)) {
            let required = false;
            for (const el of section.querySelectorAll(headingSelector + ', ' + cardSelector)) {
                if (el.closest(sectionSelector) !== section) continue;
                if (el.matches(headingSelector)) {
                    const title = textOf(el);
                    required = title.includes('必学') && !title.includes('选学');
                } else if (required && visible(el)) {
                    cards.push(el);
                }
            }
        }
        return cards;
    }

    function describeCard(card, index) {
        const text = (card.innerText || '').trim();
        const isVideo = /(?:\d{1,2}:)?\d{1,2}:\d{2}/.test(text);
        return {
            index, text, isVideo, isDoc: !isVideo || /^\s*\d+\s*页/.test(text),
            done: text.indexOf('已完成') >= 0, active: card.classList.contains('active'),
        };
    }

    const cards = () => requiredCards().map(describeCard);
    const resourceName = card => (card.innerText || '').replace(/已完成/g, '').trim();

    function cardState(index) {
        const card = requiredCards()[index];
        return card ? describeCard(card, index) : null;
    }

    function leafResources(title) {
        if (textOf(document.querySelector('.point-title-text')) !== title) return null;
        const hasSection = Array.from(document.querySelectorAll(sectionSelector)).some(visible);
        const emptyHint = (document.body?.textContent || '').includes('请点击知识点资源学习');
        const elements = requiredCards();
        if (previousLeafCards) {
            if (location.href === previousLeafUrl && elements.length === previousLeafCards.size
                    && elements.every(card => previousLeafCards.get(card) === resourceName(card))) {
                return null;
            }
            if (!hasSection && !emptyHint) return null;
            previousLeafCards = undefined;
        }
        const hasOtherCards = hasSection && Array.from(
            document.querySelectorAll(sectionSelector + ' ' + cardSelector),
        ).some(visible);
        return {cards: elements.map(describeCard), hasOtherCards, emptyHint};
    }

    const shared = location.hostname === 'wisdom-mooc.zhihuishu.com';
    const videoElement = () => document.querySelector(shared ? '#vjs_container video' : 'video');
    const videoSrc = v => v?.currentSrc || v?.src || '';
    let previousVideo = null;
    let previousSrc = '';
    let previousVideoUntil = 0;

    function clickCard(index) {
        const card = requiredCards()[index];
        if (!card) return false;
        const state = describeCard(card, index);
        if (state.done) return true;
        if (!state.active && !state.isDoc) {
            previousVideo = videoElement();
            previousSrc = videoSrc(previousVideo);
            previousVideoUntil = Date.now() + 2500;
        }
        if (!state.active || state.isDoc) {
            card.scrollIntoView?.({block: 'center'});
            card.click();
        }
        return true;
    }

    function video() {
        const v = videoElement();
        const src = videoSrc(v);
        if (!v) return null;
        if (v === previousVideo && src === previousSrc && Date.now() < previousVideoUntil) {
            return null;
        }
        previousVideo = null;
        previousSrc = '';
        previousVideoUntil = 0;
        return {
            dur: Number.isFinite(v.duration) ? v.duration : 0, ct: v.currentTime,
            paused: v.paused, ended: v.ended || (shared && !!v.closest('.vjs-ended')),
            ready: v.readyState, muted: v.muted, src,
        };
    }

    function setMuted(flag) {
        const v = videoElement();
        if (v) v.muted = flag;
    }

    function clickPlay(index) {
        const card = cardState(index);
        const v = video();
        if (!card?.active || card.done || !v?.paused || v.ended
                || (v.dur > 0 && v.ct >= v.dur - 2)) return false;
        const selectors = '#videoContStudy .vjs-play-control, .video-player-wrapper .vjs-big-play-button';
        const button = Array.from(document.querySelectorAll(selectors)).find(visible);
        if (button) {
            button.click();
            return true;
        }
        return playMedia();
    }

    function playMedia() {
        const el = videoElement();
        if (el && typeof el.play === 'function') {
            try {
                const p = el.play();
                if (p && typeof p.catch === 'function') p.catch(() => {});
            } catch (_) {}
            return true;
        }
        return false;
    }

    function onSharedCourse(courseId) {
        return shared && location.pathname.replace(/\/$/, '') === '/study/index'
            && new URLSearchParams(location.search).get('recruitAndCourseId') === courseId;
    }

    function sharedRows(courseId) {
        if (!onSharedCourse(courseId)) return [];
        return Array.from(document.querySelectorAll('__SHARED_LESSONS__'), (row, index) => {
            const chapter = row.closest('.el-collapse-item');
            const title = textOf(row.querySelector('.item-name'));
            return {row, chapter, data: {
                index, module: textOf(chapter?.querySelector('.chapter-name')),
                unit: textOf(row.querySelector('.item-num')), title,
                complete: !!row.querySelector('.finish-icon'), active: row.classList.contains('current'),
            }};
        });
    }

    function sharedState(courseId, index, title) {
        if (!onSharedCourse(courseId)) return {offCourse: true};
        const lesson = sharedRows(courseId)[index]?.data;
        if (lesson?.title !== title) return null;
        return {...lesson, player: lesson.active && !lesson.complete ? video() : null};
    }

    function sharedOpen(courseId, index, title, canExpand) {
        const lesson = sharedRows(courseId)[index];
        if (lesson?.data.title !== title) return 'missing';
        if (lesson.data.complete) return 'done';
        if (lesson.data.active) return 'active';
        if (!visible(lesson.row)) {
            const header = lesson.chapter?.querySelector('.el-collapse-item__header');
            if (canExpand && header && !lesson.chapter.classList.contains('is-active') && visible(header)) {
                header.click();
                return 'expanded';
            }
            return 'hidden';
        }
        const current = videoElement();
        previousVideo = current;
        previousSrc = videoSrc(current);
        previousVideoUntil = Date.now() + 2500;
        return 'select';
    }

    function sharedPlay(courseId, index, title) {
        const lesson = sharedState(courseId, index, title);
        const state = lesson?.player;
        if (!lesson?.active || lesson.complete || !state?.paused || state.ended) return false;
        const button = [...document.querySelectorAll('#vjs_container .vjs-play-control, #vjs_container .vjs-big-play-button')]
            .find(visible);
        if (button) {
            button.click();
            return true;
        }
        return playMedia();
    }

    function redline() {
        if (location.href.includes('login.zhihuishu')) return 'login_page';
        const hasModernSecurity = shared || location.hostname === 'fusioncourseh5.zhihuishu.com';
        const sharedChallenge = hasModernSecurity && (__SHARED_CHALLENGE__)();
        if (sharedChallenge) return sharedChallenge;
        const captcha = ['验证码', '拖动滑块', '安全验证', '请完成验证'];
        const quiz = ['随堂', '测验', '答题', '提交答案', '继续答题', '章节测试'];
        const overlays = '.el-dialog__wrapper, .el-overlay, .el-message-box, [class*=modal], '
            + '[class*=dialog], [class*=mask], [class*=captcha], [class*=verify]';
        let quizReason = null;
        for (const el of document.querySelectorAll(overlays)) {
            if (!visible(el)) continue;
            const text = el.innerText || '';
            const captchaWord = !hasModernSecurity && captcha.find(word => text.includes(word));
            if (captchaWord) return 'captcha:' + captchaWord;
            const quizWord = quiz.find(word => text.includes(word));
            if (quizWord && !quizReason) quizReason = 'quiz:' + quizWord;
        }
        if (!hasModernSecurity) {
            for (const frame of document.querySelectorAll('iframe')) {
                if (visible(frame) && /captcha|verify|nc_/i.test(frame.src)) return 'captcha:iframe';
            }
        }
        const popup = (__POPUP_QUIZ_FIND__)();
        return popup.challenge || quizReason || (popup.dialog ? 'quiz:随堂弹题' : null);
    }

    window.__zhs = {
        catalog: () => leafRows().map(({data}) => data), openLeaf, leafResources,
        cards, cardState, clickCard, video, setMuted, clickPlay, redline,
        sharedCatalog: courseId => sharedRows(courseId).map(lesson => lesson.data).filter(lesson => lesson.title),
        sharedState, sharedOpen, sharedPlay,
    };
    return window.__zhs;
}
""".replace("__SHARED_CHALLENGE__", SHARED_CHALLENGE).replace("__SHARED_LESSONS__", _SHARED_LESSONS).replace(
    "__POPUP_QUIZ_FIND__", POPUP_QUIZ_FIND
)


def ev(page: Page, expr: str, arg=None, retries: int = 5):
    """Evaluate against a probe that is injected again after document navigation."""
    script = f"(arg) => {{ const zhs = window.__zhs || ({_PROBE})(); return ({expr}); }}"
    for attempt in range(retries):
        try:
            return page.evaluate(script, arg)
        except Error as exc:
            message = str(exc).lower()
            navigating = any(fragment in message for fragment in (
                "execution context was destroyed", "cannot find context",
                "inspected target navigated",
            ))
            if not navigating or attempt == retries - 1:
                raise
            sleep(0.1)
    raise ValueError("retries 必须大于 0")


class RedLine(RuntimeError):
    """The current page requires the user to intervene."""


class _Stopped(PopupQuizStopped):
    pass


class CourseEngine:
    def __init__(self, browser: BrowserManager, db: Database, bus: EventBus,
                 state: AppState, solver=None, config_getter=None) -> None:
        self.browser = browser
        self.db = db
        self.bus = bus
        self.state = state
        self.solver = solver
        self._config_getter = config_getter
        self._full_cfg = {}
        self._course_overrides = {}
        self._course_key = ""
        self._current_leaf = ""
        self._handled_popups: dict[str, float] = {}
        self._start_lock = Lock()
        self._controls_lock = Lock()
        self._worker = None

    def _latest_full_cfg(self) -> dict:
        if callable(self._config_getter):
            try:
                latest = self._config_getter()
                if isinstance(latest, dict):
                    course_cfg = {**latest.get("course", {}), **self._course_overrides}
                    self._full_cfg = {**latest, "course": course_cfg}
            except Exception:
                pass
        return self._full_cfg

    @staticmethod
    def _popup_cfg_signature(cfg: dict) -> str:
        solver_cfg = cfg.get("solver", {}) if isinstance(cfg, dict) else {}
        knowledge_cfg = cfg.get("knowledge", {}) if isinstance(cfg, dict) else {}
        course_cfg = cfg.get("course", {}) if isinstance(cfg, dict) else {}
        return json.dumps(
            {
                "solver": solver_cfg,
                "knowledge": knowledge_cfg,
                "auto_answer_popup_quiz": course_cfg.get("auto_answer_popup_quiz", True),
            },
            sort_keys=True,
            ensure_ascii=False,
            default=str,
        )

    def start(self, cfg: dict, overrides: dict | None = None) -> None:
        with self._start_lock:
            if self._worker is not None or self.state.snapshot()["engine_state"] not in ("IDLE", "ERROR"):
                raise RuntimeError("当前已有任务正在运行")
            detected = self.browser.detect_active_page()
            if not detected["open"]:
                raise RuntimeError("请先打开 Chrome / 浏览器 并进入智慧树课程学习页")
            course_overrides = dict(overrides or {})
            course_cfg = {**cfg.get("course", {}), **course_overrides}
            full_cfg = {**cfg, "course": course_cfg}
            course_key = detected["active_url"].split("?")[0]
            course_id = ""
            shared_page = None
            is_fusion = False
            if detected["page_kind"] != "course":
                active_url = detected["active_url"]
                if detected["page_kind"].startswith("fusion_") or (urlsplit(active_url).hostname or "").lower() == FUSION_HOST:
                    is_fusion = True
                    course_id = fusion_course_id(active_url)
                    shared_page = self.browser.run_in_thread(find_fusion_course_page, self.browser, course_id)
                    if shared_page is None:
                        raise RuntimeError("请先打开 Chrome / 浏览器 并进入智慧树融合课学习页")
                    fusion_url = self.browser.run_in_thread(lambda: shared_page.url)
                    course_key = fusion_course_key(fusion_url, course_id)
                else:
                    course_id = shared_course_id(active_url)

                    def find_shared_course():
                        active = self.browser.get_active_page()
                        if active is None:
                            return None
                        return next((tab for tab in [active, *reversed(active.context.pages)]
                                     if not tab.is_closed() and classify_url(tab.url) == "shared_course"
                                     and shared_course_id(tab.url) == course_id), None)

                    if course_id:
                        shared_page = self.browser.run_in_thread(find_shared_course)
                    if shared_page is None:
                        raise RuntimeError("请先打开 Chrome / 浏览器 并进入智慧树课程学习页")
                    course_key = f"https://{SHARED_HOST}/study/index?" + urlencode({"recruitAndCourseId": course_id})
            with self._controls_lock:
                if self.state.snapshot()["engine_state"] not in ("IDLE", "ERROR"):
                    raise RuntimeError("当前已有任务正在运行")
                self.state.reset_controls_for_start()
                self.state.set_engine_state("RUNNING_COURSE")
                self._course_overrides = course_overrides
                self._worker = Thread(
                    target=self._run, args=(course_key, full_cfg, shared_page, course_id, is_fusion),
                    name="course-engine", daemon=True,
                )
                self._worker.start()

    def pause(self) -> None:
        with self._controls_lock:
            if self._worker is not None and self.state.snapshot()["engine_state"] == "RUNNING_COURSE":
                self.state.request_pause()
                self.bus.log("INFO", "course", "已暂停刷课")

    def resume(self) -> None:
        with self._controls_lock:
            if self._worker is not None and self.state.snapshot()["engine_state"] in (
                "PAUSED", "WAITING_HUMAN",
            ):
                self.state.request_resume("RUNNING_COURSE")
                self.bus.log("INFO", "course", "继续刷课")

    def stop(self) -> None:
        with self._controls_lock:
            if self._worker is not None:
                self.state.request_stop()
                self.bus.log("INFO", "course", "已请求停止刷课")

    def _checkpoint(self) -> None:
        if not self.state.wait_if_paused():
            raise _Stopped

    def _sleep(self, seconds: float) -> None:
        while seconds > 0:
            self._checkpoint()
            step = min(0.5, seconds)
            sleep(step)
            seconds -= step

    def _poll(self, read, timeout: float, interval: float = 0.5):
        deadline = monotonic() + timeout
        while True:
            self._checkpoint()
            value = read()
            if value:
                return value
            remaining = deadline - monotonic()
            if remaining <= 0:
                return None
            self._sleep(min(interval, remaining))

    def _probe(self, page: Page, method: str, *args):
        self._checkpoint()
        expr = (
            "(() => { const reason = zhs.redline(); "
            f"return reason ? {{reason}} : {{value: zhs.{method}(...arg)}}; }})()"
        )

        def evaluate():
            if self.state.is_stop_requested():
                raise _Stopped
            return ev(page, expr, args)

        result = self.browser.run_in_thread(evaluate)
        if result.get("reason"):
            raise RedLine(result["reason"])
        return result.get("value")

    def _with_human(self, page: Page, action):
        reinject = False
        awaiting_manual_clearance = False
        failed_cfg_sig = ""
        while True:
            try:
                if reinject:
                    self._checkpoint()
                    self.browser.run_in_thread(ev, page, "(delete window.__zhs, delete window.__zhsFusion, null)")
                    self._probe(page, "redline")
                    awaiting_manual_clearance = False
                    failed_cfg_sig = ""
                return action()
            except RedLine as exc:
                reason = str(exc)
                active_cfg = self._latest_full_cfg()
                course_cfg = active_cfg.get("course", {})
                cfg_sig = self._popup_cfg_signature(active_cfg)
                if awaiting_manual_clearance and failed_cfg_sig and cfg_sig != failed_cfg_sig:
                    awaiting_manual_clearance = False
                if (reason.startswith("quiz:") and self.solver is not None
                        and course_cfg.get("auto_answer_popup_quiz", True) and not awaiting_manual_clearance):
                    self._checkpoint()
                    now = monotonic()
                    self._handled_popups = {
                        sig: when for sig, when in self._handled_popups.items() if now - when < 10
                    }
                    outcome = handle_popup_quiz(
                        page, self.browser, self.solver, self.db, self.bus, active_cfg,
                        course_key=self._course_key, node_name=self._current_leaf, check_stop=self._checkpoint,
                        recently_handled=self._handled_popups.__contains__,
                        read_redline=lambda: self.browser.run_in_thread(ev, page, "zhs.redline()"),
                    )
                    if outcome["handled"]:
                        if outcome["signature"]:
                            self._handled_popups[outcome["signature"]] = monotonic()
                        self.bus.log("SUCCESS", "course", "随堂弹窗题已处理并关闭，继续刷课")
                        self._sleep(0.6)
                        reinject = True
                        awaiting_manual_clearance = False
                        failed_cfg_sig = ""
                        continue
                    reason = outcome["reason"]
                    failed_cfg_sig = cfg_sig
                    self.bus.log("WARN", "course", f"随堂弹窗自动处理失败：{reason}")
                with self._controls_lock:
                    if self.state.is_stop_requested():
                        raise _Stopped from exc
                    self.state.enter_waiting_human(reason)
                awaiting_manual_clearance = True
                self._checkpoint()
                reinject = True

    def _run(self, course_key: str, full_cfg: dict, page=None, course_id: str = "", is_fusion: bool = False) -> None:
        final_state = "IDLE"
        self._full_cfg = full_cfg
        self._course_key = course_key
        self._current_leaf = ""
        self._handled_popups.clear()
        try:
            if page is None:
                page = self.browser.run_in_thread(self.browser.get_active_page)
            if page is not None:
                if is_fusion:
                    run_fusion_course(self, page, course_key, full_cfg["course"], course_id)
                else:
                    self._run_course(page, course_key, full_cfg["course"], course_id)
            else:
                self.browser.detect_active_page()
        except _Stopped:
            pass
        except Exception as exc:
            if is_page_closed_error(exc):
                self.browser.detect_active_page()
            else:
                final_state = "ERROR"
                self.bus.log("ERROR", "course", f"刷课失败：{exc}")
        finally:
            with self._controls_lock:
                self._worker = None
                self.state.update_course({
                    "current_leaf": "", "current_item": "", "current_item_type": "",
                    "video_progress": {"ct": 0, "dur": 0, "pct": 0},
                })
                self.state.set_engine_state(final_state)

    def _run_course(self, page: Page, course_key: str, cfg: dict, course_id: str = "") -> None:
        max_units = int(cfg.get("max_units", 0))
        done = self.db.get_done_leaf_keys(course_key) if not course_id else set()
        self.state.update_course({
            "course_key": course_key, "total_leaves": 0, "scanned_leaves": 0, "done_leaves": 0,
            "current_leaf": "", "current_item": "", "current_item_type": "",
            "video_progress": {"ct": 0, "dur": 0, "pct": 0},
        })
        self.bus.log("INFO", "course", "开始刷课")

        def read_catalog():
            method, args = ("sharedCatalog", (course_id,)) if course_id else ("catalog", ())
            leaves = self._poll(lambda: self._probe(page, method, *args), 15)
            if leaves is None:
                raise RedLine("未能读取共享课视频目录，请返回课程学习页" if course_id else "catalog_not_ready")
            return leaves

        leaves = self._with_human(page, read_catalog)
        keyed = [
            (make_leaf_key(leaf["module"], leaf["unit"], leaf["title"], leaf["index"]), leaf)
            for leaf in leaves
        ]
        if course_id:
            done = {key for key, leaf in keyed if leaf["complete"]}
        done_count = sum(key in done for key, _ in keyed)
        self.state.update_course({"total_leaves": len(leaves), "done_leaves": done_count})

        start_at = str(cfg.get("start_at") or "").strip()
        start_after = str(cfg.get("start_after") or "").strip()
        marker = start_at or start_after
        offset = 0
        if marker:
            for offset, (key, leaf) in enumerate(keyed):
                if marker in (key, leaf["title"]):
                    offset += int(not start_at)
                    break
            else:
                raise ValueError(f"目录中找不到起始小节：{marker}")
        elif course_id:
            offset = next((i for i, (_, leaf) in enumerate(keyed) if leaf["active"] and not leaf["complete"]), 0)

        visited = 0
        ordered = keyed[offset:]
        first_position = offset + 1
        if course_id and not marker and offset:
            ordered.extend(keyed[:offset])
            first_position = 1
        for position, (key, leaf) in enumerate(ordered, start=first_position):
            if max_units > 0 and visited >= max_units:
                break
            self._checkpoint()
            self.state.update_course({"scanned_leaves": position})
            if key in done:
                continue
            self._current_leaf = leaf["title"]
            self.state.update_course({
                "current_leaf": leaf["title"], "current_item": "", "current_item_type": "",
                "video_progress": {"ct": 0, "dur": 0, "pct": 0},
            })
            if course_id:
                complete = self._play_shared_lesson(page, course_id, leaf, cfg)
            else:
                complete = self._with_human(page, lambda: self._process_leaf(page, leaf, cfg))
            if complete:
                self.db.upsert_leaf_progress(
                    course_key=course_key, module_name=leaf["module"], unit_name=leaf["unit"],
                    leaf_title=leaf["title"], leaf_index=leaf["index"],
                )
                done_count += 1
                self.state.update_course({"done_leaves": done_count})
            visited += 1

    def _play_shared_lesson(self, page: Page, course_id: str, leaf: dict, cfg: dict) -> bool:
        title = leaf["title"]
        args = (course_id, leaf["index"], title)
        self.state.update_course({"current_item": title, "current_item_type": "video"})

        def read():
            row = self._probe(page, "sharedState", *args) or {}
            if row.get("offCourse"):
                raise RedLine(f"已离开共享课播放页，请在原标签页重新打开该课程，再继续「{title}」")
            return row

        def click_title():
            url = page.url
            if classify_url(url) != "shared_course" or shared_course_id(url) != course_id:
                return
            label = page.locator(_SHARED_LESSONS).nth(leaf["index"]).locator(".item-name").first
            if label.text_content(timeout=1500).strip() == title:
                label.click(timeout=2500)

        def open_player():
            expanded = selected = False

            def active_player():
                nonlocal expanded, selected
                row = read()
                if row.get("complete") or row.get("player"):
                    return row
                if not row.get("active") and not selected:
                    instruction = self._probe(page, "sharedOpen", *args, not expanded)
                    if instruction == "expanded":
                        expanded = True
                    elif instruction == "select":
                        selected = True
                        try:
                            self.browser.run_in_thread(click_title)
                        except PlaywrightTimeout:
                            pass  # Wait for the selected row or a route change after a slow click.
                return None

            found = self._poll(active_player, 15)
            if found is None:
                raise RedLine(f"未能打开共享课视频「{title}」，请打开该小节后继续")
            return found

        first = self._with_human(page, open_player)
        if first.get("complete"):
            return True

        interval = max(0.5, float(cfg.get("video_poll_sec", 4.0)))
        last_position = -1.0
        last_progress = monotonic()
        ended_at = None

        def playback():
            nonlocal last_position, last_progress, ended_at
            while True:
                before = monotonic()
                row = read()
                now = monotonic()
                if now - before > interval:
                    last_progress += now - before
                    if ended_at is not None:
                        ended_at += now - before
                if row.get("complete"):
                    return True
                video = row.get("player")
                if ended_at is None and video:
                    ct, dur = float(video["ct"]), float(video["dur"])
                    pct = round(min(100, max(0, 100 * ct / dur)), 2) if dur > 0 else 0
                    self.state.update_course({"video_progress": {"ct": ct, "dur": dur, "pct": pct}})
                    if abs(ct - last_position) >= 0.05:
                        last_position, last_progress = ct, now
                    if video["ended"]:
                        ended_at = now
                    elif now - last_progress < 30:
                        if cfg.get("mute_video", True) and not video["muted"]:
                            self._probe(page, "setMuted", True)
                        if video["paused"]:
                            self._probe(page, "sharedPlay", *args)
                elif ended_at is None and not row.get("active") and last_position >= 0:
                    ended_at = now  # The site may advance before the end state can be sampled.
                if ended_at is not None and now - ended_at >= 20:
                    raise RedLine(f"共享课视频「{title}」尚未显示完成标记，请在 Chrome / 浏览器中确认学习进度")
                if ended_at is None and now - last_progress >= 30:
                    raise RedLine(f"共享课视频「{title}」播放停滞，请在 Chrome / 浏览器中检查播放器")
                self._sleep(interval)

        def resume_playback():
            nonlocal last_progress, ended_at
            last_progress = monotonic()
            if ended_at is not None:
                ended_at = last_progress
            return playback()

        return self._with_human(page, resume_playback)

    def _process_leaf(self, page: Page, leaf: dict, cfg: dict) -> bool:
        title = leaf["title"]
        deadline = monotonic() + 15
        while True:
            outcome = self._probe(page, "openLeaf", leaf["module"], leaf["unit"], title, leaf["index"])
            if outcome == "clicked":
                self._sleep(1.5)
                break
            if monotonic() >= deadline:
                raise RedLine("leaf_not_opened")
            self._sleep(1.5 if outcome == "expanded" else 0.5)

        empty_since = None

        def read_resources():
            nonlocal empty_since
            result = self._probe(page, "leafResources", title)
            if result and result["cards"]:
                return result
            if not result or not (result["hasOtherCards"] or result["emptyHint"]):
                empty_since = None
            elif empty_since is None:
                empty_since = monotonic()
            elif monotonic() - empty_since >= 9:
                return result
            return None

        resources = self._poll(read_resources, 25)
        if resources is None:
            raise RedLine("resources_not_ready")

        self.bus.log("INFO", "course", f"进入小节：{title}（必学 {len(resources['cards'])} 项）")
        for card in resources["cards"]:
            index = card["index"]
            state = self._probe(page, "cardState", index)
            if not state:
                raise RedLine("card_unavailable")
            if state["done"]:
                continue
            item_label = (state["text"] or "").replace("\n", " ")[:48]
            self.state.update_course({
                "current_item": state["text"], "current_item_type": "ppt" if state["isDoc"] else "video",
                "video_progress": {"ct": 0, "dur": 0, "pct": 0},
            })
            if state["isDoc"]:
                self.bus.log("INFO", "course", f"学习文档/PPT：{item_label}")
                self._document(page, index, float(cfg.get("ppt_max_wait_sec", 5.0)))
            else:
                self.bus.log("INFO", "course", f"学习视频：{item_label}")
                self._video(page, index, cfg)

        current = self._probe(page, "cards")
        all_done = len(current) >= len(resources["cards"]) and all(card["done"] for card in current)
        if all_done:
            self.bus.log("SUCCESS", "course", f"小节必学已完成：{title}")
        return all_done

    def _document(self, page: Page, index: int, max_wait: float) -> None:
        def card_state():
            return self._probe(page, "cardState", index) or {}

        def active_or_done():
            card = card_state()
            return card if card.get("active") or card.get("done") else None

        for _ in range(3):
            self._probe(page, "clickCard", index)
            activated = self._poll(active_or_done, 8)
            if activated:
                if not activated.get("done"):
                    self._poll(lambda: card_state().get("done"), max_wait)
                return
        raise RedLine("click_no_effect")

    def _video(self, page: Page, index: int, cfg: dict) -> None:
        def card_state():
            return self._probe(page, "cardState", index) or {}

        def read_player_initial():
            card = card_state()
            if card.get("done"):
                return {"done": True}
            return self._probe(page, "video") if card.get("active") else None

        def open_and_read():
            for _ in range(3):
                self._probe(page, "clickCard", index)
                found = self._poll(read_player_initial, 9)
                if found is not None:
                    return found
            return None

        video = open_and_read()
        if video is None:
            raise RedLine("no_video_element")
        if video.get("done"):
            return

        def read_player_live():
            card = card_state()
            if card.get("done"):
                return {"done": True}
            if not card.get("active"):
                return {"inactive": True}
            return self._probe(page, "video")

        interval = max(0.5, float(cfg.get("video_poll_sec", 4.0)))
        resumes = 0
        reopens = 0
        max_ct = 0.0
        last_ct = -1.0
        last_dur = float(video.get("dur") or 0.0)
        stall_polls = 0
        start_wait = monotonic()
        max_wait = max(300.0, (last_dur or 600.0) * 1.8 + 180.0)

        def was_near_end(dur_val: float) -> bool:
            return dur_val > 0 and (max_ct >= dur_val - 8.0 or max_ct / dur_val >= 0.96)

        def finish_video(note: str) -> None:
            self._poll(lambda: card_state().get("done"), 15)
            self.bus.log("INFO", "course", note)

        while True:
            card = card_state()
            if card.get("done"):
                return
            if not card.get("active"):
                if was_near_end(last_dur):
                    finish_video("视频播完后页面已自动切卡，继续下一项")
                    return
                if reopens < 3:
                    reopens += 1
                    video = open_and_read()
                    if video is None:
                        raise RedLine("video_card_inactive")
                    if video.get("done"):
                        return
                    continue
                raise RedLine("video_card_inactive")

            if cfg.get("mute_video", True) and not video.get("muted"):
                self._probe(page, "setMuted", True)

            ct = float(video.get("ct") or 0.0)
            dur = float(video.get("dur") or 0.0)
            if dur > 0:
                last_dur = dur
                max_wait = max(max_wait, dur * 1.8 + 180.0)
            if ct > max_ct:
                max_ct = ct
            if last_ct >= 0 and abs(ct - last_ct) < 0.25:
                stall_polls += 1
            else:
                stall_polls = 0

            percentage = round(min(100, max(0, 100 * ct / dur)), 2) if dur > 0 else 0
            self.state.update_course({"video_progress": {"ct": ct, "dur": dur, "pct": percentage}})

            near_end = bool(video.get("ended")) or (dur > 0 and ct >= dur - 2)
            reset_after_end = was_near_end(dur) and ct < max_ct - 10.0
            stalled_near_end = (
                dur > 0 and (ct >= dur - 6.0 or ct / dur >= 0.98) and stall_polls >= 2
            )
            if near_end or reset_after_end or stalled_near_end:
                finish_video("视频已播完，继续下一项")
                return

            last_ct = ct
            if video.get("paused"):
                if resumes >= 40:
                    raise RedLine("too_many_resumes")
                self._probe(page, "clickPlay", index)
                resumes += 1
            if monotonic() - start_wait > max_wait:
                raise RedLine("video_timeout")

            self._sleep(interval)
            video = self._poll(read_player_live, 15)
            if video is None or video.get("inactive"):
                if was_near_end(last_dur):
                    finish_video("视频播完后播放器已切换，继续下一项")
                    return
                if reopens < 3:
                    reopens += 1
                    video = open_and_read()
                    if video is not None:
                        if video.get("done"):
                            return
                        continue
                raise RedLine("video_card_inactive" if video else "no_video_element")
            if video.get("done"):
                return
