"""Scoped client credentials, explicit project egress policies, and Telegram pairing/approval guard."""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import secrets
import sqlite3
import time
import tomllib
from contextlib import contextmanager
from pathlib import Path
from typing import Any
from uuid import uuid4

from pydantic import BaseModel, Field

from . import delegation, store

REPO_ROOT = Path(__file__).resolve().parents[1]
EXT_ORIGIN_RE = re.compile(r"^chrome-extension://[a-z0-9]{16,64}$")

SCOPES = ("none", "shared-only", "repo-read", "repo-write")
_SCOPE_RANK = {name: idx for idx, name in enumerate(SCOPES)}

AUTH_SCHEMA = """
PRAGMA secure_delete=ON;
CREATE TABLE IF NOT EXISTS connection_vaults(id TEXT PRIMARY KEY, root TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS connections (
    id TEXT PRIMARY KEY, token_hash TEXT UNIQUE NOT NULL, label TEXT NOT NULL,
    project TEXT NOT NULL, capabilities TEXT NOT NULL, created_at TEXT NOT NULL,
    expires_at REAL, last_used REAL, revoked_at TEXT
);
CREATE TABLE IF NOT EXISTS client_tokens (
    id TEXT PRIMARY KEY,
    token_hash TEXT UNIQUE NOT NULL,
    client TEXT NOT NULL,
    allowed_projects TEXT NOT NULL,
    allow_proposals INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    revoked_at TEXT
);
CREATE TABLE IF NOT EXISTS egress_policies (
    project TEXT PRIMARY KEY,
    scope TEXT NOT NULL,
    repo_path TEXT NOT NULL DEFAULT '',
    agent TEXT NOT NULL DEFAULT 'demo',
    binary TEXT NOT NULL DEFAULT '',
    binary_sha256 TEXT NOT NULL DEFAULT '',
    destination TEXT NOT NULL DEFAULT 'offline',
    model TEXT,
    redact_aliases TEXT NOT NULL DEFAULT '{}',
    allowed_test_patterns TEXT NOT NULL DEFAULT '[]',
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS telegram_state (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS telegram_approvals (
    plan_id TEXT PRIMARY KEY,
    owner_user_id INTEGER NOT NULL,
    chat_id INTEGER NOT NULL,
    message_id INTEGER,
    project TEXT NOT NULL,
    approval_sha256 TEXT NOT NULL,
    proposal_excerpt TEXT NOT NULL,
    expires_at INTEGER NOT NULL
);
"""


class ServerSettings(BaseModel):
    host: str = "127.0.0.1"
    port: int = 18765
    log_dir: str = ""
    allowed_extension_origins: list[str] = Field(default_factory=list)


class BriefSettings(BaseModel):
    max_total_tokens: int = 800
    max_pending_shown: int = 3


class PrivacySettings(BaseModel):
    redact_home_path: bool = True
    global_aliases: dict[str, str] = Field(default_factory=dict)


class TelegramSettings(BaseModel):
    enabled: bool = False
    bot_token: str = ""
    proxy_url: str = ""
    progress_edit_interval_sec: float = 1.8


class RouterSettings(BaseModel):
    enabled: bool = False
    provider: str = "deepseek"
    model: str = "deepseek-chat"
    base_url: str = "https://api.deepseek.com/v1"
    api_key: str = ""
    fallback_agent: str = "deepseek"
    strict_privacy: bool = False
    sensitive_allowed_agents: list[str] = Field(default_factory=list)
    timeout_sec: float = 20.0


class ProviderSettings(BaseModel):
    deepseek_api_key: str = ""
    deepseek_base_url: str = "https://api.deepseek.com/v1"
    deepseek_model: str = "deepseek-chat"
    openai_api_key: str = ""
    openai_base_url: str = "https://api.openai.com/v1"
    openai_model: str = "gpt-4o-mini"
    claude_binary: str = ""
    antigravity_binary: str = ""
    antigravity_model: str = ""
    codex_binary: str = ""
    codex_model: str = ""
    follow_cc_switch: bool = True


class SourcesSettings(BaseModel):
    obsidian_dirs: list[str] = Field(default_factory=list)
    projects: dict[str, str] = Field(default_factory=dict)
    project_notes: dict[str, str] = Field(default_factory=dict)


class MemorySettings(BaseModel):
    enabled: bool = True
    summarizer: str = "codex"
    output_dir: str = ""
    exclude_dirs: list[str] = Field(default_factory=list)
    idle_minutes: int = 30
    poll_interval_sec: int = 60
    user_max_chars: int = 1800
    memory_max_chars: int = 3000


class RuntimeConfig(BaseModel):
    server: ServerSettings = Field(default_factory=ServerSettings)
    brief: BriefSettings = Field(default_factory=BriefSettings)
    privacy: PrivacySettings = Field(default_factory=PrivacySettings)
    telegram: TelegramSettings = Field(default_factory=TelegramSettings)
    router: RouterSettings = Field(default_factory=RouterSettings)
    providers: ProviderSettings = Field(default_factory=ProviderSettings)
    sources: SourcesSettings = Field(default_factory=SourcesSettings)
    memory: MemorySettings = Field(default_factory=MemorySettings)


def ensure_outside_repo(home: Path) -> Path:
    """Reject data directories located inside the personal-ai-hub source repository."""
    resolved = home.expanduser().resolve()
    repo_resolved = REPO_ROOT.resolve()
    git_root = next((p for p in (resolved, *resolved.parents) if (p / ".git").exists()), None)
    if git_root is not None or resolved == repo_resolved or repo_resolved in resolved.parents:
        raise ValueError(
            f"data directory ({resolved}) must be outside the source repository ({git_root or repo_resolved}); "
            "use %LOCALAPPDATA%\\PersonalAIHub or --home outside the repo"
        )
    return resolved


