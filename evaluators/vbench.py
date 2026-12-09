"""VBench custom_input evaluator adapter — STUB, pinned and raw-only.

What it does today:
  * reads evaluators/vbench.lock.yaml and refuses to score unless the pin is complete;
  * checks whether a `vbench` CLI is importable/on PATH;
  * writes one evaluation file per (output sha256, evaluator identity) with every
    applicable metric as null + missing_reason.
What it deliberately does not do: invent, estimate or rescale any score. Running the
real CLI and parsing its raw JSON is left unimplemented until the pinned revision's
`--help` and output format have been inspected (spec p.6: "以鎖定版本的 --help 為準").

Evaluations live beside, not inside, the immutable attempts:
  runs/{experiment}/_evaluations/vbench-custom/{output_sha256}.{identity}.json
"""
from __future__ import annotations

import shutil
from pathlib import Path

from lab.util import REPO_ROOT, canonical_json, load_yaml, sha256_bytes, utcnow, write_json  # noqa: F401

LOCK = REPO_ROOT / "evaluators" / "vbench.lock.yaml"
SUITE = "vbench-custom"


class VBenchCustomEvaluator:
    name = SUITE

    def __init__(self, lock_path: Path = LOCK, which=shutil.which):
        self.lock = load_yaml(lock_path)
        self.which = which

    @property
    def revision(self) -> str | None:
        return self.lock.get("commit")

    def identity(self) -> str:
        pin = {k: self.lock.get(k) for k in ("commit", "package_version", "weights", "cli_help_sha256", "mode", "device")}
        return sha256_bytes(canonical_json(pin))[:16]

    def unavailable_reason(self) -> str | None:
        unpinned = [k for k in ("commit", "package_version", "cli_help_sha256") if not self.lock.get(k)]
        if not self.lock.get("weights"):
            unpinned.append("weights")
        if unpinned:
            return f"VBench evaluator not pinned ({', '.join(unpinned)} missing in evaluators/vbench.lock.yaml)"
        if not self.which("vbench"):
            return "VBench is not installed in this environment"
        return ("raw-result parsing for the pinned VBench revision is not implemented yet "
                "(inspect the pinned --help and output format first)")

    def evaluate(self, record: dict, video: Path | None, case: dict | None) -> dict:
        applicable = (case or {}).get("applicable_metrics") or list(self.lock["dimensions"])
        dims = [d for d in applicable if d in self.lock["dimensions"]]
        reason = self.unavailable_reason()
        if record["status"] != "success" or video is None:
            reason = f"no valid output to evaluate (attempt status {record['status']})"
        metrics = []
        for d in dims:
            metrics.append({"name": d, "value": None, "unit": None, "evaluator": SUITE,
                            "evaluator_revision": self.revision, "missing_reason": reason,
                            "direction": self.lock["dimensions"][d].get("direction"), "range": None})
        return {"suite": SUITE, "naming": self.lock["naming"], "evaluator_identity": self.identity(),
                "evaluator_revision": self.revision, "attempt_id": record["attempt_id"],
                "output_sha256": next((a["sha256"] for a in record["artifacts"] if a["kind"] == "video"), None),
                "evaluated_at": utcnow(), "coverage": {"applicable": len(dims), "scored": 0},
                "metrics": metrics, "raw_report_uri": None}


def evaluate_experiment(exp_dir: Path, suite: str = SUITE, evaluator: VBenchCustomEvaluator | None = None,
                        cases: dict | None = None) -> dict:
    from lab.registry import load_plan
    from lab.runner import frozen_plan_path, iter_records

    if suite != SUITE:
        raise ValueError(f"unknown suite {suite}; available: {SUITE}")
    exp_dir = Path(exp_dir)
    evaluator = evaluator or VBenchCustomEvaluator()
    plan, errors, _ = load_plan(frozen_plan_path(exp_dir))
    if plan is None:
        raise ValueError("frozen plan invalid: " + "; ".join(errors))
    cases = cases if cases is not None else plan.cases
    quality_repeat = str(plan.raw["repeats"]["quality_repeat"])
    out_dir = exp_dir / "_evaluations" / SUITE
    counts = {"evaluated": 0, "cached": 0, "scored": 0}
    for rec_path, rec in iter_records(exp_dir):
        if rec["identity"]["repeat"] != quality_repeat:
            continue  # quality uses the predesignated measured repeat only
        video_art = next((a for a in rec["artifacts"] if a["kind"] == "video"), None)
        key = (video_art["sha256"] if video_art else f"attempt-{rec['attempt_id']}")
        target = out_dir / f"{key}.{evaluator.identity()}.json"
        if target.exists():
            counts["cached"] += 1
            continue
        video = rec_path.parent / video_art["uri"] if video_art and rec["status"] == "success" else None
        result = evaluator.evaluate(rec, video, cases.get(rec["identity"]["case_id"]))
        counts["scored"] += result["coverage"]["scored"]
        write_json(target, result)
        counts["evaluated"] += 1
    return counts
