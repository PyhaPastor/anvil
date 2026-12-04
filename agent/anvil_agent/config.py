"""Anvil Agent configuration loader."""
from __future__ import annotations
import logging
import os
from pathlib import Path
from typing import Optional
import toml
from pydantic import BaseModel, field_validator

CONFIG_PATH = os.environ.get("ANVIL_AGENT_CONFIG", "./config.toml")
PERSISTENT_WORKDIR = "/var/lib/anvil-agent/workdir"


class AgentConfig(BaseModel):
    name: str = "Agent-01"
    server_url: str = "https://127.0.0.1:443"
    api_token: str = ""
    poll_interval: int = 5
    verify_tls: bool = True
    ca_bundle: Optional[str] = None
    # Consecutive HTTP 401s before the agent decides its token was rotated out
    # from under it (re-provision) and exits so systemd restarts it with the new
    # token from config.toml. See Bug 13.
    auth_failure_limit: int = 3

    @field_validator("server_url")
    @classmethod
    def strip_trailing_slash(cls, v: str) -> str:
        return v.rstrip("/")

    @field_validator("poll_interval")
    @classmethod
    def min_poll(cls, v: int) -> int:
        return max(v, 2)


class HashcatConfig(BaseModel):
    binary: str = "/usr/bin/hashcat"
    extra_flags: str = ""
    workdir: str = PERSISTENT_WORKDIR
    potfile: str = ""
    cpu_fallback: bool = True       # use CPU device when no GPU is found
    # Restrict OpenCL device types: 1=CPU, 2=GPU, 4=all.  Empty = hashcat default.
    # Set "2" on GPU machines to force GPU OpenCL selection and skip the probe.
    opencl_device_types: str = ""

    # ── Stall watchdog (Bug 1) ────────────────────────────────────────────────
    # A running crack with --status-timer=1 prints a status line every second.
    # If that stream goes silent for longer than stall_timeout_seconds *after
    # cracking has begun*, the agent treats hashcat as hung, kills it, and fails
    # the job — instead of waiting forever while the dashboard shows frozen
    # progress. 0 disables the running-stall watchdog.
    stall_timeout_seconds: int = 120
    # A separate, deliberately generous grace period that applies BEFORE the
    # first status line arrives. Big jobs legitimately spend minutes here with
    # no stdout (building the dictionary cache, autotuning the kernel). During
    # warmup the watchdog treats process CPU/IO activity as proof-of-life and
    # keeps resetting this clock, so a large-but-progressing cache build is never
    # killed regardless of size; only a process that is genuinely idle (no output
    # AND no CPU/IO) for this long is treated as hung and aborted. 0 disables the
    # warmup watchdog entirely (no limit until cracking actually starts).
    # (Activity detection is Linux-only; elsewhere this falls back to pure
    # stdout-silence, so keep it large on non-Linux agents.)
    warmup_timeout_seconds: int = 1800

    @field_validator("stall_timeout_seconds", "warmup_timeout_seconds")
    @classmethod
    def non_negative_timeout(cls, v: int) -> int:
        return max(v, 0)

    @field_validator("workdir")
    @classmethod
    def reject_volatile_workdir(cls, v: str) -> str:
        # /tmp is wiped on reboot; the wordlist cache must survive restarts so
        # large downloads aren't re-fetched. Redirect with a loud warning rather
        # than crash so existing deployments keep running after upgrade.
        normalized = v.replace("\\", "/").rstrip("/") or "/"
        if normalized == "/tmp" or normalized.startswith("/tmp/"):
            logging.getLogger("anvil.agent.config").warning(
                "hashcat.workdir=%r is under /tmp (wiped on reboot). "
                "Using persistent fallback %s. Edit config.toml to silence this warning.",
                v, PERSISTENT_WORKDIR,
            )
            return PERSISTENT_WORKDIR
        return v


class HardwareConfig(BaseModel):
    sample_interval: int = 2
    gpu_backend: str = "gputil"


class LoggingConfig(BaseModel):
    level: str = "INFO"
    file: str = "./anvil-agent.log"
    max_bytes: int = 10 * 1024 * 1024   # 10 MB per file
    backup_count: int = 5               # keep 5 rotated files


class Settings(BaseModel):
    agent: AgentConfig
    hashcat: HashcatConfig = HashcatConfig()
    hardware: HardwareConfig = HardwareConfig()
    logging: LoggingConfig = LoggingConfig()


def load_settings() -> Settings:
    if not Path(CONFIG_PATH).exists():
        raise FileNotFoundError(f"Config not found: {CONFIG_PATH}")
    raw = toml.load(CONFIG_PATH)
    return Settings(**raw)


settings: Settings = load_settings()
