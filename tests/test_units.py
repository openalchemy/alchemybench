"""Unit tests (spec p.14): RTF, Wh, CUM zero denominator, missing metrics, failed attempts."""
import math
import subprocess

import pytest

from lab import stats
from lab.registry import load_profiles, profile_errors
from telemetry.nvml import NvmlSampler, summarize_samples, trapezoid_wh
from telemetry.video import FfprobeValidator, check_against_profile


def test_rtf_and_render_fps():
    assert stats.rtf(355.99, 1433 / 24)["value"] == pytest.approx(5.962149, abs=1e-6)
    assert stats.render_fps(1433, 355.99)["value"] == pytest.approx(1433 / 355.99, abs=1e-6)
    assert stats.rtf(None, 5.0) == {"value": None, "missing_reason": "elapsed time missing"}
    assert stats.rtf(10.0, 0)["value"] is None


def test_latency_reduction_and_speedup():
    assert stats.latency_reduction(100.0, 80.0)["value"] == pytest.approx(0.2)
    assert stats.speedup(100.0, 80.0)["value"] == pytest.approx(1.25)
    assert stats.latency_reduction(None, 80.0)["missing_reason"]
    assert stats.speedup(100.0, 0)["value"] is None


def test_energy_trapezoid_wh():
    # 300 W for 3600 s = 300 Wh; ramp 0 -> 100 W over 36 s = 0.5 Wh
    assert trapezoid_wh([(0, 300.0), (3600, 300.0)]) == pytest.approx(300.0)
    assert trapezoid_wh([(0, 0.0), (36, 100.0)]) == pytest.approx(0.5)
    assert trapezoid_wh([(0, 100.0)]) is None
    assert trapezoid_wh([(0, None), (1, None)]) is None


def test_cum_zero_denominator_is_null_not_zero():
    out = stats.cum([1.0, 2.0], accepted_minutes=0)
    assert out["value"] is None and "zero denominator" in out["missing_reason"]
    assert stats.cum([1.0, 2.0], 0.5)["value"] == pytest.approx(6.0)
    assert stats.cum([1.0, None], 0.5)["value"] is None
    assert stats.cum([1.0], 1.0, cost_reason="no price")["missing_reason"] == "no price"


def test_par_counts_failed_generation_as_fail_and_needs_qa():
    assert stats.par(["pass", "fail", "fail", "pass"], unattempted=1)["value"] == 0.5
    all_failed = stats.par(["fail", "fail"], 0)
    assert all_failed["value"] == 0  # a real observed zero, not a missing value
    pending = stats.par(["pass", "not_evaluated"], 0)
    assert pending["value"] is None and "no QA verdict" in pending["missing_reason"]
    assert stats.par([], 3)["value"] is None


def test_summary_median_iqr_range_and_no_p95_below_100():
    s = stats.summarize([10.0, 12.0, 11.0, None])
    assert s["n"] == 3 and s["median"]["value"] == 11.0
    assert s["range"]["value"] == 2.0 and s["iqr"]["value"] == pytest.approx(1.0)
    assert s["p95"]["value"] is None and "100" in s["p95"]["missing_reason"]
    one = stats.summarize([5.0])
    assert one["median"]["value"] == 5.0 and one["iqr"]["value"] is None and one["range"]["value"] is None
    empty = stats.summarize([None, None], "all attempts failed")
    assert empty["median"] == {"value": None, "missing_reason": "all attempts failed"}
    big = stats.summarize(list(range(1, 101)))
    assert big["p95"]["value"] == pytest.approx(95.05)


def test_missing_never_zero():
    for fn in (lambda: stats.rtf(None, None), lambda: stats.speedup(None, 1), lambda: stats.cum([], 0)):
        v = fn()
        assert v["value"] is None and v["missing_reason"]
        assert v["value"] != 0 or v["value"] is None


