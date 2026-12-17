from __future__ import annotations

import os
import sys
import threading
import time
from queue import Empty, Queue
from typing import Any, Callable, Dict, List, Optional

if os.name == "nt":
    import msvcrt  # type: ignore[import-not-found]
    select = None  # type: ignore[assignment]
    termios = None  # type: ignore[assignment]
    tty = None  # type: ignore[assignment]
else:
    msvcrt = None  # type: ignore[assignment]
    import select
    import termios
    import tty

from rich.console import Console
from rich.live import Live
from rich.panel import Panel
from rich.text import Text

from app import __version__
from app.config import ConfigManager
from app.db import Database
from app.events import EventBus
from app.state import AppState

LEVEL_STYLES = {
    "INFO": "bold bright_blue",
    "WARN": "bold yellow",
    "WARNING": "bold yellow",
    "ERROR": "bold red",
    "HUMAN": "bold magenta",
    "SUCCESS": "bold green",
    "DEBUG": "dim",
}

NETWORK_MODES = ("direct", "system", "custom")
BROWSER_CHANNELS = ("chrome", "msedge", "chromium")
SOLVER_CHANNELS = ("llm_api", "agent")


# ----------------------------------------------------------------------------
# Pure formatting / config helpers (covered by offline unit tests)
# ----------------------------------------------------------------------------
def format_seconds(value: Any) -> str:
    try:
        total = max(0, int(float(value or 0)))
    except (TypeError, ValueError):
        total = 0
    hours, remainder = divmod(total, 3600)
    minutes, seconds = divmod(remainder, 60)
    if hours:
        return f"{hours:02d}:{minutes:02d}:{seconds:02d}"
    return f"{minutes:02d}:{seconds:02d}"


def mask_secret(value: Any) -> str:
    text = str(value or "").strip()
    if not text:
        return "(未设置)"
    if len(text) <= 8:
        return "*" * len(text)
    return f"{text[:3]}***{text[-4:]}"


def format_log_line(entry: Dict[str, Any]) -> Text:
    """Build a copy-friendly colored log line: [ts] [LEVEL] [module] message."""
    ts = str(entry.get("ts", ""))
    level = str(entry.get("level", "INFO")).upper()
    module = str(entry.get("module", "app"))
    message = str(entry.get("message", ""))
    text = Text()
    if ts:
        text.append(f"[{ts}] ", style="dim")
    text.append(f"[{level}]", style=LEVEL_STYLES.get(level, "white"))
    text.append(f" [{module}] ", style="cyan")
    text.append(message)
    return text


def build_course_overrides(mute_video: bool, auto_answer_popup_quiz: bool) -> Dict[str, Any]:
    return {
        "mute_video": bool(mute_video),
        "auto_answer_popup_quiz": bool(auto_answer_popup_quiz),
    }


def build_quiz_overrides(manual_review: bool) -> Dict[str, Any]:
    return {"auto_submit": not bool(manual_review)}


def build_mastery_overrides(target_pct: Any, max_retries: Any) -> Dict[str, Any]:
    try:
        target = float(target_pct)
    except (TypeError, ValueError) as exc:
        raise ValueError("目标掌握度必须是 0–100 的数字") from exc
    try:
        retries = int(max_retries)
    except (TypeError, ValueError) as exc:
        raise ValueError("单节最多重试次数必须是整数") from exc
    if not 0 <= target <= 100:
        raise ValueError("目标掌握度须为 0–100")
    if retries < 1:
        raise ValueError("单节最多重试次数须至少为 1")
    return {"mastery_target_pct": target, "max_retries_per_node": retries}


def update_config_values(
    config_mgr: ConfigManager,
    *,
    base_url: Optional[str] = None,
    api_key: Optional[str] = None,
    model: Optional[str] = None,
    reasoning_effort: Optional[str] = None,
    network_mode: Optional[str] = None,
    proxy_url: Optional[str] = None,
    browser_channel: Optional[str] = None,
    solver_channel: Optional[str] = None,
) -> Dict[str, Any]:
    """Apply validated partial settings updates and persist them."""
    patch: Dict[str, Any] = {}
    solver: Dict[str, Any] = {}
    llm: Dict[str, Any] = {}
    if base_url is not None:
        value = base_url.strip()
        if not value:
            raise ValueError("LLM API Base URL 不能为空")
        llm["base_url"] = value
    if api_key is not None:
        llm["api_key"] = api_key.strip()
    if model is not None:
        value = model.strip()
        if not value:
            raise ValueError("LLM Model 不能为空")
        llm["model"] = value
    if reasoning_effort is not None:
        llm["reasoning_effort"] = reasoning_effort.strip().lower()
    if network_mode is not None:
        mode = network_mode.strip().lower()
        if mode not in NETWORK_MODES:
            raise ValueError(f"网络模式仅支持：{', '.join(NETWORK_MODES)}")
        network: Dict[str, Any] = {"mode": mode}
        if proxy_url is not None:
            network["proxy_url"] = proxy_url.strip()
        if mode == "custom" and not str(network.get("proxy_url", "")).strip():
            raise ValueError("自定义代理模式需要填写代理地址")
        solver["network"] = network
    elif proxy_url is not None:
        solver["network"] = {"proxy_url": proxy_url.strip()}
    if solver_channel is not None:
        channel = solver_channel.strip().lower()
        if channel not in SOLVER_CHANNELS:
            raise ValueError(f"解题通道仅支持：{', '.join(SOLVER_CHANNELS)}")
        solver["channel"] = channel
    if llm:
        solver["llm_api"] = llm
    if solver:
        patch["solver"] = solver
    if browser_channel is not None:
        raw = browser_channel.strip().lower()
        if raw not in BROWSER_CHANNELS:
            raise ValueError(f"浏览器 channel 仅支持：{', '.join(BROWSER_CHANNELS)}")
        # Keep edge_channel (legacy name) and channel (new alias) in sync.
        patch["browser"] = {"edge_channel": raw, "channel": raw}
    if not patch:
        return config_mgr.get()
    return config_mgr.update(patch)


