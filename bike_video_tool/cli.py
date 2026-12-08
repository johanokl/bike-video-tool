"""Bike Video Tool: join, trim, stabilize, resize, sharpen, and encode bicycle camera footage with FFmpeg."""

import argparse
import hashlib
import json
import os
from pathlib import Path
import sys

from .ffmpeg import JobError, say
from .job import DEFAULT_UNSHARP, ENCODERS, QUALITY, SPEED, STRENGTH, check_destination, job_lock, stabilize
from .media import RESOLUTIONS


def main(argv: list[str] | None = None) -> int:
    """Run the Bike Video Tool CLI.

    Args:
        argv: Command-line arguments without the program name. Pass None to
            read arguments from the current process.

    Returns:
        The process exit code.
    """
    # Redirected Windows consoles may use a legacy code page. A path that the
    # shell cannot display must not turn a completed render into an error.
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(errors="backslashreplace")
    parser = argparse.ArgumentParser(prog="bike-video-tool", description=__doc__)
    inputs = parser.add_mutually_exclusive_group(required=True)
    inputs.add_argument("input", nargs="?", type=Path, help="video file or FFmpeg concat list")
    inputs.add_argument("--resume", type=Path, metavar="JOB", help="retry a saved job")
    parser.add_argument("-o", "--output", type=Path, help="output path (default: INPUT.stabilized.mp4)")
    parser.add_argument("--ffmpeg-dir", type=Path,
                        help="folder with ffmpeg and ffprobe, absolute or relative to the current directory")
    parser.add_argument("--concat", action="store_true", default=None,
                        help="treat the input as an FFmpeg concat list")
    parser.add_argument("--speed", choices=SPEED,
                        help="stabilization processing speed (default: slow)")
    parser.add_argument("--stabilization", choices=STRENGTH, help="camera path smoothing strength")
    parser.add_argument("--quality", choices=QUALITY, help="compression quality (default: compact, CRF 28)")
    parser.add_argument("--codec", choices=ENCODERS)
    parser.add_argument("--resolution", choices=RESOLUTIONS,
                        help="output height with aspect ratio preserved (default: source)")
    parser.add_argument("--audio", action=argparse.BooleanOptionalAction, default=None,
                        help="include source audio (default: enabled)")
    parser.add_argument("--unsharp", action=argparse.BooleanOptionalAction, default=None,
                        help="apply mild sharpening after stabilization (default: enabled)")
    parser.add_argument("--zoom", choices=("static", "adaptive"), help="automatic crop behavior")
    parser.add_argument("--encoder-preset", help="video compression speed (default: medium)",
                        choices=("ultrafast", "veryfast", "fast", "medium", "slow"))
    parser.add_argument("--overwrite", action="store_true", default=None)
    args = parser.parse_args(argv)
    # Speed sets motion search detail, stabilization sets smoothing strength,
    # quality sets CRF, and encoder_preset sets the compression effort.
    defaults = {"concat": False, "speed": "slow", "stabilization": "balanced",
                "quality": "compact", "codec": "hevc",
                "zoom": "static", "encoder_preset": "medium", "audio": True,
                "resolution": "source", "unsharp": DEFAULT_UNSHARP, "overwrite": False}
    # Resolve before FFmpeg runs from the job directory or the path is saved for resume.
    directory = args.ffmpeg_dir.resolve() if args.ffmpeg_dir else None
    try:
        if args.resume:
            if args.output:
                parser.error("--output cannot be used with --resume")
            job = args.resume.resolve(strict=True)
            with job_lock(job):
                saved = json.loads((job / "job.json").read_text(encoding="utf-8"))
                source, output = Path(saved["source"]), Path(saved["output"])
                directory = directory or (Path(saved["ffmpeg_dir"]) if saved["ffmpeg_dir"] else None)
                settings = {key: saved["settings"].get(key, default) if getattr(args, key) is None
                            else getattr(args, key) for key, default in defaults.items()}
                stabilize(source, output, settings, job, directory, resume=True)
        else:
            source = args.input.resolve(strict=True)
            if not source.is_file():
                raise JobError("Input must be a video file or FFmpeg concat list.")
            requested_output = args.output or source.with_name(source.stem + ".stabilized.mp4")
            output = requested_output.parent.resolve() / requested_output.name
            if output.suffix.lower() not in (".mkv", ".mp4"):
                raise JobError("Output extension must be .mkv or .mp4.")
            settings = {key: value if getattr(args, key) is None else getattr(args, key)
                        for key, value in defaults.items()}
            job_id = hashlib.sha256(os.fsencode(os.path.normcase(str(output)))).hexdigest()[:16]
            job = output.parent / ".stabilize" / job_id
            check_destination(source, output, settings["overwrite"])
            with job_lock(job):
                stabilize(source, output, settings, job, directory)
    except KeyboardInterrupt:
        say("Cancelled. Completed analysis can be reused on the next run.")
        return 130
    except (JobError, OSError, ValueError, KeyError) as exc:
        say(f"Error: {exc}")
        return 1
    return 0
