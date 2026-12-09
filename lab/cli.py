"""`lab` command line (spec p.10 development contract)."""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path


def _plan_validate(a) -> int:
    from .registry import load_plan
    plan, errors, warnings = load_plan(a.plan)
    for w in warnings:
        print(f"warning: {w}")
    for e in errors:
        print(f"error: {e}")
    if errors or plan is None:
        print(f"INVALID {a.plan} ({len(errors)} error(s))")
        return 1
    expected = list(plan.expected_attempts())
    print(f"OK {plan.experiment_id} plan_sha256={plan.sha256}")
    print(f"   class={plan.raw['comparison_class']} profile={plan.raw['profile_id']} configs={len(plan.raw['configs'])} "
          f"cases={len(plan.raw['cases'])} seeds={plan.raw['seeds']} expected_attempts={len(expected)}")
    return 0


def _run(a) -> int:
    from .runner import RunError, run_plan
    try:
        s = run_plan(Path(a.plan), a.adapter, Path(a.runs_root), timeout_s=a.timeout, comfyui_url=a.comfyui_url)
    except (RunError, ValueError, NotImplementedError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    print(json.dumps(s))
    return 0


def _evaluate(a) -> int:
    from evaluators.vbench import evaluate_experiment
    counts = evaluate_experiment(Path(a.runs_dir), a.suite)
    print(json.dumps(counts))
    if counts["scored"] == 0:
        print("note: no scores produced; every metric is null with a reason (see evaluators/vbench.lock.yaml)")
    return 0


def _aggregate(a) -> int:
    from .aggregate import write_result
    r = write_result(Path(a.runs_dir), Path(a.out))
    print(f"wrote {a.out} bundle_sha256={r['bundle_sha256']} attempts={r['coverage']['present_attempts']}/"
          f"{r['coverage']['expected_attempts']}")
    return 0


def _import_legacy(a) -> int:
    from .legacy import import_legacy
    from .runner import RunError
    try:
        written = import_legacy(Path(a.plan), Path(a.values), Path(a.runs_root))
    except RunError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    print(f"wrote {len(written)} legacy record(s)")
    return 0


def _audit(a) -> int:
    from .audit import audit
    rep = audit(Path(a.result), a.publication)
    if a.json:
        print(json.dumps(rep, indent=2, ensure_ascii=False))
    else:
        for c in rep["checks"]:
            print(f"check: {c}")
        for w in rep["warnings"]:
            print(f"warning: {w}")
        for e in rep["errors"]:
            print(f"error: {e}")
        for b in rep["publication_blockers"]:
            print(f"blocker: {b}")
        gate = f" publication={a.publication}" if a.publication else " (integrity only)"
        print(("PASS" if rep["ok"] else "FAIL") + gate)
    return 0 if rep["ok"] else 1


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="lab", description="OpenAlchemy Video Test Bench")
    sub = p.add_subparsers(dest="cmd", required=True)

    plan = sub.add_parser("plan", help="plan operations")
    plan_sub = plan.add_subparsers(dest="plan_cmd", required=True)
    v = plan_sub.add_parser("validate", help="validate a frozen experiment plan")
    v.add_argument("plan")
    v.set_defaults(fn=_plan_validate)

    r = sub.add_parser("run", help="execute a frozen plan (resumable)")
    r.add_argument("plan")
    r.add_argument("--adapter", required=True, choices=["comfyui", "fake", "openalchemy-api"])
    r.add_argument("--runs-root", default="runs")
    r.add_argument("--timeout", type=float, default=None, help="per-attempt timeout seconds")
    r.add_argument("--comfyui-url", default=None, help="default: $COMFYUI_URL")
    r.set_defaults(fn=_run)

    e = sub.add_parser("evaluate", help="run a pinned quality evaluator over an experiment")
    e.add_argument("runs_dir")
    e.add_argument("--suite", default="vbench-custom")
    e.set_defaults(fn=_evaluate)

    g = sub.add_parser("aggregate", help="aggregate run records into result.json")
    g.add_argument("runs_dir")
    g.add_argument("--out", required=True)
    g.set_defaults(fn=_aggregate)

    li = sub.add_parser("import-legacy", help="write legacy_import records from reported values")
    li.add_argument("plan")
    li.add_argument("values")
    li.add_argument("--runs-root", default="runs")
    li.set_defaults(fn=_import_legacy)

    au = sub.add_parser("audit", help="audit a result.json")
    au.add_argument("result")
    au.add_argument("--publication", choices=["experiment", "review", "benchmark", "research"], default=None)
    au.add_argument("--json", action="store_true")
    au.set_defaults(fn=_audit)

    a = p.parse_args(argv)
    return a.fn(a)


if __name__ == "__main__":
    sys.exit(main())
