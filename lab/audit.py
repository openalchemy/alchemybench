"""Audit (spec p.11): schema is only step one. Checks expected pairs/attempts, file
hashes, duplicate IDs, a single timing boundary, evaluator versions, missing
reasons, recomputed numbers and publication rights. Two layers:

  integrity    - always checked; any error fails the audit.
  publication  - checked with --publication LEVEL; any blocker fails the audit.
"""
from __future__ import annotations

import json
import math
from collections import Counter
from pathlib import Path

from .aggregate import aggregate
from .registry import attempt_id, load_plan, run_dir
from .runner import frozen_plan_path, iter_records, profile_fingerprint, record_hash_ok
from .util import schema_errors, sha256_file

LEVELS = ("experiment", "review", "benchmark", "research")
VOLATILE = {"generated_at", "runs_dir"}


class Report:
    def __init__(self):
        self.errors: list[str] = []
        self.warnings: list[str] = []
        self.blockers: list[str] = []
        self.checks: list[str] = []

    def to_dict(self, level: str | None) -> dict:
        ok = not self.errors and not (level and self.blockers)
        return {"ok": ok, "publication_level": level, "checks": self.checks, "errors": self.errors,
                "publication_blockers": self.blockers if level else [], "warnings": self.warnings}


def _diff(a, b, path="") -> list[str]:
    if isinstance(a, dict) and isinstance(b, dict):
        out = []
        for k in sorted(set(a) | set(b)):
            if path == "" and k in VOLATILE:
                continue
            if k not in a or k not in b:
                out.append(f"{path}/{k}: present on one side only")
            else:
                out += _diff(a[k], b[k], f"{path}/{k}")
        return out
    if isinstance(a, list) and isinstance(b, list):
        if len(a) != len(b):
            return [f"{path}: length {len(a)} != {len(b)}"]
        return [d for x, y in zip(a, b) for d in _diff(x, y, path)]
    if isinstance(a, float) or isinstance(b, float):
        if a is None or b is None or not math.isclose(a, b, rel_tol=1e-9, abs_tol=1e-9):
            return [f"{path}: stored {a} != recomputed {b}"]
        return []
    return [] if a == b else [f"{path}: stored {a!r} != recomputed {b!r}"]


