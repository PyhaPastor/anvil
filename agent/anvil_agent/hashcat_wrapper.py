"""
Hashcat wrapper — manages the hashcat subprocess, parses machine-readable
status output, and yields progress events to callers.
"""
from __future__ import annotations
import asyncio
import json
import logging
import os
import re
import shlex
import shutil
import signal
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import AsyncIterator, List, Optional

from .config import settings

logger = logging.getLogger("anvil.agent.hashcat")

# Hashcat --machine-readable --status-json progress line pattern
_STATUS_JSON_RE = re.compile(r"^\{.*\"status\".*\}$")


@dataclass
class CrackResult:
    hash_value: str
    plaintext: str
    time_to_crack_seconds: Optional[float] = None


@dataclass
class ProgressEvent:
    progress_pct: float = 0.0
    hashrate_hs: float = 0.0
    eta_seconds: Optional[int] = None
    # None means "this status line carried no recovered_hashes field" — i.e. no
    # update, as opposed to a genuine 0. The server only overwrites its live
    # count when recovered is not None, so an absent field can't zero it out.
    recovered: Optional[int] = None
    total: int = 0
    keys_tried: int = 0        # absolute number of passwords tested so far
    status: str = "running"    # running | exhausted | cracked | aborted | error
    cracked: List[CrackResult] = field(default_factory=list)
    raw_status: Optional[dict] = None
    error: Optional[str] = None
    current_candidate: Optional[str] = None


