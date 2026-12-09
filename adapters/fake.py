"""FAKE adapter for CI and integration tests. Produces no real video and no real timings.

Every record it produces carries adapter.kind = "fake"; audit blocks publication
of any experiment containing fake records. Modes: success, oom, timeout,
invalid_output, failed. Choose per config via adapter_options:

    adapter_options:
      fake:
        mode: success
        mode_by_case: {SYN02: oom}
        mode_by_attempt: {"SYN01/42/1": timeout}
        elapsed_s: 12.0            # simulated, deterministic
        elapsed_step_s: 0.25       # added per measured repeat index
        peak_vram_gib: 10.0
        power_w: 250.0
"""
from __future__ import annotations

import json
from pathlib import Path

from telemetry.nvml import GIB, summarize_samples
from telemetry.video import FAKE_MAGIC, FakeMediaValidator

from .base import AttemptRequest, AttemptResult

MODES = ("success", "oom", "timeout", "invalid_output", "failed")


def write_fake_media(path: Path, profile: dict, decodable_frames: int | None = None, has_audio: bool = False,
                     tag: str = "") -> None:
    frames = profile["frames"]
    n = frames if decodable_frames is None else decodable_frames
    meta = {"FAKE": "synthetic placeholder written by adapters/fake.py; not a video",
            "width": profile["width"] or 64, "height": profile["height"] or 64,
            "fps": profile["fps"], "frames": frames, "has_audio": has_audio, "tag": tag,
            "frame_payload": [i % 256 for i in range(n)]}
    path.write_text(FAKE_MAGIC + "\n" + json.dumps(meta), encoding="utf-8")


class FakeAdapter:
    name = "fake"
    version = "0.1.0"
    kind = "fake"
    timing_boundaries = ("client_e2e", "worker_compute")

    def validator(self) -> FakeMediaValidator:
        return FakeMediaValidator()

    def _mode(self, req: AttemptRequest, opts: dict) -> str:
        i = req.identity
        key = f"{i['case_id']}/{i['seed']}/{i['repeat']}"
        mode = (opts.get("mode_by_attempt") or {}).get(key) \
            or (opts.get("mode_by_case") or {}).get(i["case_id"]) \
            or opts.get("mode", "success")
        if mode not in MODES:
            raise ValueError(f"unknown fake mode {mode}")
        return mode

    def run(self, req: AttemptRequest) -> AttemptResult:
        opts = (req.config.get("adapter_options") or {}).get("fake", {})
        mode = self._mode(req, opts)
        rep = req.identity["repeat"]
        rep_index = int(rep) if rep.isdigit() else 0
        elapsed = float(opts.get("elapsed_s", 10.0)) + float(opts.get("elapsed_step_s", 0.0)) * rep_index
        if rep.startswith("warmup"):
            elapsed *= float(opts.get("warmup_factor", 1.5))
        peak = float(opts.get("peak_vram_gib", 8.0))
        power = float(opts.get("power_w", 200.0))
        res = AttemptResult(status="success", simulated_elapsed_s=elapsed,
                            environment={"gpu": {"name": "FAKE-GPU (no hardware)", "count": 1},
                                         "driver": None, "cuda": None, "runtime_commit": None,
                                         "missing": {"driver": "fake adapter", "cuda": "fake adapter",
                                                     "runtime_commit": "fake adapter"}},
                            stage_missing={"queue_s": "fake adapter", "load_s": "fake adapter",
                                           "inference_s": "fake adapter", "postprocess_s": "fake adapter"},
                            log=[f"FAKE adapter mode={mode} simulated_elapsed_s={elapsed}"])
        # synthetic telemetry at a nominal 200 ms (labelled sampler=fake)
        n = max(2, int(min(elapsed, 600) / 0.2))
        samples = [{"t": k * 0.2, "mem_bytes": int(peak * GIB * min(1.0, (k + 1) / n * 1.25)), "power_w": power}
                   for k in range(n)]
        res.telemetry = summarize_samples(samples, 200.0, "fake")

        if mode == "oom":
            res.status, res.failure_reason = "oom", "FAKE: torch.OutOfMemoryError: CUDA out of memory"
            res.simulated_elapsed_s = elapsed * 0.4
            return res
        if mode == "timeout":
            res.status, res.failure_reason = "timeout", f"FAKE: no result within timeout {req.timeout_s}s"
            res.simulated_elapsed_s = float(req.timeout_s)
            return res
        if mode == "failed":
            res.status, res.failure_reason = "failed", "FAKE: worker returned execution_error"
            return res
        i = req.identity
        tag = f"{i['config_id']}/{i['case_id']}/{i['seed']}/{i['repeat']}"
        out = req.work_dir / "output.fake.mp4"
        if mode == "invalid_output":
            write_fake_media(out, req.profile, decodable_frames=req.profile["frames"] // 2, tag=tag)
        else:
            write_fake_media(out, req.profile, has_audio=req.profile.get("audio") == "required", tag=tag)
        res.output_path = out
        return res
