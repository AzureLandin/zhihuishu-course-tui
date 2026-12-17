from __future__ import annotations

import re
from html.parser import HTMLParser
from time import monotonic
from unicodedata import normalize
from urllib.parse import parse_qs, urlsplit

from app.browser import is_page_closed_error
from app.vision import IMAGE_SOURCE_JS, image_src_token


POINT = "/point/"
PREVIEW = "/examPreview/"
HISTORY = "/masteryHistory/"
QUESTIONS = "div.exam-preview div.exam-item .question-item"
OPEN_REVIEW = "请先在 Chrome / 浏览器中打开智慧树考后掌握度页 (/point/) 或解析页 (/examPreview/)"
PERCENT = r"(\d+(?:\.\d+)?)\s*%"
REVIEW_LINK = re.compile(r"^\s*查看作答记录与解析\s*[>›＞]?\s*$")
RETRY_LINK = re.compile(r"^\s*(?:去刷题|重新答题|重新刷题|继续提升|再测一次|去提升)\s*[>›＞→➜]?\s*$")
ANSWER_PREFIX = re.compile(r"^\s*参考答案\s*[:：]\s*")
JUDGMENTS = {"对": True, "正确": True, "错": False, "错误": False}


def on_route(url: str, *routes: str) -> bool:
    return any(route in urlsplit(url).path for route in routes)


def page_tabs(page) -> set:
    return set(page.context.pages)


def transition_page(browser, origin, existing_tabs: set, routes: tuple, expected_url="", *,
                    previous_url=None, match_url=None):
    """Find a same-tab navigation or a popup without selecting an old tab."""
    browser.detect_active_page()
    active = browser.get_active_page()
    candidates = [origin, active, *reversed(origin.context.pages)]
    matching = [page for page in candidates if page is not None and not page.is_closed()
                and (page is origin or page not in existing_tabs)
                and (match_url(page.url) if match_url else on_route(page.url, *routes))
                and (page is not origin or page.url != previous_url)]
    return next((page for page in matching if page.url == expected_url),
                matching[0] if matching else None)


def visible_text(page, pattern: re.Pattern):
    return next((item for item in page.get_by_text(pattern).all() if item.is_visible()), None)


def _text(root, selector: str) -> str:
    item = root.locator(selector).first
    return item.inner_text(timeout=3000).strip() if item.count() else ""


class _QuizText(HTMLParser):
    """Apply the same text and sub/sup markers as the Stage 2 DOM reader."""

    def __init__(self):
        super().__init__()
        self.parts: list[str] = []
        self.scripts: list[str] = []

    def handle_starttag(self, tag, attrs):
        if tag in {"sub", "sup"}:
            if not self.scripts:
                self.parts.append("_{" if tag == "sub" else "^{")
            self.scripts.append(tag)
        elif tag == "br" and not self.scripts:
            self.parts.append("\n")

    def handle_endtag(self, tag):
        if self.scripts and tag == self.scripts[-1]:
            self.scripts.pop()
            if not self.scripts:
                self.parts.append("}")
        elif tag in {"p", "div"} and not self.scripts:
            self.parts.append("\n")

    def handle_data(self, data):
        self.parts.append(data)


def _formatted(item) -> str:
    if not item.count():
        return ""
    parser = _QuizText()
    parser.feed(item.inner_html(timeout=3000))
    parser.close()
    return re.sub(r"[\s\ufeff]+", " ", "".join(parser.parts)).strip()


def _formatted_with_image(item, image_region=None) -> str:
    text = _formatted(item)
    if text:
        return text
    region = item if image_region is None else image_region
    try:
        if region.count():
            src = region.evaluate(IMAGE_SOURCE_JS, timeout=1500)
            if isinstance(src, str) and src:
                return f"[图片:{image_src_token(src)}]"
    except Exception:
        # An unreadable image must not prevent harvesting other questions.
        pass
    return ""


def _options(question, q_type: str, *, checked_only: bool = False) -> list[dict]:
    if q_type == "multiple":
        rows = question.locator(".el-checkbox-group > label.el-checkbox .el-checkbox__label")
    else:
        rows = question.locator(".el-radio-group > label.el-radio .el-radio__label")
    options = []
    for index, row in enumerate(rows.all()):
        if checked_only:
            label = row.locator("xpath=ancestor::label[1]")
            checked = label.locator("input:checked").count()
            if not checked and "is-checked" not in (label.get_attribute("class", timeout=1500) or "").split():
                continue
        content = row.locator(".preStyle").first
        if content.count():
            prefix = normalize("NFKC", _text(row, "span"))
            letter = re.fullmatch(r"([A-Z])\s*[.、)]?", prefix)
            text = _formatted_with_image(content, row)
        else:
            letter = None
            text = _formatted_with_image(row)
        if text:
            options.append({"label": letter[1] if letter else chr(65 + index), "text": text})
    return options


