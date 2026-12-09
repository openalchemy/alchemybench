"""Telemetry: NVML sampling, GPU energy integration, ffprobe + full-decode output validation."""
from .nvml import NvmlSampler, summarize_samples, trapezoid_wh
from .video import FakeMediaValidator, FfprobeValidator, VideoInfo, check_against_profile

__all__ = ["NvmlSampler", "summarize_samples", "trapezoid_wh", "FfprobeValidator",
           "FakeMediaValidator", "VideoInfo", "check_against_profile"]