def format_config_summary(cfg: Dict[str, Any]) -> List[str]:
    browser = cfg.get("browser", {}) or {}
    course = cfg.get("course", {}) or {}
    quiz = cfg.get("quiz", {}) or {}
    solver = cfg.get("solver", {}) or {}
    llm = solver.get("llm_api", {}) or {}
    network = solver.get("network", {}) or {}
    channel = browser.get("channel") or browser.get("edge_channel") or "chrome"
    lines = [
        f"浏览器: channel={channel} | profile={browser.get('local_profile_dir', 'data/browser-profile')} "
        f"| 直连={'开' if browser.get('direct_no_proxy', True) else '关'} "
        f"| DoH={'开' if browser.get('doh_enabled', False) else '关'}",
        f"解题通道: {solver.get('channel', 'llm_api')} | BaseURL={llm.get('base_url', '') or '(未设置)'} "
        f"| Model={llm.get('model', '') or '(未设置)'} | 推理深度={llm.get('reasoning_effort', '') or '-'}",
        f"API Key: {mask_secret(llm.get('api_key'))} | 网络={network.get('mode', 'system')}"
        + (f" ({network.get('proxy_url')})" if network.get("proxy_url") else ""),
        f"刷课: 静音={'开' if course.get('mute_video', True) else '关'} "
        f"| 随堂弹题={'开' if course.get('auto_answer_popup_quiz', True) else '关'} "
        f"| PPT等待={course.get('ppt_max_wait_sec', 5.0)}s",
        f"刷题: 自动交卷={'开' if quiz.get('auto_submit', True) else '关（提交前人工复核）'} "
        f"| 目标掌握度={quiz.get('mastery_target_pct', 85)}% "
        f"| 单节重试={quiz.get('max_retries_per_node', 3)} "
        f"| 解析自动入库={'开' if quiz.get('auto_harvest_review', True) else '关'}",
    ]
    return lines


def format_menu(
    snapshot: Dict[str, Any],
    cfg: Dict[str, Any],
    knowledge_stats: Optional[Dict[str, Any]] = None,
) -> str:
    """Plain-text idle menu body used by the Rich panel and offline tests."""
    browser = snapshot.get("browser", {}) or {}
    bank = snapshot.get("bank_stats", {}) or {}
    knowledge = knowledge_stats or {}
    open_text = "已连接" if browser.get("open") else "未连接"
    page_kind = browser.get("page_kind") or "none"
    page_title = browser.get("page_title") or "-"
    lines = [
        f"智慧树跨平台精简版 TUI  v{__version__}",
        "",
        "[当前状态]",
        f"  浏览器: {open_text} | 页面类型: {page_kind} | 标题: {page_title}",
        f"  页面地址: {browser.get('active_url') or '-'}",
        f"  题库统计: 已验证 {bank.get('verified', 0)} / 未验证 {bank.get('unverified', 0)} "
        f"/ 总计 {bank.get('total', 0)} | 知识文档 {knowledge.get('doc_count', 0)} "
        f"(切片 {knowledge.get('chunk_count', 0)})",
        "",
        "[配置摘要]",
    ]
    lines.extend(f"  {line}" for line in format_config_summary(cfg))
    lines.extend(
        [
            "",
            "[主菜单]",
            "  1. 打开 / 置前 Chrome",
            "  2. 刷新识别当前页面",
            "  3. 开始刷课（可覆盖静音 / 随堂弹题开关）",
            "  4. 当前卷全自动刷题（可选提交前人工复核）",
            "  5. 按总览/目录批量刷掌握度",
            "  6. 仅采集当前解析页入库",
            "  7. 配置与题库",
            "  8. 关闭浏览器",
            "  0. 退出",
        ]
    )
    return "\n".join(lines)