def _fill_answers(question, answer, raw: str, is_correct: bool) -> list[str]:
    slots = question.locator(".answer-item")
    count = slots.count()
    if count == 1 and raw:
        return [raw]
    if count > 1:
        spans = [ANSWER_PREFIX.sub("", span.inner_text(timeout=3000)).strip()
                 for span in answer.locator("span").all()]
        candidates = [spans, re.split(r"\s*[\r\n;；,，、]+\s*", raw), re.split(r"\s+", raw)]
        for parts in candidates:
            if len(parts) == count and all(parts):
                return parts
    if count and is_correct:
        values = [_text(slot, ".answer-text") for slot in slots.all()]
        if len(values) == count and all(values):
            return values
    return []


def _choice_answers(q_type: str, raw: str, options: list[dict]) -> tuple[list[str], list[str]]:
    raw = normalize("NFKC", raw)
    by_label = {option["label"]: option["text"] for option in options}
    if q_type == "judge" and raw in JUDGMENTS:
        meaning = JUDGMENTS[raw]
        labels = [label for label, text in by_label.items() if JUDGMENTS.get(text) is meaning]
    elif re.fullmatch(r"[A-Z][A-Z\s,、;]*", raw):
        labels = list(dict.fromkeys(re.findall(r"[A-Z]", raw)))
    else:
        return [], []
    if not labels or (q_type != "multiple" and len(labels) != 1):
        return [], []
    if any(label not in by_label for label in labels):
        return [], []
    return labels, [by_label[label] for label in labels]


def _read_question(question) -> tuple[bool, dict]:
    type_text = _text(question, ".quest-type")
    q_type = next((kind for name, kind in (("单选", "single"), ("多选", "multiple"),
                                          ("判断", "judge"), ("填空", "fill_blank"))
                   if name in type_text), "unknown")
    stem = _formatted_with_image(question.locator(".quest-title .option-name").first)
    is_correct = "回答正确" in _text(question, ".question-result")
    answer = question.locator(".analysis > p.answer-title").first
    raw = ANSWER_PREFIX.sub("", answer.inner_text(timeout=3000)).strip() if answer.count() else ""
    explanation = _text(question, ".analysis .jie-xi .html-v-analysis")
    options, answers, answer_texts = [], [], []
    if q_type == "fill_blank":
        answers = answer_texts = _fill_answers(question, answer, raw, is_correct)
    elif q_type in {"single", "multiple", "judge"}:
        options = _options(question, q_type)
        answers, answer_texts = _choice_answers(q_type, raw, options)
    return is_correct, {
        "q_type": q_type, "stem": stem, "options": options, "answers": answers,
        "answer_texts": answer_texts, "explanation": "" if explanation == "无" else explanation,
    }


