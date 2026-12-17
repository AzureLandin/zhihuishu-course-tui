from __future__ import annotations

import copy
import threading
from typing import Any, Dict, Optional

from app.config import ConfigManager
from app.db import Database
from app.events import EventBus


class StageNotReadyError(RuntimeError):
    """Raised when invoking an engine capability scheduled for a later stage."""


class AppState:
    """Thread-safe shared runtime state and human-intervention pause gate."""

    def __init__(self, config_mgr: ConfigManager, db: Database, bus: EventBus) -> None:
        self.config_mgr = config_mgr
        self.db = db
        self.bus = bus
        self._lock = threading.RLock()

        # Pause / resume / stop synchronization primitives for worker engines
        self._resume_event = threading.Event()
        self._resume_event.set()
        self._stop_event = threading.Event()

        self._engine_state = "IDLE"
        self._human_reason = ""
        self._browser: Dict[str, Any] = {
            "open": False,
            "active_url": "",
            "page_kind": "none",
            "page_title": "",
            "profile_dir": str(config_mgr.resolve_profile_dir()),
            "direct_no_proxy": bool(config_mgr.get().get("browser", {}).get("direct_no_proxy", True)),
            "doh_enabled": bool(config_mgr.get().get("browser", {}).get("doh_enabled", False)),
        }
        self._course: Dict[str, Any] = {
            "course_key": "",
            "total_leaves": 0,
            "scanned_leaves": 0,
            "done_leaves": 0,
            "current_leaf": "",
            "current_item": "",
            "current_item_type": "",
            "video_progress": {"ct": 0, "dur": 0, "pct": 0},
        }
        self._quiz: Dict[str, Any] = {
            "mode": "",
            "node_name": "",
            "current_index": 0,
            "total_questions": 0,
            "bank_hits": 0,
            "ai_solved": 0,
            "last_question_preview": "",
            "last_answer_preview": "",
            "last_source": "",
            "mastery_pct": None,
            "attempt_no": 0,
            "max_attempts": 0,
        }

        # Pluggable engine slots populated in Stage 1 / 2 / 3
        self.browser_manager: Any = None
        self.course_engine: Any = None
        self.solver: Any = None
        self.quiz_engine: Any = None
        self.review_harvester: Any = None
        self.mastery_engine: Any = None

    def snapshot(self) -> Dict[str, Any]:
        with self._lock:
            return {
                "engine_state": self._engine_state,
                "human_reason": self._human_reason,
                "browser": copy.deepcopy(self._browser),
                "course": copy.deepcopy(self._course),
                "quiz": copy.deepcopy(self._quiz),
                "bank_stats": self.db.bank_stats(),
            }

    def set_engine_state(self, state: str, human_reason: str = "") -> None:
        with self._lock:
            self._engine_state = state
            self._human_reason = human_reason
        self.bus.emit_status(self.snapshot())

    def update_browser(self, patch: Dict[str, Any]) -> None:
        with self._lock:
            self._browser.update(patch)
        self.bus.emit_status(self.snapshot())

    def update_course(self, patch: Dict[str, Any]) -> None:
        with self._lock:
            self._course.update(patch)
        self.bus.emit_status(self.snapshot())

    def update_quiz(self, patch: Dict[str, Any]) -> None:
        with self._lock:
            self._quiz.update(patch)
        self.bus.emit_status(self.snapshot())

    def reset_controls_for_start(self) -> None:
        self._stop_event.clear()
        self._resume_event.set()

    def request_pause(self) -> None:
        self._resume_event.clear()
        with self._lock:
            if self._engine_state.startswith("RUNNING_"):
                self._engine_state = "PAUSED"
        self.bus.emit_status(self.snapshot())

    def enter_waiting_human(self, reason: str, action_hint: Optional[str] = None) -> None:
        """Pause execution on RedLine or manual review without closing browser."""
        self._resume_event.clear()
        with self._lock:
            self._engine_state = "WAITING_HUMAN"
            self._human_reason = reason
        self.bus.log("HUMAN", "system", f"需要人工处理：{reason}")
        self.bus.emit_human_required(
            reason,
            action_hint or "请在 Chrome / 浏览器窗口手动处理后按 Enter 或 r 继续。",
        )
        self.bus.emit_status(self.snapshot())

    def request_resume(self, target_running_state: Optional[str] = None) -> None:
        with self._lock:
            if target_running_state:
                self._engine_state = target_running_state
            self._human_reason = ""
        self._resume_event.set()
        self.bus.emit_status(self.snapshot())

    def request_stop(self) -> None:
        self._stop_event.set()
        self._resume_event.set()
        with self._lock:
            if self._engine_state not in ("IDLE", "ERROR"):
                self._engine_state = "STOPPING"
            self._human_reason = ""
        self.bus.emit_status(self.snapshot())

    def is_stop_requested(self) -> bool:
        return self._stop_event.is_set()

    def wait_if_paused(self, poll_sec: float = 0.25) -> bool:
        """Block while paused/waiting_human; returns False if stop was requested."""
        while not self._resume_event.is_set():
            if self._stop_event.is_set():
                return False
            self._resume_event.wait(timeout=poll_sec)
        return not self._stop_event.is_set()
