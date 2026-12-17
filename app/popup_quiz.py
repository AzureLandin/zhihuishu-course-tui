from __future__ import annotations

import hashlib
import json
import re
import unicodedata
from time import monotonic, sleep

from playwright.sync_api import Error as PlaywrightError

from app.browser_security import SHARED_CHALLENGE
from app.solver import _answers
from app.vision import IMAGE_SOURCE_JS, IMAGE_SRC_TOKEN_JS, capture_question_images


# Shared with the course probe. Keep this read-only so a normal playback probe
# never marks or clicks the page.
POPUP_QUIZ_FIND = r"""() => {
    const visible = el => {
        if (!el) return false;
        const {width, height} = el.getBoundingClientRect();
        if (width <= 0 || height <= 0) return false;
        for (let node = el; node; node = node.parentElement) {
            const style = getComputedStyle(node);
            if (node.hidden || node.inert || node.getAttribute('aria-hidden') === 'true'
                || style.display === 'none' || ['hidden', 'collapse'].includes(style.visibility)
                || Number(style.opacity) === 0) return false;
        }
        return true;
    };
    const text = el => (el.innerText || el.value || '').trim();
    const controls = 'button, input[type="submit"], input[type="button"], [role="button"], '
        + '.el-button, [class*="submit" i], [class*="btn" i]';
    const nativeControl = 'button, input[type="submit"], input[type="button"], .el-button';
    const buttons = dialog => {
        const list = [...dialog.querySelectorAll(controls)].filter(visible);
        return list.filter(el => {
            const parentNative = el.parentElement?.closest(nativeControl);
            if (parentNative && dialog.contains(parentNative)) return false;
            return !list.some(other => other !== el && el.contains(other)
                && text(other) === text(el) && other.matches(nativeControl));
        });
    };
    const disabled = el => el.matches(':disabled, [disabled], .is-disabled, .disabled, [aria-disabled="true"]');
    const submitNames = ['提交作答', '提交答案', '确认提交', '提交'];
    const submit = dialog => {
        const candidates = buttons(dialog);
        for (const name of submitNames) {
            const button = candidates.find(el => text(el) === name && !disabled(el));
            if (button) return button;
        }
        return null;
    };

    const selectors = '.el-dialog, [role="dialog"], .el-message-box, [class*="dialog" i], '
        + '[class*="modal" i], [class*="popup" i], [class*="practice" i], [class*="quiz" i], [class*="captcha" i]';
    const candidates = [...document.querySelectorAll(selectors)].filter(el => {
        const box = el.getBoundingClientRect();
        return box.width >= 200 && box.height >= 120 && box.bottom > 0 && box.right > 0
            && box.top < innerHeight && box.left < innerWidth && visible(el);
    });
    const challengeTitle = /^(?:验证码|(?:安全|人机)验证)(?:[:：]|$)/;
    const challengeAction = /拖动滑块|(?:请输入|请填写|获取|发送)验证码|请完成(?:安全|人机)?验证|请进行(?:安全|人机)验证/;
    const hasClose = el => [...el.querySelectorAll(
        '.el-dialog__headerbtn, .el-dialog__close, button, [role="button"], [tabindex], '
        + '[class*="close" i], [class*="guanbi" i], [aria-label*="close" i], [aria-label*="关闭"], '
        + '[title*="close" i], [title*="关闭"], span, div, i, svg, img'
    )].some(control => {
        if (!visible(control)) return false;
        if (control.matches(
            '.el-dialog__headerbtn, .el-dialog__close, [aria-label="Close" i], [aria-label="关闭"], '
            + '[title="关闭"], [title="Close" i], [class*="close" i], [class*="guanbi" i]'
        ) || /^[×✕✖╳Xx]$/.test(text(control))) return true;
        const box = control.getBoundingClientRect(), bounds = el.getBoundingClientRect();
        return box.width >= 8 && box.height >= 8 && box.width <= 72 && box.height <= 72
            && box.top >= bounds.top - 24 && box.top <= bounds.top + 110
            && box.right >= bounds.right - 140 && box.right <= bounds.right + 24
            && !text(control)
            && (control.matches('img, svg, i') || getComputedStyle(control).cursor === 'pointer');
    });
    let dialog = null, dialogHasClose = false, challenge = null;
    for (const el of candidates) {
        const content = text(el);
        if (content.split('\n').some(line => challengeTitle.test(line.trim()) || challengeAction.test(line))
                || el.matches('[class*="captcha" i]')) {
            challenge = 'captcha:可见验证提示';
        }
        const titled = /(?:AI\s*)?随堂(?:练习|测验|弹题|测试)/i.test(content);
        const hasType = /单选题|多选题|判断题|不定项/.test(content);
        const hasSubmit = buttons(el).some(button => [...submitNames, '已提交'].includes(text(button)));
        if (!titled && !hasSubmit) continue;
        const hasOptions = !!el.querySelector('.el-radio, .el-checkbox, input[type="radio"], input[type="checkbox"]')
            || /(?:^|\n)\s*A(?:[.．、:：)\s]|$)/m.test(content)
                && /(?:^|\n)\s*B(?:[.．、:：)\s]|$)/m.test(content)
            || ((!hasSubmit || !titled && !hasType) && [...el.querySelectorAll('*')].some(badge => {
                if (text(badge) !== 'A' || !visible(badge) || badge.parentElement.firstElementChild !== badge) {
                    return false;
                }
                const next = badge.parentElement.nextElementSibling;
                return visible(next) && next.firstElementChild && text(next.firstElementChild) === 'B';
            }));
        if ((titled && (hasOptions || hasSubmit)) || (hasSubmit && (hasType || hasOptions))) {
            const containsClose = hasClose(el);
            if (!dialog || (dialog.contains(el) && (!dialogHasClose || containsClose))) {
                dialog = el;
                dialogHasClose = containsClose;
            }
        }
    }
    if (!challenge && [...document.querySelectorAll('iframe[title], iframe[aria-label]')].some(frame => {
        const box = frame.getBoundingClientRect();
        return box.width >= 32 && box.height >= 24 && box.bottom > 0 && box.right > 0
            && box.top < innerHeight && box.left < innerWidth && visible(frame)
            && getComputedStyle(frame).pointerEvents !== 'none'
            && /验证码|拖动滑块|安全验证/.test(frame.title + ' ' + (frame.getAttribute('aria-label') || ''));
    })) challenge = 'captcha:可见验证框架';
    return {dialog, challenge, visible, text, buttons, disabled, submit};
}"""


