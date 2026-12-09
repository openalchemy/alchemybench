"""Output validation: ffprobe metadata + full decode (spec p.8).

Records actual width/height/FPS/timebase/frame count/duration/audio presence.
`FakeMediaValidator` only understands files written by the fake adapter; it
exists so CI can exercise the pipeline without ffmpeg or a GPU.
"""
from __future__ import annotations

import json
import shutil
import subprocess
from dataclasses import asdict, dataclass, field
from fractions import Fraction
from pathlib import Path
from typing import Callable

FAKE_MAGIC = "ALCHEMYBENCH-FAKE-MEDIA/1"


@dataclass
class VideoInfo:
    ok: bool
    method: str
    width: int | None = None
    height: int | None = None
    frames: int | None = None
    fps: float | None = None
    duration_s: float | None = None
    timebase: str | None = None
    has_audio: bool | None = None
    decoded_frames: int | None = None
    errors: list[str] = field(default_factory=list)

    def to_output(self, video_uri: str | None) -> dict:
        d = asdict(self)
        return {k: d[k] for k in ("width", "height", "frames", "fps", "duration_s", "timebase", "has_audio")} | {
            "video_artifact": video_uri}

    def to_validation(self) -> dict:
        return {"method": self.method, "ok": self.ok, "decoded_frames": self.decoded_frames, "errors": list(self.errors)}


Runner = Callable[[list[str]], subprocess.CompletedProcess]


def _default_runner(cmd: list[str]) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, capture_output=True, text=True, timeout=3600)


def _rate(s: str | None) -> float | None:
    if not s or s in ("0/0", "N/A"):
        return None
    return float(Fraction(s))


class FfprobeValidator:
    method = "ffprobe+ffmpeg-full-decode"

    def __init__(self, ffprobe: str = "ffprobe", ffmpeg: str = "ffmpeg", runner: Runner | None = None):
        self.ffprobe, self.ffmpeg = ffprobe, ffmpeg
        self.runner = runner or _default_runner

    def available(self) -> bool:
        return shutil.which(self.ffprobe) is not None and shutil.which(self.ffmpeg) is not None

    def validate(self, path: str | Path) -> VideoInfo:
        path = str(path)
        info = VideoInfo(ok=False, method=self.method)
        probe = self.runner([self.ffprobe, "-v", "error", "-print_format", "json",
                             "-show_streams", "-show_format", path])
        if probe.returncode != 0:
            info.errors.append(f"ffprobe failed: {probe.stderr.strip()[:500]}")
            return info
        try:
            meta = json.loads(probe.stdout)
        except json.JSONDecodeError as exc:
            info.errors.append(f"ffprobe output not JSON: {exc}")
            return info
        streams = meta.get("streams", [])
        video = next((s for s in streams if s.get("codec_type") == "video"), None)
        info.has_audio = any(s.get("codec_type") == "audio" for s in streams)
        if video is None:
            info.errors.append("no video stream")
            return info
        info.width, info.height = video.get("width"), video.get("height")
        info.fps = _rate(video.get("avg_frame_rate")) or _rate(video.get("r_frame_rate"))
        info.timebase = video.get("time_base")
        nb = video.get("nb_frames")
        info.frames = int(nb) if nb not in (None, "N/A") else None
        dur = video.get("duration") or meta.get("format", {}).get("duration")
        info.duration_s = float(dur) if dur not in (None, "N/A") else None

        # full decode: every frame must decode; count what was actually read
        count = self.runner([self.ffprobe, "-v", "error", "-count_frames", "-select_streams", "v:0",
                             "-show_entries", "stream=nb_read_frames", "-print_format", "json", path])
        if count.returncode != 0:
            info.errors.append(f"frame count decode failed: {count.stderr.strip()[:500]}")
            return info
        try:
            info.decoded_frames = int(json.loads(count.stdout)["streams"][0]["nb_read_frames"])
        except (KeyError, IndexError, ValueError, json.JSONDecodeError) as exc:
            info.errors.append(f"could not read decoded frame count: {exc}")
            return info
        decode = self.runner([self.ffmpeg, "-v", "error", "-xerror", "-i", path, "-map", "0:v:0", "-f", "null", "-"])
        if decode.returncode != 0 or decode.stderr.strip():
            info.errors.append(f"full decode reported errors: {decode.stderr.strip()[:500]}")
            return info
        if info.frames is None:
            info.frames = info.decoded_frames
        elif info.frames != info.decoded_frames:
            info.errors.append(f"container frame count {info.frames} != decoded {info.decoded_frames}")
            return info
        if info.fps and info.frames:
            info.duration_s = round(info.frames / info.fps, 6) if info.duration_s is None else info.duration_s
        info.ok = True
        return info


class FakeMediaValidator:
    """Validator for FAKE media written by adapters/fake.py. Never used for real outputs."""
    method = "fake-media-decode"

    def validate(self, path: str | Path) -> VideoInfo:
        info = VideoInfo(ok=False, method=self.method)
        try:
            text = Path(path).read_text(encoding="utf-8")
            header, body = text.split("\n", 1)
            if header != FAKE_MAGIC:
                info.errors.append("not a fake-media file")
                return info
            meta = json.loads(body)
        except (OSError, ValueError) as exc:
            info.errors.append(f"decode failed: {type(exc).__name__}: {exc}")
            return info
        frames = meta.get("frame_payload", [])
        info.width, info.height = meta["width"], meta["height"]
        info.fps, info.frames = meta["fps"], meta["frames"]
        info.timebase = f"1/{int(meta['fps'])}"
        info.has_audio = meta.get("has_audio", False)
        info.decoded_frames = len(frames)
        info.duration_s = round(meta["frames"] / meta["fps"], 6)
        if info.decoded_frames != info.frames:
            info.errors.append(f"declared {info.frames} frames, decoded {info.decoded_frames}")
            return info
        info.ok = True
        return info


def check_against_profile(info: VideoInfo, profile: dict) -> list[str]:
    """Return mismatches between a decoded output and the declared profile."""
    errs: list[str] = []
    tol = profile.get("tolerance", {})
    for dim in ("width", "height"):
        if profile.get(dim) is not None and getattr(info, dim) != profile[dim]:
            errs.append(f"{dim} {getattr(info, dim)} != profile {profile[dim]}")
    if info.fps is None or abs(info.fps - profile["fps"]) > 1e-3:
        errs.append(f"fps {info.fps} != profile {profile['fps']}")
    if info.frames is None or abs(info.frames - profile["frames"]) > tol.get("frames", 0):
        errs.append(f"frames {info.frames} != profile {profile['frames']}")
    if info.duration_s is None or abs(info.duration_s - profile["duration_s"]) > tol.get("duration_s", 0.05):
        errs.append(f"duration {info.duration_s} != profile {profile['duration_s']}")
    if profile.get("audio") == "required" and info.has_audio is False:
        errs.append("profile requires audio but output has none")
    return errs
