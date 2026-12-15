"""YAML configuration: schema, defaults inheritance and macro expansion."""

import os
import re
from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, model_validator

SwapPolicy = Literal["reject_when_busy", "reject_always", "auto_swap"]
Command = str | list[str]

# Filled in at runtime, so they stay as placeholders after loading.
RUNTIME_MACROS = ("PORT", "PID")
_VAR = re.compile(r"\$\{(\w+)\}")


def expand(text: str, values: dict[str, str], keep: tuple[str, ...] = ()) -> str:
    """Replace ${NAME} with values[NAME]; names in `keep` stay as-is, anything else is an error."""

    def sub(m: re.Match) -> str:
        name = m.group(1)
        if name in values:
            return values[name]
        if name in keep:
            return m.group(0)
        raise ValueError(f"unknown macro ${{{name}}}")

    return _VAR.sub(sub, text)


def expand_cmd(cmd: Command, values: dict[str, str], keep: tuple[str, ...] = ()) -> Command:
    if isinstance(cmd, str):
        return expand(cmd, values, keep)
    return [expand(part, values, keep) for part in cmd]


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class ServerConfig(_Strict):
    host: str = "127.0.0.1"
    port: int = 8080
    health_check_timeout: float = 300  # seconds a model may take to become healthy
    shutdown_timeout: float = 15  # seconds before a stopping model is force-killed


class Defaults(_Strict):
    ttl: float = 0  # idle unload in seconds, 0 = never
    busy_cooldown: float = 90  # protect a model this long after its last request ended
    swap_policy: SwapPolicy = "reject_when_busy"
    min_free_vram_mb: int = 0
    min_free_ram_mb: int = 0
    # Global only: GPU memory measurement.
    total_vram_mb: int | None = None  # overrides the detected VRAM total
    vram_probe_cmd: Command | None = None  # prints free VRAM in MiB; replaces auto-detection


class ModelConfig(_Strict):
    cmd: Command
    cmd_stop: Command | None = None
    cwd: str | None = None
    env: dict[str, str] = Field(default_factory=dict)
    proxy: str = "http://127.0.0.1:${PORT}"
    upstream_model: str | None = None
    aliases: list[str] = Field(default_factory=list)
    check_endpoint: str = "/health"  # or "none"
    check_timeout: float | None = None  # defaults to server.health_check_timeout
    # None = inherit from `defaults`, resolved when the config is loaded.
    ttl: float | None = None
    busy_cooldown: float | None = None
    swap_policy: SwapPolicy | None = None
    min_free_vram_mb: int | None = None
    min_free_ram_mb: int | None = None


INHERITED = ("ttl", "busy_cooldown", "swap_policy", "min_free_vram_mb", "min_free_ram_mb")


class Config(_Strict):
    server: ServerConfig = Field(default_factory=ServerConfig)
    defaults: Defaults = Field(default_factory=Defaults)
    macros: dict[str, str] = Field(default_factory=dict)
    models: dict[str, ModelConfig] = Field(min_length=1)

    @model_validator(mode="after")
    def _resolve(self) -> "Config":
        reserved = {"MODEL_ID", *RUNTIME_MACROS} & self.macros.keys()
        if reserved:
            raise ValueError(f"macros may not redefine built-ins: {sorted(reserved)}")

        names: dict[str, str] = {}
        for model_id, m in self.models.items():
            for name in [model_id, *m.aliases]:
                if name in names:
                    raise ValueError(f"'{name}' is used by '{names[name]}' and '{model_id}'")
                names[name] = model_id

            for field in INHERITED:
                if getattr(m, field) is None:
                    setattr(m, field, getattr(self.defaults, field))
            if m.check_timeout is None:
                m.check_timeout = self.server.health_check_timeout

            values = {**self.macros, "MODEL_ID": model_id}
            try:
                m.cmd = expand_cmd(m.cmd, values, keep=("PORT",))
                if m.cmd_stop is not None:
                    m.cmd_stop = expand_cmd(m.cmd_stop, values, keep=RUNTIME_MACROS)
                if m.cwd is not None:
                    m.cwd = expand(m.cwd, values)
                m.env = {k: expand(v, values, keep=("PORT",)) for k, v in m.env.items()}
                m.proxy = expand(m.proxy, values, keep=("PORT",))
            except ValueError as e:
                raise ValueError(f"model '{model_id}': {e}") from None
        return self

    def resolve(self, name: str) -> str | None:
        """Model id for a model id or alias."""
        if name in self.models:
            return name
        return next((mid for mid, m in self.models.items() if name in m.aliases), None)


def load_config(path: str | os.PathLike | None = None) -> Config:
    path = Path(path or os.environ.get("LOCAL_AGENT_SWAP_CONFIG") or "config.yaml")
    data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    return Config.model_validate(data)
