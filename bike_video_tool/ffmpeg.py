"""Find FFmpeg and run its commands with progress and separate error logs."""

import math
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import time


class JobError(Exception):
    """An actionable error to display without a traceback."""


def say(message: str) -> None:
    """Print a status message on stderr and flush it immediately.

    Args:
        message: Progress, warning, or error text to show the user.
    """
    print(message, file=sys.stderr, flush=True)


def capture(command: list[str]) -> str:
    """Run a short tool query and capture its output.

    Args:
        command: Executable followed by its arguments, one string per argument.
            The command runs directly without a shell. Use this helper for
            queries whose stdout and stderr fit in memory.

    Returns:
        The command's stdout decoded as UTF-8.

    Raises:
        JobError: The command returned a nonzero exit code.
    """
    result = subprocess.run(command, capture_output=True, encoding="utf-8", errors="replace")
    if result.returncode:
        raise JobError(f"{Path(command[0]).name} failed: {result.stderr.strip()}")
    return result.stdout


def find_tools(directory: Path | None, encoder: str, *, unsharp: bool = False) -> tuple[str, str]:
    """Locate FFmpeg and verify its stabilization capabilities.

    Args:
        directory: Folder containing both ffmpeg and ffprobe. Pass None to
            look for the executables on PATH.
        encoder: FFmpeg encoder name to check, such as libx265 or libx264.
        unsharp: Require the unsharp video filter for a sharpened render.

    Returns:
        Absolute executable paths as (ffmpeg, ffprobe).

    Raises:
        JobError: An executable, required stabilization filter, or encoder is missing.
    """
    bins = []
    for name in ("ffmpeg", "ffprobe"):
        if directory:
            executable = directory / (name + (".exe" if os.name == "nt" else ""))
            if not executable.is_file():
                raise JobError(f"Expected {executable}. Point --ffmpeg-dir to the folder "
                               "containing both FFmpeg executables for this operating system.")
            found = str(executable)
        else:
            found = shutil.which(name)
        if not found:
            raise JobError(f"{name} not found. Add a full FFmpeg build to PATH or use --ffmpeg-dir.")
        bins.append(str(Path(found).resolve()))
    ffmpeg, ffprobe = bins
    required = [("filter", "vidstabdetect"), ("filter", "vidstabtransform"), ("encoder", encoder)]
    if unsharp:
        required.append(("filter", "unsharp"))
    for kind, name in required:
        help_text = capture([ffmpeg, "-hide_banner", "-h", f"{kind}={name}"])
        if not re.match(rf"^{kind.capitalize()} {name}\b", help_text):
            raise JobError(f"FFmpeg lacks {name}. Install a build with libvidstab and {encoder}.")
    return ffmpeg, ffprobe


def number(value) -> float | None:
    """Parse a finite number from FFmpeg metadata or progress output.

    Args:
        value: A number, a numeric string, or a missing value such as None or "N/A".

    Returns:
        A float, or None if the value cannot be parsed as a finite number.
    """
    try:
        converted = float(value)
        return converted if math.isfinite(converted) else None
    except (ValueError, TypeError):
        return None


def run_pass(command: list[str], job: Path, stage: str, duration: float | None) -> dict:
    """Run one FFmpeg pass and display its progress.

    Args:
        command: FFmpeg executable followed by its arguments. Include
            "-progress", "pipe:1" so progress records are sent to stdout.
        job: Existing working directory for the command, its log, and any
            relative paths in the FFmpeg arguments.
        stage: Human-readable pass name, such as "Analysis" or "Render". The
            lowercase name determines the log filename.
        duration: Expected timeline length in seconds, or None to display
            elapsed video time instead of a percentage.

    Returns:
        A dictionary with the processed frame count, wall-clock seconds, and log path.

    Raises:
        JobError: FFmpeg failed, did not report completion, or produced no frames.
    """
    log = job / f"{stage.lower()}.log"
    fields = {}
    last_message = -math.inf
    env = os.environ.copy()
    # Avoid oversubscribing the machine when a build enables libvidstab's OpenMP.
    env.setdefault("OMP_NUM_THREADS", str(min(4, os.cpu_count() or 1)))
    say(f"{stage} started.")
    started = time.monotonic()
    with log.open("wb") as errors, subprocess.Popen(
            command, cwd=job, env=env, stdout=subprocess.PIPE, stderr=errors,
            encoding="utf-8", errors="replace") as process:
        try:
            for line in process.stdout:
                key, _, value = line.strip().partition("=")
                fields[key] = value
                if key != "progress":
                    continue
                now = time.monotonic()
                if now - last_message >= 10 or value == "end":
                    position = (number(fields.get("out_time_us")) or 0) / 1_000_000
                    progress = (f"{min(99.9, max(0, position / duration * 100)):.1f}%"
                                if duration else f"{max(0, position):.0f}s")
                    if value != "end":
                        say(f"{stage} {progress} | {fields.get('frame', '?')} frames | "
                            f"{fields.get('speed', 'N/A').strip()} speed")
                    last_message = now
            code = process.wait()
        except BaseException:
            process.kill()
            process.wait()
            raise
    with log.open("rb") as handle:
        handle.seek(max(0, log.stat().st_size - 16384))
        tail = handle.read().decode("utf-8", errors="replace")
    if code or fields.get("progress") != "end":
        excerpt = "\n".join(tail.strip().splitlines()[-8:])
        raise JobError(f"{stage} failed (exit {code}). See {log}.\n{excerpt}")
    try:
        frames = int(fields["frame"])
    except (KeyError, ValueError) as exc:
        raise JobError(f"{stage} ended without a frame count. See {log}.") from exc
    if frames <= 0:
        raise JobError(f"{stage} produced no frames. See {log}.")
    say(f"{stage} completed ({frames} frames).")
    return {"frames": frames, "seconds": round(time.monotonic() - started, 2),
            "log": str(log)}