_POPUP_DOM = r"""({action, index, label, exclude = []}) => {
    const find = (__FIND__)();
    const {visible, text, buttons, disabled, submit} = find;
    const dialogMarker = '[data-zhs-popup-dialog="1"]';
    const imageSource = (__IMAGE_SOURCE__);
    const imageToken = (__IMAGE_TOKEN__);
    const stopReason = () => {
        if (location.hostname === 'login.zhihuishu.com') return 'login_page';
        const reason = (__CHALLENGE__)() || find.challenge || window.__zhs?.redline();
        return reason?.startsWith('quiz:') ? null : (reason || null);
    };
    const reason = stopReason();
    if (reason) return {error: reason === 'login_page' ? '检测到登录失效' : '检测到验证码或安全验证'};
    if (action === 'guard') return {};

    const mark = (el, attr, value = '1') => el.setAttribute(attr, value);
    const clear = (root, attr) => root.querySelectorAll('[' + attr + ']').forEach(el => el.removeAttribute(attr));
    if (action === 'open') {
        clear(document, 'data-zhs-popup-dialog');
        if (find.dialog) mark(find.dialog, 'data-zhs-popup-dialog');
    }
    const dialog = document.querySelector(dialogMarker);
    if (!visible(dialog)) return {gone: true};

    const numbered = /^\s*(\d+)[.．、)）](?!\d)\s*(.*)$/s;
    const typePattern = /^\s*[\[【(（]?\s*(单选题?|多选题?|判断题?|不定项(?:选择)?题?)\s*[\]】)）]?\s*[:：]?\s*/;
    const prefix = /^\s*([A-H])[.．、:：)）]\s*/;
    const verdict = /^(对|错|正确|错误)$/;
    const standard = '.el-radio, .el-checkbox, label:has(input[type="radio"], input[type="checkbox"])';
    const selected = el => el.matches('.is-checked, .is-selected, .checked, .selected, .active, '
        + '[aria-checked="true"], [aria-selected="true"], [aria-pressed="true"], [data-selected="true"], '
        + '[data-state="checked"], [data-checked="true"]')
        || !!el.querySelector('input:checked, .is-checked, .is-selected, [aria-checked="true"], [aria-selected="true"]');
    const locked = el => disabled(el) || !!el.querySelector('input:disabled');
    const resolvePanelBounds = () => {
        const outer = dialog.getBoundingClientRect();
        if (outer.width < innerWidth * 0.9 && outer.height < innerHeight * 0.9) return outer;
        const submitBtn = buttons(dialog).find(el => /^(提交作答|提交答案|确认提交|提交|已提交)$/.test(text(el)));
        let best = null;
        for (const child of dialog.querySelectorAll('div, section, article, main')) {
            if (!visible(child)) continue;
            if (submitBtn && !child.contains(submitBtn)) continue;
            const box = child.getBoundingClientRect();
            if (box.width < 220 || box.height < 120) continue;
            if (box.width >= innerWidth * 0.92 && box.height >= innerHeight * 0.92) continue;
            if (box.width >= outer.width * 0.95 && box.height >= outer.height * 0.95) continue;
            if (!best || (box.width * box.height > best.width * best.height)) best = box;
        }
        return best || outer;
    };
    const panelBounds = resolvePanelBounds();
    const atTopRight = el => {
        const box = el.getBoundingClientRect();
        return box.width >= 8 && box.height >= 8 && box.width <= 72 && box.height <= 72
            && box.top >= panelBounds.top - 64 && box.top <= panelBounds.top + 110
            && box.right >= panelBounds.right - 140 && box.right <= panelBounds.right + 48;
    };
    const clickable = 'button, a, [role="button"], [onclick], [tabindex="0"]';
    const closeCandidates = () => {
        const searchRoots = [dialog];
        let parent = dialog.parentElement;
        for (let depth = 0; depth < 2 && parent && parent !== document.body && parent !== document.documentElement; depth++) {
            const pBox = parent.getBoundingClientRect();
            if (pBox.width <= Math.max(panelBounds.width + 160, innerWidth) && pBox.height <= Math.max(panelBounds.height + 160, innerHeight)) {
                searchRoots.push(parent);
            }
            parent = parent.parentElement;
        }
        const optionLike = el => !!el.closest(standard + ', [data-zhs-popup-opt]');
        const submitSet = new Set(buttons(dialog).filter(el => /^(提交作答|提交答案|确认提交|提交|已提交)$/.test(text(el))));
        const inSubmit = el => [...submitSet].some(btn => btn === el || btn.contains(el) || el.contains(btn));
        const collectFrom = (root, requireTopRightForStandard) => {
            const all = [...root.querySelectorAll('*')].filter(el => visible(el) && !optionLike(el) && !inSubmit(el));
            const standardClose = el => (
                el.matches('.el-dialog__headerbtn, .el-dialog__close, [aria-label="Close" i], [aria-label="关闭"], [title="关闭"], [title="Close" i]')
                && (!requireTopRightForStandard || atTopRight(el))
            ) || (el.matches('[class*="close" i], [class*="guanbi" i]') && atTopRight(el));
            const iconClose = el => atTopRight(el) && (
                (/^[×✕✖╳Xx]$/.test(text(el)) && el.matches('button, span, div, a, i, [role="button"]'))
                || (!text(el) && (
                    el.matches('img, svg, i')
                    || ((el.matches(clickable) || getComputedStyle(el).cursor === 'pointer')
                        && (!!el.querySelector('svg, i, img') || el.matches('button, a, div, span, [role="button"]')))
                    || (el.matches('button, a, [role="button"]'))
                ))
            );
            return {
                standardList: all.filter(standardClose),
                iconList: all.filter(iconClose),
            };
        };
        const result = [];
        const add = (el, root) => {
            let control = el;
            const clickableParent = el.closest(clickable);
            if (clickableParent && clickableParent !== root && root.contains(clickableParent) && atTopRight(clickableParent)) {
                control = clickableParent;
            } else if (el.matches('svg, path, i, img') && el.parentElement && el.parentElement !== root && root.contains(el.parentElement)) {
                const p = el.parentElement;
                if (atTopRight(p) && !text(p) && (p.matches(clickable) || getComputedStyle(p).cursor === 'pointer')) {
                    control = p;
                }
            }
            if (!result.some(prior => prior === control || prior.contains(control) || control.contains(prior))) {
                result.push(control);
            }
        };
        const cornerDist = el => {
            const box = el.getBoundingClientRect();
            return Math.abs(panelBounds.right - box.right) + Math.abs(box.top - panelBounds.top);
        };
        for (const [idx, root] of searchRoots.entries()) {
            const {standardList, iconList} = collectFrom(root, idx > 0);
            standardList.sort((a, b) => cornerDist(a) - cornerDist(b)).forEach(el => add(el, root));
            iconList.sort((a, b) => cornerDist(a) - cornerDist(b)).forEach(el => add(el, root));
        }
        buttons(dialog).filter(el => /^(关闭|继续学习|我知道了|完成)$/.test(text(el))).forEach(el => add(el, dialog));
        return result;
    };

    if (action === 'state') {
        const button = submit(dialog);
        const candidates = buttons(dialog);
        const done = candidates.some(el => /^(已提交|已完成|关闭|继续学习)$/.test(text(el)));
        const disabledSubmit = candidates.some(el => /^(提交作答|提交答案|确认提交|提交)$/.test(text(el)) && disabled(el));
        return {done, disabledSubmit, hasSubmit: !!button};
    }
    if (action === 'submit') {
        clear(dialog, 'data-zhs-popup-submit');
        const button = submit(dialog);
        if (button) mark(button, 'data-zhs-popup-submit');
        return {ready: !!button};
    }
    if (action === 'close') {
        clear(document, 'data-zhs-popup-close');
        const candidates = closeCandidates();
        for (const [i, el] of candidates.entries()) mark(el, 'data-zhs-popup-close', String(i));
        return {candidates: candidates.map((_, i) => i).filter(i => !exclude.includes(i))};
    }
    if (action === 'option') {
        const row = dialog.querySelector('[data-zhs-popup-q="' + index + '"][data-zhs-popup-opt="' + label + '"]');
        if (!visible(row)) return {missing: true};
        const attributes = [row, ...row.children].map(el => [
            el.getAttribute('class'), el.getAttribute('style'), el.getAttribute('aria-checked'),
            el.getAttribute('aria-selected'), el.getAttribute('aria-pressed'),
            el.getAttribute('data-state'), el.getAttribute('data-selected'), el.getAttribute('data-checked'),
        ]);
        return {selected: selected(row), locked: locked(row), attributes};
    }

    // Vision markers would otherwise alter SVG outerHTML and its image token on reparse.
    for (const attr of ['data-zhs-question', 'data-zhs-stem', 'data-zhs-opt-img',
        'data-zhs-popup-q', 'data-zhs-popup-opt', 'data-zhs-popup-badge']) {
        dialog.removeAttribute(attr);
        clear(dialog, attr);
    }
    const closers = closeCandidates();
    const isIgnored = el => !visible(el) || el.matches('script, style, template')
        || !!el.closest(standard + ', button, [role="button"], input')
        || closers.some(close => close.contains(el));
    const ignoredLine = /^(?:AI\s*)?随堂(?:练习|测验|弹题|测试)$|^以下所有内容均由\s*AI\s*生成[，,]?\s*请注意甄别[。！!]?$|^(?:提交作答|提交答案|确认提交|提交|已提交|已完成|关闭|继续学习|我知道了|×|✕|✖)$/i;
    const inTitle = el => {
        for (let node = el; node && node !== dialog; node = node.parentElement) {
            if (ignoredLine.test(text(node))) return true;
        }
        return false;
    };
    const candidates = [...dialog.querySelectorAll('*')].filter(visible);
    const standardRows = candidates.filter(el => el.matches(standard)
        && !el.parentElement.closest(standard));
    const standardSet = new Set(standardRows);
    const details = row => {
        const raw = text(row);
        const badge = row.firstElementChild;
        const badgeText = badge && text(badge);
        const inline = raw.match(prefix);
        const isolated = badgeText && /^[A-H]$/.test(badgeText);
        const label = inline?.[1] || (isolated ? badgeText : verdict.test(raw) ? raw : '');
        const content = isolated ? raw.slice(badgeText.length).trim()
            : inline ? raw.slice(inline[0].length).trim() : raw;
        return {row, label, content, badge: isolated ? badge : null, image: imageSource(row)};
    };

    // Accept custom choices only as a consecutive sibling group with distinct labels.
    const customRows = [];
    const customKeys = rows => rows.every(({label}, i) => label === String.fromCharCode(65 + i))
        || rows.length === 2 && rows.every(({label}) => verdict.test(label));
    const optionLike = el => {
        const raw = text(el), badge = el.firstElementChild;
        return prefix.test(raw) || verdict.test(raw) || (badge && /^[A-H]$/.test(text(badge)));
    };
    for (const container of [dialog, ...candidates]) {
        if (closers.some(close => close.contains(container))) continue;
        let run = [];
        const accept = () => {
            if (run.length >= 2 && customKeys(run) && new Set(run.map(opt => opt.label)).size === run.length) {
                customRows.push(...run);
            }
            run = [];
        };
        for (const row of container.children) {
            if (!visible(row)) continue;
            if (row.closest(standard) || row.querySelector(standard) || !optionLike(row)) {
                accept();
                continue;
            }
            const detail = details(row);
            if (detail.label && (detail.content || detail.image)) run.push(detail);
            else accept();
        }
        accept();
    }
    const rawOptions = [...standardRows.map(details), ...customRows]
        .filter(({row}) => !row.parentElement.closest(standard) || standardSet.has(row))
        .sort((a, b) => a.row.compareDocumentPosition(b.row) & Node.DOCUMENT_POSITION_FOLLOWING ? -1 : 1);
    const options = rawOptions.filter((option, i) => rawOptions.findIndex(other => other.row === option.row) === i
        && !rawOptions.some(other => other.row !== option.row && other.row.contains(option.row)));
    const optionNodes = new Set(options.map(({row}) => row));
    const inOption = el => {
        for (let node = el; node && node !== dialog; node = node.parentElement) {
            if (optionNodes.has(node)) return true;
        }
        return false;
    };

    const possibleHeadings = candidates.filter(el => !inOption(el) && !isIgnored(el)
        && numbered.test(text(el)) && !options.some(({row}) => el.contains(row)));
    const headings = possibleHeadings.filter(el => !possibleHeadings.some(other => other !== el && el.contains(other)));
    const groups = (headings.length ? headings : [null]).map(heading => ({
        heading, options: [], stem: [], stemImages: [], official: [], feedback: [],
    }));
    const groupFor = el => {
        for (let i = headings.length - 1; i >= 0; i--) {
            const heading = headings[i];
            if (heading.contains(el) || heading.compareDocumentPosition(el) & Node.DOCUMENT_POSITION_FOLLOWING) {
                return groups[i];
            }
        }
        return headings.length ? null : groups[0];
    };
    for (const option of options) {
        const group = groupFor(option.row);
        if (!group) return {invalid: true};
        group.options.push(option);
    }

    const walker = document.createTreeWalker(dialog, NodeFilter.SHOW_TEXT);
    const review = /^(?:正确答案\s*[:：]|回答正确|回答错误)/;
    const reviewBlock = el => {
        for (let node = el; node && node !== dialog; node = node.parentElement) {
            const lines = text(node).split('\n').map(line => line.trim()).filter(Boolean);
            if (lines.length <= 2 && lines.some(line => review.test(line))
                    && !options.some(({row}) => node.contains(row))) return node;
        }
        return null;
    };
    const reviewNodes = new Set();
    for (let node = walker.nextNode(); node; node = walker.nextNode()) {
        const el = node.parentElement;
        if (isIgnored(el) || inOption(el) || inTitle(el)) continue;
        const group = groupFor(el);
        if (!group || !node.nodeValue.trim()) continue;
        const panel = reviewBlock(el);
        if (panel) {
            if (!reviewNodes.has(panel)) {
                reviewNodes.add(panel);
                const content = text(panel);
                group.feedback.push(content);
                const match = content.match(/正确答案\s*[:：]\s*((?:[A-H](?:\s*[,，、]\s*[A-H]|\s+[A-H])*)|正确|错误|对|错)(?=$|[\s。；;])(?![\s,，、]+[A-Z])/);
                if (match) group.official.push(match[1]);
            }
            continue;
        }
        for (const line of node.nodeValue.split('\n').map(line => line.trim())) {
            if (line && !ignoredLine.test(line)) group.stem.push(line);
        }
    }

    for (const image of dialog.querySelectorAll('img, svg, canvas')) {
        if (isIgnored(image) || inOption(image) || reviewBlock(image)) continue;
        const source = imageSource(image);
        if (source) groupFor(image)?.stemImages.push({image, source});
    }
    const questions = groups.map((group, i) => {
        const heading = group.heading;
        let stem = group.stem.join(' ').trim().replace(numbered, '$2').trim();
        const type = stem.match(typePattern)?.[1] || text(heading || dialog).match(typePattern)?.[1] || '';
        stem = stem.replace(typePattern, '').trim();
        const labels = group.options.map(({label, content}, j) => label || (verdict.test(content) ? content : String.fromCharCode(65 + j)));
        const opts = group.options.map(({row, content, image, badge}, j) => {
            const label = labels[j];
            mark(row, 'data-zhs-popup-q', String(i));
            mark(row, 'data-zhs-popup-opt', label);
            if (badge) mark(badge, 'data-zhs-popup-badge');
            if (index === i && image) mark(row, 'data-zhs-opt-img', label);
            return {label, text: content || (image ? '[图片:' + imageToken(image) + ']' : '')};
        });
        const stemHasImage = group.stemImages.length > 0;
        if (stemHasImage) {
            stem = [stem, ...group.stemImages.map(({source}) => '[图片:' + imageToken(source) + ']')]
                .filter(Boolean).join(' ');
        }
        const optionImageLabels = group.options.flatMap(({image}, j) => image ? [labels[j]] : []);
        if (index === i) {
            let block = group.options[0]?.row.parentElement || dialog;
            while (block !== dialog && (heading && !block.contains(heading)
                    || group.options.some(({row}) => !block.contains(row))
                    || group.stemImages.some(({image}) => !block.contains(image)))) block = block.parentElement;
            mark(block, 'data-zhs-question');
            if (group.stemImages.length === 1) mark(group.stemImages[0].image, 'data-zhs-stem');
        }
        const qType = /^单选/.test(type) ? 'single'
            : /^(多选|不定项)/.test(type) ? 'multiple'
            : /^判断/.test(type) ? 'judge'
            : group.options.some(({row}) => row.matches('.el-checkbox') || row.querySelector('input[type="checkbox"]')) ? 'multiple'
            : opts.length === 2 && opts.every(opt => verdict.test(opt.text)) ? 'judge' : 'single';
        return {
            q_type: qType, stem, options: opts, stem_has_image: stemHasImage,
            option_image_labels: optionImageLabels, has_images: stemHasImage || optionImageLabels.length > 0,
            image_only_options: group.options.some(({content, image}) => !content && !!image),
            official: group.official, feedback: group.feedback,
            locked: group.options.length >= 2 && group.options.every(({row}) => locked(row)),
        };
    });
    const hasSubmit = !!submit(dialog);
    const submitted = !hasSubmit && (buttons(dialog).some(el => text(el) === '已提交' && disabled(el))
        || questions.every(item => item.official.length && item.locked));
    return {questions, hasSubmit, submitted, reviewText: submitted ? text(dialog) : ''};
}""".replace("__FIND__", POPUP_QUIZ_FIND).replace("__IMAGE_SOURCE__", IMAGE_SOURCE_JS).replace(
    "__IMAGE_TOKEN__", IMAGE_SRC_TOKEN_JS
).replace("__CHALLENGE__", SHARED_CHALLENGE)


