"""Aggregator: run records -> paired summaries + coverage + JSON (spec p.9-10)."""
from __future__ import annotations

import json
import os
import statistics
from collections import defaultdict
from pathlib import Path

from . import stats
from .registry import load_plan
from .runner import frozen_plan_path, iter_records
from .util import canonical_json, missing, present, sha256_bytes, sha256_file, utcnow

AGGREGATOR_REVISION = "0.1.0"


def _load_sidecars(exp_dir: Path, sub: str) -> list[dict]:
    d = exp_dir / sub
    return [json.loads(p.read_text(encoding="utf-8")) for p in sorted(d.rglob("*.json"))] if d.exists() else []


def bundle_hash(exp_dir: Path) -> str:
    items = sorted((p.relative_to(exp_dir).as_posix(), sha256_file(p)) for p, _ in iter_records(exp_dir))
    return sha256_bytes(canonical_json(items))


def _elapsed(rec: dict) -> float | None:
    return rec["timing"].get("elapsed_s") if rec["status"] == "success" else None


def aggregate(exp_dir: Path, generated_at: str | None = None) -> dict:
    exp_dir = Path(exp_dir)
    plan, errors, _ = load_plan(frozen_plan_path(exp_dir))
    if errors:
        raise ValueError("frozen plan invalid: " + "; ".join(errors))
    raw = plan.raw
    records = [r for _, r in iter_records(exp_dir)]
    by_key = {(r["identity"]["config_id"], r["identity"]["case_id"], r["identity"]["seed"], r["identity"]["repeat"]): r
              for r in records}
    expected = list(plan.expected_attempts())
    absent = [e for e in expected if (e["config_id"], e["case_id"], e["seed"], e["repeat"]) not in by_key]
    qrep = str(raw["repeats"]["quality_repeat"])

    # evaluations are cached by output sha256 + evaluator identity (attempt id when there is no output)
    evals = defaultdict(list)
    for ev in _load_sidecars(exp_dir, "_evaluations"):
        evals[ev.get("output_sha256") or ev["attempt_id"]].extend(ev["metrics"])
    qa = {q["attempt_id"]: q["acceptance"] for q in _load_sidecars(exp_dir, "_qa")}
    price = (raw.get("budget") or {}).get("gpu_hour_price")
    cost_reason = None if price is not None else "no GPU-hour price declared in plan budget (gpu_hour_price)"

    configs = {}
    for cfg in raw["configs"]:
        cid = cfg["id"]
        mine = [r for r in records if r["identity"]["config_id"] == cid]
        measured = [r for r in mine if not r["identity"]["repeat"].startswith("warmup")]
        valid = [r for r in measured if r["status"] == "success" and r["timing"].get("elapsed_s") is not None]
        fails = defaultdict(int)
        for r in measured:
            if r["status"] != "success":
                fails[r["status"]] += 1
        no_time = [r for r in measured if r["status"] == "success" and r["timing"].get("elapsed_s") is None]
        rtfs = [stats.rtf(r["timing"]["elapsed_s"], (r["output"] or {}).get("duration_s"))["value"] for r in valid]
        fpss = [stats.render_fps((r["output"] or {}).get("frames"), r["timing"]["elapsed_s"])["value"] for r in valid]
        # quality outputs: predesignated measured repeat
        q_expected = [e for e in expected if e["config_id"] == cid and e["repeat"] == qrep]
        q_recs = [by_key[k] for k in ((cid, e["case_id"], e["seed"], qrep) for e in q_expected) if k in by_key]
        acceptance = [("fail" if r["status"] != "success" else qa.get(r["attempt_id"], r["quality_acceptance"]))
                      for r in q_recs]
        accepted_min = sum(((r["output"] or {}).get("duration_s") or 0) / 60.0
                           for r, a in zip(q_recs, acceptance) if a == "pass")
        costs = [stats.gpu_only_cost(price, r["timing"].get("elapsed_s"),
                                     ((r["environment"].get("gpu") or {}).get("count") or 1)) for r in q_recs]
        entry = {
            "label": cfg.get("label", cid),
            "profile_id": plan.profile_for(cfg)["id"],
            "adapter_kinds": sorted({r["adapter"]["kind"] for r in mine}),
            "measured_attempts_n": len(measured),
            "expected_measured_n": sum(1 for e in expected if e["config_id"] == cid and not e["repeat"].startswith("warmup")),
            "valid_n": len(valid),
            "failure_n": sum(fails.values()),
            "failures_by_status": dict(sorted(fails.items())),
            "unattempted_n": sum(1 for e in absent if e["config_id"] == cid and not e["repeat"].startswith("warmup")),
            "success_without_timing_n": len(no_time),
            "elapsed_s": stats.summarize([r["timing"]["elapsed_s"] for r in valid],
                                         _empty_reason(measured, no_time)),
            "rtf": stats.summarize(rtfs, _empty_reason(measured, no_time)),
            "render_fps": stats.summarize(fpss, _empty_reason(measured, no_time)),
            "peak_vram_gib": stats.summarize([r["telemetry"].get("peak_vram_gib") for r in measured],
                                             "no telemetry peak VRAM observations"),
            "gpu_energy_wh": stats.summarize([r["telemetry"].get("gpu_energy_wh") for r in valid],
                                             "no GPU energy observations"),
            "par": stats.par(acceptance, len(q_expected) - len(q_recs)),
            "cum_gpu_only": stats.cum(costs, accepted_min, cost_reason) | {"accepted_minutes": round(accepted_min, 6),
                                                                           "currency": (raw.get("budget") or {}).get("currency")},
            "quality": _quality(q_recs, evals, raw),
        }
        disputed = [{"case_id": r["identity"]["case_id"], "seed": r["identity"]["seed"],
                     "repeat": r["identity"]["repeat"], "reason": r["timing"].get("missing", {}).get("elapsed_s"),
                     "candidates": r["timing"].get("disputed_values", [])}
                    for r in no_time if r["timing"].get("disputed_values")]
        if disputed:
            entry["disputed"] = disputed
        configs[cid] = entry

    comparisons = []
    pairs_def = raw.get("comparisons") or [{"baseline": raw["baseline_config"], "candidate": c["id"]}
                                           for c in raw["configs"] if c["id"] != raw["baseline_config"]]
    for comp in pairs_def:
        comparisons.append(_compare(plan, comp, records))

    rel_runs = exp_dir
    return {
        "result_schema_version": "0.1.0",
        "aggregator_revision": AGGREGATOR_REVISION,
        "generated_at": generated_at or utcnow(),
        "experiment_id": plan.experiment_id,
        "plan_sha256": plan.sha256,
        "bundle_sha256": bundle_hash(exp_dir),
        "runs_dir": str(rel_runs),
        "comparison_key": {"protocol_version": raw["protocol_version"], "dataset_revision": raw["dataset_revision"],
                           "comparison_class": raw["comparison_class"], "timing_boundary": raw["timing_boundary"],
                           "evaluators": {k: (v or {}).get("revision") for k, v in (raw.get("evaluators") or {}).items()}},
        "publication_target": raw["publication_target"],
        "coverage": {"expected_attempts": len(expected), "present_attempts": len(records),
                     "unattempted": [_ident_str(e) for e in absent]},
        "configs": configs,
        "comparisons": comparisons,
        "caveats": _caveats(raw, records),
    }


