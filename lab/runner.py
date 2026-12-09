"""Runner: frozen plan -> one immutable record per attempt; resumable, idempotent.

Layout: runs/{experiment}/{config}/{case}/{seed}/{repeat}/
  record.json, record.sha256, output.*, telemetry.json, adapter.log, workflow.submitted.json
Each attempt is built in a temporary sibling directory and renamed into place only
when complete, so a crash never leaves a half-written attempt that looks finished.
An existing attempt directory is never rewritten.
"""
from __future__ import annotations

import json
import random
import shutil
import time
from pathlib import Path

from adapters import AttemptRequest, get_adapter
from telemetry.video import check_against_profile

from .registry import Plan, attempt_id, load_plan, run_dir
from .util import canonical_json, sha256_bytes, sha256_file, schema_errors, utcnow, write_json


class RunError(RuntimeError):
    pass


def ordered_attempts(plan: Plan) -> list[dict]:
    """Warmups first, then blocks of (case, seed, repeat) with configs shuffled per block (seeded)."""
    order = plan.raw["execution"].get("order") or {}
    rng = random.Random(order.get("random_seed", 0))
    attempts = list(plan.expected_attempts())
    warm = [a for a in attempts if a["repeat"].startswith("warmup")]
    measured = [a for a in attempts if not a["repeat"].startswith("warmup")]
    if order.get("strategy", "interleaved_blocks") == "interleaved_blocks":
        n = len(plan.raw["configs"])
        blocks = [measured[i:i + n] for i in range(0, len(measured), n)]
        for b in blocks:
            rng.shuffle(b)
        measured = [a for b in blocks for a in b]
    return warm + measured


def profile_fingerprint(profile: dict) -> str:
    return sha256_bytes(canonical_json(profile))


def freeze_manifest(plan: Plan) -> dict:
    base = plan.path.parent
    rels = [plan.path.name] + [c["manifest"] for c in plan.raw["cases"]] + \
        [c["workflow"] for c in plan.raw["configs"] if c.get("workflow")]
    files = {}
    for rel in rels:
        if Path(rel).is_absolute() or ".." in Path(rel).parts:
            raise RunError(f"{rel}: plan references must stay inside the plan's folder")
        files[Path(rel).as_posix()] = sha256_file(base / rel)
    used = sorted({plan.profile_for(c)["id"] for c in plan.raw["configs"]})
    return {"plan": plan.path.name, "plan_sha256": plan.sha256, "files": files,
            "profiles": {pid: profile_fingerprint(plan.profiles[pid]) for pid in used}}


def frozen_plan_path(exp_dir: Path) -> Path:
    exp_dir = Path(exp_dir)
    manifest = json.loads((exp_dir / "frozen" / "FROZEN.json").read_text(encoding="utf-8"))
    return exp_dir / "frozen" / manifest["plan"]


def freeze_plan_copy(plan: Plan, exp_dir: Path) -> None:
    """Copy the plan and every file it references into runs/{experiment}/frozen/ once."""
    exp_dir.mkdir(parents=True, exist_ok=True)
    frozen = exp_dir / "frozen"
    manifest = freeze_manifest(plan)
    if frozen.exists():
        existing = json.loads((frozen / "FROZEN.json").read_text(encoding="utf-8"))
        if existing != manifest:
            raise RunError(f"{frozen} differs from {plan.path} (plan, case manifests, workflows or profiles changed): "
                           "a changed plan needs an amendment and a new experiment_id; existing attempts are immutable")
        return
    tmp = exp_dir / ".frozen.tmp"
    if tmp.exists():
        shutil.rmtree(tmp)
    for rel in manifest["files"]:
        (tmp / rel).parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(plan.path.parent / rel, tmp / rel)
    write_json(tmp / "FROZEN.json", manifest)
    tmp.rename(frozen)


def _artifact(path: Path, base: Path, kind: str) -> dict:
    return {"kind": kind, "uri": path.relative_to(base).as_posix(), "sha256": sha256_file(path),
            "bytes": path.stat().st_size}