_DIALOG = '[data-zhs-popup-dialog="1"]'
_SUBMIT = _DIALOG + ' [data-zhs-popup-submit]'
_QUESTION_FIELDS = ("q_type", "stem", "options")
_OFFICIAL_SEPARATOR = re.compile(r"[,，、\s]+")


class PopupQuizStopped(Exception):
    """Allow the course stop signal through the handler's exception boundary."""


class _PopupQuizError(Exception):
    """A message suitable for the manual takeover prompt."""


def _signature(questions: list[dict]) -> str:
    def clean(value: str) -> str:
        return " ".join(unicodedata.normalize("NFKC", value).split())

    content = [
        [item["q_type"], clean(item["stem"]), sorted(clean(opt["text"]) for opt in item["options"])]
        for item in questions
    ]
    return hashlib.sha256(json.dumps(content, ensure_ascii=False).encode()).hexdigest()[:16]


def _valid_questions(questions: list[dict]) -> bool:
    return bool(questions) and all(
        item["stem"] and len(item["options"]) >= 2
        and len({option["label"] for option in item["options"]}) == len(item["options"])
        and all(option["text"] for option in item["options"])
        for item in questions
    )


def _harvest(db, questions, reviewed, course_key, node_name) -> int:
    if not _valid_questions(reviewed) or _signature(questions) != _signature(reviewed):
        return 0
    harvested = 0
    for item in reviewed:
        try:
            official = item["official"]
            if len(official) != 1:
                continue
            fields = {key: item[key] for key in _QUESTION_FIELDS}
            answers, answer_texts = _answers(fields, _OFFICIAL_SEPARATOR.split(official[0]))
            db.upsert_question(
                **fields, answers=answers, answer_texts=answer_texts, verified=True,
                source="popup_quiz_review", course_key=course_key, node_name=node_name,
            )
            harvested += 1
        except Exception:
            # An unreadable or unrecognized official answer never blocks playback.
            continue
    return harvested


