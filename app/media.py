"""Video helpers built on the ffmpeg binary that ships with imageio-ffmpeg (no system ffmpeg needed)."""
import hashlib
import math
import re
import subprocess
from pathlib import Path

import imageio_ffmpeg

from .config import FRAME_LONG_SIDE, MAX_FRAMES

FFMPEG = imageio_ffmpeg.get_ffmpeg_exe()
_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def duration_seconds(path: Path) -> float:
    """Read the length from ffmpeg's header output. Free: no AI, no decoding of the whole file."""
    out = subprocess.run(
        [FFMPEG, "-hide_banner", "-i", str(path)],
        capture_output=True, text=True, creationflags=_NO_WINDOW,
    ).stderr
    m = re.search(r"Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)", out)
    if not m:
        raise ValueError("Not a readable video file")
    h, mi, s = m.groups()
    return int(h) * 3600 + int(mi) * 60 + float(s)


def needs_playback_copy(path: Path) -> bool:
    """iPhone videos are often HEVC, which many browsers cannot play. H.264 and VP8/VP9 play everywhere."""
    out = subprocess.run([FFMPEG, "-hide_banner", "-i", str(path)], capture_output=True, text=True,
                         creationflags=_NO_WINDOW).stderr
    m = re.search(r"Video:\s*(\w+)", out)
    return not (m and m.group(1) in ("h264", "vp8", "vp9", "av1"))


def make_playback_copy(path: Path) -> Path:
    target = path.with_name(path.stem + "_play.mp4")
    if not target.exists():
        subprocess.run(
            [FFMPEG, "-hide_banner", "-loglevel", "error", "-i", str(path),
             "-vf", "scale='if(gt(iw,ih),-2,720)':'if(gt(iw,ih),720,-2)'",
             "-c:v", "libx264", "-preset", "veryfast", "-crf", "26", "-pix_fmt", "yuv420p",
             "-c:a", "aac", "-b:a", "96k", "-movflags", "+faststart", "-y", str(target)],
            capture_output=True, creationflags=_NO_WINDOW, check=True,
        )
    return target


def frame_times(duration: float) -> list[float]:
    """Evenly spaced sample times: about one every 1.5 s for shorts, at most MAX_FRAMES."""
    n = max(4, min(MAX_FRAMES, math.ceil(duration / 1.5)))
    step = duration / n
    return [round((i + 0.5) * step, 1) for i in range(n)]


def extract_frames(path: Path, duration: float, out_dir: Path) -> list[dict]:
    out_dir.mkdir(parents=True, exist_ok=True)
    scale = (
        f"scale='if(gt(iw,ih),{FRAME_LONG_SIDE},-2)':'if(gt(iw,ih),-2,{FRAME_LONG_SIDE})'"
    )
    frames = []
    for t in frame_times(duration):
        target = out_dir / f"t{t:07.1f}.jpg"
        if not target.exists():
            subprocess.run(
                [FFMPEG, "-hide_banner", "-loglevel", "error", "-ss", f"{t}", "-i", str(path),
                 "-frames:v", "1", "-vf", scale, "-q:v", "4", "-y", str(target)],
                capture_output=True, creationflags=_NO_WINDOW,
            )
        if target.exists():
            frames.append({"t": t, "path": target})
    if not frames:
        raise ValueError("Could not read any frames from the video")
    return frames


def fmt_time(seconds) -> str:
    if seconds is None:
        return ""
    s = max(0.0, float(seconds))
    return f"{int(s // 60)}:{s % 60:04.1f}"


_YT_PATTERNS = [
    r"youtube\.com/shorts/([A-Za-z0-9_-]{6,})",
    r"youtube\.com/watch\?(?:.*&)?v=([A-Za-z0-9_-]{6,})",
    r"youtu\.be/([A-Za-z0-9_-]{6,})",
]


def youtube_at(link: str, seconds) -> str | None:
    """A YouTube link that opens at the given second. Shorts open in the normal player, which honours t=."""
    if not link or seconds is None:
        return None
    for p in _YT_PATTERNS:
        m = re.search(p, link)
        if m:
            return f"https://www.youtube.com/watch?v={m.group(1)}&t={int(seconds)}s"
    return None
