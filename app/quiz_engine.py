from __future__ import annotations

from threading import RLock, Thread, current_thread
from time import monotonic, sleep
from urllib.parse import parse_qs, urlsplit

from playwright.sync_api import Error

from app import fusion_mastery, shared_mastery
from app.browser import SHARED_HOST, classify_url, is_page_closed_error, shared_course_id
from app.browser_security import SHARED_CHALLENGE
from app.config import deep_merge
from app.solver import SolverTransientError
from app.vision import IMAGE_SOURCE_JS, IMAGE_SRC_TOKEN_JS, capture_question_images


_OPEN_QUIZ = "请先在 Chrome / 浏览器中打开智慧树答题页或共享课的「去提升」答题页"
_QUIZ_ROUTE = "/studentReviewTestOrExam/"
_SUBMISSION_ROUTES = ("/point/", "/examPreview/", "/masteryHistory/")
UNAVAILABLE_SETTLE_SEC = 4.0
_REVIEW = (
    "全部题目已填完，请在 Chrome / 浏览器窗口复核答案后按 Enter 或 r 继续提交，"
    "或手动提交后按 s 停止任务。"
)


def _is_submission_url(url: str) -> bool:
    return classify_url(url) == "shared_result" or any(route in url for route in _SUBMISSION_ROUTES)