def audit(result_path: Path, publication: str | None = None) -> dict:
    result_path = Path(result_path)
    rep = Report()
    result = json.loads(result_path.read_text(encoding="utf-8"))
    exp_dir = (result_path.parent / result["runs_dir"]).resolve()
    if not (exp_dir / "frozen" / "FROZEN.json").exists():
        rep.errors.append(f"frozen plan bundle not found at {exp_dir / 'frozen'}")
        return rep.to_dict(publication)
    plan_path = frozen_plan_path(exp_dir)
    plan, perrs, pwarn = load_plan(plan_path)
    rep.checks.append("frozen plan validates")
    rep.errors += [f"plan: {e}" for e in perrs]
    rep.warnings += [f"plan: {w}" for w in pwarn]
    if plan is None:
        return rep.to_dict(publication)
    rep.checks.append("frozen bundle file hashes and profile fingerprints")
    manifest = json.loads((exp_dir / "frozen" / "FROZEN.json").read_text(encoding="utf-8"))
    for rel, sha in manifest["files"].items():
        f = exp_dir / "frozen" / rel
        if not f.exists() or sha256_file(f) != sha:
            rep.errors.append(f"frozen file {rel} missing or changed after freezing")
    for pid, fp in manifest.get("profiles", {}).items():
        if pid not in plan.profiles:
            rep.errors.append(f"profile {pid} no longer in the registry")
        elif profile_fingerprint(plan.profiles[pid]) != fp:
            rep.errors.append(f"profile {pid} changed since the plan was frozen: results not comparable")
    if result.get("plan_sha256") != plan.sha256:
        rep.errors.append("result.json was aggregated from a different plan revision")

    records = list(iter_records(exp_dir))
    # 1. schema + identity/path agreement + record hash
    rep.checks.append("run records: schema, path identity, record hash, artifact hashes")
    for path, rec in records:
        rel = path.parent.relative_to(exp_dir.parent).as_posix()
        for e in schema_errors("run", rec):
            rep.errors.append(f"{rel}: schema: {e}")
        if "identity" not in rec:
            continue
        if run_dir(exp_dir.parent, rec["identity"]).resolve() != path.parent.resolve():
            rep.errors.append(f"{rel}: record identity does not match its path")
        if rec.get("attempt_id") != attempt_id(rec["identity"], plan.raw):
            rep.errors.append(f"{rel}: attempt_id does not match the frozen plan's comparison key")
        h = record_hash_ok(path)
        if h is False:
            rep.errors.append(f"{rel}: record.json changed after it was written (sha256 sidecar mismatch)")
        elif h is None:
            rep.warnings.append(f"{rel}: no record.sha256 sidecar")
        for art in rec.get("artifacts", []):
            f = path.parent / art["uri"]
            if not f.exists():
                rep.errors.append(f"{rel}: artifact {art['uri']} missing")
            elif sha256_file(f) != art["sha256"]:
                rep.errors.append(f"{rel}: artifact {art['uri']} sha256 mismatch")
        for m in rec.get("metrics", []):
            if m["value"] is None and not m.get("missing_reason"):
                rep.errors.append(f"{rel}: metric {m['name']} null without reason")

    # 2. duplicates
    rep.checks.append("duplicate attempt ids / identities")
    ids = Counter(r.get("attempt_id") for _, r in records)
    for aid, n in ids.items():
        if n > 1:
            rep.errors.append(f"duplicate attempt_id {aid} ({n} records)")
    keys = Counter(tuple(sorted(r["identity"].items())) for _, r in records if "identity" in r)
    for k, n in keys.items():
        if n > 1:
            rep.errors.append(f"duplicate identity {dict(k)} ({n} records)")

    # 3. expected attempts present
    rep.checks.append("every expected attempt in the frozen plan is present")
    have = {(r["identity"]["config_id"], r["identity"]["case_id"], r["identity"]["seed"], r["identity"]["repeat"])
            for _, r in records if "identity" in r}
    for e in plan.expected_attempts():
        if (e["config_id"], e["case_id"], e["seed"], e["repeat"]) not in have:
            rep.errors.append(f"unattempted: {e['config_id']}/{e['case_id']}/{e['seed']}/{e['repeat']}")
    extra = have - {(e["config_id"], e["case_id"], e["seed"], e["repeat"]) for e in plan.expected_attempts()}
    for x in sorted(extra, key=str):
        rep.errors.append(f"attempt not in the frozen plan: {'/'.join(map(str, x))}")

    # 4. one timing boundary, matching the plan
    rep.checks.append("single timing boundary")
    bounds = {r["environment"]["timing_boundary"] for _, r in records}
    if len(bounds) > 1:
        rep.errors.append(f"mixed timing boundaries {sorted(bounds)}: cannot be compared")
    if bounds and bounds != {plan.raw["timing_boundary"]}:
        rep.errors.append(f"records use {sorted(bounds)} but the plan declares {plan.raw['timing_boundary']}")
    warm = {r["environment"]["warm_state"] for _, r in records if not r["identity"]["repeat"].startswith("warmup")}
    if "cold" in warm and "warm" in warm:
        rep.errors.append("cold and warm measured attempts are mixed; they are never pooled")

    # 5. evaluator versions
    rep.checks.append("evaluator revisions consistent and pinned")
    pinned = {k: (v or {}).get("revision") for k, v in (plan.raw.get("evaluators") or {}).items()}
    seen: dict[str, set] = {}
    ev_dir = exp_dir / "_evaluations"
    ev_metrics = []
    if ev_dir.exists():
        for p in ev_dir.rglob("*.json"):
            ev = json.loads(p.read_text(encoding="utf-8"))
            ev_metrics += ev.get("metrics", [])
    for _, r in records:
        ev_metrics += r.get("metrics", [])
    for m in ev_metrics:
        seen.setdefault(m["evaluator"], set()).add(m.get("evaluator_revision"))
        if m["value"] is None and not m.get("missing_reason"):
            rep.errors.append(f"evaluation metric {m['name']} null without reason")
    for ev, revs in seen.items():
        if len(revs) > 1:
            rep.errors.append(f"evaluator {ev} has mixed revisions {sorted(map(str, revs))}")
        if ev in pinned and revs != {pinned[ev]}:
            rep.errors.append(f"evaluator {ev} revisions {sorted(map(str, revs))} != plan pin {pinned[ev]}")
        if None in revs and any(m["value"] is not None for m in ev_metrics if m["evaluator"] == ev):
            rep.errors.append(f"evaluator {ev} produced values without a pinned revision")

    # 6. recompute
    rep.checks.append("aggregate numbers recomputed from records")
    try:
        again = aggregate(exp_dir, generated_at=result.get("generated_at"))
        for d in _diff(result, again):
            rep.errors.append(f"recompute: {d}")
    except Exception as exc:
        rep.errors.append(f"recompute failed: {type(exc).__name__}: {exc}")

    if publication:
        _publication(rep, publication, plan, records, result)
    return rep.to_dict(publication)