def format_status_lines(
    snapshot: Dict[str, Any],
    last_running_state: Optional[str] = None,
) -> List[str]:
    """Compact bottom status panel lines while a task is running/paused."""
    state = str(snapshot.get("engine_state", "IDLE") or "IDLE")
    human_reason = str(snapshot.get("human_reason", "") or "")
    browser = snapshot.get("browser", {}) or {}
    course = snapshot.get("course", {}) or {}
    quiz = snapshot.get("quiz", {}) or {}

    state_line = f"引擎状态: {state}"
    if state == "PAUSED" and last_running_state:
        state_line += f"（原任务 {last_running_state}）"
    lines = [state_line]

    if state == "WAITING_HUMAN":
        lines.append(f"人工处理: {human_reason or '等待人工确认'}")
        lines.append("处理完成后按 Enter 或 r 确认继续；按 s 停止任务")

    if browser.get("open"):
        title = browser.get("page_title") or "-"
        lines.append(
            f"浏览器: 已连接 | 页面: {browser.get('page_kind') or 'none'} | 标题: {title}"
        )
    else:
        lines.append("浏览器: 未连接")

    course_context = state == "RUNNING_COURSE" or any(
        course.get(key) for key in (
            "course_key", "current_leaf", "current_item", "done_leaves", "scanned_leaves", "total_leaves",
        )
    )
    if course_context:
        progress = course.get("video_progress") or {}
        ct, dur, pct = progress.get("ct", 0), progress.get("dur", 0), progress.get("pct", 0)
        lines.append(
            f"课程进度: 小节 {course.get('scanned_leaves', 0)}/{course.get('total_leaves', 0)} "
            f"| 已完成 {course.get('done_leaves', 0)} "
            f"| 当前小节: {course.get('current_leaf') or '-'} "
            f"| 当前资源: {course.get('current_item') or '-'}"
        )
        lines.append(
            f"视频进度: {format_seconds(ct)} / {format_seconds(dur)} ({pct}%)"
        )

    quiz_context = state in ("RUNNING_QUIZ", "RUNNING_MASTERY") or any(
        quiz.get(key) for key in (
            "mode", "node_name", "current_index", "total_questions", "bank_hits", "ai_solved", "last_source",
        )
    )
    if quiz_context:
        quiz_line = (
            f"题目进度: {quiz.get('current_index', 0)}/{quiz.get('total_questions', 0)} "
            f"| 命中题库: {quiz.get('bank_hits', 0)} | AI解题: {quiz.get('ai_solved', 0)}"
        )
        if quiz.get("mode"):
            quiz_line += f" | 模式: {quiz.get('mode')}"
        if quiz.get("node_name"):
            quiz_line += f" | 知识点: {quiz.get('node_name')}"
        lines.append(quiz_line)
        meta_parts: List[str] = []
        if quiz.get("last_source"):
            meta_parts.append(f"最近来源: {quiz.get('last_source')}")
        if quiz.get("mastery_pct") is not None:
            meta_parts.append(f"掌握度: {quiz.get('mastery_pct')}%")
        if quiz.get("max_attempts"):
            meta_parts.append(f"补刷轮次: {quiz.get('attempt_no', 0)}/{quiz.get('max_attempts')}")
        if meta_parts:
            lines.append(" | ".join(meta_parts))
        if quiz.get("last_question_preview"):
            lines.append(f"当前题目: {quiz.get('last_question_preview')}")
        if quiz.get("last_answer_preview"):
            lines.append(f"最近作答: {quiz.get('last_answer_preview')}")

    lines.append("快捷键: [p] 暂停/恢复  [s] 停止任务  [Enter/r] 人工处理完成继续  [Ctrl+C] 终止任务")
    return lines


def build_status_panel(
    snapshot: Dict[str, Any],
    last_running_state: Optional[str] = None,
) -> Panel:
    state = str(snapshot.get("engine_state", "IDLE") or "IDLE")
    lines = format_status_lines(snapshot, last_running_state)
    body = Text("\n".join(lines))
    if state == "WAITING_HUMAN":
        border = "bright_magenta"
        title = "等待人工处理"
    elif state == "PAUSED":
        border = "yellow"
        title = "已暂停"
    elif state == "ERROR":
        border = "red"
        title = "任务出错"
    else:
        border = "cyan"
        title = "任务运行中"
    return Panel(body, title=title, border_style=border, padding=(0, 1))