_DOM = r"""
({action, data}) => {
    const visible = el => {
        const box = el.getBoundingClientRect();
        const style = getComputedStyle(el);
        return box.width > 0 && box.height > 0 && style.display !== 'none'
            && !['hidden', 'collapse'].includes(style.visibility);
    };
    const text = el => (el?.innerText ?? el?.textContent ?? '').trim();
    const formatted = el => {
        if (!el) return '';
        const clone = el.cloneNode(true);
        for (const node of clone.querySelectorAll('sub, sup, br, p, div')) {
            if (node.matches('sub, sup')) {
                const marker = node.matches('sub') ? '_' : '^';
                node.replaceWith(marker + '{' + node.textContent + '}');
            } else if (node.matches('br')) {
                node.replaceWith('\n');
            } else {
                node.after('\n');
            }
        }
        return clone.textContent.replace(/\s+/g, ' ').trim();
    };
    const url = location.href;
    const fusion = location.hostname === 'fusioncourseh5.zhihuishu.com';
    const shared = fusion || location.hostname === 'wisdom-mooc.zhihuishu.com';
    const overlays = '.el-dialog__wrapper, .el-overlay, .el-message-box, [class*=modal], '
        + '[class*=dialog], [class*=mask], [class*=captcha], [class*=verify]';
    const challenge = !shared && [...document.querySelectorAll(overlays)].find(el =>
        visible(el) && /验证码|拖动滑块|安全验证|请完成验证/.test(text(el))
    );
    const challengeFrame = !shared && [...document.querySelectorAll('iframe')].find(frame =>
        visible(frame) && /captcha|verify|nc_/i.test(frame.src)
    );
    if (location.hostname.startsWith('login.zhihuishu')) {
        return {url, redline: '智慧树登录已失效，请在 Chrome / 浏览器中重新登录并返回答题页。'};
    }
    const sharedChallenge = shared && (__SHARED_CHALLENGE__)();
    if (sharedChallenge) {
        return {url, redline: `检测到智慧树安全验证（${sharedChallenge.split(':')[1]}），请在 Chrome / 浏览器中手动完成验证。`};
    }
    if (challenge || challengeFrame) {
        return {url, redline: '检测到智慧树安全验证，请在 Chrome / 浏览器中手动完成验证。'};
    }

    const root = document.querySelector(shared ? 'div.exam' : 'div.reviewTestOrExam');
    const onQuiz = fusion ? /^\/exam\/[^/]+/.test(location.pathname)
        : shared ? /^\/exam\/?$/.test(location.pathname)
        : location.pathname.includes('studentReviewTestOrExam');
    const dialogs = [...document.querySelectorAll(shared ? '.el-message-box, .el-dialog, [role="dialog"]'
        : '.el-message-box, .el-dialog')].filter(visible);
    const cards = new Map();
    const cardSelector = shared ? '.answer-card .list > .item'
        : 'div.reviewS.stu-sheet span.custom-tree-answer-normal';
    for (const card of root?.querySelectorAll(cardSelector) ?? []) {
        const number = shared ? card : card.querySelector('span.font-sec-style-node');
        if (/^\d+$/.test(text(number))) cards.set(Number(text(number)), {card, number});
    }
    const isBlank = card => shared ? !card.classList.contains('violet') : card.classList.contains('no-answer');
    const incomplete = el => /未作答|未答题|漏答|未完成.{0,4}题|还有.{0,8}题.{0,6}(?:没有|未)(?:完成|作答|答完)/.test(text(el).replace(/\s/g, ''));
    if (action === 'status') {
        const notices = [...document.querySelectorAll('.el-message-box, .el-dialog, .el-message, .el-notification')]
            .filter(visible);
        const submitted = notices.some(el => /提交成功|交卷成功|作业已提交/.test(text(el)));
        const notice = text(notices[0]).replace(/\s+/g, ' ').slice(0, 80);
        const unanswered = [...cards].filter(([, item]) => isBlank(item.card)).map(([n]) => n);
        const card_complete = cards.size > 0 && (!data.total || cards.size === data.total)
            && [...cards.keys()].every(n => n >= 1 && n <= cards.size);
        let current_index = 0;
        if (root) {
            const curQuestions = [...root.querySelectorAll(shared ? '.exam-item .question-item' : 'div.questionContent')].filter(visible);
            const curQ = curQuestions[0];
            if (curQ) {
                const curVal = shared ? text(curQ.querySelector('.quest-title .option-index'))
                    : text(curQ.querySelector('div.questionName .questionTitle .letterSortNum'));
                current_index = Number(curVal.match(/^\s*(\d+)/)?.[1] ?? 0);
            }
        }
        return {url, onQuiz, submitted, notice, unanswered, card_complete, current_index,
            incomplete: notices.some(incomplete)};
    }
    if (!onQuiz || (!root && action !== 'meta')) return {url, onQuiz};

    if (action === 'meta') {
        const header = root?.querySelector('div.header-content .left-H');
        const node_name = fusion ? text(root?.querySelector('.header .nodename')) || new URL(url).searchParams.get('nodeName') || ''
            : shared ? new URL(url).searchParams.get('name') || ''
            : text(header).replace(/^返回\s*/, '');
        const meta = {url, onQuiz, total: cards.size, node_name};
        if (cards.size > 0) return meta;
        const unavailableText = /(?:题库|题目|测试|试卷|内容|功能)?(?:正在)?建设中|暂无(?:题目|试题|测试|考题|测验)|暂未开放|尚未开放|敬请期待|没有可用(?:题目|试题)/;
        const notices = document.querySelectorAll(
            '.el-message, .ant-message, .el-notification, .el-message-box, .el-dialog, .ant-modal'
        );
        for (const notice of notices) {
            const match = visible(notice) && text(notice).match(unavailableText);
            if (match) return {...meta, unavailable: match[0], unavailable_popup: true};
        }
        const loading = [...document.querySelectorAll('.el-loading-mask, .ant-spin-spinning')].some(visible);
        const match = text(document.body).match(unavailableText);
        if (match) return {...meta, unavailable: match[0], loading};
        return root ? meta : {url, onQuiz};
    }
    const questions = [...root.querySelectorAll(shared ? '.exam-item .question-item' : 'div.questionContent')].filter(visible);
    const titleOf = question => text(question?.querySelector(
        shared ? '.quest-type' : 'div.questionName .questionTitle .letterSortNum'));
    const numberOf = question => {
        const value = shared ? text(question?.querySelector('.quest-title .option-index')) : titleOf(question);
        return Number(value.match(/^\s*(\d+)/)?.[1] ?? 0);
    };
    const question = (data.index > 0 && questions.find(el => numberOf(el) === data.index)) || questions[0];
    const title = titleOf(question);
    const index = numberOf(question);
    const card = cards.get(data.index)?.card;
    const unanswered = card ? isBlank(card) : null;

    if (action === 'goto') {
        if (index === data.index) return {url, ok: true};
        const node = cards.get(data.index)?.number;
        const next = root.querySelector('div.pre-next span.next-topic');
        const prev = root.querySelector('div.pre-next span.pre-topic');
        // Adjacent navigation commits the active question's answer (including the last question).
        const adjacent = !shared && (
            index + 1 === data.index ? next : index - 1 === data.index ? prev : null);
        const target = adjacent && visible(adjacent) && !adjacent.matches('.nonext,.nopre,.disabled,[aria-disabled=true]') ? adjacent
            : node && visible(node) ? node
            : index + 1 === data.index && next && !next.matches('.nonext') ? next
            : index - 1 === data.index && prev && !prev.matches('.nopre') ? prev : null;
        if (!target || !visible(target)) return {url, ok: false};
        target.click();
        return {url, ok: true};
    }
    if (action === 'submit') {
        const selector = shared ? '.header .right .submit' : 'span.reviewDone';
        const button = [...root.querySelectorAll(selector)].find(el =>
            visible(el) && (shared ? text(el) === '提交' : text(el).includes('提交作业'))
        );
        if (!button) return {url, ok: false};
        button.click();
        return {url, ok: true};
    }
    if (action === 'confirm') {
        if (dialogs.some(incomplete)) return {url, ok: false, incomplete: true};
        const button = dialogs.filter(dialog => !shared || /提交|交卷/.test(text(dialog))).flatMap(dialog =>
            [...dialog.querySelectorAll(fusion ? 'button, [role=button], .el-button, .btn.primary'
                : 'button, [role=button], .el-button')]
        ).find(el => visible(el) && !el.disabled &&
            /^(确定|确认|提交|继续提交|坚持提交|直接提交|确认提交|提交作业)$/.test(text(el).replace(/\s+/g, ''))
        );
        if (button) button.click();
        return {url, ok: !!button};
    }
    if (action === 'read') {
        const attributes = ['data-zhs-question', 'data-zhs-stem', 'data-zhs-opt-img'];
        for (const attr of attributes) {
            for (const el of root.querySelectorAll('[' + attr + ']')) el.removeAttribute(attr);
        }
    }
    if (!question || index !== data.index) return {url, index};
    if (action === 'card') return {url, index, unanswered};

    const choices = [];
    const seenControls = new Set();
    const selectedSelector = '.is-checked, .active, .checked, .selected, .checkedIcon, [aria-checked=true]';
    const addChoice = (row, stemEl, explicitLabel, controlEl) => {
        if (!row || !visible(row)) return;
        const control = controlEl || row.closest('.el-radio, .el-checkbox, label, li') ||
            row.querySelector('.el-radio, .el-checkbox, label, [role=radio], [role=checkbox]') || row;
        if (seenControls.has(control)) return;
        seenControls.add(control);
        const linked = control.matches('label') ? control.control : null;
        const input = linked?.matches('input[type=radio], input[type=checkbox]') ? linked
            : control.querySelector('input[type=radio], input[type=checkbox]');
        let prefix = (explicitLabel || '').trim().normalize('NFKC');
        if (!prefix && stemEl) {
            const sortEl = row.querySelector('.letterSort');
            if (sortEl) {
                prefix = text(sortEl).normalize('NFKC');
            } else {
                const range = document.createRange();
                range.setStart(row, 0);
                range.setEndBefore(stemEl);
                prefix = range.toString().trim().normalize('NFKC');
            }
        }
        const explicit = prefix.match(/^([A-Z])(?=\s|[.、:)]|$)/i)?.[1]?.toUpperCase();
        const judgment = prefix.match(/^(对|错|正确|错误)$/)?.[1];
        const label = explicit || judgment || String.fromCharCode(65 + choices.length);
        const selected = () => !!(input?.checked || row.matches(selectedSelector)
            || control.matches(selectedSelector) || control.querySelector(selectedSelector)
            || Boolean(row.closest(selectedSelector)));
        choices.push({label, text: formatted(stemEl) || judgment || '', row, control, input, selected});
    };

    // 1) 选择题：复用 Element 的原生选项控件和选中状态。
    if (shared) {
        for (const label of question.querySelectorAll('label.el-checkbox, label.el-radio')) {
            const content = label.querySelector('.preStyle');
            addChoice(label, content, text(content?.previousElementSibling), label);
        }
    }
    for (const box of question.querySelectorAll('.checkbox-view label.el-checkbox, .el-checkbox-group label.el-checkbox')) {
        const stemEl = box.querySelector('pre.preStyle') || box.querySelector('.preStyle') || box.querySelector('.el-checkbox__label');
        const sortEl = box.querySelector('.letterSort');
        addChoice(box, stemEl, text(sortEl), box);
    }
    // 2) 真实单选题 / 判断题：ul.radio-view li.clearfix > (.letterSort + .preStyle.fl.stem)
    for (const stem of question.querySelectorAll('.preStyle.fl.stem, ul.radio-view li .preStyle')) {
        const row = stem.closest('li.clearfix, .clearfix, .el-radio, .el-checkbox, [class*=option], li, label')
            || stem.parentElement;
        if (!row || !visible(stem)) continue;
        const sortEl = row.querySelector('.letterSort');
        addChoice(row, stem, text(sortEl), null);
    }

    const blankCandidates = [
        ...question.querySelectorAll(':is(.input-ques, .fillAnswer) :is(input.el-input__inner, input[type="text"], input:not([type]), textarea, [contenteditable="true"])'),
    ].filter(visible);
    const fallbackFields = blankCandidates.length ? blankCandidates : [
        ...question.querySelectorAll('input[type="text"], input:not([type]), textarea, [contenteditable="true"]'),
    ].filter(el => !el.closest('.upLoad, .el-dialog__wrapper'));
    const fields = fallbackFields.filter((el, idx, arr) => arr.indexOf(el) === idx && visible(el));
    if (action === 'blank_plan') {
        if (!title.includes('填空') || fields.length !== data.count) return {url, ok: false};
        for (const node of root.querySelectorAll('[data-zhs-blank]')) node.removeAttribute('data-zhs-blank');
        fields.forEach((field, i) => field.setAttribute('data-zhs-blank', String(i)));
        return {url, ok: true};
    }
    const q_type = title.includes('单选') ? 'single' : title.includes('多选') ? 'multiple'
        : title.includes('判断') ? 'judge' : title.includes('填空') ? 'fill_blank' : 'unknown';

    if (action === 'read') {
        const imageSource = (__IMAGE_SOURCE__);
        const imageToken = (__IMAGE_TOKEN__);
        const placeholder = src => '[图片:' + imageToken(src) + ']';
        const stemEl = question.querySelector(shared ? '.quest-title .option-name'
            : 'div.questionName .centent-pre pre.preStyle');
        const stemImage = imageSource(stemEl);
        const stem = formatted(stemEl) || (stemImage ? placeholder(stemImage) : '');
        question.setAttribute('data-zhs-question', '1');
        if (stemEl) stemEl.setAttribute('data-zhs-stem', '1');
        const option_image_labels = [];
        const options = choices.map(({label, text, row}) => {
            const src = imageSource(row);
            if (!src) return {label, text};
            row.setAttribute('data-zhs-opt-img', label);
            option_image_labels.push(label);
            return {label, text: text || placeholder(src)};
        });
        return {
            url, index, unanswered, q_type, stem,
            options, blank_count: fields.length,
            has_images: !!stemImage || option_image_labels.length > 0,
            stem_has_image: !!stemImage, option_image_labels,
        };
    }
    if (action === 'choice_plan') {
        for (const el of root.querySelectorAll('[data-zhs-choice]')) {
            el.removeAttribute('data-zhs-choice');
        }
        const planned = choices.map(option => {
            option.control.setAttribute('data-zhs-choice', option.label);
            return {label: option.label, selected: option.selected()};
        });
        return {url, ok: true, choices: planned};
    }
    if (action === 'click_one') {
        const target = choices.find(option => option.label === data.label);
        if (!target) return {url, ok: false};
        target.control.click();
        return {url, ok: true};
    }
    if (action === 'dom_answered') {
        const answered = q_type === 'fill_blank'
            ? fields.length > 0 && fields.every(field =>
                ((field.isContentEditable ? field.innerText : field.value) || '').trim().length > 0)
            : choices.some(option => option.selected());
        return {url, index, q_type, answered};
    }
    if (action !== 'fill' && action !== 'verify') return {url, ok: false};
    if (q_type === 'fill_blank') {
        if (fields.length !== data.answers.length) return {url, ok: false};
        if (action === 'fill') {
            fields.forEach((field, i) => {
                field.focus();
                const prototype = field instanceof HTMLTextAreaElement ? HTMLTextAreaElement.prototype
                    : HTMLInputElement.prototype;
                if (field.isContentEditable) field.innerText = data.answers[i];
                else Object.getOwnPropertyDescriptor(prototype, 'value').set.call(field, data.answers[i]);
                field.dispatchEvent(new Event('input', {bubbles: true}));
                field.dispatchEvent(new Event('change', {bubbles: true}));
                field.blur();
            });
            return {url, ok: true};
        }
        return {url, unanswered, ok: fields.every((field, i) =>
            (field.isContentEditable ? field.innerText : field.value) === data.answers[i]
        )};
    }

    const wanted = new Set(data.answers);
    if ([...wanted].some(answer => !choices.some(option => option.label === answer))) {
        return {url, ok: false};
    }
    if (action === 'fill') {
        for (const option of choices) {
            if (wanted.has(option.label) && !option.selected()) option.control.click();
            if (q_type === 'multiple' && !wanted.has(option.label) && option.selected()) {
                option.control.click();
            }
        }
        return {url, ok: true};
    }
    const observable = choices.some(option => option.input || option.selected()
        || option.control.hasAttribute('aria-checked'));
    return {url, ok: observable
        ? choices.every(option => option.selected() === wanted.has(option.label))
        : unanswered === false};
}
""".replace("__SHARED_CHALLENGE__", SHARED_CHALLENGE).replace(
    "__IMAGE_SOURCE__", IMAGE_SOURCE_JS,
).replace("__IMAGE_TOKEN__", IMAGE_SRC_TOKEN_JS)