def _publication(rep: Report, level: str, plan, records, result) -> None:
    if level not in LEVELS:
        rep.blockers.append(f"unknown publication level {level}")
        return
    raw = plan.raw
    rep.checks.append(f"publication gate: {level}")
    order = LEVELS.index
    target = raw["publication_target"]
    if target == "none":
        rep.blockers.append("plan publication_target is none")
    elif order(level) > order(target):
        rep.blockers.append(f"plan was frozen for {target}; cannot publish as {level}")
    kinds = {r["adapter"]["kind"] for _, r in records}
    if "fake" in kinds:
        rep.blockers.append("experiment contains FAKE adapter records (simulated data)")
    legacy_no_art = [r for _, r in records if r["record_origin"] == "legacy_import" and not r["artifacts"]]
    if legacy_no_art:
        rep.blockers.append(f"{len(legacy_no_art)} legacy record(s) have no attached artifacts (logs, media sha256): "
                            "numbers cannot be traced to result artifacts")
    for cid, cfg in result.get("configs", {}).items():
        if cfg.get("disputed"):
            rep.blockers.append(f"config {cid}: disputed elapsed value(s) must be resolved or shown as disputed, "
                                "not as a single number")
    for case_id, case in plan.cases.items():
        rights = case.get("rights", {})
        if rights.get("public_release") is not True:
            rep.blockers.append(f"case {case_id}: public release rights not confirmed")
        if not rights.get("license"):
            rep.blockers.append(f"case {case_id}: license not recorded")
        if rights.get("consent") in (None, False):
            rep.blockers.append(f"case {case_id}: consent not recorded")
    if not raw.get("disclosures"):
        rep.blockers.append("no disclosures (OpenAlchemy commercial interest, vendor hardware/sponsorship)")
    if level in ("review", "benchmark", "research"):
        if len(raw["cases"]) < 8 or len(raw["seeds"]) < 3:
            rep.blockers.append("sample policy not met (>= 8 cases x 3 seeds): downgrade to experiment")
        if not raw.get("editorial_owner"):
            rep.blockers.append("no editorial owner / independent reviewer recorded")
        q = [m for c in result.get("configs", {}).values() for m in c.get("quality", {}).values()]
        if not q or all(m.get("value") is None for m in q):
            rep.blockers.append("no quality evidence: a review needs evaluated quality or scoped exclusions")
    if level == "benchmark":
        rep.blockers.append("benchmark requires the full declared protocol with repeated compatible execution; "
                            "not verifiable by this audit version")
    if level == "research":
        rep.blockers.append("research requires baselines, ablations and independent validation; "
                            "not verifiable by this audit version")
