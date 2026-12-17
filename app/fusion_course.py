from __future__ import annotations

from time import monotonic, sleep
from urllib.parse import parse_qs, urlencode, urlsplit

from playwright.sync_api import Error, Page, TimeoutError as PlaywrightTimeout

from app.browser import FUSION_HOST, classify_url
from app.db import make_leaf_key

FUSION_COURSE_PATH = "/stuStudy/aiStudy"


def fusion_course_id(url: str) -> str:
    if not url:
        return ""
    parts = urlsplit(url)
    if (parts.hostname or "").lower() != FUSION_HOST:
        return ""
    query = parse_qs(parts.query)
    return (query.get("recruitAndCourseId") or query.get("courseId") or [""])[0].strip()


def fusion_course_key(url: str, course_id: str = "") -> str:
    cid = course_id or fusion_course_id(url)
    base = f"https://{FUSION_HOST}{FUSION_COURSE_PATH}"
    return f"{base}?{urlencode({'recruitAndCourseId': cid})}" if cid else base


def find_fusion_course_page(browser, course_id: str):
    active = browser.get_active_page()
    if active is None:
        return None
    for tab in (active, *reversed(active.context.pages)):
        if tab.is_closed():
            continue
        if classify_url(tab.url) != "fusion_course":
            continue
        if not course_id or fusion_course_id(tab.url) == course_id:
            return tab
    return None


