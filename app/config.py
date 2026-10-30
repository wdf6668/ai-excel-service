"""配置加载：config.yaml + 环境变量覆盖 + 校验 + 默认值。"""
from __future__ import annotations

import os
import threading
from dataclasses import dataclass, field
from pathlib import Path

import yaml

BASE_DIR = Path(__file__).resolve().parent.parent
CONFIG_PATH = BASE_DIR / "config.yaml"
EXAMPLE_PATH = BASE_DIR / "config.example.yaml"


@dataclass
class SiteConfig:
    title: str = "智能表格助手"
    logo_text: str = "智算表格"
    logo_url: str = ""
    primary_color: str = "#2563eb"
    footer: str = ""


@dataclass
class LLMConfig:
    mode: str = "api"  # api | mock | file
    api_base_url: str = ""
    model_name: str = ""
    api_key: str = ""
    timeout: int = 120
    max_tokens: int = 4096
    mock_script_path: str = ""

    @property
    def configured(self) -> bool:
        if self.mode in ("mock", "file"):
            return True
        return bool(self.api_base_url and self.model_name and self.api_key)


@dataclass
class ServerConfig:
    host: str = "127.0.0.1"
    port: int = 8000
    max_upload_mb: int = 10
    session_secure: bool = False
    exec_timeout_sec: int = 120
    register_mode: str = "open"   # open=自由注册 | invite=需邀请码 | closed=关闭注册
    invite_code: str = ""         # register_mode=invite 时的有效邀请码


@dataclass
class Config:
    site: SiteConfig = field(default_factory=SiteConfig)
    llm: LLMConfig = field(default_factory=LLMConfig)
    server: ServerConfig = field(default_factory=ServerConfig)


_lock = threading.Lock()
_config: Config | None = None


def _merge(dc, data: dict):
    for key, value in (data or {}).items():
        if not hasattr(dc, key):
            continue
        current = getattr(dc, key)
        if isinstance(current, (SiteConfig, LLMConfig, ServerConfig)):
            _merge(current, value or {})
        else:
            setattr(dc, key, type(current)(value) if current is not None else value)


def load_config() -> Config:
    """加载配置：优先 config.yaml，缺失则用 config.example.yaml，最终 env 覆盖。"""
    path = CONFIG_PATH if CONFIG_PATH.exists() else EXAMPLE_PATH
    data: dict = {}
    if path.exists():
        with open(path, "r", encoding="utf-8") as f:
            data = yaml.safe_load(f) or {}

    cfg = Config()
    _merge(cfg, data)

    # 环境变量覆盖（线上可让 key 不落盘）
    env_map = {
        "LLM_API_BASE_URL": (cfg.llm, "api_base_url"),
        "LLM_MODEL_NAME": (cfg.llm, "model_name"),
        "LLM_API_KEY": (cfg.llm, "api_key"),
        "LLM_MODE": (cfg.llm, "mode"),
        "SERVER_HOST": (cfg.server, "host"),
        "SERVER_PORT": (cfg.server, "port"),
        "SESSION_SECURE": (cfg.server, "session_secure"),
        "REGISTER_MODE": (cfg.server, "register_mode"),
        "INVITE_CODE": (cfg.server, "invite_code"),
    }
    for env_name, (obj, attr) in env_map.items():
        val = os.environ.get(env_name)
        if val in (None, ""):
            continue
        default = getattr(obj, attr)
        if isinstance(default, bool):
            setattr(obj, attr, val.strip().lower() in ("1", "true", "yes", "on"))
        elif isinstance(default, int):
            try:
                setattr(obj, attr, int(val))
            except ValueError:
                pass  # 非法值保持默认
        else:
            setattr(obj, attr, val)

    if cfg.llm.mode not in ("api", "mock", "file"):
        cfg.llm.mode = "api"
    if cfg.server.register_mode not in ("open", "invite", "closed"):
        cfg.server.register_mode = "open"
    return cfg


def get_config() -> Config:
    global _config
    with _lock:
        if _config is None:
            _config = load_config()
        return _config


def reload_config() -> Config:
    global _config
    with _lock:
        _config = load_config()
        return _config