class HashcatWrapper:
    # How long readline() waits before we re-check the stall watchdog. While
    # cracking, status lines arrive ~1/s so this timeout is never hit; it only
    # governs how promptly we notice silence.
    _READ_POLL = 15

    def __init__(self) -> None:
        self._proc: Optional[asyncio.subprocess.Process] = None
        self._cancelled = False
        self._stalled = False
        self._stall_error: Optional[str] = None

    def cancel(self) -> None:
        self._cancelled = True
        if self._proc and self._proc.returncode is None:
            try:
                self._proc.terminate()
            except ProcessLookupError:
                pass

    async def run(
        self,
        job_id: int,
        attack_mode: int,
        hash_type: Optional[int],
        hash_list_files: List[str],
        wordlist_path: Optional[str],
        rule_paths: List[str],
        mask: Optional[str],
        extra_flags: Optional[str],
        started_at_ts: float,
        outfile_path: Path,
    ) -> AsyncIterator[ProgressEvent]:
        # NOTE: self._cancelled is deliberately NOT reset here. A fresh wrapper is
        # created per job, and a cancel can arrive while the runner is still staging
        # files (before this generator first advances); resetting here would clobber
        # it. __init__ already initialised it to False.
        self._stalled = False
        self._stall_error = None

        # Resolve binary
        binary = settings.hashcat.binary
        if not shutil.which(binary):
            yield ProgressEvent(status="error", error=f"hashcat binary not found: {binary}")
            return

        # Cracked-results outfile lives inside the per-job dir, so the runner's
        # rmtree(job_dir) at end-of-run wipes plaintexts along with hash lists.
        workdir = Path(settings.hashcat.workdir)
        workdir.mkdir(parents=True, exist_ok=True)
        outfile = outfile_path

        # Pre-create XDG dirs under our workdir.
        # - XDG_DATA_HOME: hashcat session .pid / .induct files
        # - XDG_CACHE_HOME: pocl OpenCL kernel cache — pocl silently fails to
        #   initialise (no devices) if it cannot write here, which happens when
        #   the service user has no home directory (--no-create-home).
        # - fake_home / .nv: NVIDIA OpenCL runtime kernel cache; without a
        #   writable HOME the NVIDIA ICD silently enumerates zero devices.
        xdg_root       = workdir / "xdg"
        xdg_data_home  = xdg_root / "data"
        xdg_cache_home = xdg_root / "cache"
        fake_home      = xdg_root / "home"
        (xdg_data_home  / "hashcat" / "sessions").mkdir(parents=True, exist_ok=True)
        (xdg_cache_home / "pocl").mkdir(parents=True, exist_ok=True)
        (fake_home / ".nv" / "ComputeCache").mkdir(parents=True, exist_ok=True)

        # Auto-detect hash type if not specified
        effective_hash_type = hash_type
        if effective_hash_type is None:
            effective_hash_type = await self._identify_hash_type(
                binary, hash_list_files,
                xdg_data_home=str(xdg_data_home),
                xdg_cache_home=str(xdg_cache_home),
            )
            if effective_hash_type is None:
                yield ProgressEvent(
                    status="error",
                    error="Could not auto-detect hash type. Please specify manually.",
                )
                return
            logger.info("Job %d: auto-detected hash type %d", job_id, effective_hash_type)

        # Probe for GPU devices; fall back to CPU virtual device if none found.
        # Skip the probe entirely if the user has explicitly configured which
        # OpenCL device types to use — they know their hardware better than the probe.
        use_cpu_fallback = False
        if settings.hashcat.cpu_fallback and not settings.hashcat.opencl_device_types:
            has_gpu = await self._probe_has_gpu(
                binary,
                xdg_data_home=str(xdg_data_home),
                xdg_cache_home=str(xdg_cache_home),
                home=str(fake_home),
            )
            if not has_gpu:
                use_cpu_fallback = True
                logger.warning(
                    "Job %d: no GPU devices found — using CPU fallback (-D 1). "
                    "Performance will be limited. "
                    "If this machine has a GPU, set opencl_device_types = \"2\" in config.toml "
                    "to skip this probe and force GPU selection.",
                    job_id,
                )

        cmd = self._build_command(
            binary=binary,
            attack_mode=attack_mode,
            hash_type=effective_hash_type,
            hash_list_files=hash_list_files,
            wordlist_path=wordlist_path,
            rule_paths=rule_paths,
            mask=mask,
            extra_flags=extra_flags,
            outfile=str(outfile),
            cpu_fallback=use_cpu_fallback,
        )

        logger.info("Job %d: launching hashcat: %s", job_id, " ".join(shlex.quote(a) for a in cmd))

        try:
            self._proc = await asyncio.create_subprocess_exec(
                *cmd,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                env=self._safe_env(
                    xdg_data_home=str(xdg_data_home),
                    xdg_cache_home=str(xdg_cache_home),
                    home=str(fake_home),
                ),
            )
        except OSError as exc:
            yield ProgressEvent(status="error", error=str(exc))
            return

        # A cancel may have arrived while the runner was staging files (before this
        # generator advanced). Honour it now rather than starting a doomed run.
        if self._cancelled:
            try:
                self._proc.terminate()
                await asyncio.wait_for(self._proc.wait(), timeout=5)
            except (ProcessLookupError, asyncio.TimeoutError):
                pass
            # Even a cancel this early can race a hash that was already cracked and
            # written to the outfile, so harvest it rather than discarding (Bug 12).
            yield ProgressEvent(status="aborted", cracked=self._parse_outfile(outfile))
            return

        # Collect stderr concurrently so it doesn't block the process
        stderr_chunks: list[bytes] = []

        async def _drain_stderr() -> None:
            assert self._proc.stderr is not None
            while True:
                chunk = await self._proc.stderr.read(4096)
                if not chunk:
                    break
                stderr_chunks.append(chunk)

        stderr_task = asyncio.create_task(_drain_stderr())

        try:
            async for event in self._stream_output(
                self._proc,
                started_at_ts,
                warmup_timeout=settings.hashcat.warmup_timeout_seconds,
                stall_timeout=settings.hashcat.stall_timeout_seconds,
            ):
                if self._cancelled:
                    # Stop hashcat but DON'T return early — break out and fall
                    # through to the common outfile parse below, so hashes cracked
                    # before the cancel are still harvested and reported (Bug 12).
                    try:
                        self._proc.terminate()
                    except ProcessLookupError:
                        pass
                    break
                yield event

            # Bounded: a wedged process that ignores SIGTERM must not hang us here
            # before we reach the outfile parse — the finally below force-kills it.
            try:
                await asyncio.wait_for(stderr_task, timeout=5)
            except asyncio.TimeoutError:
                stderr_task.cancel()
        finally:
            # Ensure the subprocess is dead regardless of how the generator exits
            # (normal completion, exception, or caller dropping the async-for loop).
            if self._proc.returncode is None:
                try:
                    self._proc.terminate()
                    await asyncio.wait_for(self._proc.wait(), timeout=5)
                except (ProcessLookupError, asyncio.TimeoutError):
                    try:
                        self._proc.kill()
                    except ProcessLookupError:
                        pass

        # Collect final cracked results from outfile
        cracked = self._parse_outfile(outfile)
        rc = self._proc.returncode

        # Hashcat exit codes:
        #   0 — OK (some hashes cracked)
        #   1 — Warning (no hashes cracked, but ran to completion — treat as exhausted)
        #   2 — Error (bad args, file not found, etc.)
        #   3 — Aborted by user
        # Any other non-zero code is also an error.
        if self._cancelled:
            final_status = "aborted"
            error_msg = None
        elif self._stalled:
            # Watchdog killed a hung hashcat — surface it as a failure so the
            # job stops showing frozen progress and the operator sees why.
            final_status = "error"
            error_msg = self._stall_error or "hashcat stalled — no status output"
            logger.error("Job %d: %s", job_id, error_msg)
        elif rc in (0, 1):
            # 0 = cracked something, 1 = ran to exhaustion without cracking
            final_status = "exhausted" if rc == 1 else "completed"
            error_msg = None
        else:
            final_status = "error"
            stderr_text = b"".join(stderr_chunks).decode(errors="replace").strip()
            error_msg = stderr_text or f"hashcat exited with code {rc}"
            logger.error("Job %d: hashcat rc=%d stderr=%s", job_id, rc, stderr_text[:500])

        yield ProgressEvent(
            progress_pct=100.0 if rc in (0, 1) else 0.0,
            status=final_status,
            cracked=cracked,
            error=error_msg,
        )

    def _build_command(
        self,
        binary: str,
        attack_mode: int,
        hash_type: int,
        hash_list_files: List[str],
        wordlist_path: Optional[str],
        rule_paths: List[str],
        mask: Optional[str],
        extra_flags: Optional[str],
        outfile: str,
        cpu_fallback: bool = False,
    ) -> List[str]:
        cmd: List[str] = []

        # Force hashcat to line-buffer its output. Its stdout is a pipe here (not a
        # TTY), so glibc fully-buffers it (~4 KB): --status-json lines then sit in
        # hashcat's own buffer and don't reach our readline() until the buffer fills
        # or the process exits. That freezes live progress/hashrate/recovered on the
        # dashboard and blinds the stall watchdog. `stdbuf -oL -eL` restores line
        # buffering. It execs the target in place (no extra process, so the PID we
        # track is still hashcat). Linux/coreutils only; absent elsewhere we just run
        # hashcat directly (e.g. a Windows agent).
        stdbuf = shutil.which("stdbuf")
        if stdbuf:
            cmd.extend([stdbuf, "-oL", "-eL"])

        cmd += [
            binary,
            f"--attack-mode={attack_mode}",
            f"--hash-type={hash_type}",
            "--status",
            "--status-timer=1",
            "--status-json",
            "--quiet",
            "--potfile-disable",         # we manage cracked output ourselves
            f"--outfile={outfile}",
            # hashcat 6.x outfile-format codes (composable, comma-separated):
            #   1=hash[:salt]  2=plain  3=hex_plain  4=crack_pos
            #   5=timestamp_absolute  6=timestamp_relative
            # We use "1,3" to get "hash[:salt]:hex_plain". The trailing hex field
            # is unambiguous even when the hash itself contains ':' (NetNTLMv2)
            # or the password contains ':'.  NOTE: in hashcat ≤5.x format=5 was
            # the composite hash:hex_plain — in 6.x that became timestamp.
            "--outfile-format=1,3",
        ]

        # No GPU found — restrict hashcat to OpenCL CPU devices (type 1).
        # Requires pocl-opencl-icd (or another CPU OpenCL runtime) to be installed.
        if cpu_fallback:
            cmd.extend(["-D", "1"])

        if settings.hashcat.opencl_device_types:
            cmd.extend(["--opencl-device-types", settings.hashcat.opencl_device_types])

        if settings.hashcat.potfile:
            cmd.append(f"--potfile-path={settings.hashcat.potfile}")

        # Hash list(s)
        cmd.extend(hash_list_files)

        # Attack-mode specific positional arguments
        if attack_mode == 0 and wordlist_path:      # dictionary
            cmd.append(wordlist_path)
        elif attack_mode == 1 and wordlist_path:     # combinator (needs 2 wordlists; reuse same)
            cmd.extend([wordlist_path, wordlist_path])
        elif attack_mode == 3 and mask:              # brute-force mask
            cmd.append(mask)
        elif attack_mode in (6, 7) and wordlist_path and mask:
            if attack_mode == 6:
                cmd.extend([wordlist_path, mask])
            else:
                cmd.extend([mask, wordlist_path])

        # Rule files
        for rule_path in rule_paths:
            cmd.extend(["--rules-file", rule_path])

        # Global extra flags from server config
        _global_ef = (settings.hashcat.extra_flags or "").strip()
        if _global_ef:
            cmd.extend(shlex.split(_global_ef))

        # Per-job extra flags (already validated server-side)
        # Guard against Jinja rendering Python None as the literal string "None"
        _job_ef = (extra_flags or "").strip()
        if _job_ef and _job_ef.lower() not in ("none", "null"):
            cmd.extend(shlex.split(_job_ef))

        return cmd

    async def _probe_has_gpu(
        self, binary: str, xdg_data_home: str = "", xdg_cache_home: str = "", home: str = ""
    ) -> bool:
        """
        Run `hashcat -I` (backend info) and return True if at least one GPU
        device is listed.  Falls back to False on any error so the CPU path
        is used safely.
        """
        try:
            probe_cmd = [binary, "-I"]
            if settings.hashcat.opencl_device_types:
                probe_cmd.extend(["--opencl-device-types", settings.hashcat.opencl_device_types])

            proc = await asyncio.create_subprocess_exec(
                *probe_cmd,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                env=self._safe_env(
                    xdg_data_home=xdg_data_home,
                    xdg_cache_home=xdg_cache_home,
                    home=home,
                ),
            )
            stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=15)
            output = stdout.decode(errors="replace")
            if stderr:
                logger.debug("hashcat -I stderr: %s", stderr.decode(errors="replace")[:500])
            logger.debug("hashcat -I stdout: %s", output[:1000])

            # hashcat -I prints "Type...: GPU" for GPU devices
            for line in output.splitlines():
                stripped = line.strip()
                if re.match(r"Type[\.\s]+:\s+GPU", stripped, re.IGNORECASE):
                    return True
            return False
        except Exception as exc:
            logger.debug("hashcat -I probe failed: %s", exc)
            return False

    async def _identify_hash_type(
        self, binary: str, hash_list_files: List[str],
        xdg_data_home: str = "", xdg_cache_home: str = ""
    ) -> Optional[int]:
        """Try hashcat --identify to auto-detect hash type."""
        if not hash_list_files:
            return None
        try:
            identify_cmd = [binary, "--identify", hash_list_files[0]]
            proc = await asyncio.create_subprocess_exec(
                *identify_cmd,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL,
                env=self._safe_env(
                    xdg_data_home=xdg_data_home,
                    xdg_cache_home=xdg_cache_home,
                ),
            )
            stdout, _ = await asyncio.wait_for(proc.communicate(), timeout=15)
            for line in stdout.decode(errors="replace").splitlines():
                # hashcat --identify outputs: "<mode>  <name>  <example>"
                parts = line.strip().split()
                if parts and parts[0].isdigit():
                    return int(parts[0])
        except Exception as exc:
            logger.debug("hashcat --identify failed: %s", exc)
        return None

    @staticmethod
    def _proc_activity(pid: int) -> Optional[int]:
        """A monotonically-increasing 'work done' counter for a process, or None.

        Sums the process's CPU jiffies (utime+stime from /proc/<pid>/stat) and
        its storage I/O (read_bytes+write_bytes from /proc/<pid>/io). While
        hashcat builds a large dictionary cache under --quiet it emits nothing on
        stdout, but it is busy burning CPU and reading the wordlist — so this
        counter keeps climbing. The warmup watchdog resets its silence clock
        whenever it climbs, so a legitimate (if slow) startup is never mistaken
        for a hang, regardless of wordlist size.

        Linux-only. Returns None if /proc is unavailable or unreadable (e.g. a
        non-Linux dev box), in which case the caller falls back to plain
        stdout-silence detection.
        """
        total = 0
        try:
            with open(f"/proc/{pid}/stat", "rb") as f:
                stat = f.read()
            # Fields are space-separated, but field 2 (comm) may contain spaces
            # and is wrapped in parentheses — split after the closing ')'.
            rparen = stat.rfind(b")")
            fields = stat[rparen + 2:].split()
            # After comm, field 3 is 'state'; utime/stime are fields 14/15 (1-based),
            # i.e. indices 11/12 in this post-comm slice.
            total += int(fields[11]) + int(fields[12])
        except (OSError, ValueError, IndexError):
            return None
        # I/O is best-effort: /proc/<pid>/io may be unreadable on some kernels or
        # under restrictive perms. Missing it just means we rely on CPU jiffies.
        try:
            with open(f"/proc/{pid}/io", "rb") as f:
                for line in f:
                    if line.startswith(b"read_bytes:") or line.startswith(b"write_bytes:"):
                        total += int(line.split()[1])
        except (OSError, ValueError, IndexError):
            pass
        return total

    async def _stream_output(
        self,
        proc: asyncio.subprocess.Process,
        started_at_ts: float,
        warmup_timeout: float = 0,
        stall_timeout: float = 0,
    ) -> AsyncIterator[ProgressEvent]:
        assert proc.stdout is not None

        # Stall watchdog state. We measure silence from the last line hashcat
        # emitted and apply two different limits:
        #   • before the first status line  → warmup_timeout  (generous: a big
        #     job spends minutes here building the dict cache / autotuning with
        #     no output, which is NOT a hang). During this phase we also treat
        #     process activity (CPU/IO, via _proc_activity) as proof-of-life and
        #     reset the silence clock, so an arbitrarily large but progressing
        #     cache build is never killed — only a process that is truly idle
        #     (no output AND no CPU/IO) for warmup_timeout is aborted.
        #   • after the first status line    → stall_timeout   (tight: status
        #     lines flow ~1/s, so prolonged silence means hashcat has hung)
        # Either limit set to 0 disables that phase's watchdog.
        last_output = time.monotonic()
        first_status_seen = False
        last_activity = self._proc_activity(proc.pid)

        while True:
            try:
                line = await asyncio.wait_for(
                    proc.stdout.readline(), timeout=self._READ_POLL
                )
            except asyncio.TimeoutError:
                if proc.returncode is not None:
                    break
                # Cancel requested while hashcat is silent — terminate promptly
                # instead of waiting for the next status line (which may never come
                # if hashcat has genuinely hung).
                if self._cancelled:
                    try:
                        proc.terminate()
                    except ProcessLookupError:
                        pass
                    return
                # During warmup, process CPU/IO activity counts as proof-of-life:
                # hashcat is silent on stdout under --quiet while building a big
                # dictionary cache, but it is busy, so a climbing activity counter
                # resets the silence clock. Skipped once cracking has started
                # (status lines are then the liveness signal) and when /proc is
                # unavailable (None), where we fall back to stdout-silence only.
                if not first_status_seen:
                    activity = self._proc_activity(proc.pid)
                    if activity is not None and last_activity is not None and activity > last_activity:
                        last_output = time.monotonic()
                    last_activity = activity

                silence = time.monotonic() - last_output
                limit = stall_timeout if first_status_seen else warmup_timeout
                if limit and silence > limit:
                    where = "while cracking" if first_status_seen else "during startup"
                    msg = (
                        f"hashcat produced no output for {int(silence)}s {where} "
                        f"(limit {int(limit)}s) — treating as stalled and aborting"
                    )
                    logger.error(msg)
                    self._stalled = True
                    self._stall_error = msg
                    if proc.returncode is None:
                        try:
                            proc.terminate()
                        except ProcessLookupError:
                            pass
                    return
                continue

            if not line:
                if proc.returncode is not None:
                    break
                await asyncio.sleep(0.1)
                continue

            # Any line (even non-status chatter) proves hashcat is still alive,
            # so it resets the silence clock.
            last_output = time.monotonic()

            decoded = line.decode(errors="replace").strip()
            if not decoded:
                continue

            # Machine-readable status JSON line
            if _STATUS_JSON_RE.match(decoded):
                try:
                    data = json.loads(decoded)
                    logger.debug("hashcat JSON keys: %s", list(data.keys()))
                    first_status_seen = True
                    yield self._parse_status_json(data, started_at_ts)
                except json.JSONDecodeError as exc:
                    logger.warning("Failed to parse hashcat JSON: %s | line: %s", exc, decoded[:200])
            else:
                logger.debug("hashcat: %s", decoded)

    @staticmethod
    def _parse_status_json(data: dict, started_at_ts: float) -> ProgressEvent:
        # hashcat 6.x nests guess fields under a "guess" sub-object; older/other
        # builds put them at the top level — support both layouts.
        guess = data.get("guess") if isinstance(data.get("guess"), dict) else data

        # ── Progress ─────────────────────────────────────────────────────────
        # Prefer guess_base_count/guess_base_count_total (either nested or flat)
        g_count = guess.get("guess_base_count") or data.get("guess_base_count") or 0
        g_total = guess.get("guess_base_count_total") or data.get("guess_base_count_total") or 0
        if not g_total:
            # Fall back to top-level "progress": [done, total]
            prog = data.get("progress")
            if isinstance(prog, list) and len(prog) >= 2:
                g_count, g_total = prog[0], prog[1]
        progress_pct = min(g_count / max(g_total, 1) * 100, 100.0)

        # ── Speed ────────────────────────────────────────────────────────────
        # hashcat uses "devices" in 6.x; older builds used "speed_dev"
        speed_all = data.get("devices") or data.get("speed_dev") or []
        total_hs = sum(s.get("speed", 0) for s in speed_all)

        # ── ETA ──────────────────────────────────────────────────────────────
        eta = None
        msec_estimated = data.get("estimated_stop", 0)
        if msec_estimated:
            remaining = (msec_estimated / 1000) - time.time()
            eta = max(0, int(remaining))

        # ── Status code ──────────────────────────────────────────────────────
        status_code = data.get("status", 0)
        status_map = {
            1: "running", 2: "exhausted", 3: "cracked",
            4: "aborted", 5: "quit", 6: "bypass",
        }
        status = status_map.get(status_code, "running")

        # ── Recovered hashes ─────────────────────────────────────────────────
        # recovered_hashes is [recovered, total]. When the field is absent from
        # this status line, leave recovered as None ("no update") rather than 0,
        # so the server's live count isn't clobbered to zero for one status tick.
        recovered_total = data.get("recovered_hashes")
        if isinstance(recovered_total, list) and recovered_total:
            recovered = recovered_total[0]
            total = recovered_total[1] if len(recovered_total) > 1 else 0
        else:
            recovered = None
            total = 0

        # ── Current candidate ────────────────────────────────────────────────
        # For dictionary attacks, guess_base is the wordlist FILE PATH, not a word.
        # Only use it as a displayable candidate if it looks like an actual word
        # (no path separators, no common file extensions).
        raw_base = guess.get("guess_base") or data.get("guess_base") or ""
        mod = guess.get("guess_mod") or data.get("guess_mod") or ""
        _is_path = (
            raw_base.startswith("/") or raw_base.startswith("\\")
            or ("/" in raw_base and "." in raw_base.split("/")[-1])
            or ("\\" in raw_base)
        )
        if _is_path:
            # For rule attacks, the mod IS the actual candidate word being tested
            candidate = mod if (mod and not mod.startswith("/") and "\\" not in mod) else ""
        else:
            candidate = raw_base
            if candidate and mod and mod != candidate and not mod.startswith("/"):
                candidate = f"{candidate} → {mod}"

        logger.debug(
            "status_json: status=%d progress=%.2f%% hs=%.0f candidate=%r",
            status_code, progress_pct, total_hs, candidate,
        )

        return ProgressEvent(
            progress_pct=round(progress_pct, 2),
            hashrate_hs=total_hs,
            eta_seconds=eta,
            recovered=recovered,
            total=total,
            keys_tried=int(g_count),
            status=status,
            raw_status=data,
            current_candidate=candidate or None,
        )

    @staticmethod
    def _normalize_hash_value(hash_part: str) -> str:
        # Mirror server-side ingestion (jobs.py::_parse_and_store): when a line
        # is "<prefix>:<rest>" and <prefix> is not a $-tagged hash, the server
        # stores only <rest> as hash_value. Match cracks back to that exact form.
        parts = hash_part.split(":", 1)
        if len(parts) == 2 and not parts[0].startswith("$"):
            return parts[1]
        return hash_part

    @staticmethod
    def _parse_outfile(outfile: Path) -> List[CrackResult]:
        if not outfile.exists():
            logger.warning("hashcat outfile does not exist: %s", outfile)
            return []
        try:
            size = outfile.stat().st_size
        except OSError:
            size = -1
        logger.debug("Parsing hashcat outfile: %s (size=%d bytes)", outfile, size)
        results: List[CrackResult] = []
        line_count = 0
        try:
            with open(outfile, encoding="utf-8", errors="replace") as f:
                for line in f:
                    line_count += 1
                    line = line.rstrip("\r\n")
                    if not line:
                        continue
                    # outfile-format=1,3: hash[:salt]:hex_plain
                    idx = line.rfind(":")
                    if idx < 0:
                        logger.warning("hashcat outfile line has no separator: %r", line[:200])
                        continue
                    hash_part = line[:idx]
                    hex_plain = line[idx + 1:]
                    try:
                        plaintext = bytes.fromhex(hex_plain).decode("utf-8", errors="replace")
                    except ValueError:
                        logger.warning("hashcat outfile line has non-hex plaintext: %r", line[:200])
                        continue
                    results.append(CrackResult(
                        hash_value=HashcatWrapper._normalize_hash_value(hash_part),
                        plaintext=plaintext,
                    ))
        except OSError as exc:
            logger.warning("Failed to read hashcat outfile %s: %s", outfile, exc)
        logger.debug("Parsed hashcat outfile: %d lines read, %d crack results extracted",
                     line_count, len(results))
        return results

    @staticmethod
    def _safe_env(xdg_data_home: str = "", xdg_cache_home: str = "", home: str = "") -> dict:
        """
        Environment for hashcat subprocess.
        Inherits the full process environment (needed by GPU OpenCL runtimes)
        and overrides specific vars to point at writable dirs under workdir.
        Strips vars that could allow output-redirection attacks.
        """
        # Strip only genuinely dangerous shell vars; keep everything else so
        # GPU drivers (NVIDIA/AMD OpenCL, CUDA) get the env they need.
        strip = {"LD_PRELOAD", "LD_AUDIT", "PYTHONPATH", "PYTHONSTARTUP",
                 "PYTHONINSPECT", "PYTHONASYNCIODEBUG"}
        env = {k: v for k, v in os.environ.items() if k not in strip}
        # XDG_DATA_HOME  — hashcat session .pid/.induct files
        # XDG_CACHE_HOME — pocl kernel cache; pocl silently produces zero devices
        #                  if it cannot write here (service user has no home dir)
        if xdg_data_home:
            env["XDG_DATA_HOME"] = xdg_data_home
        if xdg_cache_home:
            env["XDG_CACHE_HOME"] = xdg_cache_home
        # HOME — NVIDIA OpenCL runtime writes kernel cache to ~/.nv/ComputeCache;
        #        without a writable HOME it silently enumerates zero GPU devices.
        if home:
            env["HOME"] = home
        return env


