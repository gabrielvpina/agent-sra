"""Runtime configuration loaded from environment variables."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

VALID_FORMATS = frozenset({"json", "brief", "table", "tsv", "ids"})


@dataclass(frozen=True)
class Config:
    email: str | None
    api_key: str | None
    cache_path: Path
    default_format: str | None
    tool_name: str = "agent-sra"

    @property
    def rate_limit_rps(self) -> float:
        return 10.0 if self.api_key else 3.0

    @property
    def min_request_interval_s(self) -> float:
        # Small safety margin under NCBI's 3 or 10 req/s ceiling.
        return 1.0 / (self.rate_limit_rps * 0.9)


def default_cache_path() -> Path:
    xdg = os.environ.get("XDG_CACHE_HOME")
    base = Path(xdg) if xdg else Path.home() / ".cache"
    return base / "agent-sra" / "cache.db"


def load_config() -> Config:
    cache_env = os.environ.get("AGENT_SRA_CACHE")
    fmt_env = os.environ.get("AGENT_SRA_FORMAT")
    return Config(
        email=os.environ.get("NCBI_EMAIL") or None,
        api_key=os.environ.get("NCBI_API_KEY") or None,
        cache_path=Path(cache_env).expanduser() if cache_env else default_cache_path(),
        default_format=fmt_env.strip().lower() if fmt_env else None,
    )


def resolve_format(
    explicit: str | None,
    config_format: str | None,
    *,
    command_default: str | None = None,
    is_tty: bool,
) -> str:
    if explicit:
        return explicit.strip().lower()
    if command_default:
        return command_default
    if config_format:
        return config_format
    return "table" if is_tty else "json"
