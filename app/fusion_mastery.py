from __future__ import annotations

import json
import re
from urllib.parse import parse_qs, urlsplit

from app import shared_mastery
from app.browser import FUSION_HOST


_MODULE = ".mastery-content"
_CARD = ".chunk-list > li.item-box"
_FALLBACK_RAW = (
    'li, [class*="item-box"], [class*="card"], [class*="chunk"]'
)
_TOOLTIP_ACTIVE = '.mastery-box-custom-popover[aria-hidden="false"]:visible'
_TOOLTIP_VISIBLE = '.mastery-box-custom-popover:not([aria-hidden="true"]):visible'
_EMPTY_TOOLTIP = '.mastery-box-custom-popover[data-zhs-no-match="1"]'
GREEN_MIN_MASTERY = shared_mastery.GREEN_MIN_MASTERY
MASTERY_SIDEBAR = re.compile(r"^\s*掌握度\s*$")
IMPROVE = re.compile(r"^\s*(?:提升掌握度|去提升)\s*[>›＞→➜]?\s*$")
OPEN_REVIEW = shared_mastery.OPEN_REVIEW
RETRY = shared_mastery.RETRY

_CARD_HELPERS_JS = r"""
const norm = s => (s || '').replace(/\s+/g, ' ').trim();
const titleOf = card => {
    const explicit = card.querySelector('.item-box-name, .item-box-name_text, [class*="name"], [class*="title"]');
    if (explicit) {
        const value = norm(explicit.textContent);
        if (value) return value;
    }
    const clone = card.cloneNode(true);
    clone.querySelectorAll('svg, [class*="badge"], [class*="tag"], .el-progress').forEach(el => el.remove());
    return norm(clone.textContent);
};
const isNonCard = el => (
    !!el.closest('.mastery-name, .mastery-status, .mastery-status-item, svg')
    || el.matches(
        'ul, ol, [class*="list"], [class*="grid"], [class*="wrap"], [class*="group"], '
        + '[class*="container"], [class*="cards"], [class*="title"], [class*="name"], '
        + '[class*="text"], [class*="icon"], [class*="badge"], [class*="tag"], [class*="status"]'
    )
);
const findCards = (mod, rawSel) => {
    const primary = Array.from(mod.querySelectorAll('.chunk-list > li.item-box'));
    if (primary.length) return {primary: true, cards: primary, rawAll: primary};
    const rawAll = Array.from(mod.querySelectorAll(rawSel));
    const candidates = rawAll.filter(el => !isNonCard(el) && titleOf(el));
    const leafCandidates = candidates.filter(el => {
        const innerCards = candidates.filter(other => other !== el && el.contains(other));
        return innerCards.length <= 1;
    });
    const cards = leafCandidates.filter(el => !leafCandidates.some(other => other !== el && other.contains(el)));
    return {primary: false, cards, rawAll};
};
"""


def course_id(url: str) -> str:
    parts = urlsplit(url)
    if parts.hostname != FUSION_HOST:
        return ""
    return parse_qs(parts.query).get("recruitAndCourseId", [""])[0]


def _norm(text: str) -> str:
    return re.sub(r"\s+", " ", text or "").strip()


def _ws_regex(text: str) -> re.Pattern:
    parts = [re.escape(seg) for seg in text.split()]
    body = r"\s+".join(parts) if parts else ""
    return re.compile(rf"^\s*{body}\s*$")


def list_cards(page) -> list[dict]:
    return page.locator(_MODULE).evaluate_all(
        f"""(modules, rawSel) => {{
            {_CARD_HELPERS_JS}
            return modules.flatMap(mod => {{
                const name = norm(mod.querySelector('.mastery-name')?.textContent);
                if (!name) return [];
                const {{cards}} = findCards(mod, rawSel);
                return cards.flatMap((card, index) => {{
                    const title = titleOf(card);
                    return title ? [{{
                        module: name,
                        unit: '',
                        title,
                        index,
                        exempt: card.classList.contains('blue'),
                    }}] : [];
                }});
            }});
        }}""",
        _FALLBACK_RAW,
    )


def card_locator(page, leaf: dict):
    target_mod = _norm(leaf["module"])
    target_title = _norm(leaf["title"])
    located = page.locator(_MODULE).evaluate_all(
        f"""(modules, arg) => {{
            {_CARD_HELPERS_JS}
            const modIndexes = [];
            modules.forEach((mod, i) => {{
                if (norm(mod.querySelector('.mastery-name')?.textContent) === arg.module) modIndexes.push(i);
            }});
            if (modIndexes.length !== 1) return null;
            const modIdx = modIndexes[0];
            const {{primary, cards, rawAll}} = findCards(modules[modIdx], arg.rawSel);
            const matches = cards.filter(card => titleOf(card) === arg.title);
            if (matches.length !== 1) return null;
            const idx = rawAll.indexOf(matches[0]);
            return idx >= 0 ? {{modIdx, primary, idx}} : null;
        }}""",
        {"module": target_mod, "title": target_title, "rawSel": _FALLBACK_RAW},
    )
    if located is None:
        return None
    module = page.locator(_MODULE).nth(located["modIdx"])
    selector = _CARD if located["primary"] else _FALLBACK_RAW
    return module.locator(selector).nth(located["idx"])


def card_tooltip(page, title: str, card=None):
    target = _norm(title)
    if card is not None and card.count():
        try:
            describedby = (card.get_attribute("aria-describedby") or "").strip()
        except Exception:
            describedby = ""
        if describedby:
            linked = page.locator(f"[id={json.dumps(describedby)}]:visible").first
            if linked.count() and linked.get_attribute("aria-hidden") != "true":
                return linked

    exact_pattern = _ws_regex(target)
    contains_pattern = re.compile(r"\s+".join(re.escape(part) for part in target.split())) if target.split() else exact_pattern
    for selector in (_TOOLTIP_ACTIVE, _TOOLTIP_VISIBLE):
        tooltips = page.locator(selector)
        if not tooltips.count():
            continue
        exact = tooltips.filter(has=page.get_by_text(exact_pattern)).first
        if exact.count():
            return exact
        matched = tooltips.filter(has_text=contains_pattern).first
        if matched.count():
            return matched
    return page.locator(_EMPTY_TOOLTIP)


def card_mastery(tooltip) -> float | None:
    return shared_mastery.card_mastery(tooltip, allow_unitless=True)


def improve_button(tooltip):
    btn = tooltip.locator("button.btn").filter(has_text=IMPROVE).first
    if btn.count():
        return btn
    return tooltip.locator("button, .btn").filter(has_text=IMPROVE).first


def wait_for_result(page, read, *, settle_sec: float = 0.6) -> dict:
    return shared_mastery.wait_for_result(page, read, settle_sec=settle_sec, allow_unitless=True)


def harvest(page, db, course_key: str, title: str, expected_total: int) -> int | None:
    return shared_mastery.harvest(page, db, course_key, title, expected_total, include_fill_blank=True)
