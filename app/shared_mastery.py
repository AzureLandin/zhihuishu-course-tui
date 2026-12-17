from __future__ import annotations

import re
from time import monotonic

from app.review_harvester import PERCENT, _choice_answers, _fill_answers, _formatted_with_image, _text


_MODULE = ".mastery-content"
_CARD = ".chunk-list > li.item-box"
_TOOLTIP = '.mastery-box-custom-popover:not([aria-hidden="true"]):visible'
GREEN_MIN_MASTERY = 80
MASTERY_MENU = re.compile(r"^掌握度分析$")
OPEN_MENU = re.compile(r"^菜单$")
OPEN_REVIEW = re.compile(r"^查看作答记录与解析$")
RETRY = re.compile(r"^重新答题$")
_TYPES = {"单选题": "single", "多选题": "multiple", "判断题": "judge"}
_EXPLICIT_ANSWER = re.compile(r"^(?:参考|正确|标准)答案\s*[:：]\s*(.+)$")


def list_cards(page) -> list[dict]:
    return page.locator(_MODULE).evaluate_all(r"""modules => {
        const text = node => (node?.textContent || '').replace(/\s+/g, ' ').trim();
        return modules.flatMap(module => {
            const name = text(module.querySelector('.mastery-name'));
            if (!name) return [];
            return Array.from(module.querySelectorAll('.chunk-list > li.item-box')).flatMap((card, index) => {
                const title = text(card.querySelector('.item-box-name'));
                return title ? [{module: name, unit: '', title, index, exempt: card.classList.contains('blue')}] : [];
            });
        });
    }""")


def card_locator(page, leaf: dict):
    heading = page.locator(".mastery-name").and_(page.get_by_text(leaf["module"], exact=True))
    module = page.locator(_MODULE).filter(has=heading)
    title = page.locator(".item-box-name, .item-box-name_text").and_(page.get_by_text(leaf["title"], exact=True))
    card = module.locator(_CARD).filter(has=title)
    return card if card.count() == 1 else None


def card_tooltip(page, title: str):
    tooltips = page.locator(_TOOLTIP)
    exact = tooltips.filter(has=page.get_by_text(title, exact=True)).first
    if exact.count():
        return exact
    candidates = tooltips.filter(has_text="掌握度")
    return candidates.first if candidates.count() == 1 else exact


def card_mastery(tooltip, *, allow_unitless: bool = False) -> float | None:
    if tooltip.count():
        body = tooltip.inner_text(timeout=1500)
        match = re.search(r"掌握度\s*[:：]?\s*" + PERCENT, body)
        if match is None and allow_unitless:
            match = re.search(r"掌握度\s*[:：]?\s*(\d+(?:\.\d+)?)", body)
        if match:
            return float(match[1])
    return None


def wait_for_result(page, read, *, settle_sec: float = 0.6, allow_unitless: bool = False) -> dict:
    last = None
    since = 0.0

    def current():
        nonlocal last, since
        rate_text = _text(page, ".charts-rate")
        pct = re.search(PERCENT, rate_text)
        if pct is None and allow_unitless:
            label_rate = _text(page, ".charts-label-rate")
            pct = (
                re.search(PERCENT, label_rate)
                or re.search(r"(\d+(?:\.\d+)?)", rate_text)
                or re.search(r"(\d+(?:\.\d+)?)", label_rate)
            )
        count_text = _text(page, ".line1-count")
        total = re.search(r"总题数\s*[:：]?\s*(\d+)", count_text)
        correct = re.search(r"已答对\s*[:：]?\s*(\d+)", count_text)
        now = monotonic()
        if pct and total and correct:
            score = float(pct[1]), int(total[1]), int(correct[1])
            if score[1] > 0 and 0 <= score[2] <= score[1] and (score[0] or not score[2]):
                if score == last and now - since >= settle_sec:
                    return {"mastery_pct": score[0], "total_questions": score[1], "correct_count": score[2]}
                if score != last:
                    last, since = score, now
                return None
        last = None
        return None

    return read(current)


def harvest(
    page, db, course_key: str, title: str, expected_total: int, *, include_fill_blank: bool = False,
) -> int | None:
    questions = page.locator(".exam-preview .exam-item .question-item").all()
    if len(questions) != expected_total:
        return None
    saved = 0
    for question in questions:
        type_text = _text(question, ".quest-type")
        kind = _TYPES.get(type_text)
        if kind is None and include_fill_blank and "填空" in type_text:
            kind = "fill_blank"
        stem = _formatted_with_image(question.locator(".quest-title .option-name").first)
        if kind is None or not stem:
            continue
        answer_el = question.locator(".analysis .answer-title").first
        explicit = _EXPLICIT_ANSWER.match(_text(question, ".analysis .answer-title"))
        raw = explicit[1] if explicit else ""
        explanation = _text(question, ".analysis .html-v-analysis")
        explanation = "" if explanation == "无" else explanation
        is_correct = "回答正确" in _text(question, ".question-result")
        if kind == "fill_blank":
            answers = _fill_answers(question, answer_el, raw, is_correct)
            if not answers:
                continue
            db.upsert_question(q_type=kind, stem=stem, options=[], answers=answers,
                               answer_texts=answers, explanation=explanation,
                               source="official_review", verified=True, course_key=course_key, node_name=title)
            saved += 1
            continue
        options, selected = [], []
        for index, option in enumerate(question.locator("label.el-radio, label.el-checkbox").all()):
            label = chr(65 + index)
            options.append({"label": label, "text": _formatted_with_image(option.locator(".preStyle").first, option)})
            control = option.locator('input[type="radio"], input[type="checkbox"]').first
            checked = bool(control.count() and control.is_checked(timeout=1500))
            if not checked:
                cls = (option.get_attribute("class", timeout=1500) or "").split()
                checked = (
                    "is-checked" in cls
                    or option.get_attribute("aria-checked", timeout=1500) == "true"
                    or option.locator(".el-radio__input.is-checked, .el-checkbox__input.is-checked").count() > 0
                )
            if checked:
                selected.append(label)
        if not options or not all(option["text"] for option in options):
            continue
        if not raw and is_correct:
            raw = "".join(selected)
        answers, answer_texts = _choice_answers(kind, raw, options)
        if not answers:
            try:
                if selected and not is_correct:
                    db.record_wrong_attempt(
                        q_type=kind, stem=stem, options=options, course_key=course_key, node_name=title,
                        wrong_answer_texts=[option["text"] for option in options if option["label"] in selected],
                    )
            except Exception:
                pass
            continue
        db.upsert_question(q_type=kind, stem=stem, options=options, answers=answers,
                           answer_texts=answer_texts, explanation=explanation,
                           source="official_review", verified=True, course_key=course_key, node_name=title)
        saved += 1
    return saved