# ----------------------------------------------------------------------------
# Cross-platform non-blocking keyboard listener (POSIX termios / Windows msvcrt)
# ----------------------------------------------------------------------------
class KeyListener:
    """Non-blocking single-key reader; restores terminal mode cleanly on exit."""

    def __init__(self, stream: Any = None) -> None:
        self.stream = stream or sys.stdin
        self.fd: Optional[int] = None
        self._old_attrs: Any = None
        self._is_windows = os.name == "nt"
        self.enabled = False

    def __enter__(self) -> "KeyListener":
        self.start()
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.stop()

    def start(self) -> None:
        try:
            if not self.stream.isatty():
                return
            if self._is_windows:
                if msvcrt is not None:
                    self.enabled = True
                return
            if termios is None or tty is None:
                return
            fd = self.stream.fileno()
            old = termios.tcgetattr(fd)
            tty.setcbreak(fd)
            self.fd = fd
            self._old_attrs = old
            self.enabled = True
        except Exception:
            self.enabled = False
            self.fd = None
            self._old_attrs = None

    def stop(self) -> None:
        try:
            if (
                not self._is_windows
                and termios is not None
                and self.enabled
                and self.fd is not None
                and self._old_attrs is not None
            ):
                termios.tcsetattr(self.fd, termios.TCSADRAIN, self._old_attrs)
        except Exception:
            pass
        finally:
            self.enabled = False
            self.fd = None
            self._old_attrs = None

    def _poll_windows(self, timeout: float) -> Optional[str]:
        if msvcrt is None:
            time.sleep(max(0.0, timeout))
            return None
        deadline = time.monotonic() + max(0.0, timeout)
        while True:
            if msvcrt.kbhit():
                ch = msvcrt.getwch()
                if ch in ("\x00", "\xe0"):
                    if msvcrt.kbhit():
                        msvcrt.getwch()
                    return None
                if ch == "\x03":
                    raise KeyboardInterrupt
                if ch in ("\r", "\n"):
                    return "enter"
                return ch.lower() or None
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return None
            time.sleep(min(0.02, remaining))

    def poll(self, timeout: float = 0.15) -> Optional[str]:
        if not self.enabled:
            time.sleep(max(0.0, timeout))
            return None
        if self._is_windows:
            return self._poll_windows(timeout)
        if self.fd is None or select is None:
            time.sleep(max(0.0, timeout))
            return None
        try:
            ready, _, _ = select.select([self.fd], [], [], max(0.0, timeout))
        except (OSError, ValueError):
            return None
        if not ready:
            return None
        try:
            raw = os.read(self.fd, 1)
        except OSError:
            return None
        if not raw:
            return None
        if raw == b"\x03":
            raise KeyboardInterrupt
        if raw in (b"\r", b"\n"):
            return "enter"
        try:
            return raw.decode("utf-8", errors="ignore").lower() or None
        except Exception:
            return None


# ----------------------------------------------------------------------------
# Runtime wiring and interactive TUI application
# ----------------------------------------------------------------------------
def attach_engines(state: AppState, bus: Optional[EventBus] = None) -> None:
    """Create the browser/solver/engines on the shared AppState."""
    logger = bus or state.bus

    def warn(name: str, exc: Exception) -> None:
        logger.log("WARN", "tui", f"模块 {name} 不可用：{exc}")

    try:
        from app.browser import BrowserManager

        state.browser_manager = BrowserManager(state.config_mgr, state.bus, state)
    except Exception as exc:
        warn("browser", exc)

    try:
        from app.solver import QuestionSolver

        state.solver = QuestionSolver(state.db, state.bus)
    except Exception as exc:
        warn("solver", exc)

    try:
        from app.course_engine import CourseEngine

        if state.browser_manager is not None:
            state.course_engine = CourseEngine(
                state.browser_manager, state.db, state.bus, state,
                solver=state.solver, config_getter=state.config_mgr.get,
            )
    except Exception as exc:
        warn("course_engine", exc)

    try:
        from app.quiz_engine import QuizEngine

        if state.browser_manager is not None and state.solver is not None:
            state.quiz_engine = QuizEngine(
                state.browser_manager, state.solver, state.db, state.bus, state
            )
    except Exception as exc:
        warn("quiz_engine", exc)

    try:
        from app.review_harvester import ReviewHarvester

        if state.browser_manager is not None:
            state.review_harvester = ReviewHarvester(
                state.browser_manager, state.db, state.bus, state
            )
    except Exception as exc:
        warn("review_harvester", exc)

    try:
        from app.mastery_engine import MasteryEngine

        if (
            state.browser_manager is not None
            and state.quiz_engine is not None
            and state.review_harvester is not None
        ):
            state.mastery_engine = MasteryEngine(
                state.browser_manager,
                state.quiz_engine,
                state.review_harvester,
                state.db,
                state.bus,
                state,
            )
    except Exception as exc:
        warn("mastery_engine", exc)


