"""Manage cached motion analysis and publish a validated render."""

from contextlib import contextmanager
import errno
import hashlib
import json
import os
from pathlib import Path
import shutil
import tempfile

from . import concat
from .ffmpeg import JobError, capture, find_tools, number, run_pass, say
from .media import check_format, color_range, geometry, output_geometry, packet_timing, probe, rate, validate


# Smoothing radius in seconds. libvidstab uses 2 * radius_in_frames + 1 frames.
STRENGTH = {"gentle": 0.25, "balanced": 0.5, "strong": 1.0}

# Detection options control the number of blocks sampled and the motion search.
# The interpolation mode controls how each frame is resampled during rendering.
SPEED = {
    "fast": ("accuracy=8:stepsize=12", "bilinear"),
    "balanced": ("accuracy=9:stepsize=8", "bicubic"),
    "slow": ("accuracy=15", "bicubic"),
}

# Constant rate factor for the encoder. Lower CRF keeps more detail at a larger size.
QUALITY = {"compact": 28, "standard": 23, "high": 20, "archival": 18}

DEFAULT_UNSHARP = True


ENCODERS = {"hevc": ("libx265", "hevc"), "h264": ("libx264", "h264")}


def fingerprint(path: Path) -> dict:
    """Identify a file using its metadata and sampled content.

    Args:
        path: Existing file to sample. Its path, identity, size, and
            modification time are included in the fingerprint.
    """
    stat = path.stat()
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for offset in sorted({0, stat.st_size // 2, max(0, stat.st_size - (1 << 20))}):
            handle.seek(offset)
            digest.update(handle.read(1 << 20))
    # Reading can update atime. Compare only identity and modification metadata.
    after = path.stat()
    if (stat.st_size, stat.st_mtime_ns, stat.st_ino, stat.st_dev) != (
            after.st_size, after.st_mtime_ns, after.st_ino, after.st_dev):
        raise JobError("The input changed while being read.")
    return {"path": str(path), "size": stat.st_size, "mtime_ns": stat.st_mtime_ns,
            "inode": stat.st_ino, "device": stat.st_dev, "sample_sha256": digest.hexdigest()}


def input_fingerprint(source: Path, clips: list[Path] | None) -> dict:
    """Identify all files that contribute to the motion analysis.

    Args:
        source: Path to the video file or concat list.
        clips: Clip paths referenced by the concat list. Pass None for an
            ordinary video input. Duplicate paths are fingerprinted once.
    """
    identity = fingerprint(source)
    if clips:
        identity["clips"] = [fingerprint(clip) for clip in dict.fromkeys(clips)]
    return identity


def write_json(path: Path, data: dict) -> None:
    """Save a manifest atomically.

    Args:
        path: Destination JSON file. The temporary file is written beside it.
        data: JSON-serializable dictionary to save.
    """
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    temporary.replace(path)


@contextmanager
def job_lock(directory: Path):
    """Hold an exclusive job lock until the context exits.

    Args:
        directory: Working directory to create if needed and lock while in use.
    """
    directory.mkdir(parents=True, exist_ok=True)
    with (directory / "lock").open("a+b") as handle:
        try:
            if os.name == "nt":
                import msvcrt
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            raise JobError(f"Another process is using job directory {directory}.") from exc
        yield


def check_destination(source: Path, output: Path, overwrite: bool) -> None:
    """Check that the destination is safe to publish to.

    Args:
        source: Input file or concat clip that must be protected.
        output: Destination path in an existing directory.
        overwrite: Allow replacing an existing regular file that differs from source.
    """
    if output == source or (output.exists() and output.samefile(source)):
        raise JobError("Output must be different from the input file.")
    if output.exists() and (not overwrite or not output.is_file()):
        raise JobError(f"Output already exists: {output}. Use --overwrite for an existing file.")
    if not output.parent.is_dir():
        raise JobError(f"Output directory does not exist: {output.parent}")


def publish(temporary: Path, output: Path, overwrite: bool) -> None:
    """Publish the verified render atomically.

    Args:
        temporary: Validated render in the same directory as output.
        output: Final video path.
        overwrite: Allow replacing an existing destination. When false, publishing
            fails if another file is already present at output.
    """
    if overwrite:
        temporary.replace(output)
    elif os.name == "nt":
        temporary.rename(output)
    else:
        # A normal POSIX rename would overwrite a destination created after preflight.
        try:
            os.link(temporary, output)
        except OSError as exc:
            if exc.errno in (errno.EPERM, errno.ENOSYS, errno.ENOTSUP):
                raise JobError("The output filesystem does not support safe publication. "
                               "Choose a destination on a filesystem that supports hard links.") from exc
            raise
        temporary.unlink()


def stabilize(source: Path, output: Path, settings: dict, job: Path,
              directory: Path | None, resume: bool = False) -> None:
    """Analyze and render one input while the caller holds the job lock.

    The filter coordinates refer to the decoded frames in order. Both passes
    share the same source selection and format preparation so cached motion
    stays aligned. A completed analysis survives an interrupted render.

    Args:
        source: Path to the video file or concat list.
        output: Final video path, including the desired container extension.
        settings: Resolved CLI options for analysis, smoothing, zoom, output
            size, sharpening, encoding, audio, concat detection, and overwriting.
        job: Working directory holding motion data, logs, and the manifest.
            The caller must hold this directory's lock.
        directory: Folder containing ffmpeg and ffprobe, or None to use PATH.
        resume: Require the source and any concat clips to match the saved
            fingerprints before continuing the job.
    """
    overwrite = settings["overwrite"]
    check_destination(source, output, overwrite)
    encoder, codec = ENCODERS[settings["codec"]]
    unsharp = settings.get("unsharp", DEFAULT_UNSHARP)
    ffmpeg, ffprobe = find_tools(directory, encoder, unsharp=unsharp)
    version = capture([ffmpeg, "-version"]).splitlines()[0]
    probe_version = capture([ffprobe, "-version"]).splitlines()[0]
    clips = concat.read_sources(source, settings.get("concat", False))
    input_options = concat.INPUT_OPTIONS if clips else ()
    if clips:
        for clip in dict.fromkeys(clips):
            check_destination(clip, output, overwrite)
        concat.check_streams(ffprobe, clips)
    container, video, input_audio = probe(ffprobe, source, input_options)
    check_format(video)
    input_size = geometry(video)
    output_size = output_geometry(video, settings.get("resolution", "source"))
    audio = input_audio if settings.get("audio", True) else []
    mp4 = output.suffix.lower() == ".mp4"
    # AAC is widely playable in MP4. AVI cameras often record PCM or ADPCM.
    audio_encoders = ["aac" if clips or (mp4 and track["codec_name"] != "aac") else "copy"
                      for track in audio]
    duration = number(video.get("duration")) or number(container.get("duration"))
    fps = rate(video)
    smoothing = max(1, round(fps * STRENGTH[settings["stabilization"]]))
    source_id = input_fingerprint(source, clips)
    # Concat frame selection compares PTS to unshifted demuxer metadata.
    timestamps = ["-copyts"] if clips else ["-copyts", "-start_at_zero"]
    common = [ffmpeg, "-hide_banner", "-loglevel", "warning", "-nostdin", "-xerror",
              "-nostats", "-progress", "pipe:1", *timestamps, *input_options, "-i", str(source),
              "-map", f"0:{video['index']}"]
    # Older FFmpeg builds can compress full-range values when they automatically
    # convert JPEG pixel formats into libvidstab's yuv420p layout.
    source_range = color_range(video)
    prepare = "format=pix_fmts=yuv420p"
    if source_range == "pc":
        prepare = f"scale=in_range=full:out_range=full,{prepare}"
    if clips:
        prepare = f"{concat.VIDEO_SELECT},{prepare}"
    detection, interpolation = SPEED[settings["speed"]]
    # shakiness sets the expected motion range. optzoom picks a fixed or dynamic
    # crop, and crop=black uses a neutral fill if correction exposes an edge.
    detect = f"{prepare},vidstabdetect=shakiness=8:{detection}:result=motion.part.trf"
    transform = (f"{prepare},vidstabtransform=input=motion.trf:smoothing={smoothing}:optalgo=gauss:"
                 f"optzoom={1 if settings['zoom'] == 'static' else 2}:"
                 f"crop=black:interpol={interpolation}")
    if output_size != input_size:
        width, height = output_size
        # Resize after applying corrections measured at the source resolution.
        transform += f",scale={width}:{height}:flags=lanczos+accurate_rnd"
        if source_range == "pc":
            transform += ":in_range=full:out_range=full"
    if unsharp:
        # Use a 5x5 luma kernel with amount 0.4. Chroma amount 0 leaves color detail alone.
        transform += ",unsharp=5:5:0.4:5:5:0"
    analysis_key = {"schema": 1, "source": source_id, "ffmpeg": ffmpeg, "version": version,
                    "stream": video["index"], "geometry": list(input_size), "filter": detect}
    manifest_path = job / "job.json"
    prior = json.loads(manifest_path.read_text(encoding="utf-8")) if manifest_path.exists() else {}
    if resume and prior.get("analysis_key", {}).get("source") != source_id:
        raise JobError("The input changed since this job was created. Start a new run.")
    input_timing = None
    if clips:
        say("Checking the concat timeline.")
        input_timing = packet_timing(ffprobe, source, [video, *audio], job / "concat.log",
                                     input_options=input_options)
        start, end = input_timing[0]["start"], input_timing[0]["end"]
        if start is None or end is None:
            raise JobError("The concat list selects no video frames.")
        duration = end - start
    motion = job / "motion.trf"
    reusable = prior.get("analysis_key") == analysis_key and prior.get("analysis")
    if not (reusable and motion.is_file()
            and motion.stat().st_size == reusable["motion_bytes"]):
        reusable = None
    manifest = {"source": str(source), "output": str(output), "settings": settings,
                "ffmpeg_dir": str(directory) if directory else None, "ffmpeg": version,
                "ffprobe": probe_version, "analysis_key": analysis_key, "analysis": reusable,
                "input": {"codec": video["codec_name"], "fps": fps, "duration": duration,
                          "width": video["width"], "height": video["height"],
                          "pixel_format": video["pix_fmt"], "audio_tracks": len(input_audio)},
                "render_filter": transform, "output_size": list(output_size),
                "crf": QUALITY[settings["quality"]],
                "audio_encoders": audio_encoders,
                "crop_diagnostic": "Automatic zoom; exact retained field of view unavailable.",
                "state": "pending"}
    write_json(manifest_path, manifest)
    say(f"Job: {job}")
    if reusable:
        say(f"Using completed analysis ({reusable['frames']} frames).")
    else:
        motion_part = job / "motion.part.trf"
        motion_part.unlink(missing_ok=True)
        try:
            analyzed = run_pass(common + ["-vf", detect, "-an", "-fps_mode", "passthrough",
                                          "-f", "null", "-"], job, "Analysis", duration)
            if input_fingerprint(source, clips) != source_id:
                raise JobError("The input changed during analysis.")
            if not motion_part.is_file() or motion_part.stat().st_size == 0:
                raise JobError("FFmpeg did not produce a motion file.")
            analyzed["motion_bytes"] = motion_part.stat().st_size
            motion_part.replace(motion)
            manifest.update(analysis=analyzed, state="analyzed")
            write_json(manifest_path, manifest)
        finally:
            motion_part.unlink(missing_ok=True)
    if shutil.disk_usage(output.parent).free < 64 * 1024**2:
        raise JobError("Less than 64 MiB available on the output drive.")
    with tempfile.NamedTemporaryFile(dir=output.parent, prefix=f".{output.stem}.",
                                     suffix=f".stabilize-part{output.suffix}",
                                     delete=False) as handle:
        temporary = Path(handle.name)
    try:
        video_options = ["-c:v", encoder, "-preset", settings["encoder_preset"],
                         "-crf", str(QUALITY[settings["quality"]]), "-pix_fmt", "yuv420p"]
        color_keys = {"color_space": "colorspace", "color_transfer": "color_trc",
                      "color_primaries": "color_primaries"}
        for field, option in color_keys.items():
            if video.get(field) not in (None, "unknown", "unspecified"):
                video_options += [f"-{option}", video[field]]
        if source_range:
            video_options += ["-color_range", source_range]
        container_options = ["-movflags", "+faststart"] if mp4 else []
        if mp4 and codec == "hevc":
            container_options += ["-tag:v", "hvc1"]
        audio_options = [arg for index, mode in enumerate(audio_encoders)
                         for arg in (f"-c:a:{index}", mode)]
        if clips:
            for index, track in enumerate(audio):
                audio_options += [f"-filter:a:{index}", concat.audio_filter(track)]
        audio_mapping = ["-map", "0:a?"] if audio else ["-an"]
        # Resolution, cadence and source selection are identical up to vidstabtransform.
        rendered = run_pass(common + [*audio_mapping, "-vf", transform,
                                      "-fps_mode", "passthrough", "-enc_time_base:v", "filter",
                                      *video_options, *audio_options, *container_options,
                                      "-y", str(temporary)], job, "Render", duration)
        expected = manifest["analysis"]["frames"]
        if rendered["frames"] != expected:
            raise JobError(f"Analysis saw {expected} frames, render produced {rendered['frames']}.")
        with Path(rendered["log"]).open("rb") as log:
            if any(b"not enough transforms" in line.lower() for line in log):
                raise JobError("The motion file did not cover all frames. Remove it and retry.")
        say("Checking video and audio timing." if audio else "Checking video timing.")
        validation = validate(ffprobe, source, temporary, video, audio, audio_encoders,
                              codec, expected, fps, job, input_timing=input_timing,
                              output_size=output_size)
        if input_fingerprint(source, clips) != source_id:
            raise JobError("The input changed during rendering or validation.")
        check_destination(source, output, overwrite)
        output_bytes = temporary.stat().st_size
        publish(temporary, output, overwrite)
        manifest.update(render=rendered, validation=validation, output_bytes=output_bytes,
                        state="complete")
        write_json(manifest_path, manifest)
    finally:
        temporary.unlink(missing_ok=True)
    print(f"Stabilized video: {output}", flush=True)
    print(f"Run report: {manifest_path}", flush=True)
