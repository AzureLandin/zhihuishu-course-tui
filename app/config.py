from __future__ import annotations

import copy
import json
import os
import sys
import tempfile
from pathlib import Path
from typing import Any, Dict

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_CONFIG_PATH = PROJECT_ROOT / "config.default.json"
DATA_DIR = PROJECT_ROOT / "data"
LOGS_DIR = PROJECT_ROOT / "logs"
RUNTIME_CONFIG_PATH = DATA_DIR / "config.json"
DB_PATH = DATA_DIR / "zhs.db"

DEFAULT_PROFILE_DIR = "data/browser-profile"


def default_browser_channel(platform: str | None = None) -> str:
    """Return the default browser channel for the current desktop platform."""
    return "chrome" if (platform or sys.platform) == "darwin" else "msedge"


def normalize_profile_dir(value: str | None) -> str:
    """Normalize legacy Windows-style profile paths (e.g. data\\edge-profile) to POSIX."""
    raw = str(value or "").strip()
    if not raw:
        raw = DEFAULT_PROFILE_DIR
    return raw.replace("\\", "/")


def normalize_browser_channel(channel: Any) -> str | None:
    """Map config channel names to Playwright's channel argument (None = bundled Chromium)."""
    if channel is None:
        return None
    text = str(channel).strip().lower()
    if text in ("", "none", "chromium"):
        return None
    return text


def resolve_browser_channel(
    browser_cfg: Dict[str, Any] | None = None,
    *,
    platform: str | None = None,
) -> str | None:
    """Read browser.channel / browser.edge_channel, defaulting to Chrome on macOS."""
    cfg = browser_cfg or {}
    raw = cfg.get("channel")
    if raw is None or not str(raw).strip():
        raw = cfg.get("edge_channel")
    if raw is None or not str(raw).strip():
        raw = default_browser_channel(platform)
    return normalize_browser_channel(raw)


def _normalize_config(cfg: Dict[str, Any]) -> Dict[str, Any]:
    browser = cfg.get("browser")
    if isinstance(browser, dict):
        browser["local_profile_dir"] = normalize_profile_dir(browser.get("local_profile_dir"))
    return cfg


PROXY_ENV_KEYS = (
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "ALL_PROXY",
    "http_proxy",
    "https_proxy",
    "all_proxy",
)


def deep_merge(base: Dict[str, Any], override: Dict[str, Any]) -> Dict[str, Any]:
    result = copy.deepcopy(base)
    for key, val in override.items():
        if isinstance(val, dict) and isinstance(result.get(key), dict):
            result[key] = deep_merge(result[key], val)
        else:
            result[key] = copy.deepcopy(val)
    return result


class ConfigManager:
    """Loads, deep-merges, and persists runtime configuration."""

    def __init__(
        self,
        default_path: Path = DEFAULT_CONFIG_PATH,
        runtime_path: Path = RUNTIME_CONFIG_PATH,
    ) -> None:
        self.default_path = default_path
        self.runtime_path = runtime_path
        self.runtime_path.parent.mkdir(parents=True, exist_ok=True)
        self._defaults = self._read_json(self.default_path)
        self._config = self._load_initial()

    @staticmethod
    def _read_json(path: Path) -> Dict[str, Any]:
        with path.open("r", encoding="utf-8") as fh:
            data = json.load(fh)
        if not isinstance(data, dict):
            raise ValueError(f"Expected JSON object in {path}")
        return data

    def _load_initial(self) -> Dict[str, Any]:
        if self.runtime_path.exists():
            try:
                saved = self._read_json(self.runtime_path)
                merged = deep_merge(self._defaults, saved)
                return _normalize_config(merged)
            except Exception:
                pass
        cfg = _normalize_config(copy.deepcopy(self._defaults))
        self._write_json(cfg)
        return cfg

    def _write_json(self, cfg: Dict[str, Any]) -> None:
        self.runtime_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.runtime_path.with_suffix(".json.tmp")
        with tmp.open("w", encoding="utf-8") as fh:
            json.dump(cfg, fh, ensure_ascii=False, indent=2)
        tmp.replace(self.runtime_path)

    def get(self) -> Dict[str, Any]:
        return copy.deepcopy(self._config)

    def update(self, patch: Dict[str, Any]) -> Dict[str, Any]:
        merged = deep_merge(self._config, patch)
        _normalize_config(merged)
        self._config = merged
        self._write_json(merged)
        return self.get()

    def resolve_profile_dir(self, cfg: Dict[str, Any] | None = None) -> Path:
        data = cfg or self._config
        bcfg = data.get("browser", {})
        mode = bcfg.get("profile_mode", "reuse_legacy")
        if mode == "reuse_legacy":
            raw_legacy = (bcfg.get("legacy_profile_dir") or "").strip()
            if raw_legacy and Path(raw_legacy).exists():
                return Path(raw_legacy)
        local_rel = normalize_profile_dir(bcfg.get("local_profile_dir"))
        local_path = Path(local_rel)
        if not local_path.is_absolute():
            local_path = PROJECT_ROOT / local_path
        local_path.mkdir(parents=True, exist_ok=True)
        return local_path

    def resolve_browser_channel(self, cfg: Dict[str, Any] | None = None) -> str | None:
        data = cfg or self._config
        browser = data.get("browser", {}) if isinstance(data, dict) else {}
        return resolve_browser_channel(browser if isinstance(browser, dict) else None)


def ensure_writable_temp_env(
    env: dict[str, str], fallback_dir: Path | None = None,
) -> dict[str, str]:
    """Preserve the inherited temp directory when it can actually be used."""
    current = env.get("TEMP") or env.get("TMP") or env.get("TMPDIR")
    if current:
        try:
            Path(tempfile.mkdtemp(prefix="zhs-probe-", dir=current)).rmdir()
            return env
        except OSError:
            pass
    fallback = fallback_dir or PROJECT_ROOT / "tmp"
    fallback.mkdir(parents=True, exist_ok=True)
    env["TEMP"] = env["TMP"] = str(fallback)
    return env


def build_direct_env(base_env: Dict[str, str] | None = None) -> Dict[str, str]:
    """Strip proxy env vars for domestic direct browser traffic while preserving local NO_PROXY."""
    env = dict(os.environ if base_env is None else base_env)
    for key in PROXY_ENV_KEYS:
        env.pop(key, None)
    env["NO_PROXY"] = "127.0.0.1,localhost"
    env["no_proxy"] = "127.0.0.1,localhost"
    return env


def build_solver_env(
    network_cfg: Dict[str, Any],
    base_env: Dict[str, str] | None = None,
) -> Dict[str, str]:
    """Build isolated subprocess environment for LLM/Agent solver calls."""
    mode = (network_cfg or {}).get("mode", "system")
    proxy_url = ((network_cfg or {}).get("proxy_url") or "").strip()
    env = dict(os.environ if base_env is None else base_env)
    env["NO_PROXY"] = "127.0.0.1,localhost"
    env["no_proxy"] = "127.0.0.1,localhost"
    if mode == "direct":
        for key in PROXY_ENV_KEYS:
            env.pop(key, None)
    elif mode == "custom" and proxy_url:
        env["HTTP_PROXY"] = proxy_url
        env["HTTPS_PROXY"] = proxy_url
        env["ALL_PROXY"] = proxy_url
        env["http_proxy"] = proxy_url
        env["https_proxy"] = proxy_url
        env["all_proxy"] = proxy_url
    return env