def build_record(plan: Plan, adapter, ident: dict, req: AttemptRequest, res, work: Path) -> dict:
    cfg, profile = req.config, req.profile
    validation = {"method": "not_run", "ok": None, "decoded_frames": None, "errors": []}
    output = None
    status, reason = res.status, res.failure_reason
    if status == "success":
        info = adapter.validator().validate(res.output_path)
        validation = info.to_validation()
        mismatches = check_against_profile(info, profile) if info.ok else []
        if not info.ok or mismatches:
            status = "invalid_output"
            reason = "; ".join(info.errors + mismatches) or "output failed validation"
            validation["ok"] = False
            validation["errors"] = info.errors + mismatches
        output = info.to_output(res.output_path.name)
    elif res.output_path is not None:
        output = {"video_artifact": res.output_path.name}

    stop = time.perf_counter()
    timing: dict = {"submitted_at": res.submitted_at, "completed_at": utcnow(), "stages": {}, "missing": {}}
    if res.simulated_elapsed_s is not None:
        timing["elapsed_s"] = round(res.simulated_elapsed_s, 6)
    elif res.clock_start is not None:
        timing["elapsed_s"] = round(stop - res.clock_start, 6)
    else:
        timing["elapsed_s"] = None
        timing["missing"]["elapsed_s"] = "adapter did not start a clock"
    for k, v in res.stages.items():
        timing["stages"][k] = v
    for k, why in res.stage_missing.items():
        timing["stages"].setdefault(k, None)
        timing["missing"][k] = why
    if not timing["missing"]:
        del timing["missing"]

    env = {"timing_boundary": req.timing_boundary,
           "warm_state": "warmup" if ident["repeat"].startswith("warmup") else "warm",
           "concurrency": 1, "gpu": None} | res.environment
    telemetry = res.telemetry or {"sampler": "none", "missing": {"all": "adapter returned no telemetry"}}

    # files -> artifacts
    if res.log:
        (work / "adapter.log").write_text("\n".join(res.log) + "\n", encoding="utf-8")
    write_json(work / "telemetry.json", telemetry)
    write_json(work / "validation.json", validation)
    if res.submitted_workflow is not None:
        write_json(work / "workflow.submitted.json", res.submitted_workflow)
    kinds = {"adapter.log": "log", "telemetry.json": "telemetry", "validation.json": "validation",
             "workflow.submitted.json": "workflow"}
    artifacts = []
    for p in sorted(work.iterdir()):
        if p.name in kinds:
            artifacts.append(_artifact(p, work, kinds[p.name]))
        elif res.output_path is not None and p.name == res.output_path.name:
            artifacts.append(_artifact(p, work, "video"))

    wf_sha = None
    if cfg.get("workflow"):
        wf_sha = sha256_file(plan.path.parent / cfg["workflow"])
    record = {
        "schema_version": "0.1.0",
        "attempt_id": attempt_id(ident, plan.raw),
        "record_origin": "runner",
        "identity": ident,
        "status": status,
        "failure_reason": reason if status != "success" else None,
        "adapter": {"name": adapter.name, "version": adapter.version, "kind": adapter.kind},
        "environment": env,
        "parameters": cfg.get("parameters", {}),
        "workflow_sha256": wf_sha,
        "provenance": {"plan_sha256": plan.sha256, "case_input_sha256s": req.case["input"].get("sha256s", {})}
                      | res.provenance,
        "timing": timing,
        "telemetry": telemetry,
        "output": output,
        "validation": validation,
        "metrics": [],
        "artifacts": artifacts,
        "quality_acceptance": "fail" if status != "success" else "not_evaluated",
    }
    if adapter.kind == "fake":
        record["notes"] = ["FAKE ADAPTER: simulated timings, telemetry and media. Not evidence of any real run."]
    return record


def run_plan(plan_path: Path, adapter_name: str, runs_root: Path, timeout_s: float | None = None,
             comfyui_url: str | None = None, adapter=None, log=print) -> dict:
    plan, errors, _warnings = load_plan(plan_path)
    if errors:
        raise RunError("plan invalid:\n  " + "\n  ".join(errors))
    if not plan.raw["frozen"]:
        raise RunError("plan is not frozen")
    declared = plan.raw["execution"]["adapter"]
    if declared != adapter_name:
        raise RunError(f"plan declares adapter {declared!r} but --adapter {adapter_name!r} was given")
    adapter = adapter or get_adapter(adapter_name, comfyui_url=comfyui_url)
    boundary = plan.raw["timing_boundary"]
    if boundary not in adapter.timing_boundaries:
        raise RunError(f"adapter {adapter.name} cannot measure timing boundary {boundary}")
    timeout_s = timeout_s or plan.raw["execution"].get("timeout_s", 3600)
    exp_dir = Path(runs_root) / plan.experiment_id
    freeze_plan_copy(plan, exp_dir)

    summary = {"ran": 0, "skipped": 0, "by_status": {}}
    for ident in ordered_attempts(plan):
        final = run_dir(runs_root, ident)
        aid = attempt_id(ident, plan.raw)
        if final.exists():
            rec_path = final / "record.json"
            if not rec_path.exists():
                raise RunError(f"{final} exists without record.json; inspect it manually (never overwritten)")
            existing = json.loads(rec_path.read_text(encoding="utf-8"))
            if existing.get("attempt_id") != aid:
                raise RunError(f"{final} holds attempt {existing.get('attempt_id')}, expected {aid}: "
                               "the plan changed; use a new experiment_id")
            summary["skipped"] += 1
            continue
        tmp = final.parent / f".{final.name}.tmp"
        if tmp.exists():
            shutil.rmtree(tmp)  # stale partial attempt from an interrupted run; it never became a record
        tmp.mkdir(parents=True)
        cfg = plan.config(ident["config_id"])
        req = AttemptRequest(identity=ident, config=cfg, case=plan.cases[ident["case_id"]],
                             profile=plan.profile_for(cfg), plan_dir=plan.path.parent, work_dir=tmp,
                             timeout_s=timeout_s, timing_boundary=boundary)
        res = adapter.run(req)
        record = build_record(plan, adapter, ident, req, res, tmp)
        errs = schema_errors("run", record)
        if errs:
            raise RunError(f"adapter produced an invalid record for {final}: {errs}")
        write_json(tmp / "record.json", record)
        (tmp / "record.sha256").write_text(sha256_file(tmp / "record.json") + "\n", encoding="utf-8")
        tmp.rename(final)
        summary["ran"] += 1
        summary["by_status"][record["status"]] = summary["by_status"].get(record["status"], 0) + 1
        log(f"{record['status']:<15} {final.relative_to(runs_root).as_posix()}")
    return summary


def iter_records(exp_dir: Path):
    """Yield (path, record) for every committed attempt under an experiment directory."""
    for rec in sorted(Path(exp_dir).rglob("record.json")):
        if any(part.startswith(".") and part.endswith(".tmp") for part in rec.parts):
            continue
        yield rec, json.loads(rec.read_text(encoding="utf-8"))


def record_hash_ok(rec_path: Path) -> bool | None:
    side = rec_path.with_name("record.sha256")
    if not side.exists():
        return None
    return side.read_text(encoding="utf-8").strip() == sha256_bytes(rec_path.read_bytes())