FUSION_PROBE = r"""
() => {
    const textOf = el => (el?.textContent || '').trim();
    const visible = el => {
        if (!el) return false;
        const style = getComputedStyle(el);
        const rect = el.getBoundingClientRect();
        return style.display !== 'none' && style.visibility !== 'hidden'
            && rect.width > 0 && rect.height > 0;
    };
    const videoSrc = v => v?.currentSrc || v?.src || '';
    let previousVideo = null;
    let previousSrc = '';
    let previousVideoUntil = 0;

    const fusion = location.hostname === 'fusioncourseh5.zhihuishu.com';
    const FUSION_PATH = '/stuStudy/aiStudy';
    const FUSION_EXCLUDE = '.layout-sidebar, .layout-header, .study-container, .el-dialog__wrapper, .el-dialog, [role="dialog"], .el-message-box, script, style, noscript, template, head';
    const PROGRESS_RE = /必学\s*(\d+)\s*[/／]\s*(\d+)/;

    function onFusionCourse(courseId) {
        if (!fusion) return false;
        if (location.pathname.replace(/\/+$/, '') !== FUSION_PATH) return false;
        if (!courseId) return true;
        const params = new URLSearchParams(location.search);
        const actual = (params.get('recruitAndCourseId') || params.get('courseId') || '').trim();
        return actual === courseId;
    }

    function fusionVideoElement() {
        return document.querySelector('.able-player-container video.vjs-tech')
            || document.querySelector('.able-player-container video');
    }

    function fusionKgName() {
        return textOf(document.querySelector('.study-container .kg-name')).replace(/\s+/g, ' ').trim();
    }

    function stripNumberPrefix(value) {
        return String(value || '').replace(/^\d+(?:\.\d+)*\s*/, '').replace(/\s+/g, ' ').trim();
    }

    function fusionTitlesMatch(kgName, leafTitle, uniqueStripped) {
        const a = String(kgName || '').replace(/\s+/g, ' ').trim();
        const b = String(leafTitle || '').replace(/\s+/g, ' ').trim();
        if (!a || !b) return false;
        if (a === b) return true;
        if (!uniqueStripped) return false;
        const sa = stripNumberPrefix(a);
        const sb = stripNumberPrefix(b);
        return Boolean(sa && sb && sa === sb);
    }

    function extractFusionRowTitle(row) {
        const clone = row.cloneNode(true);
        for (const rm of clone.querySelectorAll('.el-progress, [class*="progress"], [class*="badge"], [class*="status"]')) {
            rm.remove();
        }
        for (const blk of clone.querySelectorAll('div, p, li, br')) {
            blk.after(' ');
        }
        let raw = (clone.textContent || '').replace(/\s+/g, ' ').trim();
        raw = raw.replace(PROGRESS_RE, '').replace(/(?:已完成|未完成|进行中|学习中)\s*$/g, '').trim();
        return raw;
    }

    function fusionLeafRows(courseId) {
        if (!onFusionCourse(courseId)) return {offCourse: true, rows: [], ambiguous: false};
        const all = [...document.querySelectorAll('*')];
        const badges = [];
        for (const el of all) {
            if (el === document.body || el === document.documentElement || el.closest(FUSION_EXCLUDE)) continue;
            const txt = textOf(el);
            if (!PROGRESS_RE.test(txt)) continue;
            const childHas = [...el.querySelectorAll('*')].some(ch => PROGRESS_RE.test(textOf(ch)));
            if (!childHas) badges.push(el);
        }
        if (!badges.length) {
            return {offCourse: false, rows: [], ambiguous: false};
        }
        const seenRows = new Set();
        const rawRows = [];
        let ambiguous = false;
        for (const badge of badges) {
            let cur = badge;
            let picked = null;
            while (cur && cur !== document.body) {
                if (cur.closest(FUSION_EXCLUDE) && cur !== document.body) break;
                const badgeCount = badges.filter(b => cur.contains(b)).length;
                if (badgeCount > 1) break;
                const candidateTitle = extractFusionRowTitle(cur);
                if (candidateTitle && !/^(?:\d+%|[\d:/]+)$/.test(candidateTitle)) {
                    picked = cur;
                    const cls = String(cur.className || '');
                    if (cur.matches('li, [role="treeitem"]') || /(?:item|row|point|node|leaf|lesson)/i.test(cls)) {
                        break;
                    }
                }
                cur = cur.parentElement;
            }
            if (!picked || seenRows.has(picked)) {
                ambiguous = true;
                continue;
            }
            seenRows.add(picked);
            const match = (picked.innerText || picked.textContent || '').match(PROGRESS_RE);
            const doneCount = match ? Number(match[1]) : 0;
            const totalCount = match ? Number(match[2]) : 0;
            const title = extractFusionRowTitle(picked);
            if (!title || totalCount <= 0) {
                ambiguous = true;
                continue;
            }
            let chapter = picked.closest('.el-collapse-item');
            let header = chapter?.querySelector(':scope > .el-collapse-item__header, :scope > [class*="header"], :scope > [class*="title"]');
            if (!header || header.contains(picked)) {
                chapter = null;
                header = null;
                for (let anc = picked.parentElement; anc && anc !== document.body; anc = anc.parentElement) {
                    if (anc.matches(FUSION_EXCLUDE)) break;
                    const cand = anc.querySelector(':scope > .el-collapse-item__header, :scope > [class*="header"], :scope > [class*="title"], :scope > h1, :scope > h2, :scope > h3, :scope > h4');
                    if (cand && !cand.contains(picked)) {
                        chapter = anc;
                        header = cand;
                        break;
                    }
                }
            }
            let moduleName = header ? textOf(header).replace(PROGRESS_RE, '').replace(/\s+/g, ' ').trim() : '';
            if (moduleName === title) moduleName = '';
            const rowCls = String(picked.className || '');
            const activeByClass = /\b(?:active|current|is-active|is-current)\b/i.test(rowCls)
                || Boolean(picked.querySelector('.active, .current'));
            rawRows.push({
                row: picked,
                chapter,
                header,
                data: {
                    index: rawRows.length,
                    module: moduleName,
                    unit: '',
                    title,
                    doneCount,
                    totalCount,
                    complete: doneCount >= totalCount,
                    activeByClass,
                    visible: visible(picked),
                },
            });
        }
        const strippedCounts = new Map();
        for (const item of rawRows) {
            const key = stripNumberPrefix(item.data.title);
            if (key) strippedCounts.set(key, (strippedCounts.get(key) || 0) + 1);
        }
        const kgName = fusionKgName();
        for (const item of rawRows) {
            const uniqueStripped = (strippedCounts.get(stripNumberPrefix(item.data.title)) || 0) === 1;
            const matchesKg = fusionTitlesMatch(kgName, item.data.title, uniqueStripped);
            item.data.active = item.data.activeByClass || matchesKg;
            item.data.matchesKg = matchesKg;
        }
        return {offCourse: false, rows: rawRows, ambiguous, kgName};
    }

    function fusionCatalog(courseId) {
        const res = fusionLeafRows(courseId);
        if (res.offCourse) return {offCourse: true, leaves: []};
        const hasStudy = Boolean(document.querySelector('.study-container'));
        const hasPlayer = Boolean(document.querySelector('.able-player-container'));
        if (!res.rows.length) {
            return {offCourse: false, pending: true, hasStudy, hasPlayer, leaves: []};
        }
        if (res.ambiguous) {
            return {offCourse: false, ambiguous: true, leaves: res.rows.map(r => r.data)};
        }
        return {offCourse: false, pending: false, hasStudy, hasPlayer, kgName: res.kgName, leaves: res.rows.map(r => r.data)};
    }

    function fusionCards() {
        const cards = [...document.querySelectorAll('.basic-info-video-card-container')].filter(visible);
        return cards.map((card, index) => {
            const txt = (card.innerText || '').trim();
            const isVideo = /(?:\d{1,2}:)?\d{1,2}:\d{2}/.test(txt);
            return {
                index,
                text: txt,
                isVideo,
                isDoc: !isVideo || /^\s*\d+\s*页/.test(txt),
                done: txt.includes('已完成'),
                active: card.classList.contains('active') || card.classList.contains('current'),
            };
        });
    }

    function fusionVideo() {
        const v = fusionVideoElement();
        const src = videoSrc(v);
        if (!v) return null;
        if (v === previousVideo && src === previousSrc && Date.now() < previousVideoUntil) {
            return null;
        }
        previousVideo = null;
        previousSrc = '';
        previousVideoUntil = 0;
        return {
            dur: Number.isFinite(v.duration) ? v.duration : 0,
            ct: v.currentTime,
            paused: v.paused,
            ended: v.ended || Boolean(v.closest('.vjs-ended')),
            ready: v.readyState,
            muted: v.muted,
            src,
        };
    }

    function fusionSetMuted(flag) {
        const v = fusionVideoElement();
        if (v) v.muted = flag;
    }

    function fusionState(courseId, index, title) {
        const res = fusionLeafRows(courseId);
        if (res.offCourse) return {offCourse: true};
        const item = res.rows[index]?.data;
        if (!item || item.title !== title) return {missing: true, kgName: res.kgName};
        return {
            ...item,
            kgName: res.kgName,
            cards: fusionCards(),
            player: item.active && !item.complete ? fusionVideo() : null,
            anyPlayer: fusionVideo(),
        };
    }

    function fusionOpen(courseId, index, title, canExpand) {
        const res = fusionLeafRows(courseId);
        if (res.offCourse) return 'off_course';
        const item = res.rows[index];
        if (!item || item.data.title !== title) return 'missing';
        if (item.data.complete) return 'done';
        if (item.data.active) return 'active';
        if (!visible(item.row)) {
            if (canExpand && item.header && visible(item.header)) {
                item.header.scrollIntoView?.({block: 'center'});
                item.header.click();
                return 'expanded';
            }
            return canExpand ? 'hidden' : 'pending';
        }
        for (const el of document.querySelectorAll('[data-zhs-fusion-target]')) {
            el.removeAttribute('data-zhs-fusion-target');
        }
        item.row.setAttribute('data-zhs-fusion-target', '1');
        item.row.scrollIntoView?.({block: 'center'});
        const current = fusionVideoElement();
        previousVideo = current;
        previousSrc = videoSrc(current);
        previousVideoUntil = Date.now() + 2500;
        return 'select';
    }

    function fusionClickCard(index) {
        const cards = [...document.querySelectorAll('.basic-info-video-card-container')].filter(visible);
        const card = cards[index];
        if (!card) return false;
        const txt = (card.innerText || '').trim();
        const done = txt.includes('已完成');
        if (done) return true;
        const isVideo = /(?:\d{1,2}:)?\d{1,2}:\d{2}/.test(txt);
        const active = card.classList.contains('active') || card.classList.contains('current');
        if (!active && isVideo) {
            previousVideo = fusionVideoElement();
            previousSrc = videoSrc(previousVideo);
            previousVideoUntil = Date.now() + 2500;
        }
        if (!active || !isVideo) {
            card.scrollIntoView?.({block: 'center'});
            card.click();
        }
        return true;
    }

    function fusionPlay(courseId, index, title) {
        const st = fusionState(courseId, index, title);
        const state = st?.player;
        if (!st?.active || st.complete || !state?.paused || state.ended) return false;
        const button = [
            ...document.querySelectorAll('.able-player-container .vjs-play-control, .able-player-container .vjs-big-play-button'),
        ].find(visible);
        if (button) {
            button.click();
            return true;
        }
        const el = fusionVideoElement();
        if (el && typeof el.play === 'function') {
            try {
                const p = el.play();
                if (p && typeof p.catch === 'function') p.catch(() => {});
            } catch (_) {}
            return true;
        }
        return false;
    }

    window.__zhsFusion = {
        fusionCatalog, fusionState, fusionOpen, fusionClickCard, fusionPlay, fusionSetMuted,
    };
    return window.__zhsFusion;
}
"""