def handle_popup_quiz(
    page, browser, solver, db, bus, full_cfg, *, course_key="", node_name="", check_stop=None,
    recently_handled=None, read_redline=None,
) -> dict:
    result = {"handled": False, "reason": "", "signature": "", "solved": 0, "harvested": 0}
    failure = "无法读取随堂弹窗"

    def checkpoint():
        if check_stop is not None:
            check_stop()

    def evaluate(action, **kwargs):
        data = page.evaluate(_POPUP_DOM, {"action": action, **kwargs})
        if data.get("error"):
            raise _PopupQuizError(data["error"])
        return data

    def read(action, **kwargs):
        checkpoint()
        return browser.run_in_thread(evaluate, action, **kwargs)

    def click(selector):
        checkpoint()

        def perform():
            locator = page.locator(selector)
            evaluate("guard")
            locator.scroll_into_view_if_needed(timeout=3000)
            evaluate("guard")
            locator.click(timeout=3000)

        browser.run_in_thread(perform)

    def poll(probe, seconds):
        deadline = monotonic() + seconds
        while True:
            checkpoint()
            outcome = probe()
            if outcome:
                return outcome
            remaining = deadline - monotonic()
            if remaining <= 0:
                return None
            sleep(min(0.15, remaining))

    def finish():
        read("guard")
        reason = (read_redline() if read_redline is not None else
                  browser.run_in_thread(page.evaluate, "() => window.__zhs?.redline() || null"))
        if reason:
            raise _PopupQuizError("随堂弹窗已消失，但页面仍需人工处理")
        result["handled"] = True

    def capture(index, item):
        def take():
            parsed = evaluate("parse", index=index)
            if (not _valid_questions(parsed.get("questions", []))
                    or _signature(parsed["questions"]) != result["signature"]
                    or parsed["questions"][index]["options"] != item["options"]):
                return []
            return capture_question_images(page, item, bus)

        return browser.run_in_thread(take)

    def matching_quiz():
        parsed = read("parse")
        current = parsed.get("questions", [])
        if not _valid_questions(current) or _signature(current) != result["signature"]:
            raise _PopupQuizError("随堂弹窗题目已变化，请人工确认")
        # A reordered option list keeps the same signature for loop detection.
        # A live reorder invalidates the solver's labels for this attempt.
        if any(a["options"] != b["options"] for a, b in zip(questions, current)):
            raise _PopupQuizError("随堂弹窗选项顺序已变化，请人工确认")
        return parsed

    def set_choice(index, label, wanted, before):
        selector = f'{_DIALOG} [data-zhs-popup-q="{index}"][data-zhs-popup-opt="{label}"]'
        if before.get("missing") or before.get("locked"):
            raise _PopupQuizError(f"随堂弹窗第 {index + 1} 题选项 {label} 无法点选")

        def applied():
            after = read("option", index=index, label=label)
            return not after.get("missing") and (
                after["selected"] != before["selected"] and after["selected"] == wanted
                or after["attributes"] != before["attributes"] and wanted and not before["selected"]
            )

        click(selector)
        if poll(applied, 0.45):
            return
        child = selector + " [data-zhs-popup-badge]"
        if not browser.run_in_thread(lambda: page.locator(child).count()):
            child = selector + " > :first-child"
        if browser.run_in_thread(lambda: page.locator(child).count()):
            click(child)
            if poll(applied, 0.45):
                return
        raise _PopupQuizError(f"随堂弹窗第 {index + 1} 题选项 {label} 点击后未确认")

    def submit():
        if not read("submit").get("ready"):
            raise _PopupQuizError("找不到可用的随堂弹窗提交按钮")
        click(_SUBMIT)

    def confirmation():
        state = read("state")
        if state.get("gone"):
            return "gone"
        if state["disabledSubmit"] or (state["done"] and not state["hasSubmit"]):
            return "submitted"
        parsed = read("parse")
        if parsed.get("gone"):
            return "gone"
        now_feedback = [item["feedback"] for item in parsed.get("questions", [])]
        return "submitted" if any(now_feedback) and now_feedback != initial_feedback else None

    try:
        initial = read("open")
        questions = initial.get("questions", [])
        if initial.get("gone"):
            raise _PopupQuizError("未找到可见随堂弹窗")
        if not _valid_questions(questions) and not initial.get("submitted"):
            raise _PopupQuizError("无法解析随堂弹窗的题干或选项")
        if _valid_questions(questions):
            result["signature"] = _signature(questions)
        else:
            review = " ".join(unicodedata.normalize("NFKC", initial["reviewText"]).split())
            result["signature"] = hashlib.sha256(review.encode()).hexdigest()[:16]
        if recently_handled is not None and recently_handled(result["signature"]):
            raise _PopupQuizError("同一随堂弹窗在 10 秒内重复出现，请人工处理")

        if not initial.get("submitted"):
            if not initial.get("hasSubmit"):
                raise _PopupQuizError("找不到可用的随堂弹窗提交按钮")
            selections = []
            for index, item in enumerate(questions):
                checkpoint()
                failure = f"随堂弹窗第 {index + 1} 题解题失败"
                question = {**{key: item[key] for key in _QUESTION_FIELDS}, "blank_count": 0,
                            "node_name": node_name, "has_images": item["has_images"],
                            "image_only_options": item["image_only_options"]}
                if course_key:
                    question["course_key"] = course_key
                capture_images = None
                if item["has_images"]:
                    capture_images = lambda i=index, q=item: capture(i, q)
                try:
                    solved = solver.solve(question, full_cfg, use_bank=True, capture_images=capture_images)
                except ValueError as exc:
                    if str(exc).startswith("请填写 LLM API 配置："):
                        raise _PopupQuizError(f"{failure}，请检查 LLM API 配置") from exc
                    raise
                checkpoint()
                answers, _ = _answers(question, solved.get("answers"))
                selections.append(set(answers))
                result["solved"] += 1
                bus.log("INFO", "course",
                        f"随堂弹窗第 {index + 1} 题已解题（来源：{solved.get('source', '未知')}）：{','.join(answers)}")

            failure = "无法点选随堂弹窗选项"
            matching_quiz()
            for index, (item, answers) in enumerate(zip(questions, selections)):
                for option in item["options"]:
                    label = option["label"]
                    wanted = label in answers
                    current = read("option", index=index, label=label)
                    if current.get("missing"):
                        raise _PopupQuizError(f"随堂弹窗第 {index + 1} 题选项 {label} 已消失")
                    if current["selected"] != wanted and (wanted or item["q_type"] == "multiple"):
                        set_choice(index, label, wanted, current)

            failure = "随堂弹窗提交失败"
            current = matching_quiz()
            initial_feedback = [item["feedback"] for item in current["questions"]]
            submit()
            submitted = poll(confirmation, 5)
            if not submitted:
                matching_quiz()
                submit()
                submitted = poll(confirmation, 3)
            if not submitted:
                raise _PopupQuizError("随堂弹窗提交后无变化，请人工确认")
            if submitted == "gone":
                finish()
                return result

        try:
            reviewed = read("parse").get("questions", [])
            result["harvested"] = _harvest(db, questions, reviewed, course_key, node_name)
        except (PopupQuizStopped, _PopupQuizError):
            raise
        except Exception:
            pass

        failure = "随堂弹窗已提交但未能自动关闭，请手动关闭后继续"
        candidates = read("close")
        if candidates.get("gone"):
            finish()
            return result
        for index in candidates["candidates"][:4]:
            selector = f'[data-zhs-popup-close="{index}"]'
            try:
                click(selector)
            except PlaywrightError:
                try:
                    browser.run_in_thread(
                        page.evaluate,
                        "(sel) => { const el = document.querySelector(sel); if (el) el.click(); }",
                        selector,
                    )
                except PlaywrightError:
                    pass
            if poll(lambda: read("state").get("gone"), 2.5):
                finish()
                return result
        try:
            browser.run_in_thread(lambda: page.keyboard.press("Escape"))
        except PlaywrightError:
            pass
        if poll(lambda: read("state").get("gone"), 2.0):
            finish()
            return result
        raise _PopupQuizError(failure)
    except PopupQuizStopped:
        raise
    except _PopupQuizError as exc:
        result["reason"] = str(exc)
    except Exception as exc:
        result["reason"] = f"{failure}（{type(exc).__name__}）"
    return result