def load_runtime_config(home: Path, *, include_env: bool = True) -> RuntimeConfig:
    ensure_outside_repo(home)
    cfg_path = home / "config.toml"
    raw: dict[str, Any] = {}
    if cfg_path.is_file():
        with cfg_path.open("rb") as f:
            raw = tomllib.load(f)
    cfg = RuntimeConfig.model_validate(raw)
    if cfg.server.host != "127.0.0.1":
        raise ValueError("daemon server.host must remain '127.0.0.1' for local boundary safety")
    env_bot = os.environ.get("PAH_TELEGRAM_BOT_TOKEN", "").strip()
    if include_env and env_bot:
        cfg.telegram.bot_token = env_bot
    if include_env:
        env_ds = os.environ.get("DEEPSEEK_API_KEY", "").strip()
        if env_ds and not cfg.providers.deepseek_api_key:
            cfg.providers.deepseek_api_key = env_ds
        env_oai = os.environ.get("OPENAI_API_KEY", "").strip()
        if env_oai and not cfg.providers.openai_api_key:
            cfg.providers.openai_api_key = env_oai
        if not cfg.router.api_key:
            if cfg.router.provider == "deepseek":
                cfg.router.api_key = cfg.providers.deepseek_api_key
            elif cfg.router.provider == "openai":
                cfg.router.api_key = cfg.providers.openai_api_key
    return cfg


def _format_toml_str(val: str) -> str:
    return json.dumps(val, ensure_ascii=False)