def _fusion_ev(page: Page, probe_base: str, expr: str, arg=None, retries: int = 5):
    script = (
        f"(arg) => {{ const zhs = window.__zhs || ({probe_base})(); "
        f"const zf = window.__zhsFusion || ({FUSION_PROBE})(); return ({expr}); }}"
    )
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


def _fusion_probe(engine, page: Page, method: str, *args):
    from app.course_engine import RedLine, _PROBE, _Stopped

    engine._checkpoint()
    expr = (
        "(() => { const reason = zhs.redline(); "
        f"return reason ? {{reason}} : {{value: zf.{method}(...arg)}}; }})()"
    )

    def evaluate():
        if engine.state.is_stop_requested():
            raise _Stopped
        return _fusion_ev(page, _PROBE, expr, args)

    result = engine.browser.run_in_thread(evaluate)
    if result.get("reason"):
        raise RedLine(result["reason"])
    return result.get("value")


def run_fusion_course(engine, page: Page, course_key: str, cfg: dict, course_id: str = "") -> None:
    from app.course_engine import RedLine

    max_units = int(cfg.get("max_units", 0))
    engine.state.update_course({
        "course_key": course_key,
        "total_leaves": 0,
        "scanned_leaves": 0,
        "done_leaves": 0,
        "current_leaf": "",
        "current_item": "",
        "current_item_type": "",
        "video_progress": {"ct": 0, "dur": 0, "pct": 0},
    })
    engine.bus.log("INFO", "course", "开始融合课刷课")

    def read_catalog():
        def probe_once():
            res = _fusion_probe(engine, page, "fusionCatalog", course_id) or {}
            if res.get("offCourse"):
                raise RedLine("已离开融合课学习页，请返回课程学习页后继续")
            if res.get("ambiguous"):
                raise RedLine("融合课右侧目录存在无法可靠区分的重复或异常条目，请在 Chrome / 浏览器中确认后继续")
            if res.get("pending") or not res.get("leaves"):
                return None
            if not res.get("hasStudy") or not res.get("hasPlayer"):
                raise RedLine("融合课页面缺少学习区或播放器容器，无法可靠辨识，请在 Chrome / 浏览器中确认后继续")
            return res

        cat = engine._poll(probe_once, float(cfg.get("catalog_wait_sec", 15.0)))
        if cat is None:
            raise RedLine("未能可靠辨识融合课右侧目录及必学进度，请在 Chrome / 浏览器中确认课程学习页后继续")
        return cat

    catalog = engine._with_human(page, read_catalog)
    leaves = catalog["leaves"]
    keyed = [
        (make_leaf_key(leaf["module"], leaf["unit"], leaf["title"], leaf["index"]), leaf)
        for leaf in leaves
    ]
    done = {key for key, leaf in keyed if leaf["complete"]}
    done_count = len(done)
    engine.state.update_course({"total_leaves": len(leaves), "done_leaves": done_count})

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
    else:
        offset = next((i for i, (_, leaf) in enumerate(keyed) if leaf["active"] and not leaf["complete"]), 0)

    ordered = keyed[offset:]
    first_position = offset + 1
    if not marker and offset:
        ordered.extend(keyed[:offset])
        first_position = 1

    visited = 0
    for position, (key, leaf) in enumerate(ordered, start=first_position):
        if max_units > 0 and visited >= max_units:
            break
        engine._checkpoint()
        engine.state.update_course({"scanned_leaves": position})
        if key in done:
            continue

        engine._current_leaf = leaf["title"]
        engine.state.update_course({
            "current_leaf": leaf["title"],
            "current_item": "",
            "current_item_type": "",
            "video_progress": {"ct": 0, "dur": 0, "pct": 0},
        })

        complete = _play_fusion_leaf(engine, page, course_id, leaf, cfg)
        if complete:
            engine.db.upsert_leaf_progress(
                course_key=course_key,
                module_name=leaf["module"],
                unit_name=leaf["unit"],
                leaf_title=leaf["title"],
                leaf_index=leaf["index"],
            )
            done.add(key)
            done_count += 1
            engine.state.update_course({"done_leaves": done_count})
        visited += 1