def _empty_reason(measured: list, no_time: list) -> str:
    if not measured:
        return "no measured attempts recorded"
    if no_time:
        reasons = sorted({r["timing"].get("missing", {}).get("elapsed_s", "elapsed missing") for r in no_time})
        return "no valid timed attempts; " + "; ".join(reasons)
    return "no successful attempts (all failed)"


def _ident_str(i: dict) -> str:
    return f"{i['config_id']}/{i['case_id']}/{i['seed']}/{i['repeat']}"


def _quality(q_recs: list[dict], evals: dict, raw: dict) -> dict:
    """Seed-averaged per-case means, then equal-weight mean across cases (spec p.9)."""
    per_metric: dict[str, dict[str, list]] = defaultdict(lambda: defaultdict(list))
    reasons: dict[str, set] = defaultdict(set)
    for r in q_recs:
        video = next((a["sha256"] for a in r["artifacts"] if a["kind"] == "video"), None)
        for m in evals.get(video or r["attempt_id"], []) + r.get("metrics", []):
            if m["value"] is None:
                reasons[m["name"]].add(m["missing_reason"])
            else:
                per_metric[m["name"]][r["identity"]["case_id"]].append(m["value"])
    out = {}
    for name in sorted(set(per_metric) | set(reasons)):
        case_means = [statistics.fmean(v) for v in per_metric[name].values() if v]
        if case_means:
            out[name] = present(round(statistics.fmean(case_means), 6)) | {"n_cases": len(case_means), "raw_only": True}
        else:
            out[name] = missing("; ".join(sorted(reasons[name])) or "not evaluated") | {"n_cases": 0}
    if not out:
        out["_all"] = missing("no evaluation results recorded for the quality repeat")
    return out


