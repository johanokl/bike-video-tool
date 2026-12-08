"""Read local FFmpeg concat lists and check that their clips can share a timeline."""

from pathlib import Path
import re

from .ffmpeg import JobError
from .media import check_format, probe


# safe=0 allows quoted local paths with spaces and absolute paths. The protocol
# whitelist keeps the list local. Segment metadata supplies the cut boundaries.
INPUT_OPTIONS = ("-f", "concat", "-safe", "0", "-protocol_whitelist", "file",
                 "-segment_time_metadata", "1", "-fflags", "+genpts")
VIDEO_SELECT = "select=concatdec_select"


def file_token(text: str) -> str:
    """Parse one clip path using FFmpeg quoting and escaping rules.

    Args:
        text: Everything after the file directive, including any quotes and escapes.
    """
    parts = []
    remaining = iter(text.strip())
    for char in remaining:
        if char == "'":
            for quoted in remaining:
                if quoted == "'":
                    break
                parts.append(quoted)
            else:
                raise JobError("Unclosed quote in concat file path.")
        elif char == "\\":
            escaped = next(remaining, None)
            if escaped is None:
                raise JobError("Trailing escape in concat file path.")
            parts.append(escaped)
        elif char.isspace():
            if "".join(remaining).strip():
                raise JobError("Quote concat file paths that contain spaces.")
            break
        else:
            parts.append(char)
    return "".join(parts)


def read_sources(path: Path, force: bool) -> list[Path] | None:
    """Read the clip paths referenced by a local concat list.

    Args:
        path: Path to a concat list or video. Resolve relative clip paths
            against this file's parent directory.
        force: Parse path as a concat list even if its extension and contents
            do not identify it as one.

    Returns:
        Clip paths in list order, or None for an ordinary video input.
    """
    if not force and path.suffix.lower() != ".ffconcat":
        with path.open("rb") as handle:
            prefix = handle.read(8192)
        first = next((line.strip() for line in prefix.splitlines()
                      if line.strip() and not line.lstrip().startswith(b"#")), b"")
        if not re.match(rb"(?:ffconcat|file)(?:[ \t]|$)", first):
            return None
    clips = []
    for line_no, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        words = line.strip().split(maxsplit=1)
        if not words or words[0].startswith("#"):
            continue
        directive, value = words[0], words[1] if len(words) > 1 else ""
        if directive == "file":
            token = file_token(value)
            clip = Path(token)
            if not token or (not clip.is_absolute() and re.match(r"^[A-Za-z][\w+.-]*:", token)):
                raise JobError(f"{path}:{line_no}: expected a local clip path.")
            clip = path.parent / clip
            if not clip.is_file():
                raise JobError(f"{path}:{line_no}: clip not found: {clip}")
            clips.append(clip)
        elif directive not in {"ffconcat", "inpoint", "outpoint", "duration"}:
            raise JobError(f"{path}:{line_no}: unsupported concat directive {directive!r}.")
    if not clips:
        raise JobError(f"No files listed in {path}.")
    return clips


def check_streams(ffprobe: str, clips: list[Path]) -> None:
    """Check that the clips have matching stream properties for concatenation.

    Args:
        ffprobe: Path to the ffprobe executable.
        clips: Clip paths in concat order. Each distinct clip is checked
            against the first clip's video and audio streams.
    """
    video_fields = ("index", "codec_name", "time_base", "width", "height", "pix_fmt",
                    "color_range", "color_space", "color_transfer", "color_primaries",
                    "sample_aspect_ratio")
    audio_fields = ("index", "codec_name", "time_base", "sample_rate", "channels", "channel_layout")
    first = None
    for clip in dict.fromkeys(clips):
        _, video, audio = probe(ffprobe, clip)
        check_format(video)
        rotation = next((item["rotation"] for item in video.get("side_data_list", [])
                         if "rotation" in item), 0)
        streams = (tuple(video.get(field) for field in video_fields), rotation,
                   [tuple(track.get(field) for field in audio_fields) for track in audio])
        if first is None:
            first = streams
        elif streams != first:
            raise JobError(f"Concat clip streams differ from the first clip: {clip}. "
                           "Use clips with matching video and audio properties.")


def audio_filter(track: dict) -> str:
    """Build an FFmpeg audio filter for the concat cuts.

    Args:
        track: An ffprobe audio stream dictionary. Its sample_rate in Hz
            determines how many samples fit in each cut block.

    asetnsamples uses roughly 5 ms blocks so aselect can cut within a larger
    input packet. aresample follows the timestamps and corrects gaps or
    overlaps at the joins. min_hard_comp is the correction threshold in seconds.
    """
    samples = max(1, int(track["sample_rate"]) // 200)
    return (f"asetnsamples=n={samples}:p=0,aselect=concatdec_select,"
            "aresample=async=1:min_hard_comp=0.005")
