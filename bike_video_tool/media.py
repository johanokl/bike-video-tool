"""Inspect video properties and confirm a render preserved the media timeline."""

from fractions import Fraction
import json
from pathlib import Path
import subprocess

from .ffmpeg import JobError, capture, number


RESOLUTIONS = {"source": None, "720p": 720, "1080p": 1080}
YUV420 = {"yuv420p", "yuvj420p"}
MJPEG_FORMATS = YUV420 | {
    "yuv422p", "yuvj422p", "yuv444p", "yuvj444p",
    "yuv440p", "yuvj440p", "yuv411p", "yuvj411p", "gray",
}


def rate(video: dict) -> float:
    """Estimate the frame rate for the stabilization smoothing window.

    Args:
        video: An ffprobe video stream dictionary. It must contain a positive
            avg_frame_rate or r_frame_rate as a rational string.
    """
    for field in ("avg_frame_rate", "r_frame_rate"):
        try:
            fps = float(Fraction(video.get(field, "0/0")))
        except (ValueError, ZeroDivisionError):
            continue
        if fps > 0:
            return fps
    raise JobError("Could not determine the frame rate for the smoothing preset.")


def probe(ffprobe: str, path: Path, input_options: tuple[str, ...] = ()) -> tuple[dict, dict, list[dict]]:
    """Inspect the container and streams of a video input.

    Args:
        ffprobe: Path to the ffprobe executable.
        path: Video file or concat list to inspect.
        input_options: Demuxer arguments to pass before the input path.
            Leave empty for a regular video file.

    Returns:
        Container metadata, the first video stream that is not cover art,
        and the audio streams in input order.
    """
    data = json.loads(capture([ffprobe, "-v", "error", *input_options, "-show_streams",
                               "-show_format", "-of", "json", str(path)]))
    video = next((s for s in data["streams"] if s["codec_type"] == "video"
                  and not s.get("disposition", {}).get("attached_pic")), None)
    if video is None:
        raise JobError(f"No video stream found in {path}.")
    audio = [s for s in data["streams"] if s["codec_type"] == "audio"]
    return data["format"], video, audio


def geometry(video: dict) -> tuple[int, int]:
    """Return the width and height in pixels after autorotation.

    Args:
        video: An ffprobe video stream dictionary with width, height, and
            optional rotation side data. Rotation must be a multiple of 90 degrees.
    """
    # FFmpeg autorotates before the user filter graph in both passes.
    rotation = next((s["rotation"] for s in video.get("side_data_list", [])
                     if "rotation" in s), 0)
    if rotation % 90:
        raise JobError("Only rotations in multiples of 90 degrees are supported.")
    width, height = video["width"], video["height"]
    return (height, width) if rotation % 180 else (width, height)


def output_geometry(video: dict, resolution: str) -> tuple[int, int]:
    """Calculate the output pixel size while keeping the source's proportions.

    Args:
        video: An ffprobe video stream dictionary with size and rotation information.
        resolution: "source" to keep the oriented size, or "720p" or "1080p"
            to set the height and round the proportional width to an even number.
    """
    width, height = geometry(video)
    target_height = RESOLUTIONS[resolution]
    if target_height is None or target_height == height:
        return width, height
    # YUV 4:2:0 needs even dimensions. FFmpeg's scale filter adjusts the
    # pixel aspect ratio for any rounding so the display aspect stays correct.
    target_width = max(2, 2 * round(Fraction(width * target_height, 2 * height)))
    return target_width, target_height


def check_format(video: dict) -> None:
    """Reject video formats that the stabilization pipeline cannot process.

    Args:
        video: An ffprobe video stream dictionary with codec, pixel format,
            color transfer, field order, and geometry information.
    """
    formats = MJPEG_FORMATS if video.get("codec_name") == "mjpeg" else YUV420
    if (video.get("pix_fmt") not in formats
            or video.get("color_transfer") in {"smpte2084", "arib-std-b67"}
            or video.get("field_order") not in {None, "unknown", "progressive"}):
        raise JobError("Expected progressive 8-bit SDR video in 4:2:0 or a supported MJPEG format. "
                       f"Input format is {video.get('pix_fmt')}, "
                       f"{video.get('field_order', 'unknown')} field order, "
                       f"{video.get('color_transfer', 'unknown')} transfer.")
    if any(d % 2 for d in geometry(video)):
        raise JobError("Both video dimensions must be even.")


def color_range(video: dict) -> str | None:
    """Get the effective color range of a video stream.

    Args:
        video: An ffprobe video stream dictionary. The color_range field takes
            precedence over a full-range inference from the pixel format.

    Returns:
        "pc" for full range, "tv" for limited range, or None if unspecified.
    """
    signaled = video.get("color_range")
    if signaled in {"pc", "tv"}:
        return signaled
    if video.get("pix_fmt", "").startswith("yuvj"):
        return "pc"
    return None


