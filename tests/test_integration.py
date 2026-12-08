"""Exercise the real FFmpeg filters and encoder through the CLI."""

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[1]


def executable(name: str) -> str:
    """Locate a tool for the integration tests.

    Args:
        name: Executable basename without a platform suffix, such as "ffmpeg".
    """
    directory = os.environ.get("BIKE_VIDEO_TOOL_TEST_FFMPEG_DIR")
    if directory:
        suffix = ".exe" if os.name == "nt" else ""
        path = (ROOT / directory).resolve() / (name + suffix)
        if path.is_file():
            return str(path)
    else:
        found = shutil.which(name)
        if found:
            return found
    raise RuntimeError(f"Could not find {name}. See the test setup in README.md.")


class FFmpegIntegrationTest(unittest.TestCase):
    def run_command(self, *args: str) -> str:
        """Run a command, assert success, and return stdout.

        Args:
            *args: Executable followed by its arguments, one string per argument.
        """
        result = subprocess.run(args, cwd=ROOT, capture_output=True, encoding="utf-8",
                                errors="replace", timeout=60)
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout

    def stabilize(self, source: Path, *options: str) -> list[dict]:
        """Run the CLI and inspect the output MP4 streams.

        Args:
            source: Video file or concat list to pass to the CLI.
            *options: Additional CLI arguments to include after the input path.
        """
        command = [sys.executable, str(ROOT / "bike_video_tool.py"), str(source), *options]
        directory = os.environ.get("BIKE_VIDEO_TOOL_TEST_FFMPEG_DIR")
        if directory:
            # Pass relative paths through so the CLI resolves them from ROOT.
            command += ["--ffmpeg-dir", directory]
        self.run_command(*command)
        output = source.with_name(source.stem + ".stabilized.mp4")
        result = json.loads(self.run_command(
            executable("ffprobe"), "-v", "error", "-count_packets", "-show_streams",
            "-show_format", "-of", "json", str(output),
        ))
        self.assertIn("mp4", result["format"]["format_name"].split(","))
        return result["streams"]

    def test_stabilizes_hevc_and_keeps_audio(self):
        ffmpeg = executable("ffmpeg")
        with tempfile.TemporaryDirectory(prefix="bike video tool test ") as directory:
            source = Path(directory) / "test ride.mp4"
            self.run_command(
                ffmpeg, "-v", "error", "-f", "lavfi", "-i", "testsrc2=s=320x240:r=30:d=2",
                "-f", "lavfi", "-i", "sine=frequency=750:duration=2",
                "-vf", "crop=288:216:16+8*sin(n*0.65):12+6*sin(n*0.8)",
                "-c:v", "libx265", "-preset", "ultrafast", "-c:a", "aac", str(source),
            )
            streams = self.stabilize(source)
            self.assertEqual([s["codec_name"] for s in streams], ["hevc", "aac"])
            self.assertEqual(streams[0]["codec_tag_string"], "hvc1")
            self.assertEqual((streams[0]["width"], streams[0]["height"]), (288, 216))
            self.assertEqual(int(streams[0]["nb_read_packets"]), 60)
            report = next(Path(directory).glob(".stabilize/*/job.json"))
            settings = json.loads(report.read_text(encoding="utf-8"))
            self.assertEqual(settings["settings"]["encoder_preset"], "medium")
            self.assertEqual(settings["crf"], 28)
            self.assertTrue(settings["render_filter"].endswith(",unsharp=5:5:0.4:5:5:0"))
            (muted_video,) = self.stabilize(source, "--no-audio", "--no-unsharp",
                                            "--resolution", "720p", "--encoder-preset", "ultrafast",
                                            "--overwrite")
            self.assertEqual(int(muted_video["nb_read_packets"]), 60)
            self.assertEqual((muted_video["width"], muted_video["height"]), (960, 720))
            self.assertEqual(muted_video["display_aspect_ratio"], "4:3")
            unsharpened = json.loads(report.read_text(encoding="utf-8"))
            self.assertNotIn(",unsharp=", unsharpened["render_filter"])
            self.assertIn(",scale=960:720:flags=lanczos+accurate_rnd", unsharpened["render_filter"])

    def test_concat_trims_and_stabilizes_mjpeg_avi(self):
        ffmpeg = executable("ffmpeg")
        with tempfile.TemporaryDirectory(prefix="bike video tool test ") as directory:
            first = Path(directory) / "first clip.AVI"
            self.run_command(
                ffmpeg, "-v", "error", "-f", "lavfi", "-i", "testsrc2=s=320x240:r=30:d=2",
                "-f", "lavfi", "-i", "sine=frequency=750:sample_rate=8000:duration=2",
                "-vf", "crop=288:216:16+8*sin(n*0.65):12+6*sin(n*0.8)",
                "-c:v", "mjpeg", "-pix_fmt", "yuvj422p", "-c:a", "pcm_s16le", str(first),
            )
            shutil.copyfile(first, Path(directory) / "middle clip.AVI")
            shutil.copyfile(first, Path(directory) / "last clip.AVI")
            playlist = Path(directory) / "ride.txt"
            playlist.write_text(
                "file 'first clip.AVI'\ninpoint 0.5\n\nfile 'middle clip.AVI'\n\n"
                "file 'last clip.AVI'\noutpoint 1\n", encoding="utf-8",
            )
            video, audio = self.stabilize(playlist, "--speed", "fast")
            self.assertEqual(video["codec_name"], "hevc")
            self.assertEqual(video["color_range"], "pc")
            self.assertEqual(int(video["nb_read_packets"]), 135)
            self.assertAlmostEqual(float(video["duration"]), 4.5, places=3)
            self.assertEqual(audio["codec_name"], "aac")
            self.assertAlmostEqual(float(audio["duration"]), 4.5, delta=0.01)
            (muted_video,) = self.stabilize(playlist, "--speed", "fast",
                                            "--no-audio", "--overwrite")
            self.assertEqual(int(muted_video["nb_read_packets"]), 135)
            self.assertAlmostEqual(float(muted_video["duration"]), 4.5, places=3)