def test_profile_registry():
    profiles = load_profiles()
    for pid in ("short-delivery-720p24-5s-v1", "short-portrait-720p24-5s-v1", "long-delivery-576p24-60s-v1",
                "legacy-h3-576x1024-24fps-1433f-v1", "native-example-832x480-16fps-81f-v1"):
        assert pid in profiles
        assert profile_errors(profiles[pid], f"{pid}.yaml") == []
    legacy, long_ = profiles["legacy-h3-576x1024-24fps-1433f-v1"], profiles["long-delivery-576p24-60s-v1"]
    assert legacy["frames"] == 1433 and long_["frames"] == 1440   # never presented as each other
    assert profiles["short-portrait-720p24-5s-v1"]["width"] == 720
    assert profiles["native-example-832x480-16fps-81f-v1"]["status"] == "example"
    bad = dict(long_, duration_s=59.0)
    assert any("duration_s" in e for e in profile_errors(bad))


def test_nvml_sampler_records_actual_interval_and_unavailable():
    clock = iter([0.0, 0.21, 0.43, 0.62])

    class Backend:
        def read(self):
            return (8 * 1024 ** 3, 250.0)

    s = NvmlSampler(200, backend=Backend(), clock=lambda: next(clock))
    for _ in range(4):
        s.sample_once()
    out = s.summary()
    assert out["samples_n"] == 4 and out["target_interval_ms"] == 200
    assert out["actual_interval_ms_median"] == pytest.approx(210.0)
    assert out["actual_interval_ms_max"] == pytest.approx(220.0)
    assert out["peak_vram_gib"] == 8.0
    assert out["gpu_energy_wh"] == pytest.approx(250 * 0.62 / 3600, abs=1e-6)

    class Broken:
        def __init__(self):
            raise RuntimeError("no driver")

    unavailable = NvmlSampler(200, backend=None)
    unavailable.unavailable_reason = "NVML unavailable: test"
    unavailable.backend = None
    summ = unavailable.summary()
    assert summ["peak_vram_gib"] is None and summ["missing"]["peak_vram_gib"].startswith("NVML unavailable")
    assert summarize_samples([], 200, "nvml")["missing"]["peak_vram_gib"] == "no samples"


def _cp(stdout="", stderr="", code=0):
    return subprocess.CompletedProcess([], code, stdout=stdout, stderr=stderr)


def test_ffprobe_validator_parses_and_requires_full_decode():
    probe = ('{"streams":[{"codec_type":"video","width":1280,"height":720,"avg_frame_rate":"24/1",'
             '"time_base":"1/12288","nb_frames":"120","duration":"5.000000"},{"codec_type":"audio"}],'
             '"format":{"duration":"5.0"}}')
    calls = []

    def runner(cmd):
        calls.append(cmd)
        if "-count_frames" in cmd:
            return _cp('{"streams":[{"nb_read_frames":"120"}]}')
        if cmd[0] == "ffmpeg":
            return _cp()
        return _cp(probe)

    info = FfprobeValidator(runner=runner).validate("x.mp4")
    assert info.ok and info.frames == 120 and info.fps == 24 and info.has_audio and info.decoded_frames == 120
    assert any(c[0] == "ffmpeg" and "null" in c for c in calls)  # full decode was run
    profile = load_profiles()["short-delivery-720p24-5s-v1"]
    assert check_against_profile(info, profile) == []

    def truncated(cmd):
        if "-count_frames" in cmd:
            return _cp('{"streams":[{"nb_read_frames":"97"}]}')
        if cmd[0] == "ffmpeg":
            return _cp(stderr="Invalid NAL unit size")
        return _cp(probe)

    bad = FfprobeValidator(runner=truncated).validate("x.mp4")
    assert not bad.ok and bad.errors


def test_profile_mismatch_detected():
    from telemetry.video import VideoInfo
    profile = load_profiles()["short-delivery-720p24-5s-v1"]
    info = VideoInfo(ok=True, method="t", width=832, height=480, frames=81, fps=16.0, duration_s=5.0625)
    errs = check_against_profile(info, profile)
    assert any("width" in e for e in errs) and any("frames" in e for e in errs)


@pytest.mark.skipif(not FfprobeValidator().available(), reason="ffprobe/ffmpeg not installed")
def test_real_ffprobe_on_generated_clip(tmp_path):  # pragma: no cover - only where ffmpeg exists
    out = tmp_path / "c.mp4"
    subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc=size=1280x720:rate=24", "-frames:v", "120",
                    "-pix_fmt", "yuv420p", str(out)], check=True)
    info = FfprobeValidator().validate(out)
    assert info.ok and info.decoded_frames == 120 and math.isclose(info.fps, 24)
