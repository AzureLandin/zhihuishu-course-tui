from __future__ import annotations

import importlib.util
import io
import json
import os
import subprocess
import sys
import tempfile
try:
    import termios
except ImportError:
    termios = None  # type: ignore[assignment]
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

MISSING_DEPS = [
    name for name in ("rich", "playwright", "pydantic", "httpx", "pypdf")
    if importlib.util.find_spec(name) is None
]
HAS_DEPS = not MISSING_DEPS
SKIP_REASON = f"缺少运行依赖: {', '.join(MISSING_DEPS)}（请先安装 requirements.txt）"


class ImportDependencyTest(unittest.TestCase):
    def test_core_modules_import_without_fastapi_uvicorn_websockets(self) -> None:
        if not HAS_DEPS:
            self.skipTest(SKIP_REASON)
        script = r"""
import importlib
import sys

BLOCKED = {"fastapi", "uvicorn", "websockets"}

class Blocker:
    def find_spec(self, fullname, path=None, target=None):
        if fullname.split(".", 1)[0] in BLOCKED:
            raise ModuleNotFoundError(f"blocked in test: {fullname}")
        return None

sys.meta_path.insert(0, Blocker())
modules = [
    "app.events", "app.config", "app.state", "app.browser",
    "app.course_engine", "app.fusion_course", "app.popup_quiz",
    "app.quiz_engine", "app.mastery_engine", "app.review_harvester",
    "app.solver", "app.db", "app.direct_proxy", "app.tui", "main", "tui",
]
for name in modules:
    importlib.import_module(name)
    print("OK", name)
for name in BLOCKED:
    assert name not in sys.modules, f"{name} should not be imported"
"""
        proc = subprocess.run(
            [sys.executable, "-c", script],
            cwd=str(ROOT),
            capture_output=True,
            text=True,
            env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"},
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        for name in (
            "app.events", "app.config", "app.state", "app.browser",
            "app.course_engine", "app.fusion_course", "app.popup_quiz",
            "app.quiz_engine", "app.mastery_engine", "app.review_harvester",
            "app.solver", "app.db", "app.tui",
        ):
            self.assertIn(f"OK {name}", proc.stdout)

    def test_requirements_do_not_require_web_stack(self) -> None:
        text = (ROOT / "requirements.txt").read_text(encoding="utf-8")
        for forbidden in ("fastapi", "uvicorn", "websockets"):
            self.assertNotIn(forbidden, text)
        for required in ("playwright", "pydantic", "httpx", "pypdf", "rich"):
            self.assertIn(required, text)


@unittest.skipUnless(HAS_DEPS, SKIP_REASON)
class ConfigTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.tmpdir = Path(self.tmp.name)
        self.runtime = self.tmpdir / "data" / "config.json"

    def test_default_config_on_macos_uses_posix_profile_and_chrome(self) -> None:
        from app.config import PROJECT_ROOT, ConfigManager, resolve_browser_channel

        mgr = ConfigManager(runtime_path=self.runtime)
        cfg = mgr.get()
        self.assertEqual(cfg["browser"]["local_profile_dir"], "data/browser-profile")
        self.assertEqual(cfg["browser"]["edge_channel"], "chrome")
        if sys.platform == "darwin":
            self.assertEqual(resolve_browser_channel(cfg["browser"]), "chrome")
            self.assertEqual(mgr.resolve_browser_channel(), "chrome")
        profile = mgr.resolve_profile_dir(cfg)
        self.assertEqual(profile.parts[-2:], ("data", "browser-profile"))
        self.assertTrue(profile.exists())
        self.assertEqual(profile, PROJECT_ROOT / "data" / "browser-profile")

    def test_legacy_backslash_profile_is_normalized(self) -> None:
        from app.config import ConfigManager, normalize_profile_dir, PROJECT_ROOT

        self.assertEqual(normalize_profile_dir("data\\edge-profile"), "data/edge-profile")
        self.assertEqual(normalize_profile_dir(""), "data/browser-profile")
        default_data = json.loads((PROJECT_ROOT / "config.default.json").read_text(encoding="utf-8"))
        default_data["browser"]["local_profile_dir"] = "data\\edge-profile"
        default_path = self.tmpdir / "old-default.json"
        default_path.write_text(json.dumps(default_data, ensure_ascii=False), encoding="utf-8")
        mgr = ConfigManager(default_path=default_path, runtime_path=self.runtime)
        self.assertEqual(mgr.get()["browser"]["local_profile_dir"], "data/edge-profile")
        # An already persisted runtime config with backslashes is normalized on load too.
        saved = mgr.get()
        saved["browser"]["local_profile_dir"] = "data\\edge-profile"
        self.runtime.write_text(json.dumps(saved, ensure_ascii=False), encoding="utf-8")
        mgr2 = ConfigManager(default_path=default_path, runtime_path=self.runtime)
        self.assertEqual(mgr2.get()["browser"]["local_profile_dir"], "data/edge-profile")
        abs_old = str(self.tmpdir / "legacy" / "profile")
        legacy_cfg = {"browser": {"local_profile_dir": abs_old.replace("/", "\\")}}
        resolved = mgr2.resolve_profile_dir(legacy_cfg)
        self.assertEqual(resolved, self.tmpdir / "legacy" / "profile")
        self.assertTrue(resolved.exists())

    def test_browser_channel_variants_and_direct_env(self) -> None:
        from app.config import (
            ConfigManager, build_direct_env, build_solver_env, resolve_browser_channel,
        )

        self.assertEqual(resolve_browser_channel({"edge_channel": "chrome"}), "chrome")
        self.assertEqual(resolve_browser_channel({"channel": "msedge"}), "msedge")
        self.assertEqual(resolve_browser_channel({"channel": "chrome", "edge_channel": "msedge"}), "chrome")
        self.assertIsNone(resolve_browser_channel({"edge_channel": "chromium"}))
        self.assertEqual(resolve_browser_channel({}, platform="darwin"), "chrome")
        self.assertEqual(resolve_browser_channel({}, platform="win32"), "msedge")

        mgr = ConfigManager(runtime_path=self.runtime)
        updated = mgr.update({"browser": {"channel": "chromium"}})
        self.assertIsNone(mgr.resolve_browser_channel(updated))
        reloaded = ConfigManager(runtime_path=self.runtime)
        self.assertEqual(reloaded.get()["browser"]["channel"], "chromium")

        base = {"HTTP_PROXY": "http://127.0.0.1:7890", "HTTPS_PROXY": "http://127.0.0.1:7890",
                "NO_PROXY": "example.com", "PATH": "/usr/bin"}
        direct = build_direct_env(base)
        self.assertNotIn("HTTP_PROXY", direct)
        self.assertNotIn("HTTPS_PROXY", direct)
        self.assertEqual(direct["NO_PROXY"], "127.0.0.1,localhost")
        custom = build_solver_env({"mode": "custom", "proxy_url": "http://127.0.0.1:7891"}, base)
        self.assertEqual(custom["HTTPS_PROXY"], "http://127.0.0.1:7891")
        stripped = build_solver_env({"mode": "direct"}, base)
        self.assertNotIn("HTTP_PROXY", stripped)


@unittest.skipUnless(HAS_DEPS, SKIP_REASON)
class EventBusAndStateTest(unittest.TestCase):
    def setUp(self) -> None:
        from app.config import ConfigManager
        from app.db import Database
        from app.events import EventBus

        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.tmpdir = Path(self.tmp.name)
        self.cfg = ConfigManager(runtime_path=self.tmpdir / "config.json")
        self.db = Database(self.tmpdir / "zhs.db")
        self.log_dir = self.tmpdir / "logs"
        self.bus = EventBus(self.db, log_dir=self.log_dir, max_file_bytes=180, backup_count=2)

    def test_event_bus_thread_safety_redaction_and_rotation(self) -> None:
        from app.events import redact_log_text, EventBus

        queue = self.bus.subscribe()
        secret = "sk-1234567890ABCDEF"
        threads_count, per_thread = 6, 4

        def worker(idx: int) -> None:
            for j in range(per_thread):
                self.bus.log("INFO", "test", f"t{idx}-{j} api_key={secret} token=abc123")

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(threads_count)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.bus.emit_status({"engine_state": "RUNNING_QUIZ"})
        self.bus.emit_human_required("需要验证码")

        events = []
        while not queue.empty():
            events.append(queue.get_nowait())
        logs = [e for e in events if e["type"] == "log"]
        self.assertEqual(len(logs), threads_count * per_thread)
        for event in logs:
            self.assertNotIn(secret, event["data"]["message"])
            self.assertIn("***", event["data"]["message"])
        self.assertTrue(any(e["type"] == "status" for e in events))
        human = next(e for e in events if e["type"] == "human_required")
        self.assertEqual(human["data"]["reason"], "需要验证码")
        self.assertIn("Chrome / 浏览器", human["data"]["action_hint"])
        self.assertNotIn("Edge", human["data"]["action_hint"])

        recent = self.bus.get_recent_logs(limit=5)
        self.assertEqual(len(recent), 5)
        self.assertNotIn(secret, self.log_dir.joinpath("app.log").read_text(encoding="utf-8"))
        self.assertIn("api_key=***", self.log_dir.joinpath("app.log").read_text(encoding="utf-8"))
        self.assertEqual(redact_log_text("Authorization: Bearer secret-token"), "Authorization: Bearer ***")
        self.assertTrue((self.log_dir / "app.log.1").exists(), "app.log should rotate once over max bytes")

        self.bus.unsubscribe(queue)
        self.assertEqual(self.bus.subscriber_count(), 0)
        self.bus.log("INFO", "test", "after unsubscribe")
        self.assertTrue(queue.empty())

        # Small bounded queue drops old entries without blocking the logger.
        bounded = EventBus(self.db, log_dir=self.tmpdir / "logs2")
        q2 = bounded.subscribe(maxsize=2)
        for i in range(5):
            bounded.emit_status({"n": i})
        self.assertEqual(q2.qsize(), 2)

    def test_state_pause_waiting_human_resume_stop_flow(self) -> None:
        from app.state import AppState

        state = AppState(self.cfg, self.db, self.bus)
        queue = self.bus.subscribe()
        self.assertEqual(state.snapshot()["engine_state"], "IDLE")

        state.reset_controls_for_start()
        state.set_engine_state("RUNNING_COURSE")
        state.update_course({"current_leaf": "第一小节", "total_leaves": 3})
        state.update_quiz({"current_index": 1, "total_questions": 5})
        state.request_pause()
        self.assertEqual(state.snapshot()["engine_state"], "PAUSED")

        timer = threading.Timer(0.08, lambda: state.request_resume("RUNNING_COURSE"))
        timer.start()
        self.assertTrue(state.wait_if_paused(poll_sec=0.02))
        timer.join()
        self.assertEqual(state.snapshot()["engine_state"], "RUNNING_COURSE")

        state.enter_waiting_human("需要安全验证")
        snap = state.snapshot()
        self.assertEqual(snap["engine_state"], "WAITING_HUMAN")
        self.assertEqual(snap["human_reason"], "需要安全验证")

        timer = threading.Timer(0.08, lambda: state.request_resume("RUNNING_COURSE"))
        timer.start()
        self.assertTrue(state.wait_if_paused(poll_sec=0.02))
        timer.join()
        self.assertEqual(state.snapshot()["engine_state"], "RUNNING_COURSE")
        self.assertEqual(state.snapshot()["human_reason"], "")

        state.request_pause()
        state.request_stop()
        self.assertEqual(state.snapshot()["engine_state"], "STOPPING")
        self.assertTrue(state.is_stop_requested())
        self.assertFalse(state.wait_if_paused(poll_sec=0.01))

        state.reset_controls_for_start()
        self.assertFalse(state.is_stop_requested())
        self.assertTrue(state.wait_if_paused(poll_sec=0.01))

        events = []
        while not queue.empty():
            events.append(queue.get_nowait())
        self.assertTrue(any(e["type"] == "status" for e in events))
        human = next(e for e in events if e["type"] == "human_required")
        self.assertEqual(human["data"]["reason"], "需要安全验证")
        human_logs = [e for e in events if e["type"] == "log" and e["data"]["level"] == "HUMAN"]
        self.assertTrue(human_logs)


class _FakePage:
    def __init__(self, url: str = "https://www.zhihuishu.com/", title: str = "智慧树") -> None:
        self.url = url
        self._title = title

    def is_closed(self) -> bool:
        return False

    def title(self) -> str:
        return self._title

    def on(self, *_args, **_kwargs) -> None:
        pass

    def goto(self, *_args, **_kwargs) -> None:
        pass


class _FakeContext:
    def __init__(self) -> None:
        self.pages = [_FakePage()]
        self._handlers = {}

    def on(self, event: str, handler) -> None:
        self._handlers[event] = handler

    def close(self) -> None:
        pass


class _FakeChromium:
    def __init__(self) -> None:
        self.calls = []

    def launch_persistent_context(self, **kwargs):
        self.calls.append(kwargs)
        return _FakeContext()


class _FakePlaywright:
    def __init__(self) -> None:
        self.chromium = _FakeChromium()

    def stop(self) -> None:
        pass


@unittest.skipUnless(HAS_DEPS, SKIP_REASON)
class BrowserAdapterTest(unittest.TestCase):
    def test_browser_manager_uses_chrome_channel_and_persistent_profile(self) -> None:
        from app.browser import BrowserManager
        from app.config import ConfigManager
        from app.db import Database
        from app.events import EventBus
        from app.state import AppState

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        tmpdir = Path(tmp.name)
        default = json.loads((ROOT / "config.default.json").read_text(encoding="utf-8"))
        default["browser"]["local_profile_dir"] = str(tmpdir / "browser-profile")
        default["browser"]["direct_no_proxy"] = False
        default["browser"]["doh_enabled"] = False
        default_path = tmpdir / "config.default.json"
        default_path.write_text(json.dumps(default, ensure_ascii=False), encoding="utf-8")
        cfg_mgr = ConfigManager(default_path=default_path, runtime_path=tmpdir / "runtime.json")
        db = Database(tmpdir / "zhs.db")
        bus = EventBus(db, log_dir=tmpdir / "logs")
        state = AppState(cfg_mgr, db, bus)

        for channel, expected in (("chrome", "chrome"), ("msedge", "msedge"), ("chromium", None)):
            cfg_mgr.update({"browser": {"edge_channel": channel, "channel": channel}})
            manager = BrowserManager(cfg_mgr, bus, state)
            fake = _FakePlaywright()
            manager._playwright = fake
            status = manager.open(cfg_mgr.get())
            self.assertTrue(status["open"])
            call = fake.chromium.calls[0]
            self.assertEqual(call["channel"], expected)
            self.assertEqual(call["user_data_dir"], str(tmpdir / "browser-profile"))
            self.assertTrue(call["headless"] is False)
            main_thread_id = threading.get_ident()
            worker_id = manager.run_in_thread(threading.get_ident)
            self.assertNotEqual(worker_id, main_thread_id)
            manager.close()
            self.assertFalse(manager.get_status()["open"])

    def test_classify_url_and_launch_args(self) -> None:
        from app.browser import build_launch_args, classify_url, shared_course_id

        self.assertEqual(classify_url("https://studyh5.zhihuishu.com/learnPage/abc"), "course")
        self.assertEqual(classify_url("https://wisdom-mooc.zhihuishu.com/study/index?recruitAndCourseId=42"), "shared_course")
        self.assertEqual(shared_course_id("https://wisdom-mooc.zhihuishu.com/study/index?recruitAndCourseId=42"), "42")
        self.assertEqual(classify_url("https://fusioncourseh5.zhihuishu.com/stuStudy/aiStudy?recruitAndCourseId=1"), "fusion_course")
        self.assertEqual(classify_url("https://exam.zhihuishu.com/studentReviewTestOrExam/x"), "quiz")
        self.assertIn("--no-proxy-server", build_launch_args({"direct_no_proxy": True}))
        self.assertIn("--proxy-server=http://127.0.0.1:9999", build_launch_args({}, "http://127.0.0.1:9999"))


@unittest.skipUnless(HAS_DEPS, SKIP_REASON)
class TuiFormattingAndConfigTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.tmpdir = Path(self.tmp.name)

    def _snapshot(self) -> dict:
        return {
            "engine_state": "RUNNING_QUIZ",
            "human_reason": "",
            "browser": {
                "open": True, "active_url": "https://exam.zhihuishu.com/studentReviewTestOrExam/x",
                "page_kind": "quiz", "page_title": "知识点测试",
            },
            "course": {
                "course_key": "c1", "total_leaves": 4, "scanned_leaves": 2, "done_leaves": 1,
                "current_leaf": "第一小节", "current_item": "视频1",
                "video_progress": {"ct": 60, "dur": 120, "pct": 50.0},
            },
            "quiz": {
                "mode": "single", "node_name": "第一知识点", "current_index": 2,
                "total_questions": 5, "bank_hits": 1, "ai_solved": 3, "last_source": "llm_api",
                "mastery_pct": 80.0, "attempt_no": 1, "max_attempts": 3,
                "last_question_preview": "水的化学式是？", "last_answer_preview": "A",
            },
            "bank_stats": {"total": 12, "verified": 9, "unverified": 3},
        }

    def test_status_formatting_all_states(self) -> None:
        from app.tui import build_status_panel, format_seconds, format_status_lines

        self.assertEqual(format_seconds(0), "00:00")
        self.assertEqual(format_seconds(65), "01:05")
        self.assertEqual(format_seconds(3661), "01:01:01")

        snap = self._snapshot()
        lines = format_status_lines(snap)
        joined = "\n".join(lines)
        self.assertIn("RUNNING_QUIZ", joined)
        self.assertIn("2/5", joined)
        self.assertIn("命中题库: 1", joined)
        self.assertIn("AI解题: 3", joined)
        self.assertIn("01:00 / 02:00 (50.0%)", joined)
        self.assertIn("第一小节", joined)
        self.assertIn("[p] 暂停/恢复", joined)
        self.assertIn("[s] 停止任务", joined)
        self.assertIn("[Enter/r]", joined)

        snap["engine_state"] = "RUNNING_COURSE"
        self.assertIn("RUNNING_COURSE", "\n".join(format_status_lines(snap)))

        snap["engine_state"] = "RUNNING_MASTERY"
        self.assertIn("RUNNING_MASTERY", "\n".join(format_status_lines(snap)))

        snap["engine_state"] = "PAUSED"
        paused = "\n".join(format_status_lines(snap, "RUNNING_QUIZ"))
        self.assertIn("PAUSED", paused)
        self.assertIn("RUNNING_QUIZ", paused)

        snap["engine_state"] = "WAITING_HUMAN"
        snap["human_reason"] = "检测到安全验证"
        waiting = "\n".join(format_status_lines(snap))
        self.assertIn("WAITING_HUMAN", waiting)
        self.assertIn("检测到安全验证", waiting)
        self.assertIn("Enter 或 r", waiting)

        panel = build_status_panel(self._snapshot(), "RUNNING_QUIZ")
        self.assertEqual(panel.title, "任务运行中")

    def test_menu_and_overrides(self) -> None:
        from app.config import ConfigManager
        from app.tui import (
            build_course_overrides, build_mastery_overrides, build_quiz_overrides,
            format_config_summary, format_menu, format_log_line, mask_secret,
        )

        cfg = ConfigManager(runtime_path=self.tmpdir / "config.json").get()
        cfg["solver"]["llm_api"]["api_key"] = "sk-super-secret-123456"
        text = format_menu(self._snapshot(), cfg, {"doc_count": 3, "chunk_count": 17})
        for expected in (
            "1. 打开 / 置前 Chrome", "2. 刷新识别当前页面", "3. 开始刷课",
            "4. 当前卷全自动刷题", "5. 按总览/目录批量刷掌握度",
            "6. 仅采集当前解析页入库", "7. 配置与题库", "8. 关闭浏览器", "0. 退出",
            "已连接", "quiz", "知识点测试", "已验证 9", "未验证 3", "知识文档 3",
        ):
            self.assertIn(expected, text)
        self.assertNotIn("sk-super-secret-123456", text)
        summary = "\n".join(format_config_summary(cfg))
        self.assertIn("channel=chrome", summary)
        self.assertIn("deepseek-flash", summary)
        self.assertIn("***", summary)
        self.assertEqual(mask_secret(""), "(未设置)")
        self.assertEqual(mask_secret("12345678"), "********")

        self.assertEqual(build_course_overrides(False, True),
                         {"mute_video": False, "auto_answer_popup_quiz": True})
        self.assertEqual(build_quiz_overrides(True), {"auto_submit": False})
        self.assertEqual(build_quiz_overrides(False), {"auto_submit": True})
        self.assertEqual(build_mastery_overrides("90", "4"),
                         {"mastery_target_pct": 90.0, "max_retries_per_node": 4})
        with self.assertRaises(ValueError):
            build_mastery_overrides("101", "1")
        with self.assertRaises(ValueError):
            build_mastery_overrides("85", "0")

        line = format_log_line({"ts": "2026-01-01 10:00:00", "level": "WARN", "module": "quiz", "message": "测试"})
        self.assertIn("[WARN]", line.plain)
        self.assertIn("[quiz]", line.plain)
        self.assertIn("测试", line.plain)

    def test_config_update_helper_persistence(self) -> None:
        from app.config import ConfigManager
        from app.tui import update_config_values

        runtime = self.tmpdir / "config.json"
        mgr = ConfigManager(runtime_path=runtime)
        updated = update_config_values(
            mgr,
            base_url="https://api.example.com/v1",
            api_key="sk-test-key",
            model="test-model",
            reasoning_effort="HIGH",
            network_mode="direct",
            browser_channel="msedge",
            solver_channel="llm_api",
        )
        self.assertEqual(updated["solver"]["llm_api"]["base_url"], "https://api.example.com/v1")
        self.assertEqual(updated["solver"]["llm_api"]["api_key"], "sk-test-key")
        self.assertEqual(updated["solver"]["llm_api"]["model"], "test-model")
        self.assertEqual(updated["solver"]["llm_api"]["reasoning_effort"], "high")
        self.assertEqual(updated["solver"]["network"]["mode"], "direct")
        self.assertEqual(updated["solver"]["channel"], "llm_api")
        self.assertEqual(updated["browser"]["edge_channel"], "msedge")
        self.assertEqual(updated["browser"]["channel"], "msedge")
        self.assertEqual(mgr.resolve_browser_channel(), "msedge")
        reloaded = ConfigManager(runtime_path=runtime)
        self.assertEqual(reloaded.get()["solver"]["llm_api"]["model"], "test-model")

        update_config_values(mgr, browser_channel="chromium")
        self.assertIsNone(mgr.resolve_browser_channel())
        update_config_values(mgr, network_mode="custom", proxy_url="http://127.0.0.1:7890")
        self.assertEqual(mgr.get()["solver"]["network"]["proxy_url"], "http://127.0.0.1:7890")
        with self.assertRaises(ValueError):
            update_config_values(mgr, browser_channel="firefox")
        with self.assertRaises(ValueError):
            update_config_values(mgr, network_mode="custom", proxy_url="")
        with self.assertRaises(ValueError):
            update_config_values(mgr, base_url="  ")
        with self.assertRaises(ValueError):
            update_config_values(mgr, model="")
        with self.assertRaises(ValueError):
            update_config_values(mgr, solver_channel="unknown")

    def test_tui_app_menu_dispatch_and_config_read_write(self) -> None:
        from rich.console import Console

        from app.config import ConfigManager
        from app.db import Database
        from app.events import EventBus
        from app.tui import TuiApp

        runtime = self.tmpdir / "config.json"
        cfg_mgr = ConfigManager(runtime_path=runtime)
        db = Database(self.tmpdir / "zhs.db")
        bus = EventBus(db, log_dir=self.tmpdir / "logs")
        output = io.StringIO()
        answers = iter(["7", "3", "my-model", "6", "chromium", "9", "0", "0"])
        app = TuiApp(
            config_mgr=cfg_mgr, db=db, bus=bus,
            console=Console(file=output, width=140, force_terminal=False),
            input_func=lambda _prompt: next(answers),
            auto_attach=False,
        )
        self.assertEqual(app.run(), 0)
        rendered = output.getvalue()
        self.assertIn("智慧树跨平台精简版 TUI", rendered)
        self.assertIn("题库统计", rendered)
        self.assertIn("已退出智慧树 TUI。", rendered)
        saved = cfg_mgr.get()
        self.assertEqual(saved["solver"]["llm_api"]["model"], "my-model")
        self.assertEqual(saved["browser"]["channel"], "chromium")
        self.assertIsNone(cfg_mgr.resolve_browser_channel())

    def test_key_listener_restores_terminal_and_maps_keys(self) -> None:
        from app.tui import KeyListener

        if os.name == "nt" or termios is None:
            self.skipTest("POSIX termios test only runs on Unix-like systems")

        master, slave = os.openpty()
        stream = os.fdopen(slave, "r", buffering=1)
        try:
            old_attrs = termios.tcgetattr(stream.fileno())
            self.assertTrue(old_attrs[3] & termios.ICANON)
            with self.assertRaises(RuntimeError):
                with KeyListener(stream) as keys:
                    self.assertTrue(keys.enabled)
                    modified = termios.tcgetattr(stream.fileno())
                    self.assertFalse(modified[3] & termios.ICANON)
                    os.write(master, b"p")
                    self.assertEqual(keys.poll(0.5), "p")
                    os.write(master, b"\n")
                    self.assertEqual(keys.poll(0.5), "enter")
                    raise RuntimeError("simulated failure")
            restored = termios.tcgetattr(stream.fileno())
            self.assertTrue(restored[3] & termios.ICANON)
            self.assertEqual(restored[3] & termios.ECHO, old_attrs[3] & termios.ECHO)

            with self.assertRaises(KeyboardInterrupt):
                with KeyListener(stream) as keys:
                    raise KeyboardInterrupt
            restored = termios.tcgetattr(stream.fileno())
            self.assertTrue(restored[3] & termios.ICANON)

            # If Ctrl+C is delivered as a raw 0x03 byte, poll() raises KeyboardInterrupt too.
            keys = KeyListener(stream)
            keys.start()
            try:
                fd = stream.fileno()
                with mock.patch("app.tui.select.select", return_value=([fd], [], [])), \
                        mock.patch("app.tui.os.read", return_value=b"\x03"):
                    with self.assertRaises(KeyboardInterrupt):
                        keys.poll(0.1)
            finally:
                keys.stop()
            restored = termios.tcgetattr(stream.fileno())
            self.assertTrue(restored[3] & termios.ICANON)
        finally:
            stream.close()
            os.close(master)

        # Non-TTY streams are disabled safely and never modify terminal settings.
        with KeyListener(io.StringIO()) as keys:
            self.assertFalse(keys.enabled)
            self.assertIsNone(keys.poll(0.0))

    def test_key_listener_windows_msvcrt_path(self) -> None:
        from app import tui as tui_mod

        fake_stream = mock.MagicMock()
        fake_stream.isatty.return_value = True
        seq = iter(["p", "\r", "\xe0", "H", "\x03"])
        hits = iter([True, True, True, True, True])
        fake_msvcrt = mock.MagicMock()
        fake_msvcrt.kbhit.side_effect = lambda: next(hits, False)
        fake_msvcrt.getwch.side_effect = lambda: next(seq)

        with mock.patch.object(tui_mod.os, "name", "nt"), mock.patch.object(tui_mod, "msvcrt", fake_msvcrt):
            with tui_mod.KeyListener(fake_stream) as keys:
                self.assertTrue(keys.enabled)
                self.assertEqual(keys.poll(0.05), "p")
                self.assertEqual(keys.poll(0.05), "enter")
                self.assertIsNone(keys.poll(0.05))
                with self.assertRaises(KeyboardInterrupt):
                    keys.poll(0.05)

    def test_running_screen_handles_waiting_human_and_completion(self) -> None:
        from rich.console import Console

        from app.config import ConfigManager
        from app.db import Database
        from app.events import EventBus
        from app.tui import TuiApp
        from app.state import AppState

        cfg = ConfigManager(runtime_path=self.tmpdir / "config.json")
        db = Database(self.tmpdir / "zhs.db")
        bus = EventBus(db, log_dir=self.tmpdir / "logs")
        state = AppState(cfg, db, bus)
        output = io.StringIO()
        app = TuiApp(
            config_mgr=cfg, db=db, bus=bus, state=state,
            console=Console(file=output, width=140, force_terminal=False),
            input_func=lambda _prompt: "0", auto_attach=False,
        )
        state.reset_controls_for_start()
        state.set_engine_state("RUNNING_COURSE")
        state.update_course({"current_leaf": "小节A", "scanned_leaves": 1, "total_leaves": 2,
                             "video_progress": {"ct": 15, "dur": 60, "pct": 25}})
        app.last_running_state = "RUNNING_COURSE"

        def script() -> None:
            time.sleep(0.25)
            state.enter_waiting_human("请完成验证码")
            time.sleep(0.35)
            state.request_resume("RUNNING_COURSE")
            time.sleep(0.25)
            state.set_engine_state("IDLE")

        thread = threading.Thread(target=script, daemon=True)
        thread.start()
        with mock.patch("sys.stdout", new=io.StringIO()):
            app.run_task_screen()
        thread.join(timeout=2)
        rendered = output.getvalue()
        self.assertIn("任务结束", rendered)
        self.assertIn("IDLE", rendered)


class QuizSheetCheckTest(unittest.TestCase):
    def _make_engine(self):
        if not HAS_DEPS:
            self.skipTest(SKIP_REASON)
        from app.config import ConfigManager
        from app.db import Database
        from app.events import EventBus
        from app.quiz_engine import QuizEngine
        from app.state import AppState

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        cfg_mgr = ConfigManager(ROOT / "config.default.json", root / "config.json")
        db = Database(root / "test.db")
        bus = EventBus(db, log_dir=root / "logs")
        state = AppState(cfg_mgr, db, bus)
        browser = mock.MagicMock()
        browser.run_in_thread.side_effect = lambda fn, *a, **kw: fn(*a, **kw)
        solver = mock.MagicMock()
        return QuizEngine(browser, solver, db, bus, state)

    def test_check_sheet_flushes_last_choice_question_by_navigating_away(self) -> None:
        engine = self._make_engine()
        current = {"index": 3, "unanswered": [3]}
        actions: list[tuple[str, dict]] = []

        def fake_dom(_page, action, **data):
            actions.append((action, dict(data)))
            if action == "status":
                return {
                    "url": "https://studentexamcomh5.zhihuishu.com/studentReviewTestOrExam/1",
                    "onQuiz": True,
                    "submitted": False,
                    "unanswered": list(current["unanswered"]),
                    "card_complete": True,
                    "current_index": current["index"],
                }
            if action == "goto":
                current["index"] = data["index"]
                if data["index"] != 3:
                    current["unanswered"] = []
                return {"ok": True}
            if action == "read":
                return {"q_type": "single"}
            raise AssertionError(f"Unexpected action: {action}")

        engine._dom = fake_dom
        engine._check_sheet(object(), total=3, blanks={}, repair=True)
        self.assertTrue(any(act == "goto" and kw.get("index") == 2 for act, kw in actions))

        # Also works when repair=False (e.g. after manual review staying on last question)
        current["index"] = 3
        current["unanswered"] = [3]
        actions.clear()
        engine._check_sheet(object(), total=3, blanks={}, repair=False)
        self.assertTrue(any(act == "goto" and kw.get("index") == 2 for act, kw in actions))

    def test_check_sheet_still_raises_if_unanswered_persists_after_flush(self) -> None:
        engine = self._make_engine()
        goto_calls = 0

        def fake_dom(_page, action, **data):
            nonlocal goto_calls
            if action == "status":
                return {
                    "url": "https://studentexamcomh5.zhihuishu.com/studentReviewTestOrExam/1",
                    "onQuiz": True,
                    "submitted": False,
                    "unanswered": [3],
                    "card_complete": True,
                    "current_index": 3 if goto_calls == 0 else 2,
                }
            if action == "goto":
                goto_calls += 1
                return {"ok": True}
            if action == "read":
                return {"q_type": "single"}
            raise AssertionError(f"Unexpected action: {action}")

        engine._dom = fake_dom
        with self.assertRaisesRegex(RuntimeError, "第 3 题仍未作答"):
            engine._check_sheet(object(), total=3, blanks={}, repair=True)
        self.assertEqual(goto_calls, 1)

    def test_check_sheet_single_question_quiz_uses_dom_answered_fallback(self) -> None:
        engine = self._make_engine()
        answered_flag = {"value": True}

        def fake_dom(_page, action, **data):
            if action == "status":
                return {
                    "url": "https://studentexamcomh5.zhihuishu.com/studentReviewTestOrExam/1",
                    "onQuiz": True,
                    "submitted": False,
                    "unanswered": [1],
                    "card_complete": True,
                    "current_index": 1,
                }
            if action == "dom_answered":
                return {"answered": answered_flag["value"], "index": data["index"]}
            raise AssertionError(f"Unexpected action: {action}")

        engine._dom = fake_dom
        engine._check_sheet(object(), total=1, blanks={}, repair=True)

        answered_flag["value"] = False
        with self.assertRaisesRegex(RuntimeError, "第 1 题仍未作答"):
            engine._check_sheet(object(), total=1, blanks={}, repair=True)


class MasteryOverviewTabTest(unittest.TestCase):
    def _make_mastery(self):
        if not HAS_DEPS:
            self.skipTest(SKIP_REASON)
        from app.config import ConfigManager
        from app.db import Database
        from app.events import EventBus
        from app.mastery_engine import MasteryEngine
        from app.state import AppState

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        cfg_mgr = ConfigManager(ROOT / "config.default.json", root / "config.json")
        db = Database(root / "test.db")
        bus = EventBus(db, log_dir=root / "logs")
        state = AppState(cfg_mgr, db, bus)
        browser = mock.MagicMock()
        browser.run_in_thread.side_effect = lambda fn, *a, **kw: fn(*a, **kw)
        quiz = mock.MagicMock()
        review = mock.MagicMock()
        return MasteryEngine(browser, quiz, review, db, bus, state)

    def test_overview_module_cards_retries_tab_click_and_matches_by_name(self) -> None:
        engine = self._make_mastery()
        state = {"active": False, "attempts": []}
        fake_page = mock.MagicMock()
        fake_page.locator.return_value.all.return_value = []
        fake_btn = mock.MagicMock()

        def fake_tabs(_page):
            # Shifted index: target sits at index 1 even though caller passed index 2
            return [
                ("面向对象基础", not state["active"], mock.MagicMock(), ()),
                ("Java界面编程", state["active"], fake_btn, ()),
            ]

        def fake_activate(_page, _button, name, attempt):
            state["attempts"].append((name, attempt))
            if attempt >= 2:
                state["active"] = True

        engine._course_probe = lambda *a, **kw: None
        engine._overview_tabs = fake_tabs
        engine._activate_overview_tab = fake_activate
        engine._overview_cards = lambda _p, name, _pids: [
            (f"{name}||c1||0", {"module": name, "unit": "", "title": "c1", "index": 0}, 97.0, mock.MagicMock())
        ]

        cards = engine._overview_module_cards(fake_page, 2, "Java界面编程")
        self.assertEqual(len(cards), 1)
        self.assertEqual(cards[0][1]["module"], "Java界面编程")
        self.assertEqual(state["attempts"], [("Java界面编程", 1), ("Java界面编程", 2)])


if __name__ == "__main__":
    unittest.main()