class TuiApp:
    def __init__(
        self,
        config_mgr: Optional[ConfigManager] = None,
        db: Optional[Database] = None,
        bus: Optional[EventBus] = None,
        state: Optional[AppState] = None,
        console: Optional[Console] = None,
        input_func: Optional[Callable[[str], str]] = None,
        auto_attach: bool = True,
        queue_maxsize: int = 2000,
    ) -> None:
        self.config_mgr = config_mgr or ConfigManager()
        self.db = db or Database()
        self.bus = bus or EventBus(self.db)
        self.state = state or AppState(self.config_mgr, self.db, self.bus)
        if auto_attach and self.state.browser_manager is None:
            attach_engines(self.state)
        self.console = console or Console()
        self._input_func = input_func
        self.events: Queue = self.bus.subscribe(maxsize=queue_maxsize)
        self.last_running_state: Optional[str] = None
        self._last_browser_refresh = 0.0

    # ------------------------------ UI helpers ------------------------------
    def _prompt(self, prompt_text: str) -> str:
        if self._input_func is not None:
            return str(self._input_func(prompt_text)).strip()
        return str(self.console.input(prompt_text)).strip()

    def _ask(self, prompt_text: str, default: str = "") -> str:
        suffix = f"（默认 {default}）" if default != "" else ""
        try:
            value = self._prompt(f"{prompt_text}{suffix}: ")
        except (EOFError, KeyboardInterrupt):
            return default
        return value if value != "" else default

    def _ask_bool(self, prompt_text: str, default: bool) -> bool:
        hint = "[Y/n]" if default else "[y/N]"
        value = self._ask(f"{prompt_text} {hint}", "").lower()
        if not value:
            return default
        if value in ("y", "yes", "1", "true", "是", "开"):
            return True
        if value in ("n", "no", "0", "false", "否", "关"):
            return False
        return default

    def drain_events(self, print_logs: bool = True) -> None:
        while True:
            try:
                event = self.events.get_nowait()
            except Empty:
                break
            if event.get("type") == "log" and print_logs:
                self.console.print(format_log_line(event.get("data", {})))

    def render_idle(self) -> None:
        snapshot = self.state.snapshot()
        try:
            knowledge_stats = self.db.knowledge_stats()
        except Exception:
            knowledge_stats = {}
        body = Text(format_menu(snapshot, self.config_mgr.get(), knowledge_stats))
        self.console.print(Panel(body, title="智慧树 TUI", border_style="cyan", padding=(0, 1)))

    # --------------------------- Browser operations --------------------------
    def refresh_browser(self, quiet: bool = False) -> None:
        manager = self.state.browser_manager
        if manager is None:
            if not quiet:
                self.bus.log("ERROR", "tui", "浏览器控制器不可用，请检查 playwright 安装")
            return
        try:
            status = manager.detect_active_page()
            self.state.update_browser(status)
            if not quiet:
                self.bus.log(
                    "INFO", "tui",
                    f"当前页面：{status.get('page_kind', 'none')} | {status.get('page_title', '')}",
                )
        except Exception as exc:
            if not quiet:
                self.bus.log("ERROR", "tui", f"刷新页面识别失败：{exc}")

    def open_browser(self) -> None:
        manager = self.state.browser_manager
        if manager is None:
            self.bus.log("ERROR", "tui", "浏览器控制器不可用，请检查 playwright 安装")
            return
        cfg = self.config_mgr.get()
        self.state.update_browser({
            "profile_dir": str(self.config_mgr.resolve_profile_dir(cfg)),
            "direct_no_proxy": bool(cfg.get("browser", {}).get("direct_no_proxy", True)),
            "doh_enabled": bool(cfg.get("browser", {}).get("doh_enabled", False)),
        })
        with self.console.status("正在打开 / 置前 Chrome / 浏览器..."):
            try:
                res = manager.open(cfg)
                self.state.update_browser(res)
            except Exception as exc:
                self.bus.log("ERROR", "tui", str(exc))

    def close_browser(self) -> None:
        manager = self.state.browser_manager
        if manager is None:
            self.bus.log("ERROR", "tui", "浏览器控制器不可用")
            return
        try:
            res = manager.close()
            self.state.update_browser(res)
            self.bus.log("INFO", "tui", "已关闭浏览器")
        except Exception as exc:
            self.bus.log("ERROR", "tui", f"关闭浏览器失败：{exc}")

    # ----------------------------- Task control ------------------------------
    def pause_current_task(self) -> None:
        st = self.state
        cur = st.snapshot().get("engine_state")
        if st.mastery_engine is not None and getattr(st.mastery_engine, "is_active", lambda: False)():
            st.mastery_engine.pause()
        elif cur == "RUNNING_COURSE" and st.course_engine is not None:
            st.course_engine.pause()
        elif cur == "RUNNING_QUIZ" and st.quiz_engine is not None:
            st.quiz_engine.pause()
        else:
            st.request_pause()

    def resume_current_task(self) -> None:
        st = self.state
        if st.mastery_engine is not None and getattr(st.mastery_engine, "is_active", lambda: False)():
            st.mastery_engine.resume()
        elif st.quiz_engine is not None and getattr(st.quiz_engine, "is_active", lambda: False)():
            st.quiz_engine.resume()
        elif st.course_engine is not None:
            st.course_engine.resume()
        else:
            st.request_resume(self.last_running_state or "RUNNING_QUIZ")

    def stop_current_task(self) -> None:
        st = self.state
        try:
            if st.mastery_engine is not None and getattr(st.mastery_engine, "is_active", lambda: False)():
                st.mastery_engine.stop()
            if st.quiz_engine is not None:
                st.quiz_engine.stop()
            if st.course_engine is not None:
                st.course_engine.stop()
        finally:
            st.request_stop()

    def _handle_key(self, key: str) -> None:
        cur = self.state.snapshot().get("engine_state")
        if key == "p":
            if cur in ("RUNNING_COURSE", "RUNNING_QUIZ", "RUNNING_MASTERY"):
                self.pause_current_task()
                self.bus.log("INFO", "tui", "已暂停当前任务（按 p 恢复）")
            elif cur == "PAUSED":
                self.resume_current_task()
                self.bus.log("INFO", "tui", "已恢复当前任务")
        elif key == "s":
            if cur not in ("IDLE", "ERROR"):
                self.stop_current_task()
                self.bus.log("INFO", "tui", "已请求停止当前任务")
        elif key == "enter" or key == "r":
            if cur == "WAITING_HUMAN":
                self.resume_current_task()
                self.bus.log("INFO", "tui", "确认人工处理完成，继续任务")

    def run_task_screen(self) -> None:
        """Show scrolling logs above a Rich Live status panel until the task ends."""
        last_state: Optional[str] = None
        live = Live(
            build_status_panel(self.state.snapshot(), self.last_running_state),
            console=self.console,
            refresh_per_second=4,
            transient=True,
            vertical_overflow="visible",
        )
        keys = KeyListener()
        try:
            with keys:
                live.start()
                try:
                    while True:
                        self.drain_events(print_logs=True)
                        snapshot = self.state.snapshot()
                        cur = str(snapshot.get("engine_state", "IDLE"))
                        if cur in ("RUNNING_COURSE", "RUNNING_QUIZ", "RUNNING_MASTERY"):
                            self.last_running_state = cur
                        if cur == "WAITING_HUMAN" and last_state != "WAITING_HUMAN":
                            reason = snapshot.get("human_reason") or "请人工处理"
                            try:
                                sys.stdout.write("\a")
                                sys.stdout.flush()
                            except Exception:
                                pass
                            self.console.print(
                                Text(
                                    f"[HUMAN] 需要人工处理：{reason}（处理完成后按 Enter 或 r 继续）",
                                    style="bold magenta",
                                )
                            )
                        last_state = cur
                        live.update(build_status_panel(snapshot, self.last_running_state))
                        if cur in ("IDLE", "ERROR") and self.last_running_state is not None:
                            break
                        key = keys.poll(0.15)
                        if key:
                            self._handle_key(key)
                except KeyboardInterrupt:
                    self.stop_current_task()
                    self.bus.log("WARN", "tui", "收到 Ctrl+C，正在终止当前任务")
                    deadline = time.monotonic() + 3.0
                    while time.monotonic() < deadline:
                        self.drain_events(print_logs=True)
                        if self.state.snapshot().get("engine_state") in ("IDLE", "ERROR"):
                            break
                        time.sleep(0.1)
                finally:
                    self.drain_events(print_logs=True)
                    live.update(build_status_panel(self.state.snapshot(), self.last_running_state))
        finally:
            try:
                live.stop()
            except Exception:
                pass
            keys.stop()
            # A small final status line after leaving Live keeps the latest state visible.
            self.drain_events(print_logs=True)
            snap = self.state.snapshot()
            self.console.print(
                Panel(
                    Text("\n".join(format_status_lines(snap, self.last_running_state))),
                    title="任务结束",
                    border_style="green" if snap.get("engine_state") == "IDLE" else "red",
                    padding=(0, 1),
                )
            )

    def _launch_engine_start(self, start_fn: Callable[[], None], expected_state: str) -> bool:
        try:
            start_fn()
        except (ValueError, RuntimeError) as exc:
            self.bus.log("ERROR", "tui", str(exc))
            self.drain_events(print_logs=True)
            return False
        except Exception as exc:
            self.bus.log("ERROR", "tui", f"启动任务失败：{exc}")
            self.drain_events(print_logs=True)
            return False
        self.last_running_state = expected_state
        self.run_task_screen()
        return True

    # ------------------------------ Menu actions -----------------------------
    def action_start_course(self) -> None:
        if self.state.course_engine is None:
            self.bus.log("ERROR", "tui", "刷课引擎不可用，请检查依赖安装")
            return
        cfg = self.config_mgr.get()
        course_cfg = cfg.get("course", {}) or {}
        mute_video = self._ask_bool(
            "视频静音？", bool(course_cfg.get("mute_video", True))
        )
        auto_popup = self._ask_bool(
            "自动作答随堂弹题？", bool(course_cfg.get("auto_answer_popup_quiz", True))
        )
        overrides = build_course_overrides(mute_video, auto_popup)
        self._launch_engine_start(
            lambda: self.state.course_engine.start(self.config_mgr.get(), overrides),
            "RUNNING_COURSE",
        )

    def action_start_quiz(self) -> None:
        if self.state.quiz_engine is None:
            self.bus.log("ERROR", "tui", "刷题引擎不可用，请检查依赖安装")
            return
        cfg = self.config_mgr.get()
        quiz_cfg = cfg.get("quiz", {}) or {}
        default_manual = not bool(quiz_cfg.get("auto_submit", True))
        manual_review = self._ask_bool("提交前暂停人工复核？", default_manual)
        overrides = build_quiz_overrides(manual_review)
        self._launch_engine_start(
            lambda: self.state.quiz_engine.start_single(self.config_mgr.get(), overrides),
            "RUNNING_QUIZ",
        )

    def action_start_mastery(self) -> None:
        if self.state.mastery_engine is None:
            self.bus.log("ERROR", "tui", "掌握度批量引擎不可用，请检查依赖安装")
            return
        cfg = self.config_mgr.get()
        quiz_cfg = cfg.get("quiz", {}) or {}
        default_target = str(quiz_cfg.get("mastery_target_pct", 85))
        default_retries = str(quiz_cfg.get("max_retries_per_node", 3))
        raw_target = self._ask("目标掌握度 %", default_target)
        raw_retries = self._ask("单节最多重试次数", default_retries)
        try:
            overrides = build_mastery_overrides(raw_target, raw_retries)
        except ValueError as exc:
            self.bus.log("ERROR", "tui", str(exc))
            self.drain_events(print_logs=True)
            return
        updated = self.config_mgr.update({
            "quiz": {
                "mastery_target_pct": overrides["mastery_target_pct"],
                "max_retries_per_node": overrides["max_retries_per_node"],
            }
        })
        self.state.bus.log(
            "INFO", "tui",
            f"批量掌握度目标：{updated['quiz']['mastery_target_pct']}%，单节最多重试 "
            f"{updated['quiz']['max_retries_per_node']} 次",
        )
        self._launch_engine_start(
            lambda: self.state.mastery_engine.start(self.config_mgr.get(), overrides),
            "RUNNING_MASTERY",
        )

    def action_harvest_review(self) -> None:
        harvester = self.state.review_harvester
        if harvester is None:
            self.bus.log("ERROR", "tui", "解析采集引擎不可用，请检查依赖安装")
            return
        self.state.reset_controls_for_start()
        self.state.update_quiz({"mode": "harvest", "node_name": "", "current_index": 0, "total_questions": 0})
        self.state.set_engine_state("RUNNING_QUIZ")

        def worker() -> None:
            failed = False
            try:
                res = harvester.harvest_current_review("", "")
                self.bus.log(
                    "SUCCESS", "review",
                    f"解析采集完成：{res.get('harvested_count', 0)}/{res.get('total_questions', 0)} 题",
                )
            except Exception as exc:
                failed = True
                self.bus.log("ERROR", "review", f"采集解析页失败：{exc}")
            finally:
                self.state.update_quiz({"mode": ""})
                self.state.set_engine_state("ERROR" if failed else "IDLE")

        thread = threading.Thread(target=worker, name="review-harvest-tui", daemon=True)
        thread.start()
        self.last_running_state = "RUNNING_QUIZ"
        self.run_task_screen()

    def action_test_solver(self) -> None:
        if self.state.solver is None:
            self.bus.log("ERROR", "tui", "解题引擎不可用，请检查依赖安装")
            return
        sample = {
            "q_type": "single",
            "stem": "水的化学式是？",
            "options": [{"label": "A", "text": "H2O"}, {"label": "B", "text": "CO2"}],
            "blank_count": 0,
            "node_name": "连通性测试",
        }
        self.console.print("正在测试解题通道，请稍候...")
        try:
            with self.console.status("调用解题通道中..."):
                result = self.state.solver.solve(sample, self.config_mgr.get(), False)
            self.bus.log("SUCCESS", "solver", f"解题通道测试通过：{result}")
        except Exception as exc:
            self.bus.log("ERROR", "solver", f"解题通道测试失败：{exc}")
        self.drain_events(print_logs=True)

    def action_show_bank(self) -> None:
        bank = self.db.bank_stats()
        knowledge = self.db.knowledge_stats()
        lines = [
            f"题库总数: {bank.get('total', 0)}",
            f"已验证: {bank.get('verified', 0)}",
            f"未验证: {bank.get('unverified', 0)}",
            f"知识文档: {knowledge.get('doc_count', 0)} | 切片: {knowledge.get('chunk_count', 0)} "
            f"| 错题记录: {knowledge.get('wrong_attempt_count', 0)}",
            f"FTS5 可用: {'是' if knowledge.get('fts5_available') else '否'}",
            f"数据库路径: {self.db.db_path}",
            f"日志文件: {self.bus.app_log_path}",
        ]
        self.console.print(Panel(Text("\n".join(lines)), title="题库统计", border_style="cyan"))

    def action_config_menu(self) -> None:
        while True:
            cfg = self.config_mgr.get()
            lines = ["[配置与题库]"] + ["  " + line for line in format_config_summary(cfg)]
            lines.extend([
                "",
                "  1. 修改 LLM API Base URL",
                "  2. 修改 LLM API Key",
                "  3. 修改 LLM Model",
                "  4. 修改推理深度 (reasoning_effort)",
                "  5. 修改解题网络模式 / 代理",
                "  6. 修改浏览器 channel (chrome/msedge/chromium)",
                "  7. 修改解题通道 (llm_api/agent)",
                "  8. 测试解题通道",
                "  9. 查看题库统计",
                "  0. 返回主菜单",
            ])
            self.console.print(Panel(Text("\n".join(lines)), title="配置与题库", border_style="cyan"))
            choice = self._ask("请选择 [0-9]", "0")
            try:
                llm = cfg.get("solver", {}).get("llm_api", {}) or {}
                network = cfg.get("solver", {}).get("network", {}) or {}
                if choice == "1":
                    value = self._ask("LLM API Base URL", llm.get("base_url", ""))
                    update_config_values(self.config_mgr, base_url=value)
                elif choice == "2":
                    value = self._ask("LLM API Key（留空则清除）", "")
                    if str(value).strip() == "":
                        value = ""
                    update_config_values(self.config_mgr, api_key=value)
                elif choice == "3":
                    value = self._ask("LLM Model", llm.get("model", ""))
                    update_config_values(self.config_mgr, model=value)
                elif choice == "4":
                    value = self._ask(
                        "推理深度 (low/medium/high)",
                        llm.get("reasoning_effort", "low"),
                    )
                    update_config_values(self.config_mgr, reasoning_effort=value)
                elif choice == "5":
                    mode = self._ask(
                        "网络模式 (direct/system/custom)", network.get("mode", "direct")
                    )
                    proxy = network.get("proxy_url", "")
                    if mode.strip().lower() == "custom":
                        proxy = self._ask("代理地址 proxy_url", proxy)
                    update_config_values(
                        self.config_mgr, network_mode=mode, proxy_url=proxy
                    )
                elif choice == "6":
                    browser_cfg = cfg.get("browser", {}) or {}
                    default_channel = (
                        browser_cfg.get("channel") or browser_cfg.get("edge_channel") or "chrome"
                    )
                    channel = self._ask(
                        "浏览器 channel (chrome/msedge/chromium)", default_channel
                    )
                    update_config_values(self.config_mgr, browser_channel=channel)
                elif choice == "7":
                    channel = self._ask(
                        "解题通道 (llm_api/agent)",
                        cfg.get("solver", {}).get("channel", "llm_api"),
                    )
                    update_config_values(self.config_mgr, solver_channel=channel)
                elif choice == "8":
                    self.action_test_solver()
                    continue
                elif choice == "9":
                    self.action_show_bank()
                    continue
                elif choice == "0":
                    return
                else:
                    self.bus.log("WARN", "tui", "无效选项，请输入 0-9")
                    self.drain_events(print_logs=True)
                    continue
                self.bus.log("INFO", "tui", "配置已保存")
            except ValueError as exc:
                self.bus.log("ERROR", "tui", str(exc))
            self.drain_events(print_logs=True)

    # --------------------------------- Main ----------------------------------
    def shutdown(self) -> None:
        snap = self.state.snapshot()
        if snap.get("engine_state") not in ("IDLE", "ERROR"):
            try:
                self.stop_current_task()
            except Exception:
                pass
        manager = self.state.browser_manager
        if manager is not None and snap.get("browser", {}).get("open"):
            try:
                manager.close()
            except Exception:
                pass
        try:
            self.bus.unsubscribe(self.events)
        except Exception:
            pass

    def run(self) -> int:
        self.bus.log("INFO", "tui", f"智慧树跨平台 TUI 已启动（v{__version__}）")
        try:
            while True:
                self.drain_events(print_logs=True)
                self.render_idle()
                try:
                    choice = self._prompt("请选择操作 [0-8]: ")
                except EOFError:
                    choice = "0"
                except KeyboardInterrupt:
                    self.console.print("\n收到 Ctrl+C，退出。")
                    choice = "0"
                if choice == "0" or choice.lower() in ("q", "quit", "exit"):
                    break
                if choice == "1":
                    self.open_browser()
                elif choice == "2":
                    self.refresh_browser()
                elif choice == "3":
                    self.action_start_course()
                elif choice == "4":
                    self.action_start_quiz()
                elif choice == "5":
                    self.action_start_mastery()
                elif choice == "6":
                    self.action_harvest_review()
                elif choice == "7":
                    self.action_config_menu()
                elif choice == "8":
                    self.close_browser()
                else:
                    self.bus.log("WARN", "tui", "无效选项，请输入 0-8")
                self.drain_events(print_logs=True)
        finally:
            self.drain_events(print_logs=True)
            self.shutdown()
        self.console.print("已退出智慧树 TUI。")
        return 0


def main() -> int:
    console = Console()
    try:
        app = TuiApp(console=console)
        return app.run()
    except KeyboardInterrupt:
        console.print("\n已退出智慧树 TUI。")
        return 0
    except Exception as exc:
        console.print(f"[bold red]启动失败：{exc}[/bold red]")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