def _compare(plan, comp: dict, records: list[dict]) -> dict:
    b, c = comp["baseline"], comp["candidate"]
    pb, pc = plan.profile_for(plan.config(b))["id"], plan.profile_for(plan.config(c))["id"]
    out = {"baseline": b, "candidate": c, "note": comp.get("note")}
    if pb != pc:
        return out | {"pairs": [], "latency_reduction": missing(f"incompatible profiles {pb} vs {pc}: not rankable"),
                      "speedup": missing(f"incompatible profiles {pb} vs {pc}: not rankable")}

    def per_pair(cfg):
        d = defaultdict(list)
        notes = defaultdict(set)
        for r in records:
            i = r["identity"]
            if i["config_id"] != cfg or i["repeat"].startswith("warmup"):
                continue
            e = _elapsed(r)
            if e is None:
                notes[(i["case_id"], i["seed"])].add(
                    r["timing"].get("missing", {}).get("elapsed_s") if r["status"] == "success"
                    else f"attempt {r['status']}")
            else:
                d[(i["case_id"], i["seed"])].append(e)
        return d, notes

    bd, bn = per_pair(b)
    cd, cn = per_pair(c)
    keys = sorted({(case["id"], s) for case in plan.raw["cases"] for s in plan.raw["seeds"]})
    pairs, lr, sp = [], [], []
    for case_id, seed in keys:
        bv = statistics.median(bd[(case_id, seed)]) if bd.get((case_id, seed)) else None
        cv = statistics.median(cd[(case_id, seed)]) if cd.get((case_id, seed)) else None
        row = {"case_id": case_id, "seed": seed, "profile_id": pb,
               "baseline_elapsed_s": bv, "candidate_elapsed_s": cv,
               "latency_reduction": stats.latency_reduction(bv, cv), "speedup": stats.speedup(bv, cv)}
        why = []
        if bv is None:
            why.append(f"baseline: {'; '.join(sorted(x for x in bn.get((case_id, seed), set()) if x)) or 'no attempt'}")
        if cv is None:
            why.append(f"candidate: {'; '.join(sorted(x for x in cn.get((case_id, seed), set()) if x)) or 'no attempt'}")
        if why:
            reason = " | ".join(why)
            row["latency_reduction"] = missing(reason)
            row["speedup"] = missing(reason)
        pairs.append(row)
        lr.append(row["latency_reduction"]["value"])
        sp.append(row["speedup"]["value"])
    valid = sum(1 for v in lr if v is not None)
    empty = "no valid pairs" + (f": {pairs[0]['latency_reduction']['missing_reason']}" if pairs and valid == 0 else "")
    return out | {"pair_key": ["case_id", "seed", "profile_id"], "pairs_expected": len(keys), "pairs_valid": valid,
                  "pairs": pairs, "latency_reduction": stats.summarize(lr, empty), "speedup": stats.summarize(sp, empty)}


def _caveats(raw: dict, records: list[dict]) -> list[str]:
    out = []
    kinds = {r["adapter"]["kind"] for r in records}
    if "fake" in kinds:
        out.append("Contains FAKE adapter records: simulated numbers, not evidence. Never publishable.")
    if "legacy" in kinds:
        out.append("Contains legacy-imported values reported before this bench existed; no attempt artifacts attached.")
    if raw["comparison_class"] in ("optimized", "native"):
        out.append(f"{raw['comparison_class']} comparison: differences cannot be attributed to a single factor.")
    n_cases, n_seeds = len(raw["cases"]), len(raw["seeds"])
    if n_cases < 8 or n_seeds < 3:
        out.append(f"Limited sample ({n_cases} case(s) x {n_seeds} seed(s)): experiment at most, not a review.")
    if raw["repeats"]["measured"] < 3:
        out.append(f"{raw['repeats']['measured']} measured repeat(s) per case/seed: no run-to-run variance estimate.")
    return out


def write_result(exp_dir: Path, out: Path) -> dict:
    result = aggregate(exp_dir)
    out = Path(out)
    result["runs_dir"] = os.path.relpath(Path(exp_dir).resolve(), out.resolve().parent).replace("\\", "/")
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(result, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return result