class ReviewHarvester:
    def __init__(self, browser_manager, db, bus, state) -> None:
        self.browser = browser_manager
        self.db = db
        self.bus = bus
        self.state = state

    def harvest_current_review(self, course_key: str = "", node_name: str = "", *, page=None) -> dict:
        return self.browser.run_in_thread(self._harvest, course_key, node_name, page)

    @staticmethod
    def read_point_score(page) -> dict:
        body = _text(page, "body")
        pct = re.search(PERCENT, body)
        total = re.search(r"总题数\s*[:：]?\s*(\d+)", body)
        correct = re.search(r"已答对\s*[:：]?\s*(\d+)", body)
        return {"mastery_pct": float(pct[1]) if pct else None,
                "total_questions": int(total[1]) if total else None,
                "correct_count": int(correct[1]) if correct else None}

    @classmethod
    def wait_point_score(cls, page, *, timeout: float = 6.0, settle_sec: float = 0.6) -> dict:
        """Wait for /point/ async score API and counter animation to finish loading."""
        score = cls.read_point_score(page)
        wait_fn = getattr(page, "wait_for_timeout", None)
        if not callable(wait_fn):
            return score
        deadline = monotonic() + timeout
        stable_since = None
        last_pct = score.get("mastery_pct")
        while monotonic() < deadline:
            total_q = score.get("total_questions")
            pct = score.get("mastery_pct")
            loaded = (total_q is not None and total_q > 0) or (pct is not None and pct > 0)
            if loaded:
                if pct == last_pct:
                    if stable_since is None:
                        stable_since = monotonic()
                    elif monotonic() - stable_since >= settle_sec:
                        return score
                else:
                    last_pct = pct
                    stable_since = monotonic()
            wait_fn(150)
            score = cls.read_point_score(page)
        return score

    @staticmethod
    def click_retry_button(page) -> bool:
        if on_route(page.url, PREVIEW):
            button = page.locator("div.exam-preview .header .right .submit").first
            if not button.count() or not button.is_visible():
                button = visible_text(page, RETRY_LINK)
                if button is None:
                    return False
        elif on_route(page.url, POINT, HISTORY):
            button = visible_text(page, RETRY_LINK)
            if button is None:
                return False
        else:
            return False
        button.click(timeout=3000)
        return True

    @staticmethod
    def click_close_preview(page) -> bool:
        if not on_route(page.url, PREVIEW):
            return False
        for button in page.locator("div.exam-preview .header .right .close-btn").all():
            if button.is_visible():
                button.click(timeout=3000)
                return True
        return False

    def _harvest(self, course_key, node_name, page) -> dict:
        if page is None:
            self.browser.detect_active_page()
            page = self.browser.get_active_page()
            if page is not None and not on_route(page.url, POINT, PREVIEW):
                pages = getattr(getattr(page, "context", None), "pages", None) or []
                review_tab = next(
                    (tab for tab in reversed(pages) if not tab.is_closed() and on_route(tab.url, POINT, PREVIEW)),
                    None,
                )
                if review_tab is not None:
                    page = review_tab
        if page is None or not on_route(page.url, POINT, PREVIEW):
            raise RuntimeError(OPEN_REVIEW)

        score = {}
        if on_route(page.url, POINT):
            deadline = monotonic() + 10
            while (link := visible_text(page, REVIEW_LINK)) is None:
                if monotonic() >= deadline:
                    raise RuntimeError("掌握度页未找到「查看作答记录与解析」入口")
                page.wait_for_timeout(100)
            score = self.wait_point_score(page)
            existing_tabs = page_tabs(page)
            link.click(timeout=3000)
            origin = page
            deadline = monotonic() + 10
            while not (page := transition_page(self.browser, origin, existing_tabs, (PREVIEW,))):
                if monotonic() >= deadline:
                    raise RuntimeError("查看作答记录后未进入解析页 (/examPreview/)")
                try:
                    live_page = next((tab for tab in origin.context.pages if not tab.is_closed()), None)
                    if live_page is None:
                        raise RuntimeError("Chrome / 浏览器页面已关闭")
                    live_page.wait_for_timeout(100)
                except Exception as exc:
                    if not is_page_closed_error(exc):
                        raise

        page.locator(QUESTIONS).first.wait_for(state="attached", timeout=10000)
        review_url = page.url
        node_name = (_text(page, "div.exam-preview .header .left .nodename")
                     or parse_qs(urlsplit(review_url).query).get("nodeName", [""])[0] or node_name)
        mastery_pct = score.get("mastery_pct")
        if mastery_pct is None:
            pct = re.search(PERCENT, _text(page, "div.exam-preview .header"))
            mastery_pct = float(pct[1]) if pct else None

        questions = page.locator(QUESTIONS).all()
        correct_count = harvested_count = 0
        for question in questions:
            is_correct, item = _read_question(question)
            correct_count += is_correct
            if item["stem"] and item["answers"]:
                self.db.upsert_question(**item, source="official_review", verified=True,
                                        course_key=course_key, node_name=node_name)
                harvested_count += 1
            elif not is_correct and item["stem"] and item["q_type"] in {"single", "multiple", "judge"}:
                try:
                    selected = _options(question, item["q_type"], checked_only=True)
                    if selected:
                        self.db.record_wrong_attempt(
                            q_type=item["q_type"], stem=item["stem"], options=item["options"],
                            wrong_answer_texts=[option["text"] for option in selected],
                            course_key=course_key, node_name=node_name,
                        )
                except Exception:
                    pass

        total_questions = score.get("total_questions")
        if not total_questions:
            total_questions = len(questions)
            if mastery_pct == 0.0 and correct_count > 0:
                mastery_pct = None
        elif score.get("correct_count") is not None:
            correct_count = score["correct_count"]
        self.state.update_quiz({"mastery_pct": mastery_pct, "node_name": node_name})
        self.bus.emit_status(self.state.snapshot())
        suffix = f"（掌握度 {mastery_pct:g}%）" if mastery_pct is not None else ""
        self.bus.log("SUCCESS", "review", f"已采集官方解析入库：{harvested_count}/{total_questions} 题{suffix}")
        return {"node_name": node_name, "mastery_pct": mastery_pct, "total_questions": total_questions,
                "correct_count": correct_count, "harvested_count": harvested_count, "review_url": review_url}
