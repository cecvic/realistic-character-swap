"""Compare decoded H3 outputs, including timestamps, without rendering on a GPU."""
import argparse
import json
from pathlib import Path
import subprocess
import sys


def fingerprint(path):
    path = str(Path(path).resolve(strict=True))
    streams = json.loads(subprocess.check_output([
        "ffprobe", "-v", "error", "-show_entries",
        "stream=codec_type,width,height,pix_fmt,color_range,color_space,color_transfer,"
        "color_primaries,sample_aspect_ratio,sample_rate,channel_layout,channels,time_base,start_pts,duration_ts"
        ":frame=pts,pkt_duration,duration,media_type", "-of", "json", path,
    ]))
    video = [s for s in streams["streams"] if s["codec_type"] == "video"]
    if len(video) != 1:
        raise ValueError("Expected one video stream")
    # Preserve the decoded pixel format. Double PCM avoids the 16-bit audio
    # conversion of FFmpeg's default framehash muxer.
    hashes = subprocess.check_output([
        "ffmpeg", "-nostdin", "-v", "error", "-xerror", "-threads", "1", "-copyts",
        "-i", path, "-map", "0:v", "-map", "0:a?", "-vsync", "0",
        "-c:v", "rawvideo", "-pix_fmt", "+" + video[0]["pix_fmt"], "-threads:v", "1",
        "-c:a", "pcm_f64le", "-f", "framehash", "-hash", "sha256", "-",
    ], text=True)
    rows = [row for row in hashes.splitlines() if row and not row.startswith("#")]
    if not any(row.split(",")[0].strip() == "0" for row in rows):
        raise ValueError("No decoded frames")
    return streams, rows


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("baseline")
    parser.add_argument("candidate")
    args = parser.parse_args()
    try:
        base, candidate = fingerprint(args.baseline), fingerprint(args.candidate)
    except (ValueError, OSError, subprocess.CalledProcessError, KeyError) as error:
        print(f"Verification failed: {error}", file=sys.stderr)
        return 2
    if base != candidate:
        print("Mismatch in decoded video, audio, timing or stream properties.", file=sys.stderr)
        return 1
    print("Decoded frames, audio and timing match.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