def _play_fusion_leaf(engine, page: Page, course_id: str, leaf: dict, cfg: dict) -> bool:
    from app.course_engine import RedLine

    title = leaf["title"]
    args = (course_id, leaf["index"], title)
    engine.state.update_course({"current_item": title, "current_item_type": "video"})

    def read():
        row = _fusion_probe(engine, page, "fusionState", *args) or {}
        if row.get("offCourse"):
            raise RedLine(f"已离开融合课学习页，请在原标签页重新打开该课程，再继续「{title}」")
        if row.get("missing"):
            raise RedLine(f"融合课目录已变动或无法定位「{title}」，请在 Chrome / 浏览器中确认后继续")
        return row

    def click_target():
        url = page.url
        if classify_url(url) != "fusion_course" or (course_id and fusion_course_id(url) != course_id):
            return
        target = page.locator('[data-zhs-fusion-target="1"]').first
        if target.count():
            target.click(timeout=2500)

    def open_leaf():
        expanded = False
        selected = False

        def ready():
            nonlocal expanded, selected
            row = read()
            if row.get("complete"):
                return row
            if row.get("active") and (row.get("player") or row.get("cards")):
                return row
            if not row.get("active") and not selected:
                instruction = _fusion_probe(engine, page, "fusionOpen", *args, not expanded)
                if instruction == "off_course":
                    raise RedLine(f"已离开融合课学习页，请在原标签页重新打开该课程，再继续「{title}」")
                if instruction == "missing":
                    raise RedLine(f"融合课目录已变动或无法定位「{title}」，请在 Chrome / 浏览器中确认后继续")
                if instruction == "done":
                    return {**row, "complete": True}
                if instruction == "expanded":
                    expanded = True
                elif instruction == "hidden":
                    raise RedLine(f"无法展开或定位融合课小节「{title}」，请在 Chrome / 浏览器中手动展开后继续")
                elif instruction == "select":
                    selected = True
                    try:
                        engine.browser.run_in_thread(click_target)
                    except PlaywrightTimeout:
                        pass
            return None

        found = engine._poll(ready, 15)
        if found is None:
            raise RedLine(f"未能可靠打开融合课小节「{title}」，请在 Chrome / 浏览器中手动打开后继续")
        return found

    first = engine._with_human(page, open_leaf)
    if first.get("complete"):
        return True

    interval = max(0.5, float(cfg.get("video_poll_sec", 4.0)))
    auto_advance_wait = max(1.5, float(cfg.get("auto_advance_wait_sec", min(12.0, max(4.0, interval * 2.5)))))
    ppt_max_wait = float(cfg.get("ppt_max_wait_sec", 5.0))

    last_position = -1.0
    last_src = ""
    last_progress = monotonic()
    ended_at: float | None = None
    done_before_end = int(first.get("doneCount", 0))
    resumes = 0

    def handle_doc_cards_if_any(row: dict) -> bool:
        cards = row.get("cards") or []
        pending_docs = [c for c in cards if c.get("isDoc") and not c.get("done")]
        for card in pending_docs:
            engine.state.update_course({"current_item": card.get("text") or title, "current_item_type": "ppt"})
            _fusion_probe(engine, page, "fusionClickCard", card["index"])
            engine._poll(
                lambda idx=card["index"]: (
                    (read().get("cards") or [{}])[idx].get("done")
                    if idx < len(read().get("cards") or [])
                    else False
                ),
                ppt_max_wait,
            )
        return read().get("complete", False)

    def playback():
        nonlocal last_position, last_src, last_progress, ended_at, done_before_end, resumes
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
                ct = float(video.get("ct") or 0.0)
                dur = float(video.get("dur") or 0.0)
                src = str(video.get("src") or "")
                pct = round(min(100, max(0, 100 * ct / dur)), 2) if dur > 0 else 0
                engine.state.update_course({"video_progress": {"ct": ct, "dur": dur, "pct": pct}})

                if src and last_src and src != last_src:
                    # Website naturally auto-switched to another video in the same leaf.
                    last_src = src
                    last_position = ct
                    last_progress = now
                    done_before_end = int(row.get("doneCount", done_before_end))
                else:
                    if src and not last_src:
                        last_src = src
                    if abs(ct - last_position) >= 0.05:
                        last_position, last_progress = ct, now

                near_end = bool(video.get("ended")) or (
                    dur > 0 and ct > 0 and (ct >= dur - 2.0 if dur > 4.0 else ct >= dur - 0.15)
                )
                if near_end:
                    ended_at = now
                    done_before_end = int(row.get("doneCount", 0))
                    engine.bus.log("INFO", "course", f"融合课视频接近或已自然结束，等待目录进度或网站自动连播：{title}")
                elif now - last_progress < 30:
                    if cfg.get("mute_video", True) and not video.get("muted"):
                        _fusion_probe(engine, page, "fusionSetMuted", True)
                    if video.get("paused"):
                        if resumes >= 40:
                            raise RedLine(f"融合课视频「{title}」反复暂停，请在 Chrome / 浏览器中检查后继续")
                        _fusion_probe(engine, page, "fusionPlay", *args)
                        resumes += 1
            elif ended_at is None:
                if not row.get("active") and last_position >= 0:
                    # Website naturally auto-advanced to the next leaf before end state was polled.
                    ended_at = now
                elif handle_doc_cards_if_any(row):
                    return True
                elif not row.get("active"):
                    raise RedLine(f"融合课小节「{title}」失去激活状态且无法可靠继续，请在 Chrome / 浏览器中确认后继续")
                elif not (row.get("cards") or []) and now - last_progress >= min(8.0, auto_advance_wait):
                    raise RedLine(f"融合课小节「{title}」缺少可识别的播放器或资源卡片，请在 Chrome / 浏览器中确认后继续")

            if ended_at is not None:
                # Observe natural auto-advance or directory progress update.
                cur_done = int(row.get("doneCount", 0))
                if row.get("complete"):
                    return True
                if not row.get("active"):
                    # Site switched .kg-name / active row to another leaf naturally.
                    if cur_done > done_before_end:
                        engine.bus.log("INFO", "course", f"融合课「{title}」已随自然连播推进进度 ({cur_done}/{row.get('totalCount')})")
                        return False
                    if now - ended_at >= min(auto_advance_wait, 4.0):
                        raise RedLine(
                            f"网站已切离「{title}」，但该小节必学进度仍为 {cur_done}/{row.get('totalCount')}，请在 Chrome / 浏览器中确认后继续"
                        )
                if video:
                    v_src = str(video.get("src") or "")
                    v_ct = float(video.get("ct") or 0.0)
                    if (v_src and last_src and v_src != last_src) or (last_position > 5.0 and v_ct < 3.0 and not video.get("paused")):
                        # Natural auto-play moved to the next video inside the same leaf.
                        ended_at = None
                        last_src = v_src
                        last_position = v_ct
                        last_progress = now
                        done_before_end = cur_done
                        continue
                if now - ended_at >= auto_advance_wait:
                    # Try unfinished cards (e.g. next video/doc card) if site didn't auto-advance.
                    cards = row.get("cards") or []
                    next_card = next((c for c in cards if not c.get("done") and not c.get("active")), None)
                    if next_card is not None:
                        if next_card.get("isDoc"):
                            if handle_doc_cards_if_any(row):
                                return True
                        else:
                            _fusion_probe(engine, page, "fusionClickCard", next_card["index"])
                            ended_at = None
                            last_position = -1.0
                            last_progress = monotonic()
                            continue
                    raise RedLine(
                        f"融合课小节「{title}」视频已自然结束，但必学进度 ({cur_done}/{row.get('totalCount')}) 未完成且未自动连播，请在 Chrome / 浏览器中确认后继续"
                    )

            if ended_at is None and now - last_progress >= 30:
                raise RedLine(f"融合课视频「{title}」播放停滞，请在 Chrome / 浏览器中检查播放器")

            engine._sleep(min(interval, 0.5) if ended_at is not None else interval)

    def resume_playback():
        nonlocal last_progress, ended_at
        last_progress = monotonic()
        if ended_at is not None:
            ended_at = last_progress
        return playback()

    return engine._with_human(page, resume_playback)
