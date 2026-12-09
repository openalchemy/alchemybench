"""Import values reported before the bench existed as legacy run records.

Records are marked record_origin=legacy_import and adapter.kind=legacy. Only the
values given in the reported-values file are written; everything else is null with
a reason. A value listed under `disputed` is never collapsed to one number.
"""
from __future__ import annotations

from pathlib import Path

from .registry import attempt_id, load_plan, run_dir
from .runner import RunError, freeze_plan_copy
from .util import load_yaml, schema_errors, sha256_file, write_json

NOT_RECORDED = "not recorded with the legacy run"


def import_legacy(plan_path: Path, values_path: Path, runs_root: Path) -> list[Path]:
    plan, errors, _ = load_plan(plan_path)
    if errors:
        raise RunError("plan invalid:\n  " + "\n  ".join(errors))
    if plan.raw.get("record_origin") != "legacy_import":
        raise RunError("plan is not a legacy_import experiment")
    vals = load_yaml(values_path)
    src, env, out = vals["source"], vals["environment"], vals["output"]
    freeze_plan_copy(plan, Path(runs_root) / plan.experiment_id)
    written = []
    for ident in plan.expected_attempts():
        cfg = plan.config(ident["config_id"])
        v = vals["runs"].get(cfg["id"])
        if v is None:
            raise RunError(f"no reported values for config {cfg['id']}")
        final = run_dir(runs_root, ident)
        if final.exists():
            continue  # immutable
        timing: dict = {"submitted_at": None, "completed_at": None, "elapsed_s": v.get("elapsed_s"),
                        "stages": {"queue_s": None, "load_s": None, "inference_s": None, "postprocess_s": None},
                        "missing": {"submitted_at": NOT_RECORDED, "completed_at": NOT_RECORDED,
                                    "queue_s": "excluded from the reported boundary", "load_s": NOT_RECORDED,
                                    "inference_s": NOT_RECORDED, "postprocess_s": NOT_RECORDED}}
        if v.get("elapsed_s") is None:
            cands = v.get("disputed") or []
            timing["missing"]["elapsed_s"] = (
                "disputed: " + " vs ".join(f"{c['value']} s ({c['source']})" for c in cands)
                if cands else "not reported")
            if cands:
                timing["disputed_values"] = cands
        peak = v.get("peak_vram_gib")
        tele = {"sampler": "legacy_reported", "target_interval_ms": None, "actual_interval_ms_median": None,
                "actual_interval_ms_max": None, "samples_n": None, "peak_vram_gib": peak, "gpu_energy_wh": None,
                "missing": {"target_interval_ms": NOT_RECORDED, "actual_interval_ms_median": NOT_RECORDED,
                            "actual_interval_ms_max": NOT_RECORDED, "samples_n": NOT_RECORDED,
                            "gpu_energy_wh": "power was not reported"}}
        if peak is None:
            tele["missing"]["peak_vram_gib"] = "not reported"
        record = {
            "schema_version": "0.1.0",
            "attempt_id": attempt_id(ident, plan.raw),
            "record_origin": "legacy_import",
            "identity": ident,
            "status": "success",
            "failure_reason": None,
            "adapter": {"name": "legacy-import", "version": "0.1.0", "kind": "legacy"},
            "environment": {"gpu": env["gpu"], "driver": None, "cuda": None, "runtime_commit": None,
                            "timing_boundary": plan.raw["timing_boundary"],
                            "timing_boundary_note": env["timing_boundary_note"],
                            "warm_state": env.get("warm_state", "unknown"), "concurrency": 1,
                            "missing": {"driver": NOT_RECORDED, "cuda": NOT_RECORDED, "runtime_commit": NOT_RECORDED}},
            "parameters": cfg["parameters"],
            "workflow_sha256": None,
            "provenance": {"plan_sha256": plan.sha256, "reported_values_sha256": sha256_file(values_path)},
            "timing": timing,
            "telemetry": tele,
            "output": {"width": out["width"], "height": out["height"], "frames": out["frames"], "fps": out["fps"],
                       "duration_s": round(out["frames"] / out["fps"], 6), "timebase": None, "has_audio": None,
                       "video_artifact": None,
                       "missing": {"timebase": NOT_RECORDED, "has_audio": NOT_RECORDED,
                                   "video_artifact": "output media not attached to the legacy run"}},
            "validation": {"method": "not_available_legacy", "ok": None, "decoded_frames": None,
                           "errors": ["output was not decoded or probed by alchemybench"]},
            "metrics": [],
            "artifacts": [],
            "quality_acceptance": "not_evaluated",
            "source": src | {"peak_vram_note": env.get("peak_vram_note")},
            "notes": ["LEGACY IMPORT: values copied from the published article; not re-measured by alchemybench."],
        }
        errs = schema_errors("run", record)
        if errs:
            raise RunError(f"legacy record invalid for {cfg['id']}: {errs}")
        final.mkdir(parents=True)
        write_json(final / "record.json", record)
        (final / "record.sha256").write_text(sha256_file(final / "record.json") + "\n", encoding="utf-8")
        written.append(final)
    return written