def packet_timing(ffprobe, path, streams, log, *, input_options=()):
    """Summarize packet counts and presentation times without storing the whole timeline.

    Args:
        ffprobe: Path to the ffprobe executable.
        path: Video file or concat list whose packets will be scanned.
        streams: ffprobe stream dictionaries to summarize, in the desired
            result order. Each dictionary identifies its stream by index.
        log: Path to the file where ffprobe diagnostics are appended.
        input_options: Concat demuxer arguments that enable segment metadata.
            Leave empty when summarizing an ordinary media file.

    Returns:
        One dictionary per requested stream with its packet count and start
        and end timestamps in seconds. Missing timestamps are reported as None.
    """
    timing = {s["index"]: {"packets": 0, "start": None, "end": None} for s in streams}
    video_indices = {s["index"] for s in streams if s["codec_type"] == "video"}
    sample_rates = {s["index"]: number(s.get("sample_rate")) for s in streams
                    if s["codec_type"] == "audio"}
    entries = ("packet=stream_index,pts_time,duration_time,flags:"
               "packet_side_data=skip_samples,discard_padding")
    if input_options:
        entries += (":packet_tags=lavf.concatdec.start_time,lavf.concatdec.duration,"
                    "lavf.concat.start_time,lavf.concat.duration")
    command = [ffprobe, "-v", "error", *input_options, "-show_packets", "-show_entries",
               entries, "-of", "compact=p=0", str(path)]
    with log.open("ab") as errors, subprocess.Popen(
            command, stdout=subprocess.PIPE, stderr=errors, encoding="utf-8",
            errors="replace") as process:
        try:
            for line in process.stdout:
                fields = {}
                for part in line.strip().split("|"):
                    key, separator, value = part.partition("=")
                    if separator:
                        fields[key.rsplit(":", 1)[-1]] = value
                index = int(fields.get("stream_index", "-1"))
                if index not in timing:
                    continue
                # MP4 edit lists can mark video preroll or AAC priming as decode-only.
                discard = "D" in fields.get("flags", "")
                if index in video_indices and discard:
                    continue
                stream = timing[index]
                if not input_options:
                    stream["packets"] += 1
                if discard:
                    continue
                pts = number(fields.get("pts_time"))
                if pts is None:
                    continue
                duration = number(fields.get("duration_time")) or 0
                end = pts + duration
                sample_rate = sample_rates.get(index)
                if sample_rate and duration:
                    # Skip encoder priming and trailing padding when comparing audible timing.
                    pts += int(fields.get("skip_samples", 0)) / sample_rate
                    end -= int(fields.get("discard_padding", 0)) / sample_rate
                    if pts >= end - 0.000001:
                        continue
                if input_options:
                    start = number(fields.get("lavf.concatdec.start_time",
                                              fields.get("lavf.concat.start_time")))
                    length = number(fields.get("lavf.concatdec.duration",
                                               fields.get("lavf.concat.duration")))
                    if start is None:
                        raise JobError("FFprobe did not report concat segment timestamps.")
                    lower = start / 1_000_000
                    upper = (start + length) / 1_000_000 if length is not None else float("inf")
                    if index in video_indices:
                        if not lower <= pts < upper:
                            continue
                    else:
                        # PCM packets at a cut can contain samples on both sides.
                        pts, end = max(pts, lower), min(end, upper)
                        if pts >= end:
                            continue
                    stream["packets"] += 1
                stream["start"] = pts if stream["start"] is None else min(stream["start"], pts)
                stream["end"] = end if stream["end"] is None else max(stream["end"], end)
            code = process.wait()
        except BaseException:
            process.kill()
            process.wait()
            raise
    if code:
        raise JobError(f"Could not inspect packet timestamps for {path}. See {log}.")
    return list(timing.values())


def validate(ffprobe, source, temporary, video, audio, audio_encoders, codec, frames, fps, job,
             *, input_timing=None, output_size=None):
    """Check the temporary render with ffprobe before publishing it.

    Args:
        ffprobe: Path to the ffprobe executable.
        source: Original video or concat list used to create the render.
        temporary: Rendered file to verify before moving it to the output path.
        video: Original video stream metadata used to check color range and default size.
        audio: Source audio streams selected for output, in audio_encoders order.
            Pass an empty list for video-only output.
        audio_encoders: One encoder name or "copy" for each audio stream.
        codec: Expected video codec as reported by ffprobe, such as "hevc".
        frames: Expected number of rendered video frames.
        fps: Input frames per second, used to set the allowed timing difference.
        job: Working directory where the validation log is written.
        input_timing: Optional precomputed packet summary for the trimmed
            concat timeline. When omitted, scan the source file for timing.
        output_size: Expected width and height in pixels after resizing. When
            omitted, use the dimensions of the input after autorotation.

    Returns:
        Input and output timing summaries with the allowed difference in seconds.
    """
    _, rendered, rendered_audio = probe(ffprobe, temporary)
    if rendered["codec_name"] != codec or geometry(rendered) != (output_size or geometry(video)):
        raise JobError("Output codec or dimensions did not match the render settings.")
    source_range = color_range(video)
    if source_range and color_range(rendered) != source_range:
        raise JobError("Output color range did not match the source.")
    expected_audio = [track["codec_name"] if mode == "copy" else mode
                      for track, mode in zip(audio, audio_encoders)]
    if [s["codec_name"] for s in rendered_audio] != expected_audio:
        raise JobError("Output audio streams did not match the render settings.")
    log = job / "validate.log"
    log.write_bytes(b"")
    before = input_timing
    if before is None:
        before = packet_timing(ffprobe, source, [video, *audio], log)
    after = packet_timing(ffprobe, temporary, [rendered, *rendered_audio], log)
    if after[0]["packets"] != frames:
        raise JobError(f"Expected {frames} encoded frames, found {after[0]['packets']}.")
    tolerance = max(0.002, 1 / fps + 0.001)
    for index, (original, result) in enumerate(zip(before, after)):
        if index and audio_encoders[index - 1] == "copy" and original["packets"] != result["packets"]:
            raise JobError(f"Audio track {index} packet count changed when copying.")
        for edge in ("start", "end"):
            if original[edge] is None or result[edge] is None:
                raise JobError(f"Missing {edge} timestamps for stream {index}.")
            # Compare relative to the first video timestamp to allow muxer rebasing.
            drift = (result[edge] - after[0]["start"]) - (original[edge] - before[0]["start"])
            if abs(drift) > tolerance:
                raise JobError(f"Stream {index} {edge} timing changed by {drift:.3f}s.")
    return {"input": before, "output": after, "tolerance_seconds": tolerance}