def kill_stray_hashcat() -> int:
    """Kill hashcat processes left over from a previous agent run.

    If the agent (or the box) restarts while a job is cracking, the hashcat child
    can keep running and peg the GPU(s) with no Python process managing it, so the
    job stays wedged. On startup we reap those. A process is treated as ours only
    if BOTH the hashcat binary name AND our workdir appear in its command line, so
    unrelated hashcat invocations on the same host are left alone.

    Linux-only (scans /proc); a no-op on platforms without it. Returns the count
    of processes signalled.
    """
    proc_root = Path("/proc")
    if not proc_root.is_dir():
        return 0

    binary_name = Path(settings.hashcat.binary).name
    workdir = str(settings.hashcat.workdir)
    my_pid = os.getpid()
    targets: list[tuple[int, str]] = []

    for entry in proc_root.iterdir():
        if not entry.name.isdigit():
            continue
        pid = int(entry.name)
        if pid == my_pid:
            continue
        try:
            raw = (entry / "cmdline").read_bytes()
        except OSError:
            continue  # process vanished or not readable
        if not raw:
            continue
        cmdline = raw.replace(b"\x00", b" ").decode(errors="replace").strip()
        if binary_name in cmdline and workdir in cmdline:
            targets.append((pid, cmdline))

    for pid, cmdline in targets:
        logger.warning("Killing stray hashcat (pid=%d) from a previous run: %s", pid, cmdline[:300])
        try:
            os.kill(pid, signal.SIGTERM)
        except OSError:
            pass

    if targets:
        time.sleep(2)
        for pid, _ in targets:
            try:
                os.kill(pid, 0)  # raises if already gone
            except OSError:
                continue
            try:
                os.kill(pid, signal.SIGKILL)
                logger.warning("Stray hashcat pid=%d ignored SIGTERM; sent SIGKILL", pid)
            except OSError:
                pass

    return len(targets)
