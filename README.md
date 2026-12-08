# Bike Video Tool

Process bicycle camera footage locally: join, trim, stabilize, resize, sharpen, and encode your rides with Python and
FFmpeg. Stabilization uses FFmpeg's two-pass `libvidstab` filters. The default output is a separate MP4 with H.265/HEVC
video encoded using the `medium` preset and CRF `28`. The tool preserves frame timing and keeps the source resolution by
default.

## Setup

Install Python 3.10 or newer and FFmpeg 6.1 or newer. Use a build that includes `ffprobe`, `libvidstab`, the `unsharp`
filter, and `libx265`.

- **Windows.** Extract the Gyan full build and add its `bin` folder to `PATH`, or pass the folder with `--ffmpeg-dir`.
  [FFmpeg download page](https://ffmpeg.org/download.html#build-windows) · [Gyan Windows
  builds](https://www.gyan.dev/ffmpeg/builds/)
- **Linux.** On Ubuntu 24.04 or Debian 13, install `python3` and `ffmpeg` with `sudo apt install python3 ffmpeg`. On
  other distributions, use an FFmpeg package that provides the capabilities below. [Ubuntu FFmpeg
  package](https://packages.ubuntu.com/noble/ffmpeg) · [Debian FFmpeg
  package](https://packages.debian.org/trixie/ffmpeg)
- **macOS.** Run `brew install python ffmpeg-full`. Use `--ffmpeg-dir "$(brew --prefix ffmpeg-full)/bin"` if another
  FFmpeg build comes first on your `PATH`. [Homebrew ffmpeg-full formula](https://formulae.brew.sh/formula/ffmpeg-full)

With the binaries on `PATH`, these commands display the capabilities that the tool checks at startup.

```powershell
ffmpeg -hide_banner -h filter=vidstabdetect
ffmpeg -hide_banner -h filter=vidstabtransform
ffmpeg -hide_banner -h filter=unsharp
ffmpeg -hide_banner -h encoder=libx265
ffprobe -version
```

Run directly from the repository. The script uses Python’s standard library. The repository folder is `bike-video-tool`.
From that folder, run the launcher directly or install the package in a virtual environment to use the `bike-video-tool`
command:

```powershell
python -m pip install .
bike-video-tool --help
bike-video-tool "ride.mp4"
```

The examples below use the checkout launcher. After installation, you can replace `python bike_video_tool.py` with
`bike-video-tool`.

## Run

```powershell
python bike_video_tool.py "input.mp4"
python bike_video_tool.py "input.mp4" --ffmpeg-dir ".tools/ffmpeg-9.1-full_build/bin"
```

`--ffmpeg-dir` accepts absolute paths and paths relative to the directory where you run the command. On Linux or macOS,
use `python3`.

Either command processes the entire recording and saves `input.stabilized.mp4` beside it. The job path printed at
startup contains reusable motion data, FFmpeg logs, and a JSON report with settings, timings, and frame and packet
checks. Processing time depends on the size of the recording and the speed of the encoder.

Choose a stabilization speed with `--speed`. The slower presets track more areas of each frame, which can help when the
camera shakes hard or the scene has little detail. [FFmpeg motion detection
options](https://ffmpeg.org/ffmpeg-filters.html#vidstabdetect)

| Speed            | Motion tracking and rendering                                             |
| ---------------- | ------------------------------------------------------------------------- |
| `fast`           | Uses fewer tracking blocks, a coarser search, and bilinear interpolation. |
| `balanced`       | Tracks more blocks than `fast` and uses bicubic interpolation.            |
| `slow` (default) | Uses the most tracking blocks and bicubic interpolation.                  |

`--speed` controls the work done by stabilization. Use `--stabilization` to control how much camera motion is smoothed
and `--encoder-preset` to control the time spent compressing the result.

Choose `--stabilization gentle` if turns feel overly corrected, or `--stabilization strong` for more smoothing. Static
auto zoom is the default and keeps the framing consistent. If strong movements leave visible edges, try `--zoom
adaptive`. Adaptive zoom can change the framing as you ride. Crop depends on the footage, and libvidstab does not report
an exact crop cap.

```powershell
python bike_video_tool.py "input.mp4" --stabilization gentle --zoom adaptive -o "ride-gentle.mp4"
python bike_video_tool.py "input.mp4" --codec h264 --encoder-preset medium -o "ride-compatible.mp4"
python bike_video_tool.py "ride.avi" --speed fast --encoder-preset fast
```

The default `--quality compact` uses CRF 28. Choose `standard` for 23, `high` for 20, or `archival` for 18. For MP4
output the tool copies existing AAC tracks and converts other audio, including PCM from AVI, to AAC for playback
compatibility.

Use `--resolution 720p` or `--resolution 1080p` to set the output height. The width follows the source proportions, so
16:9 footage becomes 1280×720 or 1920×1080. The tool stabilizes at source resolution, then resizes with Lanczos
filtering and accurate rounding when the pixel dimensions differ. Use `--resolution source` to keep the input size,
including when rerendering a saved job.

```powershell
python bike_video_tool.py "input.mp4" --resolution 720p
```

Mild sharpening is enabled by default after stabilization and any resizing. It sharpens brightness detail with a 5×5
kernel at strength 0.4. Use `--no-unsharp` to disable it on a new run or when resuming a job. Changes to resolution or
sharpening can reuse completed motion analysis.

Pass `--no-audio` to produce a video-only file from a recording or concat list.

```powershell
python bike_video_tool.py "input.mp4" --no-audio
```

Supported inputs include progressive 8-bit 4:2:0 SDR video, such as HEVC with variable frame timing, and progressive
8-bit Motion JPEG in AVI. The tool converts MJPEG chroma formats such as 4:2:2 and 4:4:4 to 4:2:0 and preserves
full-range video levels. HDR and higher bit depths require a different backend. The filters correct whole-frame motion.
Motion blur and rolling shutter distortion can remain visible.

The full recording stays on disk. FFmpeg can use significant memory and disk space for its motion data as resolution and
recording length increase.

## Join and trim clips

Save a UTF-8 file without a byte order mark, for example `ride.ffconcat` or `ride.txt`, with these FFmpeg concat
directives. The optional `ffconcat version 1.0` header goes on the first line.

```text
ffconcat version 1.0
file 'NOR_0000000_000000_20261119_122607_0002.AVI'
inpoint 180

file 'NOR_0000000_000000_20261119_123608_0003.AVI'

file 'NOR_0000000_000000_20261119_124608_0004.AVI'
outpoint 323
```

```powershell
python bike_video_tool.py "ride.ffconcat" --output "ride.stabilized.mp4"
```

The tool resolves relative paths beside the list. This example keeps the first clip from 180 seconds onward, the entire
middle clip, and the last clip up to 323 seconds. It uses the same trimmed frames for both stabilization passes and
encodes one MP4. Cuts follow frame timestamps for video and roughly 5 ms blocks for audio. Audio from lists is encoded
to AAC.

Lists support local clips and the `file`, `inpoint`, `outpoint`, and optional `duration` directives, with normal FFmpeg
time syntax. Clips must have matching video and audio stream properties, as required by the concat demuxer. The CLI
recognizes `.ffconcat` and typical headerless lists automatically. Pass `--concat` to force list parsing. [FFmpeg concat
demuxer](https://ffmpeg.org/ffmpeg-formats.html#concat)

## Retry a job

Press Ctrl+C to stop a run. Use the job directory printed by the tool to retry it.

```powershell
python bike_video_tool.py --resume ".stabilize\JOB_ID"
```

Completed motion analysis is reused when the source and analysis configuration match. For a concat list, the source
identity includes every referenced clip. Changing `--speed` reruns analysis. The render restarts from the beginning, and
changing render settings such as `--stabilization`, `--encoder-preset`, or `--no-audio` can reuse the cache. A resumed
job uses its saved audio setting unless you pass `--audio` or `--no-audio`. Pass `--overwrite` to replace an existing
result. A new render is validated before it takes the final filename.

On Linux and macOS, use a destination on a filesystem that supports hard links, such as ext4 or APFS. This lets the tool
place the validated file at its final path without replacing a file created there during the run.

## Code layout

| File                        | Responsibility                                                                     |
| --------------------------- | ---------------------------------------------------------------------------------- |
| `bike_video_tool.py`        | Launches the tool from a checkout.                                                 |
| `bike_video_tool/cli.py`    | Parses arguments and selects or resumes a job.                                     |
| `bike_video_tool/concat.py` | Reads local clip paths, checks stream compatibility, and configures trim filters.  |
| `bike_video_tool/ffmpeg.py` | Finds the tools and reads pass progress while saving FFmpeg logs.                  |
| `bike_video_tool/media.py`  | Reads stream properties and checks frame count and audio/video timing.             |
| `bike_video_tool/job.py`    | Runs the two passes, manages the motion cache, and publishes the validated output. |

FFmpeg handles decoded frames. Python reads its progress and timestamp summaries. The analysis cache key includes source
identity, the FFmpeg build, the selected stream, and the filters applied before motion estimation. Rendering uses the
same frame selection and preprocessing to keep the corrections aligned.

## Run the integration tests

From the repository root, run `python -m unittest discover -s tests -v`. Use `python3` on Linux or macOS. The two tests
use the Python standard library and a real FFmpeg build with the capabilities listed under Setup. They exercise a single
HEVC input and a concat list that trims three MJPEG AVI clips. Both check the HEVC MP4 output with default AAC audio and
with `--no-audio`.

If FFmpeg is outside `PATH`, set `BIKE_VIDEO_TOOL_TEST_FFMPEG_DIR` to the folder containing both executables before
running the test. For example, on Windows PowerShell:

```powershell
$env:BIKE_VIDEO_TOOL_TEST_FFMPEG_DIR = ".tools/ffmpeg-9.1-full_build/bin"
python -m unittest discover -s tests -v
```

On Linux or macOS, the equivalent command is:

```sh
BIKE_VIDEO_TOOL_TEST_FFMPEG_DIR=/path/to/ffmpeg/bin python3 -m unittest discover -s tests -v
```

## License

Licensed under the [GNU General Public License v3.0](LICENSE).

## Authors

[Johan Lindqvist](https://github.com/johanokl) and AI.