class QuizUnavailableError(RuntimeError):
    pass


class QuizSubmitTimeoutError(RuntimeError):
    pass


class QuizWaitTimeoutError(RuntimeError):
    pass


_WaitTimeout = QuizWaitTimeoutError


class _Stopped(Exception):
    pass


class QuizEngine:
    def __init__(self, browser_manager, solver, db, bus, state) -> None:
        self.browser = browser_manager
        self.solver = solver
        self.db = db
        self.bus = bus
        self.state = state
        self._lock = RLock()
        self._worker: Thread | None = None
        self._running_state = "RUNNING_QUIZ"

    def is_active(self) -> bool:
        with self._lock:
            return self._worker is not None

    def _check_available(self, *, in_mastery: bool = False) -> None:
        states = ("IDLE", "ERROR", "RUNNING_MASTERY") if in_mastery else ("IDLE", "ERROR")
        if self._worker is not None or self.state.snapshot()["engine_state"] not in states:
            raise RuntimeError("当前已有任务正在运行")

    def start_single(self, cfg: dict, overrides: dict | None = None) -> None:
        with self._lock:
            self._check_available()
            allow_review = self.state.review_harvester is not None

            detected = self.browser.detect_active_page()
            if not detected.get("open"):
                raise RuntimeError(_OPEN_QUIZ)
            page_kind = detected.get("page_kind")
            allowed = {"quiz", "shared_quiz", "review"} if allow_review else {"quiz", "shared_quiz"}
            allowed.add("fusion_quiz")
            shared_page = None
            if page_kind not in allowed:
                def _select_target():
                    active = self.browser.get_active_page()
                    pages = getattr(getattr(active, "context", None), "pages", None) or []
                    course_id = shared_course_id(detected.get("active_url", ""))
                    preferred_kinds = ("shared_quiz",) if course_id else ("quiz", "shared_quiz", "review")
                    if str(page_kind).startswith("fusion_"):
                        matches = [tab for tab in pages if not tab.is_closed() and classify_url(tab.url) == "fusion_quiz"]
                        if len(matches) != 1:
                            raise RuntimeError("请仅保留一个融合课知识点答题页，再启动当前卷")
                        preferred_kinds = ("fusion_quiz",)
                    for preferred in preferred_kinds:
                        if preferred not in allowed:
                            continue
                        for tab in reversed(pages):
                            if (not tab.is_closed() and classify_url(tab.url) == preferred
                                    and (not course_id or shared_course_id(tab.url) == course_id)):
                                self.browser._active_page = tab
                                self.state.update_browser({"active_url": tab.url, "page_kind": preferred})
                                return preferred, tab
                    raise RuntimeError(_OPEN_QUIZ)

                page_kind, selected = self.browser.run_in_thread(_select_target)
                if page_kind in {"shared_quiz", "fusion_quiz"}:
                    shared_page = selected
            elif page_kind in {"shared_quiz", "fusion_quiz"}:
                shared_page = self.browser.run_in_thread(self.browser.get_active_page)
            merged = self._merge_config(cfg, overrides)
            self.state.reset_controls_for_start()
            self._running_state = "RUNNING_QUIZ"
            self.state.set_engine_state(self._running_state)
            self._worker = Thread(
                target=self._background,
                args=(merged, page_kind == "review", shared_page),
                daemon=True,
                name="quiz-engine",
            )
            try:
                self._worker.start()
            except RuntimeError:
                self._worker = None
                self.state.set_engine_state("IDLE")
                raise

    def _lock_page(self, page) -> None:
        def _set() -> None:
            self.browser._active_page = page
            try:
                if hasattr(page, "bring_to_front"):
                    page.bring_to_front()
            except Exception:
                pass
            self.state.update_browser({"active_url": page.url, "page_kind": classify_url(page.url)})

        self.browser.run_in_thread(_set)

    def _await_route(
        self, origin, existing_tabs: set, routes: tuple[str, ...], message: str,
        *, expected_url: str = "", timeout: float = 12.0, match_url=None,
    ):
        from app.review_harvester import transition_page

        deadline = monotonic() + timeout
        while True:
            before = monotonic()
            self._checkpoint()
            deadline += monotonic() - before
            found = self.browser.run_in_thread(
                transition_page, self.browser, origin, existing_tabs, routes, expected_url, match_url=match_url,
            )
            if found is not None:
                return found
            if match_url and not self.browser.run_in_thread(origin.is_closed):
                status = self._dom(origin, "status")
                if status.get("redline"):
                    self._human(status["redline"])
                    deadline = monotonic() + timeout
            if monotonic() >= deadline:
                raise RuntimeError(message)
            sleep(0.1)

    def _enter_quiz_from_review(self, review_page, existing_tabs: set):
        from app.review_harvester import POINT, on_route, page_tabs

        next_page = self._await_route(
            review_page, existing_tabs, (_QUIZ_ROUTE, POINT), "点击重新答题后未能进入新试卷页",
        )
        if self.browser.run_in_thread(lambda: on_route(next_page.url, POINT)):
            tabs = self.browser.run_in_thread(page_tabs, next_page)
            clicked = self.browser.run_in_thread(self.state.review_harvester.click_retry_button, next_page)
            if not clicked:
                raise RuntimeError("掌握度页未找到重新答题入口")
            next_page = self._await_route(
                next_page, tabs, (_QUIZ_ROUTE,), "未能从掌握度页进入新试卷页",
            )
        self._lock_page(next_page)
        return next_page

    def _background_shared(self, cfg: dict, page) -> None:
        from app.review_harvester import page_tabs

        start_url = self.browser.run_in_thread(lambda: page.url)
        fusion = classify_url(start_url) == "fusion_quiz"
        adapter = fusion_mastery if fusion else shared_mastery
        def identity(url):
            if fusion:
                return parse_qs(urlsplit(url).query).get("recruitAndCourseId", [""])[0]
            return shared_course_id(url)

        course_id = identity(start_url)
        if not course_id and not fusion:
            raise RuntimeError("当前共享课试卷缺少课程标识")
        key = ("fusion:" + (course_id or urlsplit(start_url).path.split("/")[2])) if fusion else f"https://{SHARED_HOST}/study/{course_id}"
        cfg = {**cfg, "course_key": cfg.get("course_key") or key}
        self.state.update_quiz({"attempt_no": 0, "max_attempts": 0, "mastery_pct": None})
        tabs = self.browser.run_in_thread(page_tabs, page)
        attempt = self._run(cfg, "single", parent_owned=True, clear_worker=False, page=page)
        if not attempt["submitted"] or self.state.is_stop_requested():
            return

        result = self._await_route(page, tabs, (), "已交卷，未找到共享课掌握度结果页",
                                   expected_url=attempt["final_url"],
                                   match_url=lambda url: classify_url(url) == ("fusion_result" if fusion else "shared_result")
                                   and (not course_id or identity(url) == course_id))
        self._lock_page(result)

        def wait_for_data(target, read, message):
            data = None

            def ready(_status):
                nonlocal data
                data = self.browser.run_in_thread(read)
                return data is not None

            self._wait(target, "status", ready, message, timeout=25)
            return data

        score = adapter.wait_for_result(
            result, lambda read: wait_for_data(result, read, "未能读取共享课交卷结果"),
        )
        pct = score["mastery_pct"]
        self.state.update_quiz({"mastery_pct": pct})
        self.db.update_quiz_attempt(attempt["attempt_id"], score_pct=pct,
                                    correct_count=score["correct_count"], status="submitted", finished=True)
        if not cfg.get("quiz", {}).get("auto_harvest_review", True):
            return

        try:
            def open_review(_status):
                def click():
                    link = result.get_by_text(shared_mastery.OPEN_REVIEW).first
                    if not link.is_visible():
                        return False
                    link.click(timeout=3000)
                    return True

                return self.browser.run_in_thread(click)

            review_tabs = self.browser.run_in_thread(page_tabs, result)
            self._wait(result, "status", open_review, "未找到共享课作答解析入口")
            review = self._await_route(
                result, review_tabs, (), "未能打开共享课作答解析",
                match_url=lambda url: classify_url(url) == ("fusion_review" if fusion else "shared_review")
                and (not course_id or (fusion and not identity(url)) or identity(url) == course_id),
            )
            self._lock_page(review)
            node = self.state.snapshot()["quiz"]["node_name"]
            total = score["total_questions"]
            saved = wait_for_data(review, lambda: adapter.harvest(review, self.db, cfg["course_key"], node, total),
                                  "共享课解析页未加载完整题目")
            self.db.update_quiz_attempt(attempt["attempt_id"], harvested_count=saved, status="harvested", finished=True)
            self.bus.log("INFO", "review", f"共享课解析确认入库：{saved}/{total} 题")
        except _Stopped:
            raise
        except Exception as exc:
            self.bus.log("WARN", "review", f"共享课解析未完成：{exc}")

    def _background(self, cfg: dict, start_from_review: bool = False, shared_page=None) -> None:
        final_state = "IDLE"
        try:
            if shared_page is not None:
                self._background_shared(cfg, shared_page)
                return
            quiz_cfg = cfg.get("quiz", {})
            auto_submit = bool(quiz_cfg.get("auto_submit", True))
            auto_harvest = bool(quiz_cfg.get("auto_harvest_review", True))
            target = float(quiz_cfg.get("mastery_target_pct", 85))
            max_attempts = max(1, int(quiz_cfg.get("max_retries_per_node", 3)))
            harvester = self.state.review_harvester
            can_retry = auto_submit and harvester is not None and max_attempts > 1
            total_rounds = max_attempts if can_retry else 1
            best: float | None = None

            page = self.browser.run_in_thread(self.browser.get_active_page)
            if page is None:
                raise RuntimeError(_OPEN_QUIZ)

            if start_from_review:
                from app.review_harvester import page_tabs

                self._checkpoint()
                tabs = self.browser.run_in_thread(page_tabs, page)
                self.bus.log("INFO", "quiz", "当前处于解析/掌握度页，自动点击「重新答题」开始刷题")
                if not self.browser.run_in_thread(harvester.click_retry_button, page):
                    raise RuntimeError("当前解析页未找到「重新答题」按钮")
                page = self._enter_quiz_from_review(page, tabs)

            for attempt in range(1, total_rounds + 1):
                self._checkpoint()
                self.state.update_quiz({
                    "attempt_no": attempt - 1 if total_rounds > 1 else 0,
                    "max_attempts": total_rounds if total_rounds > 1 else 0,
                })
                existing_tabs = None
                if harvester is not None:
                    from app.review_harvester import page_tabs

                    existing_tabs = self.browser.run_in_thread(page_tabs, page)

                res = self._run(cfg, "single", parent_owned=True, clear_worker=False)
                self._checkpoint()
                if not res.get("submitted") or self.state.is_stop_requested():
                    break
                self.state.update_quiz({"attempt_no": attempt if total_rounds > 1 else 0})
                if harvester is None:
                    break

                from app.review_harvester import POINT, PREVIEW, QUESTIONS, on_route, page_tabs

                try:
                    review_page = self._await_route(
                        page, existing_tabs or set(), (POINT, PREVIEW),
                        "已交卷，未找到掌握度或解析页", expected_url=res.get("final_url", ""),
                    )
                    tabs_before_harvest = self.browser.run_in_thread(page_tabs, review_page)
                    if auto_harvest:
                        score = harvester.harvest_current_review(
                            cfg.get("course_key", ""), "", page=review_page,
                        )
                        review_page = self._await_route(
                            review_page, tabs_before_harvest, (PREVIEW,),
                            "解析页已离开", expected_url=score.get("review_url", ""),
                        )
                    else:
                        def _read_only_score():
                            if on_route(review_page.url, POINT):
                                return harvester.wait_point_score(review_page)
                            qs = review_page.locator(QUESTIONS)
                            qs.first.wait_for(state="attached", timeout=10000)
                            ok_n = sum(
                                "回答正确" in item.locator(".question-result").first.inner_text(timeout=3000)
                                for item in qs.all() if item.locator(".question-result").count()
                            )
                            return {"mastery_pct": None, "total_questions": qs.count(), "correct_count": ok_n}

                        score = self.browser.run_in_thread(_read_only_score)

                    total = score.get("total_questions")
                    correct = score.get("correct_count")
                    pct = score.get("mastery_pct")
                    if pct is None and total and correct is not None:
                        pct = 100.0 * correct / total
                    if res.get("attempt_id") is not None:
                        self.db.update_quiz_attempt(
                            res["attempt_id"],
                            score_pct=pct,
                            correct_count=correct,
                            harvested_count=score.get("harvested_count", 0),
                            status="harvested" if auto_harvest else "submitted",
                            finished=True,
                        )
                    if pct is not None:
                        best = pct if best is None else max(best, pct)
                        self.state.update_quiz({"mastery_pct": best})
                except _Stopped:
                    raise
                except Exception as exc:
                    self.bus.log("WARN", "review", f"单卷交卷后解析/读取掌握度未完成：{exc}")
                    break

                if not can_retry:
                    break
                done = (best >= target) if best is not None else bool(total and correct == total)
                if done:
                    pct_text = f"掌握度 {best:g}% >= 目标 {target:g}%" if best is not None else "本轮全部答对"
                    self.bus.log("SUCCESS", "quiz", f"当前知识点已达标（{pct_text}），结束补刷")
                    break
                if attempt < total_rounds:
                    self._checkpoint()
                    pct_text = f"{best:g}%" if best is not None else "未知"
                    self.bus.log(
                        "INFO", "quiz",
                        f"当前掌握度 {pct_text} < 目标 {target:g}%，自动点击「重新答题」开始第 {attempt + 1}/{total_rounds} 轮补刷",
                    )
                    tabs_before_retry = self.browser.run_in_thread(page_tabs, review_page)
                    if not self.browser.run_in_thread(harvester.click_retry_button, review_page):
                        self.bus.log("WARN", "quiz", "解析页未找到「重新答题」按钮，停止自动补刷")
                        break
                    page = self._enter_quiz_from_review(review_page, tabs_before_retry)
                else:
                    pct_text = f"{best:g}%" if best is not None else "未知"
                    self.bus.log("INFO", "quiz", f"已达到 {total_rounds} 次补刷上限，当前最高掌握度 {pct_text}")
        except _Stopped:
            pass
        except QuizUnavailableError as exc:
            self.bus.log("WARN", "quiz", f"单卷任务已结束（{exc}）")
        except Exception as exc:
            if not self.state.is_stop_requested() and not is_page_closed_error(exc):
                final_state = "ERROR"
                if self.state.snapshot()["engine_state"] != "ERROR":
                    self.bus.log("ERROR", "quiz", f"单卷任务失败：{exc}")
        finally:
            with self._lock:
                self._worker = None
                if final_state == "ERROR" or self.state.snapshot()["engine_state"] == "ERROR":
                    self.state.set_engine_state("ERROR")
                else:
                    self.state.set_engine_state("IDLE")

    def run_current_quiz_blocking(
        self, cfg: dict, overrides: dict | None = None, mode: str = "single"
    ) -> dict:
        merged = self._merge_config(cfg, overrides)
        with self._lock:
            self._check_available(in_mastery=mode == "mastery")
            parent_owned = mode == "mastery" and self.state.snapshot()["engine_state"] == "RUNNING_MASTERY"
            self._running_state = "RUNNING_MASTERY" if mode == "mastery" else "RUNNING_QUIZ"
            if not parent_owned:
                self.state.reset_controls_for_start()
                self.state.set_engine_state(self._running_state)
            self._worker = current_thread()
        return self._run(merged, mode, parent_owned=parent_owned)

    @staticmethod
    def _merge_config(cfg: dict, overrides: dict | None) -> dict:
        patch = dict(overrides or {})
        flat_quiz = {
            key: patch.pop(key) for key in (
                "auto_submit", "use_unverified_bank", "mastery_target_pct",
                "max_retries_per_node", "auto_harvest_review",
            ) if key in patch
        }
        patch["quiz"] = {**patch.get("quiz", {}), **flat_quiz}
        return deep_merge(cfg, patch)

    def pause(self) -> None:
        with self._lock:
            if self._worker is not None and self.state.snapshot()["engine_state"] == self._running_state:
                self.state.request_pause()

    def resume(self) -> None:
        with self._lock:
            if self._worker is not None and self.state.snapshot()["engine_state"] in {"PAUSED", "WAITING_HUMAN"}:
                self.state.request_resume(self._running_state)

    def stop(self) -> None:
        with self._lock:
            if self._worker is not None:
                self.state.request_stop()

    def _checkpoint(self) -> None:
        if not self.state.wait_if_paused():
            raise _Stopped

    def _dom(self, page, action: str, **data) -> dict:
        try:
            return self.browser.run_in_thread(page.evaluate, _DOM, {"action": action, "data": data})
        except Error as exc:
            if is_page_closed_error(exc):
                raise _Stopped from exc
            if "execution context was destroyed" in str(exc).lower():
                return {}
            raise

    def _human(self, message: str) -> None:
        with self._lock:
            if self.state.is_stop_requested():
                raise _Stopped
            self.state.enter_waiting_human(message)
        self._checkpoint()

    def _wait(self, page, action, predicate, message: str, *, timeout: float = 8, **data) -> dict:
        deadline = monotonic() + timeout
        while True:
            before = monotonic()
            self._checkpoint()
            deadline += monotonic() - before
            result = self._dom(page, action, **data)
            if result.get("redline"):
                self._human(result["redline"])
                deadline = monotonic() + timeout
                continue
            if predicate(result):
                return result
            if monotonic() >= deadline:
                raise _WaitTimeout(message)
            sleep(0.05)

    def _fill_choices(self, page, index: int, q_type: str, answers: list[str]) -> None:
        """Click choice controls one by one via Playwright so Vue/Element-UI multi-select persists."""
        wanted = set(answers)
        is_multi = q_type == "multiple"

        def _native_click_choice(label: str) -> bool:
            locator_fn = getattr(page, "locator", None)
            if not callable(locator_fn):
                return False
            loc = locator_fn(f'[data-zhs-choice="{label}"]').first
            try:
                if not loc.count():
                    return False
                inner = loc.locator(".el-checkbox__inner").first
                if inner.count() and inner.is_visible():
                    try:
                        inner.click(timeout=2000)
                        return True
                    except Exception:
                        pass
                loc.click(timeout=3000)
                return True
            except Exception:
                return False

        corrected = False
        for attempt in range(3):
            self._checkpoint()
            message = f"无法读取第 {index} 题选项"
            try:
                plan = self._wait(page, "choice_plan", lambda r: r.get("ok"), message, index=index)
            except _WaitTimeout:
                if corrected:
                    raise
                corrected = True
                self._wait(page, "goto", lambda r: r.get("ok"), f"无法切换到第 {index} 题",
                           index=index, timeout=3)
                plan = self._wait(page, "choice_plan", lambda r: r.get("ok"), message, index=index)
            choices = plan.get("choices") or []
            known = {opt["label"] for opt in choices}
            if any(ans not in known for ans in wanted):
                raise RuntimeError(f"无法填写第 {index} 题")
            to_click = [
                opt["label"] for opt in choices
                if (opt["label"] in wanted and not opt["selected"])
                or (is_multi and opt["label"] not in wanted and opt["selected"])
            ]
            if not to_click:
                break
            for label in to_click:
                self._checkpoint()
                clicked = self.browser.run_in_thread(_native_click_choice, label)
                if not clicked:
                    self._wait(
                        page, "click_one", lambda r: r.get("ok"), f"无法点击第 {index} 题选项 {label}",
                        index=index, label=label,
                    )
                if is_multi:
                    sleep(0.25)
                elif attempt > 0:
                    sleep(0.1)
            if is_multi:
                sleep(0.25)

    def _fill_blanks(self, page, index: int, answers: list[str], *, strategy: int = 0) -> None:
        """Use exactly the visible fields selected by the question reader."""
        def _native_fill() -> bool:
            locator = getattr(page, "locator", None)
            if not callable(locator):
                return False
            for i, value in enumerate(answers):
                field = locator(f'[data-zhs-blank="{i}"]:visible')
                if field.count() != 1:
                    return False
                field.click(timeout=2000)
                # Replace in one input event. Clearing first can queue an empty autosave.
                if strategy:
                    field.select_text(timeout=2000)
                    field.press_sequentially(str(value), delay=45, timeout=4000 + 60 * len(str(value)))
                    # A real keyup also follows non-Latin text inserted via insertText.
                    field.press("End", timeout=2000)
                else:
                    field.fill(str(value), timeout=2000)
                if strategy >= 2:
                    heading = locator('[data-zhs-question] .questionTitle:visible, [data-zhs-question] .quest-type:visible')
                    if heading.count() == 1:
                        heading.click(timeout=2000)
                        continue
                field.press("Tab", timeout=2000)
            return True

        if callable(getattr(page, "locator", None)):
            self._wait(page, "blank_plan", lambda r: r.get("ok"),
                       f"第 {index} 题填空控件尚未就绪", index=index, count=len(answers))
            if self.browser.run_in_thread(_native_fill):
                return
        self._wait(page, "fill", lambda r: r.get("ok"), f"无法填写第 {index} 题",
                   index=index, answers=answers)

    def _write_blank(self, page, index: int, answers: list[str], *, strategy: int = 0,
                     interactive: bool = False) -> None:
        stable_since = None

        def stable(r):
            nonlocal stable_since
            if not r.get("ok"):
                stable_since = None
                return False
            now = monotonic()
            if stable_since is None:
                stable_since = now
            # Some pages mark the card only when leaving the question.
            return now - stable_since >= (0.45 if r.get("unanswered") is False else 1.5)

        for attempt in range(2):
            self._fill_blanks(page, index, answers, strategy=strategy + attempt)
            stable_since = None
            try:
                self._wait(page, "verify", stable, f"第 {index} 题填空内容未保留",
                           timeout=3, index=index, answers=answers)
                return
            except _WaitTimeout as exc:
                if attempt:
                    if interactive:
                        self.state.update_quiz({"current_index": index, "last_answer_preview": "、".join(answers)[:120]})
                        self._human(f"第 {index} 题输入内容被页面清空。请在本卷手动填写，确认答题卡已更新后继续。")
                        return
                    raise RuntimeError(f"第 {index} 题填空内容未保留，已停止交卷，请手动检查。") from exc
                self.bus.log("WARN", "quiz", f"第 {index} 题输入框内容未保留，重新填写")

    def _check_sheet(self, page, total: int, blanks: dict, *, repair: bool, interactive: bool = False) -> None:
        """Recheck after navigation. Never overwrite answers after manual review."""
        def settled(r):
            nonlocal previous, since
            if r.get("submitted") or _is_submission_url(r.get("url", "")):
                return True
            if not r.get("card_complete") or not isinstance(r.get("unanswered"), list):
                previous = None
                return False
            if previous != r["unanswered"]:
                previous, since = r["unanswered"], monotonic()
            return monotonic() - since >= (1.2 if previous else 0.25)

        flushed_current = False
        attempt = 0
        while True:
            previous, since = None, 0.0
            status = self._wait(page, "status", settled, "无法核实完整答题卡，已停止交卷",
                                total=total, timeout=5)
            missing = status.get("unanswered", [])
            if not missing or status.get("submitted") or _is_submission_url(status.get("url", "")):
                return
            cur_idx = status.get("current_index") or 0
            if not flushed_current and total > 1 and cur_idx in missing:
                flushed_current = True
                other = cur_idx - 1 if cur_idx > 1 else cur_idx + 1
                self.bus.log("INFO", "quiz", f"第 {cur_idx} 题答题卡尚未刷新，切换至第 {other} 题以同步状态")
                self._wait(page, "goto", lambda r: r.get("ok"), f"无法切换到第 {other} 题", index=other)
                self._wait(page, "read", lambda r: r.get("q_type"), f"未加载第 {other} 题", index=other)
                continue
            if total == 1 and missing == [1]:
                dom_check = self._dom(page, "dom_answered", index=1)
                if dom_check.get("answered"):
                    self.bus.log("INFO", "quiz", "单题试卷无法切题刷新答题卡，已确认第 1 题题面已作答，尝试直接提交")
                    return
            targets = [n for n in missing if n in blanks]
            if not repair or not targets or attempt == 2:
                numbers = "、".join(map(str, missing))
                if interactive and targets:
                    first = targets[0]
                    self._wait(page, "goto", lambda r: r.get("ok"), f"无法返回第 {first} 题", index=first)
                    self._wait(page, "read", lambda r: r.get("q_type") == "fill_blank",
                               f"第 {first} 题尚未加载", index=first)
                    self.state.update_quiz({"current_index": first, "last_question_preview": blanks[first][0][:120],
                                            "last_answer_preview": "、".join(blanks[first][1])[:120]})
                    self._human(f"第 {numbers} 题仍未保存，已暂停在本卷。请手动补填，点网页下一题或上一题，"
                                "确认答题卡标为已答，再点「我已处理，继续」。无需重开试卷。")
                    repair = False
                    continue
                raise RuntimeError(f"答题卡第 {numbers} 题仍未作答，已停止交卷，请在 Chrome / 浏览器中检查并手动补填。")
            for index in targets:
                stem, answers = blanks[index]
                self.bus.log("WARN", "quiz", f"答题卡第 {index} 题未保存，同卷补填 {attempt + 1}/2（不新增补刷轮次）")
                self._wait(page, "goto", lambda r: r.get("ok"), f"无法返回第 {index} 题", index=index)
                item = self._wait(page, "read", lambda r: r.get("q_type") == "fill_blank"
                                  and r.get("stem") == stem and r.get("blank_count") == len(answers),
                                  f"第 {index} 题内容已变更，停止补填", index=index, timeout=3)
                if item.get("unanswered") is False:
                    continue
                self._write_blank(page, index, answers, strategy=attempt + 1, interactive=interactive)
                if total > 1:
                    other = index + 1 if index < total else index - 1
                    self._wait(page, "goto", lambda r: r.get("ok"), f"无法切换到第 {other} 题", index=other)
                    self._wait(page, "read", lambda r: r.get("q_type"), f"未加载第 {other} 题", index=other)
            attempt += 1

    def _submit(self, page, original_url: str) -> str:
        kind = classify_url(original_url)
        shared = kind in {"shared_quiz", "fusion_quiz"}

        def submitted(status: dict) -> bool:
            url = status.get("url", "")
            if shared:
                return classify_url(url) == ("fusion_result" if kind == "fusion_quiz" else "shared_result")
            return bool(status.get("submitted") or _is_submission_url(url))

        def finished(status: dict) -> bool:
            return submitted(status) or (
                not shared and bool(status.get("url")) and status["url"] != original_url
                and status.get("onQuiz") is False
            )

        status = self._wait(page, "status", lambda result: "onQuiz" in result, "无法读取答题页状态")
        if submitted(status):
            return status["url"]
        if not status["onQuiz"]:
            raise RuntimeError("答题页已离开，请返回试卷后重试")
        self._wait(page, "submit", lambda r: r.get("ok"), "未找到「提交作业」按钮")
        confirm_clicks = 0
        last_confirm_at = -999.0
        latest_status = status

        def check_submission(status: dict) -> bool:
            nonlocal confirm_clicks, last_confirm_at, latest_status
            if status.get("url"):
                latest_status = status
            if finished(status):
                return True
            if status.get("incomplete"):
                raise RuntimeError("网页提示仍有题目未完成，已停止确认交卷，请检查答题卡。")
            if status.get("onQuiz") and confirm_clicks < 3 and monotonic() - last_confirm_at >= 1.5:
                confirm = self._dom(page, "confirm")
                if confirm.get("incomplete"):
                    raise RuntimeError("网页提示有未作答题目，已停止确认交卷。")
                if confirm.get("ok"):
                    confirm_clicks += 1
                    last_confirm_at = monotonic()
            return False

        message = "30 秒内未收到交卷成功提示或页面跳转"
        try:
            return self._wait(page, "status", check_submission, message, timeout=30)["url"]
        except _WaitTimeout as exc:
            url = urlsplit(latest_status.get("url") or original_url)
            path = url.path[-160:] or url.netloc or "未知"
            notice = latest_status.get("notice") or "无可见提示"
            diag = f"{path}，提示：{notice}"
            raise QuizSubmitTimeoutError(f"{message}（当前状态：{diag}）") from exc

    def _run(self, cfg: dict, mode: str, *, parent_owned: bool, clear_worker: bool = True, page=None) -> dict:
        result = {
            "attempt_id": None, "total_questions": 0, "bank_hits": 0, "ai_solved": 0,
            "submitted": False, "final_url": "",
        }
        final_status = "stopped"
        try:
            self._checkpoint()
            if page is None:
                page = self.browser.run_in_thread(self.browser.get_active_page)
            if page is None:
                raise RuntimeError(_OPEN_QUIZ)
            unavailable_since: float | None = None

            def _meta_ready(r: dict) -> bool:
                nonlocal unavailable_since
                if r.get("total"):
                    unavailable_since = None
                    return True
                if r.get("unavailable_popup"):
                    return True
                if r.get("unavailable") and not r.get("loading"):
                    now = monotonic()
                    if unavailable_since is None:
                        unavailable_since = now
                        return False
                    return now - unavailable_since >= UNAVAILABLE_SETTLE_SEC
                unavailable_since = None
                return False

            meta = self._wait(page, "meta", _meta_ready, "未能读取答题卡题号", timeout=15)
            if meta.get("unavailable"):
                self.bus.log("WARN", "quiz", f"当前知识点暂无可用题目（{meta['unavailable']}）")
                raise QuizUnavailableError(meta["unavailable"])
            total = result["total_questions"] = meta["total"]
            result["final_url"] = meta["url"]
            node_name = meta["node_name"]
            course_key = cfg.get("course_key") or self.state.snapshot()["course"].get("course_key", "")
            result["attempt_id"] = self.db.create_quiz_attempt(
                course_key=course_key, node_name=node_name, quiz_url=meta["url"],
                mode=mode, total_questions=total,
            )
            self.state.update_quiz({
                "mode": mode, "node_name": node_name, "current_index": 0, "total_questions": total,
                "bank_hits": 0, "ai_solved": 0, "last_question_preview": "",
                "last_answer_preview": "", "last_source": "",
            })
            blanks = {}
            interactive = mode == "mastery" or not clear_worker
            for index in range(1, total + 1):
                self._wait(page, "goto", lambda r: r.get("ok"), f"无法切换到第 {index} 题", index=index)
                item = self._wait(page, "read", lambda r: r.get("q_type"), f"未加载第 {index} 题", index=index)

                def _is_supported(q_item: dict) -> bool:
                    return (
                        q_item.get("q_type") == "fill_blank" and q_item.get("blank_count", 0) > 0
                        or q_item.get("q_type") in {"single", "multiple", "judge"} and bool(q_item.get("options"))
                    )

                if not _is_supported(item) and item.get("q_type") != "unknown":
                    # Wait briefly for Vue to finish mounting options/inputs after title updates
                    render_deadline = monotonic() + 2.5
                    while monotonic() < render_deadline and not _is_supported(item):
                        self._checkpoint()
                        sleep(0.1)
                        refreshed = self._dom(page, "read", index=index)
                        if refreshed.get("q_type"):
                            item = refreshed

                question = {
                    **{key: item[key] for key in ("q_type", "stem", "options", "blank_count")},
                    "node_name": node_name,
                    "course_key": course_key,
                }
                self.state.update_quiz({
                    "current_index": index, "last_question_preview": item["stem"][:120],
                    "last_answer_preview": "", "last_source": "",
                })
                supported = _is_supported(item)
                if not supported:
                    message = f"第 {index} 题无法自动识别，请在 Chrome / 浏览器中手动作答后继续。"
                    self.bus.log("WARN", "quiz", message)
                    while item["unanswered"] is not False:
                        self._human(message)
                        item = self._wait(
                            page, "card", lambda r: "unanswered" in r,
                            f"请返回第 {index} 题后继续", index=index,
                        )
                        if item["unanswered"] is None:
                            break
                    continue

                self._checkpoint()
                if item.get("has_images"):
                    solved = self.solver.solve(
                        question, cfg, use_bank=True,
                        capture_images=lambda: self.browser.run_in_thread(capture_question_images, page, item, self.bus),
                    )
                else:
                    solved = self.solver.solve(question, cfg, use_bank=True)
                if question["q_type"] == "fill_blank":
                    blanks[index] = (question["stem"], list(solved["answers"]))
                    self._write_blank(page, index, solved["answers"], interactive=interactive)
                else:
                    self._fill_choices(page, index, question["q_type"], solved["answers"])
                    self._wait(
                        page, "verify", lambda r: r.get("ok"), f"第 {index} 题的答案未能通过页面校验",
                        index=index, answers=solved["answers"],
                    )
                source = solved["source"]
                if source == "bank":
                    result["bank_hits"] += 1
                else:
                    result["ai_solved"] += 1
                    self.db.upsert_question(
                        q_type=question["q_type"], stem=question["stem"], options=question["options"],
                        answers=solved["answers"], answer_texts=solved["answer_texts"],
                        explanation=solved["reasoning"], source=source, verified=False,
                        course_key=course_key, node_name=node_name,
                    )
                self.state.update_quiz({
                    "bank_hits": result["bank_hits"], "ai_solved": result["ai_solved"],
                    "last_answer_preview": "、".join(solved["answers"])[:120], "last_source": source,
                })

            self._check_sheet(page, total, blanks, repair=True, interactive=interactive)
            if not cfg.get("quiz", {}).get("auto_submit", True):
                try:
                    self._human(_REVIEW)
                except _Stopped:
                    # A user may have submitted manually and pressed Stop to release the gate.
                    status = self._dom(page, "status")
                    if not status.get("submitted") and not _is_submission_url(status.get("url", "")):
                        raise
                    result["final_url"] = status["url"]
                else:
                    self._check_sheet(page, total, blanks, repair=False)
                    result["final_url"] = self._submit(page, meta["url"])
            else:
                result["final_url"] = self._submit(page, meta["url"])
            result["submitted"] = True
            final_status = "submitted"
            return result
        except _Stopped:
            return result
        except QuizUnavailableError:
            final_status = "unavailable"
            raise
        except Exception as exc:
            if self.state.is_stop_requested():
                return result
            if parent_owned and isinstance(exc, (SolverTransientError, QuizSubmitTimeoutError, QuizWaitTimeoutError)):
                final_status = "timeout"
                self.bus.log("WARN", "quiz", f"单卷任务瞬态异常：{exc}")
            else:
                final_status = "error"
                self.bus.log("ERROR", "quiz", f"单卷任务失败：{exc}")
            raise
        finally:
            try:
                if result["attempt_id"] is not None:
                    self.db.update_quiz_attempt(
                        result["attempt_id"], total_questions=result["total_questions"],
                        bank_hits=result["bank_hits"], ai_solved=result["ai_solved"],
                        status=final_status, finished=True,
                    )
            except Exception as exc:
                final_status = "error"
                self.bus.log("ERROR", "quiz", f"无法保存单卷结果：{exc}")
                raise
            finally:
                with self._lock:
                    if clear_worker:
                        self._worker = None
                    if final_status == "error":
                        self.state.set_engine_state("ERROR")
                    elif not parent_owned or final_status == "stopped" or self.state.is_stop_requested():
                        self.state.set_engine_state("IDLE")