def save_runtime_config(home: Path, cfg: RuntimeConfig) -> Path:
    """Persist RuntimeConfig cleanly to <home>/config.toml with 0o600 permissions."""
    home = ensure_outside_repo(home)
    home.mkdir(mode=0o700, parents=True, exist_ok=True)
    origins_str = ", ".join(_format_toml_str(o) for o in cfg.server.allowed_extension_origins)
    obs_str = ", ".join(_format_toml_str(d) for d in cfg.sources.obsidian_dirs)
    excl_str = ", ".join(_format_toml_str(d) for d in cfg.memory.exclude_dirs)
    aliases_lines = [
        f"{_format_toml_str(k)} = {_format_toml_str(v)}"
        for k, v in sorted(cfg.privacy.global_aliases.items())
    ]
    proj_lines = [
        f"{_format_toml_str(k)} = {_format_toml_str(v)}"
        for k, v in sorted(cfg.sources.projects.items())
    ]
    proj_note_lines = [
        f"{_format_toml_str(k)} = {_format_toml_str(v)}"
        for k, v in sorted(cfg.sources.project_notes.items())
    ]
    lines = [
        "[server]",
        f"host = {_format_toml_str(cfg.server.host)}",
        f"port = {int(cfg.server.port)}",
        f"log_dir = {_format_toml_str(cfg.server.log_dir)}",
        f"allowed_extension_origins = [{origins_str}]",
        "",
        "[brief]",
        f"max_total_tokens = {int(cfg.brief.max_total_tokens)}",
        f"max_pending_shown = {int(cfg.brief.max_pending_shown)}",
        "",
        "[privacy]",
        f"redact_home_path = {'true' if cfg.privacy.redact_home_path else 'false'}",
        "[privacy.global_aliases]",
        *aliases_lines,
        "",
        "[telegram]",
        f"enabled = {'true' if cfg.telegram.enabled else 'false'}",
        f"bot_token = {_format_toml_str(cfg.telegram.bot_token)}",
        f"proxy_url = {_format_toml_str(cfg.telegram.proxy_url)}",
        f"progress_edit_interval_sec = {float(cfg.telegram.progress_edit_interval_sec)}",
        "",
        "[router]",
        f"enabled = {'true' if cfg.router.enabled else 'false'}",
        f"provider = {_format_toml_str(cfg.router.provider)}",
        f"model = {_format_toml_str(cfg.router.model)}",
        f"base_url = {_format_toml_str(cfg.router.base_url)}",
        f"api_key = {_format_toml_str(cfg.router.api_key)}",
        f"fallback_agent = {_format_toml_str(cfg.router.fallback_agent)}",
        f"strict_privacy = {'true' if cfg.router.strict_privacy else 'false'}",
        "sensitive_allowed_agents = [" + ", ".join(_format_toml_str(a) for a in cfg.router.sensitive_allowed_agents) + "]",
        f"timeout_sec = {float(cfg.router.timeout_sec)}",
        "",
        "[providers]",
        f"deepseek_api_key = {_format_toml_str(cfg.providers.deepseek_api_key)}",
        f"deepseek_base_url = {_format_toml_str(cfg.providers.deepseek_base_url)}",
        f"deepseek_model = {_format_toml_str(cfg.providers.deepseek_model)}",
        f"openai_api_key = {_format_toml_str(cfg.providers.openai_api_key)}",
        f"openai_base_url = {_format_toml_str(cfg.providers.openai_base_url)}",
        f"openai_model = {_format_toml_str(cfg.providers.openai_model)}",
        f"claude_binary = {_format_toml_str(cfg.providers.claude_binary)}",
        f"antigravity_binary = {_format_toml_str(cfg.providers.antigravity_binary)}",
        f"antigravity_model = {_format_toml_str(cfg.providers.antigravity_model)}",
        f"codex_binary = {_format_toml_str(cfg.providers.codex_binary)}",
        f"codex_model = {_format_toml_str(cfg.providers.codex_model)}",
        f"follow_cc_switch = {'true' if cfg.providers.follow_cc_switch else 'false'}",
        "",
        "[sources]",
        f"obsidian_dirs = [{obs_str}]",
        "[sources.projects]",
        *proj_lines,
        "[sources.project_notes]",
        *proj_note_lines,
        "",
        "[memory]",
        f"enabled = {'true' if cfg.memory.enabled else 'false'}",
        f"summarizer = {_format_toml_str(cfg.memory.summarizer)}",
        f"output_dir = {_format_toml_str(cfg.memory.output_dir)}",
        f"exclude_dirs = [{excl_str}]",
        f"idle_minutes = {int(cfg.memory.idle_minutes)}",
        f"poll_interval_sec = {int(cfg.memory.poll_interval_sec)}",
        f"user_max_chars = {int(cfg.memory.user_max_chars)}",
        f"memory_max_chars = {int(cfg.memory.memory_max_chars)}",
        "",
    ]
    cfg_path = home / "config.toml"
    fd = os.open(cfg_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as f:
        f.write("\n".join(lines))
    return cfg_path


def resolve_log_dir(home: Path, cfg: RuntimeConfig | None = None) -> Path:
    cfg = cfg or (load_runtime_config(home) if (home / "config.toml").is_file() else RuntimeConfig())
    if cfg.server.log_dir.strip():
        return Path(cfg.server.log_dir.strip()).expanduser().resolve()
    return home / "logs"


def configure_log_dir(home: Path, log_dir: str) -> dict[str, str]:
    cfg = load_runtime_config(home, include_env=False)
    target = Path(log_dir.strip()).expanduser().resolve()
    target.mkdir(parents=True, exist_ok=True)
    cfg.server.log_dir = str(target)
    save_runtime_config(home, cfg)
    return {"log_dir": cfg.server.log_dir}


def allow_extension_origin(home: Path, origin: str) -> dict[str, Any]:
    norm = origin.strip().rstrip("/")
    if not EXT_ORIGIN_RE.fullmatch(norm):
        raise ValueError("origin must match 'chrome-extension://<extension-id>'")
    cfg = load_runtime_config(home, include_env=False)
    if norm not in cfg.server.allowed_extension_origins:
        cfg.server.allowed_extension_origins.append(norm)
        save_runtime_config(home, cfg)
    return {"allowed_extension_origins": cfg.server.allowed_extension_origins}


def configure_telegram_settings(
    home: Path,
    *,
    enabled: bool | None = None,
    bot_token: str | None = None,
    proxy_url: str | None = None,
) -> dict[str, Any]:
    cfg = load_runtime_config(home, include_env=False)
    if enabled is not None:
        cfg.telegram.enabled = bool(enabled)
    if bot_token is not None:
        cfg.telegram.bot_token = bot_token.strip()
    if proxy_url is not None:
        cfg.telegram.proxy_url = proxy_url.strip()
    save_runtime_config(home, cfg)
    return {
        "enabled": cfg.telegram.enabled,
        "bot_token_configured": bool(cfg.telegram.bot_token or os.environ.get("PAH_TELEGRAM_BOT_TOKEN", "").strip()),
        "proxy_url": cfg.telegram.proxy_url,
    }


_ROUTER_DEFAULTS = {
    "deepseek": ("https://api.deepseek.com/v1", "deepseek-chat"),
    "openai": ("https://api.openai.com/v1", "gpt-4o-mini"),
    "ollama": ("http://127.0.0.1:11434/v1", "qwen2.5:3b"),
    "codex": ("cli://codex", ""),
    "antigravity": ("cli://antigravity", ""),
    "claude-code": ("cli://claude-code", ""),
}


def configure_router_settings(
    home: Path,
    *,
    enabled: bool | None = None,
    provider: str | None = None,
    model: str | None = None,
    base_url: str | None = None,
    api_key: str | None = None,
    fallback_agent: str | None = None,
    strict_privacy: bool | None = None,
    sensitive_allowed_agents: list[str] | None = None,
) -> dict[str, Any]:
    cfg = load_runtime_config(home, include_env=False)
    if enabled is not None:
        cfg.router.enabled = bool(enabled)
    if provider is not None:
        prov = provider.strip().lower()
        if prov not in _ROUTER_DEFAULTS:
            raise ValueError(f"router provider must be one of {tuple(_ROUTER_DEFAULTS)}")
        cfg.router.provider = prov
        default_url, default_model = _ROUTER_DEFAULTS[prov]
        if base_url is None:
            cfg.router.base_url = default_url
        if model is None:
            cfg.router.model = default_model
    if model is not None:
        cfg.router.model = model.strip()
    if base_url is not None:
        cfg.router.base_url = base_url.strip().rstrip("/")
    if api_key is not None:
        cfg.router.api_key = api_key.strip()
    if fallback_agent is not None:
        fb = fallback_agent.strip().lower()
        if fb not in ("deepseek", "openai", "claude-code", "antigravity", "codex"):
            raise ValueError("fallback_agent must be one of deepseek, openai, claude-code, antigravity, codex")
        cfg.router.fallback_agent = fb
    if strict_privacy is not None:
        cfg.router.strict_privacy = bool(strict_privacy)
    if sensitive_allowed_agents is not None:
        valid = ("deepseek", "openai", "claude-code", "antigravity", "codex")
        cleaned: list[str] = []
        for raw_a in sensitive_allowed_agents:
            a = raw_a.strip().lower()
            if not a:
                continue
            if a not in valid:
                raise ValueError(f"sensitive_allowed_agents must only contain {valid}")
            if a not in cleaned:
                cleaned.append(a)
        cfg.router.sensitive_allowed_agents = cleaned
    save_runtime_config(home, cfg)
    eff = load_runtime_config(home, include_env=True)
    return {
        "enabled": cfg.router.enabled,
        "provider": cfg.router.provider,
        "model": cfg.router.model,
        "base_url": cfg.router.base_url,
        "api_key_configured": bool(eff.router.api_key),
        "fallback_agent": cfg.router.fallback_agent,
        "strict_privacy": cfg.router.strict_privacy,
        "sensitive_allowed_agents": cfg.router.sensitive_allowed_agents,
    }


def configure_provider_settings(
    home: Path,
    *,
    deepseek_api_key: str | None = None,
    deepseek_model: str | None = None,
    deepseek_base_url: str | None = None,
    openai_api_key: str | None = None,
    openai_model: str | None = None,
    openai_base_url: str | None = None,
    claude_binary: str | None = None,
    antigravity_binary: str | None = None,
    antigravity_model: str | None = None,
    codex_binary: str | None = None,
    codex_model: str | None = None,
    follow_cc_switch: bool | None = None,
) -> dict[str, Any]:
    cfg = load_runtime_config(home, include_env=False)
    if deepseek_api_key is not None:
        cfg.providers.deepseek_api_key = deepseek_api_key.strip()
    if deepseek_model is not None:
        cfg.providers.deepseek_model = deepseek_model.strip()
    if deepseek_base_url is not None:
        cfg.providers.deepseek_base_url = deepseek_base_url.strip().rstrip("/")
    if openai_api_key is not None:
        cfg.providers.openai_api_key = openai_api_key.strip()
    if openai_model is not None:
        cfg.providers.openai_model = openai_model.strip()
    if openai_base_url is not None:
        cfg.providers.openai_base_url = openai_base_url.strip().rstrip("/")
    if claude_binary is not None:
        cfg.providers.claude_binary = str(Path(claude_binary).expanduser().resolve(strict=True)) if claude_binary.strip() else ""
    if antigravity_binary is not None:
        cfg.providers.antigravity_binary = str(Path(antigravity_binary).expanduser().resolve(strict=True)) if antigravity_binary.strip() else ""
    if antigravity_model is not None:
        cfg.providers.antigravity_model = antigravity_model.strip()
    if codex_binary is not None:
        cfg.providers.codex_binary = str(Path(codex_binary).expanduser().resolve(strict=True)) if codex_binary.strip() else ""
    if codex_model is not None:
        cfg.providers.codex_model = codex_model.strip()
    if follow_cc_switch is not None:
        cfg.providers.follow_cc_switch = bool(follow_cc_switch)
    save_runtime_config(home, cfg)
    eff = load_runtime_config(home, include_env=True)
    return {
        "deepseek_configured": bool(eff.providers.deepseek_api_key),
        "deepseek_model": cfg.providers.deepseek_model,
        "openai_configured": bool(eff.providers.openai_api_key),
        "openai_model": cfg.providers.openai_model,
        "claude_binary": cfg.providers.claude_binary,
        "antigravity_binary": cfg.providers.antigravity_binary,
        "antigravity_model": cfg.providers.antigravity_model,
        "codex_binary": cfg.providers.codex_binary,
        "codex_model": cfg.providers.codex_model,
        "follow_cc_switch": cfg.providers.follow_cc_switch,
    }


def add_obsidian_dir(home: Path, directory: str) -> dict[str, Any]:
    resolved = Path(directory).expanduser().resolve(strict=True)
    if not resolved.is_dir():
        raise ValueError("obsidian path must be an existing directory")
    cfg = load_runtime_config(home, include_env=False)
    norm = str(resolved)
    if norm not in cfg.sources.obsidian_dirs:
        cfg.sources.obsidian_dirs.append(norm)
        save_runtime_config(home, cfg)
    return {"obsidian_dirs": cfg.sources.obsidian_dirs}


def register_project_source(home: Path, project: str, repo_path: str, note: str = "") -> dict[str, Any]:
    proj = store.slug(project)
    resolved = Path(repo_path).expanduser().resolve(strict=True)
    if not resolved.is_dir():
        raise ValueError("project path must be an existing directory")
    cfg = load_runtime_config(home, include_env=False)
    cfg.sources.projects[proj] = str(resolved)
    if note.strip():
        cfg.sources.project_notes[proj] = note.strip()[:200]
    save_runtime_config(home, cfg)
    return {
        "project": proj,
        "path": cfg.sources.projects[proj],
        "note": cfg.sources.project_notes.get(proj, ""),
    }


_VALID_SUMMARIZERS = ("codex", "antigravity", "claude-code", "deepseek", "openai")


def resolve_memory_output_dir(cfg: RuntimeConfig) -> Path | None:
    if cfg.memory.output_dir.strip():
        return Path(cfg.memory.output_dir.strip()).expanduser().resolve()
    if cfg.sources.obsidian_dirs:
        return (Path(cfg.sources.obsidian_dirs[0]).expanduser().resolve() / "_ai_memory")
    return None


def configure_memory_settings(
    home: Path,
    *,
    enabled: bool | None = None,
    summarizer: str | None = None,
    output_dir: str | None = None,
    add_exclude_dir: str | None = None,
    idle_minutes: int | None = None,
    poll_interval_sec: int | None = None,
) -> dict[str, Any]:
    cfg = load_runtime_config(home, include_env=False)
    if enabled is not None:
        cfg.memory.enabled = bool(enabled)
    if summarizer is not None:
        s = summarizer.strip().lower()
        if s not in _VALID_SUMMARIZERS:
            raise ValueError(f"summarizer must be one of {_VALID_SUMMARIZERS}")
        cfg.memory.summarizer = s
    if output_dir is not None:
        if output_dir.strip():
            out_p = Path(output_dir.strip()).expanduser().resolve()
            out_p.mkdir(parents=True, exist_ok=True)
            cfg.memory.output_dir = str(out_p)
        else:
            cfg.memory.output_dir = ""
    if add_exclude_dir is not None and add_exclude_dir.strip():
        ex_p = str(Path(add_exclude_dir.strip()).expanduser().resolve())
        if ex_p not in cfg.memory.exclude_dirs:
            cfg.memory.exclude_dirs.append(ex_p)
    if idle_minutes is not None:
        cfg.memory.idle_minutes = max(0, int(idle_minutes))
    if poll_interval_sec is not None:
        cfg.memory.poll_interval_sec = max(15, int(poll_interval_sec))
    save_runtime_config(home, cfg)
    eff_dir = resolve_memory_output_dir(cfg)
    return {
        "enabled": cfg.memory.enabled,
        "summarizer": cfg.memory.summarizer,
        "output_dir": str(eff_dir) if eff_dir else "",
        "exclude_dirs": cfg.memory.exclude_dirs,
        "idle_minutes": cfg.memory.idle_minutes,
        "poll_interval_sec": cfg.memory.poll_interval_sec,
    }


def ensure_auth_store(home: Path) -> None:
    ensure_outside_repo(home)
    if not (home / "shared.sqlite3").is_file():
        raise ValueError("run init with this data directory first")
    auth_path = home / "auth.sqlite3"
    fd = os.open(auth_path, os.O_CREAT | os.O_WRONLY, 0o600)
    os.close(fd)
    # Use rollback journal with secure_delete=ON like dispatch.sqlite3
    conn = sqlite3.connect(str(auth_path), timeout=store.BUSY_TIMEOUT_SECONDS)
    try:
        with conn:
            conn.execute("PRAGMA journal_mode=delete")
            conn.execute("PRAGMA secure_delete=ON")
            conn.executescript(AUTH_SCHEMA)
    finally:
        conn.close()


@contextmanager
def connect_auth(home: Path, *, readonly: bool = False):
    ensure_outside_repo(home)
    auth_path = home / "auth.sqlite3"
    if not auth_path.is_file():
        if readonly:
            raise ValueError("auth store is not initialized")
        ensure_auth_store(home)
    uri_mode = "ro" if readonly else "rw"
    conn = sqlite3.connect(
        auth_path.resolve().as_uri() + f"?mode={uri_mode}",
        uri=True,
        timeout=store.BUSY_TIMEOUT_SECONDS,
    )
    conn.row_factory = sqlite3.Row
    try:
        with conn:
            if not readonly:
                conn.execute("PRAGMA secure_delete=ON")
            yield conn
    finally:
        conn.close()


def _hash_token(raw_token: str) -> str:
    return hashlib.sha256(raw_token.encode("utf-8")).hexdigest()


# -------------------- CC Switch Settings Inspector (Explicit Pinning Only) --------------------


def read_cc_switch_claude_settings(settings_path: Path | None = None) -> dict[str, str]:
    """Read provider settings, including Claude's model selection outside the env block."""
    path = settings_path or (Path.home() / ".claude" / "settings.json")
    if not path.is_file():
        return {}
    try:
        raw = json.loads(path.read_text(encoding="utf-8-sig"))
        if not isinstance(raw, dict):
            return {}
        env_obj = raw.get("env", {})
        if not isinstance(env_obj, dict):
            env_obj = {}
        env = {k: str(v).strip() for k, v in env_obj.items() if v is not None and str(v).strip()}
        model = raw.get("model")
        if isinstance(model, str) and model.strip():
            env.setdefault("ANTHROPIC_MODEL", model.strip())
        return env
    except (OSError, json.JSONDecodeError):
        return {}


# -------------------- Scoped Client Tokens --------------------


CAPABILITIES = ("published.read", "sessions.read", "memory.read", "obsidian.read", "delegate.run")


def require_grant(home, cid, project, capability):
    with connect_auth(home, readonly=True) as db:
        row = db.execute("""SELECT capabilities FROM connections WHERE id=? AND project=? AND revoked_at IS NULL
                            AND (expires_at IS NULL OR expires_at>?)""", (cid, project, time.time())).fetchone()
        if not row or capability not in json.loads(row["capabilities"]):
            raise PermissionError("connection unavailable")


def issue_connection(home, label, project, capabilities=(), ttl_days=None, vault=None):
    project = store.slug(project)
    label = store.slug(label)
    if project in ("assistant", "global", "all"):
        raise ValueError("select one project")
    grants = set(capabilities) | {"published.read"}
    if grants.difference(CAPABILITIES) or (ttl_days is not None and ttl_days <= 0):
        raise ValueError("invalid capability or lifetime")
    ensure_auth_store(home)
    cid = uuid4().hex
    raw = "pah_c1_" + secrets.token_urlsafe(32)
    expiry = time.time() + ttl_days * 86400 if ttl_days else None
    with connect_auth(home) as db:
        if "obsidian.read" in grants:
            roots = load_runtime_config(home, include_env=False).sources.obsidian_dirs
            if not vault or str(Path(vault).resolve(strict=True)) not in roots:
                raise ValueError("specify one registered vault with --vault")
            db.execute("INSERT INTO connection_vaults VALUES(?,?)", (cid, str(Path(vault).resolve())))
        db.execute("INSERT INTO connections VALUES(?,?,?,?,?,?,?,NULL,NULL)",
                   (cid, _hash_token(raw), label, project, json.dumps(sorted(grants)), store.timestamp(), expiry))
    return {"connection_id": cid, "token": raw, "project": project, "capabilities": sorted(grants)}


def manage_connection(home, action, cid=None, capabilities=()):
    ensure_auth_store(home)
    with connect_auth(home) as db:
        db.execute("BEGIN IMMEDIATE")
        rows = db.execute("""SELECT id AS connection_id,label,project,capabilities,created_at,
                             expires_at,last_used,revoked_at FROM connections WHERE ? IS NULL OR id=?""",
                          (cid, cid)).fetchall()
        items = [{**dict(r), "capabilities": json.loads(r["capabilities"])} for r in rows]
        if action == "list":
            return items
        if not cid or not items:
            raise ValueError("connection not found")
        item = items[0]
        if action == "show":
            return item
        if item["revoked_at"]:
            raise ValueError("connection revoked")
        if action == "revoke":
            db.execute("UPDATE connections SET revoked_at=? WHERE id=?", (store.timestamp(), cid))
        elif action == "narrow":
            keep = set(capabilities) | {"published.read"}
            if not keep.issubset(item["capabilities"]):
                raise ValueError("cannot expand grants")
            db.execute("UPDATE connections SET capabilities=? WHERE id=?", (json.dumps(sorted(keep)), cid))
        elif action == "rotate":
            raw = "pah_c1_" + secrets.token_urlsafe(32)
            db.execute("UPDATE connections SET token_hash=? WHERE id=?", (_hash_token(raw), cid))
            return {"connection_id": cid, "token": raw}
        else:
            raise ValueError("invalid connection operation")
    return {"connection_id": cid, "action": action}


def issue_client_token(
    home: Path,
    client: str,
    projects: list[str],
    *,
    allow_proposals: bool = False,
) -> dict[str, Any]:
    client_slug = store.slug(client)
    cleaned: list[str] = []
    for p in projects:
        p = p.strip()
        if p in ("all", "*"):
            raise ValueError("wildcard or 'all' project scope is forbidden for client tokens")
        ps = store.slug(p)
        if ps not in cleaned:
            cleaned.append(ps)
    if not cleaned:
        raise ValueError("provide at least one allowed project slug")

    ensure_auth_store(home)
    token_id = uuid4().hex
    raw_token = f"pah_{secrets.token_urlsafe(32)}"
    token_hash = _hash_token(raw_token)
    now = store.timestamp()

    with connect_auth(home) as db:
        db.execute(
            "INSERT INTO client_tokens VALUES (?,?,?,?,?,?,NULL)",
            (token_id, token_hash, client_slug, json.dumps(cleaned), int(bool(allow_proposals)), now),
        )
    return {
        "id": token_id,
        "client": client_slug,
        "token": raw_token,
        "allowed_projects": cleaned,
        "allow_proposals": bool(allow_proposals),
        "created_at": now,
    }


def list_client_tokens(home: Path) -> list[dict[str, Any]]:
    ensure_auth_store(home)
    with connect_auth(home, readonly=True) as db:
        rows = db.execute(
            "SELECT id, client, allowed_projects, allow_proposals, created_at, revoked_at "
            "FROM client_tokens ORDER BY created_at, id"
        ).fetchall()
    return [
        {
            "id": r["id"],
            "client": r["client"],
            "allowed_projects": json.loads(r["allowed_projects"]),
            "allow_proposals": bool(r["allow_proposals"]),
            "legacy_assistant": "assistant" in json.loads(r["allowed_projects"]),
            "created_at": r["created_at"],
            "revoked_at": r["revoked_at"],
        }
        for r in rows
    ]


def revoke_client_token(home: Path, token_id: str) -> dict[str, str]:
    tid = store.note_id(token_id)
    ensure_auth_store(home)
    with connect_auth(home) as db:
        changed = db.execute(
            "UPDATE client_tokens SET revoked_at=? WHERE id=? AND revoked_at IS NULL",
            (store.timestamp(), tid),
        ).rowcount
    if changed != 1:
        raise ValueError("active token not found")
    return {"id": tid, "status": "revoked"}


def authenticate_client_token(home: Path, bearer_token: str) -> dict[str, Any]:
    raw = bearer_token.strip()
    if not raw.startswith("pah_") or len(raw) < 20:
        raise PermissionError("invalid bearer token")
    thash = _hash_token(raw)
    ensure_auth_store(home)
    if raw.startswith("pah_c1_"):
        with connect_auth(home) as db:
            now = time.time()
            connection = db.execute("""UPDATE connections SET last_used=? WHERE token_hash=? AND revoked_at IS NULL
                                       AND (expires_at IS NULL OR expires_at>?) RETURNING *""",
                                    (now, thash, now)).fetchone()
            if connection:
                return {"id": connection["id"], "connection_id": connection["id"], "client": connection["label"],
                        "allowed_projects": [connection["project"]], "allow_proposals": False,
                        "capabilities": json.loads(connection["capabilities"])}
    with connect_auth(home, readonly=True) as db:
        row = db.execute(
            "SELECT id, client, allowed_projects, allow_proposals, revoked_at "
            "FROM client_tokens WHERE token_hash=?",
            (thash,),
        ).fetchone()
    if row is None or row["revoked_at"] is not None:
        raise PermissionError("invalid or revoked bearer token")
    return {
        "id": row["id"],
        "client": row["client"],
        "allowed_projects": json.loads(row["allowed_projects"]),
        "allow_proposals": bool(row["allow_proposals"]),
    }


def resolve_authorized_project(token_info: dict[str, Any], requested_project: str | None) -> str:
    """Resolve target project solely from request + token scope (never from a global default)."""
    allowed: list[str] = token_info["allowed_projects"]
    if requested_project is None or not str(requested_project).strip():
        if len(allowed) == 1:
            return allowed[0]
        raise ValueError("project must be specified explicitly when token covers multiple projects")
    cand = str(requested_project).strip()
    if cand in ("all", "*"):
        raise PermissionError("cross-project ('all') access is reserved for local owner CLI")
    proj = store.slug(cand)
    if proj not in allowed:
        raise PermissionError(f"token is not authorized for project '{proj}'")
    return proj


# -------------------- Project Egress Policies --------------------


def set_project_policy(
    home: Path,
    project: str,
    *,
    scope: str,
    repo_path: str | None = None,
    agent: str = "demo",
    binary: str | None = None,
    endpoint: str | None = None,
    model: str | None = None,
    from_cc_switch: bool = False,
    claude_settings_path: Path | None = None,
    redact_aliases: dict[str, str] | None = None,
    allowed_test_patterns: list[str] | None = None,
) -> dict[str, Any]:
    proj = store.slug(project)
    if scope not in SCOPES:
        raise ValueError(f"scope must be one of {SCOPES}")

    if from_cc_switch:
        cc_env = read_cc_switch_claude_settings(claude_settings_path)
        if not endpoint:
            endpoint = cc_env.get("ANTHROPIC_BASE_URL") or delegation.CLAUDE_HOST
        if not model and cc_env.get("ANTHROPIC_MODEL"):
            model = cc_env["ANTHROPIC_MODEL"]

    if model is not None and not delegation.MODEL.fullmatch(model):
        raise ValueError("invalid model name")

    norm_repo = ""
    if repo_path:
        rp = Path(repo_path).expanduser()
        if not rp.is_absolute():
            raise ValueError("repo_path must be an absolute local directory path")
        resolved_rp = rp.resolve(strict=True)
        if not resolved_rp.is_dir():
            raise ValueError("repo_path is not an existing directory")
        norm_repo = str(resolved_rp)

    if scope in ("repo-read", "repo-write") and not norm_repo:
        raise ValueError(f"scope '{scope}' requires --repo pointing to the project directory")

    bin_path = ""
    bin_sha = ""
    dest = "offline"
    if scope == "none" or agent == "demo":
        if agent not in ("demo", "claude-code"):
            raise ValueError("supported policy agents are 'demo' and 'claude-code'")
        agent = "demo" if scope == "none" else agent
        if agent == "claude-code":
            if not binary:
                raise ValueError("claude-code policy requires --binary")
            bin_path, bin_sha = delegation.binary_identity(binary)
            dest = delegation.validate_endpoint(endpoint or delegation.CLAUDE_HOST)
    else:
        if agent != "claude-code":
            raise ValueError("repo analysis/write policies currently support 'demo' or 'claude-code'")
        if not binary:
            raise ValueError("claude-code policy requires --binary")
        bin_path, bin_sha = delegation.binary_identity(binary)
        dest = delegation.validate_endpoint(endpoint or delegation.CLAUDE_HOST)

    ensure_auth_store(home)
    now = store.timestamp()
    aliases_json = json.dumps(redact_aliases or {}, ensure_ascii=False, sort_keys=True)
    tests_json = json.dumps(["Bash(pytest *)"] if allowed_test_patterns is None else allowed_test_patterns, ensure_ascii=False)

    with connect_auth(home) as db:
        db.execute(
            """
            INSERT INTO egress_policies
            (project, scope, repo_path, agent, binary, binary_sha256, destination, model, redact_aliases, allowed_test_patterns, updated_at)
            VALUES (?,?,?,?,?,?,?,?,?,?,?)
            ON CONFLICT(project) DO UPDATE SET
                scope=excluded.scope,
                repo_path=excluded.repo_path,
                agent=excluded.agent,
                binary=excluded.binary,
                binary_sha256=excluded.binary_sha256,
                destination=excluded.destination,
                model=excluded.model,
                redact_aliases=excluded.redact_aliases,
                allowed_test_patterns=excluded.allowed_test_patterns,
                updated_at=excluded.updated_at
            """,
            (proj, scope, norm_repo, agent, bin_path, bin_sha, dest, model, aliases_json, tests_json, now),
        )
    return get_project_policy(home, proj)


def get_project_policy(home: Path, project: str) -> dict[str, Any]:
    proj = store.slug(project)
    ensure_auth_store(home)
    with connect_auth(home, readonly=True) as db:
        row = db.execute("SELECT * FROM egress_policies WHERE project=?", (proj,)).fetchone()
    if row is None:
        return {
            "project": proj,
            "scope": "none",
            "repo_path": "",
            "agent": "demo",
            "binary": "",
            "binary_sha256": "",
            "destination": "offline",
            "model": None,
            "redact_aliases": {},
            "allowed_test_patterns": [],
        }
    return {
        "project": row["project"],
        "scope": row["scope"],
        "repo_path": row["repo_path"],
        "agent": row["agent"],
        "binary": row["binary"],
        "binary_sha256": row["binary_sha256"],
        "destination": row["destination"],
        "model": row["model"],
        "redact_aliases": json.loads(row["redact_aliases"]),
        "allowed_test_patterns": json.loads(row["allowed_test_patterns"]),
        "updated_at": row["updated_at"],
    }


def list_project_policies(home: Path) -> list[dict[str, Any]]:
    ensure_auth_store(home)
    with connect_auth(home, readonly=True) as db:
        rows = db.execute("SELECT project FROM egress_policies ORDER BY project").fetchall()
    return [get_project_policy(home, r["project"]) for r in rows]


def verify_project_egress(
    home: Path,
    project: str,
    *,
    required_scope: str,
    ambient_endpoint: str | None = None,
    claude_settings_path: Path | None = None,
) -> dict[str, Any]:
    """Verify explicit egress permission, binary hash, and provider origin (env + CC Switch) before sending data."""
    policy = get_project_policy(home, project)
    if _SCOPE_RANK[policy["scope"]] < _SCOPE_RANK[required_scope]:
        raise PermissionError(
            f"project '{policy['project']}' egress scope is '{policy['scope']}', "
            f"which does not permit '{required_scope}'; run 'personal-ai-hub policy set' locally first"
        )

    if policy["agent"] != "demo":
        cur_bin, cur_sha = delegation.binary_identity(policy["binary"])
        if cur_bin != policy["binary"] or cur_sha != policy["binary_sha256"]:
            raise PermissionError("CLI binary changed since policy approval; re-confirm 'policy set'")

        # 1. Check ambient environment variable drift
        env_ep = ambient_endpoint if ambient_endpoint is not None else os.environ.get("ANTHROPIC_BASE_URL")
        if env_ep and env_ep.strip():
            norm_env = delegation.validate_endpoint(env_ep.strip())
            if norm_env != policy["destination"]:
                raise PermissionError(
                    f"active environment endpoint ({norm_env}) differs from approved project policy "
                    f"({policy['destination']}); re-confirm 'policy set' before sending data"
                )

        # 2. Check CC Switch ~/.claude/settings.json drift if present
        cc_env = read_cc_switch_claude_settings(claude_settings_path)
        cc_ep = cc_env.get("ANTHROPIC_BASE_URL", "").strip()
        if cc_ep:
            norm_cc = delegation.validate_endpoint(cc_ep)
            if norm_cc != policy["destination"]:
                raise PermissionError(
                    f"CC Switch active provider ({norm_cc}) differs from approved project policy "
                    f"({policy['destination']}); re-run 'policy set --from-cc-switch' to confirm new provider"
                )

    return policy


def resolve_pinned_claude_credentials(
    approved_destination: str,
    claude_settings_path: Path | None = None,
) -> dict[str, str]:
    """Resolve auth env vars for an ALREADY verified destination (supports shell env or matching CC Switch)."""
    env_key = os.environ.get("ANTHROPIC_API_KEY", "").strip()
    env_tok = os.environ.get("ANTHROPIC_AUTH_TOKEN", "").strip()
    if env_key:
        return {"ANTHROPIC_API_KEY": env_key, "ANTHROPIC_BASE_URL": approved_destination}
    if env_tok:
        return {"ANTHROPIC_AUTH_TOKEN": env_tok, "ANTHROPIC_BASE_URL": approved_destination}

    cc_env = read_cc_switch_claude_settings(claude_settings_path)
    cc_ep_raw = cc_env.get("ANTHROPIC_BASE_URL", "").strip() or delegation.CLAUDE_HOST
    norm_cc = delegation.validate_endpoint(cc_ep_raw)
    if norm_cc != approved_destination:
        raise PermissionError(
            f"CC Switch endpoint ({norm_cc}) does not match approved destination ({approved_destination})"
        )
    if cc_env.get("ANTHROPIC_API_KEY"):
        return {"ANTHROPIC_API_KEY": cc_env["ANTHROPIC_API_KEY"], "ANTHROPIC_BASE_URL": approved_destination}
    if cc_env.get("ANTHROPIC_AUTH_TOKEN"):
        return {"ANTHROPIC_AUTH_TOKEN": cc_env["ANTHROPIC_AUTH_TOKEN"], "ANTHROPIC_BASE_URL": approved_destination}

    raise ValueError(
        "set ANTHROPIC_API_KEY locally or configure a matching provider in CC Switch (~/.claude/settings.json)"
    )


# -------------------- Telegram Pairing & Persistent Approval Bindings --------------------


def get_telegram_owners(home: Path) -> list[int]:
    ensure_auth_store(home)
    with connect_auth(home, readonly=True) as db:
        row = db.execute("SELECT value FROM telegram_state WHERE key='owners'").fetchone()
    if not row:
        return []
    return [int(x) for x in json.loads(row["value"])]


def open_telegram_pair_window(
    home: Path,
    *,
    ttl_seconds: int = 180,
    allow_additional: bool = False,
) -> dict[str, Any]:
    ensure_auth_store(home)
    owners = get_telegram_owners(home)
    if owners and not allow_additional:
        raise ValueError("an owner is already paired; pass --allow-additional to pair another ID")
    code = f"{secrets.randbelow(900000) + 100000}"
    expires_at = int(time.time()) + min(max(30, ttl_seconds), 300)
    payload = {
        "code_sha256": _hash_token(code),
        "expires_at": expires_at,
        "attempts": 0,
        "allow_additional": bool(allow_additional),
    }
    with connect_auth(home) as db:
        db.execute(
            "INSERT INTO telegram_state VALUES('pair_window', ?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (json.dumps(payload),),
        )
    return {"code": code, "expires_at": expires_at}


def consume_telegram_pair_code(home: Path, user_id: int, submitted_code: str) -> bool:
    """Atomically verify and consume a 3-minute pairing code for a private-chat user."""
    if not isinstance(user_id, int) or user_id <= 0:
        return False
    clean_code = submitted_code.strip()
    if not clean_code.isdigit() or len(clean_code) != 6:
        return False

    ensure_auth_store(home)
    now = int(time.time())
    with connect_auth(home) as db:
        db.execute("BEGIN IMMEDIATE")
        w_row = db.execute("SELECT value FROM telegram_state WHERE key='pair_window'").fetchone()
        if not w_row:
            return False
        window = json.loads(w_row["value"])
        if now > int(window.get("expires_at", 0)) or int(window.get("attempts", 0)) >= 3:
            db.execute("DELETE FROM telegram_state WHERE key='pair_window'")
            return False

        o_row = db.execute("SELECT value FROM telegram_state WHERE key='owners'").fetchone()
        owners: list[int] = [int(x) for x in json.loads(o_row["value"])] if o_row else []
        if owners and not window.get("allow_additional"):
            db.execute("DELETE FROM telegram_state WHERE key='pair_window'")
            return False

        submitted_hash = _hash_token(clean_code)
        if not hmac.compare_digest(submitted_hash, str(window.get("code_sha256", ""))):
            window["attempts"] = int(window.get("attempts", 0)) + 1
            if window["attempts"] >= 3:
                db.execute("DELETE FROM telegram_state WHERE key='pair_window'")
            else:
                db.execute(
                    "UPDATE telegram_state SET value=? WHERE key='pair_window'",
                    (json.dumps(window),),
                )
            return False

        if user_id not in owners:
            owners.append(user_id)
        db.execute(
            "INSERT INTO telegram_state VALUES('owners', ?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (json.dumps(owners),),
        )
        db.execute("DELETE FROM telegram_state WHERE key='pair_window'")
        return True


def save_telegram_approval(
    home: Path,
    *,
    plan_id: str,
    owner_user_id: int,
    chat_id: int,
    message_id: int | None,
    project: str,
    approval_sha256: str,
    proposal_excerpt: str,
    expires_at: int,
) -> None:
    ensure_auth_store(home)
    now = int(time.time())
    with connect_auth(home) as db:
        db.execute("DELETE FROM telegram_approvals WHERE expires_at <= ?", (now,))
        db.execute(
            """
            INSERT INTO telegram_approvals
            (plan_id, owner_user_id, chat_id, message_id, project, approval_sha256, proposal_excerpt, expires_at)
            VALUES (?,?,?,?,?,?,?,?)
            ON CONFLICT(plan_id) DO UPDATE SET message_id=excluded.message_id
            """,
            (
                store.note_id(plan_id),
                int(owner_user_id),
                int(chat_id),
                int(message_id) if message_id is not None else None,
                store.slug(project),
                approval_sha256,
                proposal_excerpt[:600],
                int(expires_at),
            ),
        )


def get_telegram_approval(home: Path, plan_id: str) -> dict[str, Any] | None:
    ensure_auth_store(home)
    with connect_auth(home, readonly=True) as db:
        row = db.execute(
            "SELECT * FROM telegram_approvals WHERE plan_id=?",
            (store.note_id(plan_id),),
        ).fetchone()
    return dict(row) if row else None


def delete_telegram_approval(home: Path, plan_id: str) -> None:
    ensure_auth_store(home)
    with connect_auth(home) as db:
        db.execute("DELETE FROM telegram_approvals WHERE plan_id=?", (store.note_id(plan_id),))


def pop_project_telegram_approvals(home: Path, project: str) -> list[dict[str, Any]]:
    proj = store.slug(project)
    ensure_auth_store(home)
    with connect_auth(home) as db:
        db.execute("BEGIN IMMEDIATE")
        rows = db.execute("SELECT * FROM telegram_approvals WHERE project=?", (proj,)).fetchall()
        db.execute("DELETE FROM telegram_approvals WHERE project=?", (proj,))
    return [dict(r) for r in rows]
