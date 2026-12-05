"""Trusted /app inside the conversion rootfs. Exit 20 denotes invalid media."""

import json
import math
import shutil
import signal
import struct
import subprocess
import sys

INPUT = "/input.mp4"
MAX_DURATION = 600
# FFmpeg uses the same exit code for decode errors and operational failures.
DECODE_ERRORS = (
    b"error while decoding", b"error submitting packet to decoder",
    b"error submitting a packet to the decoder", b"invalid data found when processing input",
    b"corrupt decoded frame", b"packet corrupt",
)


def probe(path):
    return subprocess.run(
        ["/usr/bin/ffprobe", "-v", "error", "-protocol_whitelist", "file",
         "-show_entries", "format=format_name,duration:stream=codec_type,codec_name,width,height",
         "-of", "json", path],
        stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, check=False,
    )


def media_duration(path):
    result = probe(path)
    if result.returncode:
        if result.returncode < 0:
            raise RuntimeError("ffprobe terminated")
        return 0
    try:
        info = json.loads(result.stdout)
        duration = float(info["format"]["duration"])
        if not math.isfinite(duration) or duration <= 0:
            return 0
        if "mp4" not in info["format"]["format_name"].split(","):
            return 0
        video = next(stream for stream in info["streams"] if stream["codec_type"] == "video")
        audio = [stream for stream in info["streams"] if stream["codec_type"] == "audio"]
        if video["codec_name"] != "h264" or any(stream["codec_name"] != "aac" for stream in audio):
            return 0
        if not (2 <= video["width"] <= 1920 and 2 <= video["height"] <= 1080):
            return 0
    except (ValueError, TypeError, KeyError, StopIteration):
        return 0
    return duration


def transcode(source, output):
    duration = media_duration(source)
    if not 0 < duration <= MAX_DURATION:
        return 0
    result = subprocess.run(
        ["/usr/bin/ffmpeg", "-nostdin", "-v", "error", "-xerror",
         "-protocol_whitelist", "file", "-threads", "1", "-i", source,
         "-map", "0:v:0", "-map", "0:a:0?", "-map_metadata", "-1",
         "-map_chapters", "-1", "-vf", "scale=trunc(iw/2)*2:trunc(ih/2)*2",
         "-filter_threads", "1", "-c:v", "libx264", "-threads", "1",
         "-pix_fmt", "yuv420p", "-preset", "veryfast", "-crf", "23",
         "-c:a", "aac", "-t", str(MAX_DURATION), "-movflags", "+faststart", output],
        stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, check=False,
    )
    if result.returncode:
        diagnostic = result.stderr.lower()
        if result.returncode > 0 and any(error in diagnostic for error in DECODE_ERRORS):
            return 0
        raise RuntimeError(f"ffmpeg failed ({result.returncode})")
    output_duration = media_duration(output)
    if not output_duration:
        raise RuntimeError("invalid conversion output")
    # AAC padding and final packet timestamps can extend the muxed output.
    if output_duration > MAX_DURATION:
        return 0
    return max(1, round(output_duration * 1000))


def time_limit(_signum, _frame):
    raise TimeoutError("media execution exceeded 60 seconds")


def main():
    signal.signal(signal.SIGALRM, time_limit)
    signal.alarm(60)
    output = "/work/video.mp4"
    duration = transcode(INPUT, output)
    if not duration:
        return 20
    sys.stdout.buffer.write(struct.pack("!Q", duration))
    with open(output, "rb") as source:
        shutil.copyfileobj(source, sys.stdout.buffer)
    return 0


if __name__ == "__main__":
    sys.exit(main())
