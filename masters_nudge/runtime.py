"""Resolve paths/settings once, separately from Provider judgment."""
from __future__ import annotations
import os
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Mapping
from .contracts import ToolFault
from .settings import DEFAULT_REASONING_EFFORT, load_user_settings

DEFAULT_MODEL = ""  # Omit --model so Codex selects its current recommended model.
PROVIDER_REASONING_EFFORT = DEFAULT_REASONING_EFFORT
PROVIDER_TIMEOUT_SEC = 1200
HOOK_TIMEOUT_SEC = 1320


@dataclass(frozen=True)
class RuntimePaths:
    runtime_dir: Path
    data_dir: Path
    settings_dir: Path

    @classmethod
    def resolve(cls, runtime_dir=None, *, environ=None):
        env = os.environ if environ is None else environ
        user_dir = Path(env.get("USERPROFILE") or env.get("HOME") or Path.home())
        settings = Path(env["MASTERS_NUDGE_DATA_DIR"]) if env.get("MASTERS_NUDGE_DATA_DIR") else user_dir / ".masters-nudge"
        data = settings if env.get("MASTERS_NUDGE_DATA_DIR") else settings / "data"
        runtime = Path(env.get("MASTERS_NUDGE_RUNTIME_DIR") or runtime_dir or user_dir / ".masters-nudge" / "runtime")
        return cls(runtime.resolve(), data, settings)


@dataclass(frozen=True)
class RuntimeSettings:
    provider: str
    model: str
    paths: RuntimePaths
    configuration_source: str = "default"
    configuration_error: str = ""
    strict: bool = False
    reasoning_effort: str = DEFAULT_REASONING_EFFORT

    codex_config: Path | None = None

    def resolve_model(self) -> str:
        if self.codex_config is None:
            return self.model
        try:
            text = self.codex_config.read_text(encoding="utf-8-sig")
        except FileNotFoundError:
            return DEFAULT_MODEL
        except (OSError, UnicodeError) as exc:
            raise ToolFault("configuration", "無法讀取 Codex config.toml") from exc
        try:
            if sys.version_info >= (3, 11):
                import tomllib
            else:
                import tomli as tomllib
            model = tomllib.loads(text).get("model")
        except ImportError as exc:
            raise ToolFault("configuration", "Python 3.10 讀取 Codex 設定需要 tomli") from exc
        except ValueError as exc:
            raise ToolFault("configuration", "Codex config.toml 格式錯誤") from exc
        if model is None:
            return DEFAULT_MODEL
        if (not isinstance(model, str) or not model or model.startswith("-")
                or any(c.isspace() or not c.isprintable() for c in model)):
            raise ToolFault("configuration", "Codex config.toml 的 model 無效")
        return model

    @classmethod
    def from_env(cls, runtime_dir=None, *, environ=None, host=None):
        env = os.environ if environ is None else environ
        paths = RuntimePaths.resolve(runtime_dir, environ=env)
        config = load_user_settings(paths.settings_dir)
        error = config.error
        if host not in (None, "codex", "codex_cli"):
            error = f"不支援執行環境：{host}"
        codex_config = None
        if config.model == "codex-config":
            home = Path(env.get("USERPROFILE") or env.get("HOME") or Path.home())
            codex_config = Path(env.get("CODEX_HOME") or home / ".codex") / "config.toml"
        return cls(config.provider or "openai", DEFAULT_MODEL if codex_config else config.model, paths,
                   "config" if config.provider else "default", error,
                   env.get("MASTERS_NUDGE_TEST_MODE") == "1", config.reasoning_effort, codex_config)


def active_guard(environment: Mapping[str, str] | None = None) -> bool:
    env = os.environ if environment is None else environment
    return env.get("MASTERS_NUDGE_ACTIVE") == "1"


def provider_environment() -> dict[str, str]:
    return {**os.environ, "MASTERS_NUDGE_ACTIVE": "1"}
