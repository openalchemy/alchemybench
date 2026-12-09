"""Integration (spec p.14): success/failure/timeout fake adapter, media decode, recompute, audit."""
import json

import pytest

from lab.aggregate import write_result
from lab.audit import audit
from lab.cli import main
from lab.runner import RunError, iter_records, run_plan

from .conftest import edit_plan

EXP = "smoke-fake-001"


@pytest.fixture
def ran(smoke_plan, tmp_path):
    runs = tmp_path / "runs"
    summary = run_plan(smoke_plan, "fake", runs, log=lambda *_: None)
    return smoke_plan, runs, summary


def test_all_outcomes_recorded(ran):
    _, runs, summary = ran
    assert summary == {"ran": 14, "skipped": 0,
                       "by_status": {"success": 11, "timeout": 1, "invalid_output": 1, "oom": 1}}
    recs = {(r["identity"]["config_id"], r["identity"]["case_id"], r["identity"]["repeat"]): r
            for _, r in iter_records(runs / EXP)}
    assert recs[("cfg-b", "SYN02", "2")]["status"] == "oom"
    assert recs[("cfg-b", "SYN01", "2")]["status"] == "timeout"
    bad = recs[("cfg-a", "SYN02", "1")]
    assert bad["status"] == "invalid_output" and "decoded" in bad["failure_reason"]
    assert bad["validation"]["ok"] is False and bad["quality_acceptance"] == "fail"
    ok = recs[("cfg-a", "SYN01", "0")]
    assert ok["output"]["frames"] == 120 and ok["validation"]["decoded_frames"] == 120
    assert ok["adapter"]["kind"] == "fake" and "FAKE" in ok["notes"][0]
    assert ok["telemetry"]["target_interval_ms"] == 200 and ok["telemetry"]["actual_interval_ms_median"] is not None
    assert all(len(a["sha256"]) == 64 for a in ok["artifacts"])
    assert (runs / EXP / "cfg-a" / "SYN01" / "42" / "0" / "record.json").exists()
    assert recs[("cfg-a", "SYN01", "warmup-0")]["environment"]["warm_state"] == "warmup"


def test_resume_is_idempotent_and_immutable(ran):
    plan, runs, _ = ran
    rec = runs / EXP / "cfg-a" / "SYN01" / "42" / "0" / "record.json"
    before = rec.read_bytes()
    again = run_plan(plan, "fake", runs, log=lambda *_: None)
    assert again == {"ran": 0, "skipped": 14, "by_status": {}}
    assert rec.read_bytes() == before


def test_resume_after_interrupt(smoke_plan, tmp_path):
    runs = tmp_path / "runs"
    run_plan(smoke_plan, "fake", runs, log=lambda *_: None)
    victim = runs / EXP / "cfg-b" / "SYN02" / "42" / "1"
    import shutil
    shutil.rmtree(victim)                                       # attempt never completed
    (victim.parent / ".1.tmp").mkdir()                          # stale partial dir from the crash
    s = run_plan(smoke_plan, "fake", runs, log=lambda *_: None)
    assert s["ran"] == 1 and s["skipped"] == 13
    assert (victim / "record.json").exists() and not (victim.parent / ".1.tmp").exists()


def test_changed_plan_refused(ran):
    plan, runs, _ = ran
    edit_plan(plan, lambda r: r["configs"][0]["adapter_options"]["fake"].update({"elapsed_s": 1.0}))
    with pytest.raises(RunError, match="new experiment_id"):
        run_plan(plan, "fake", runs, log=lambda *_: None)


def test_adapter_must_match_plan(smoke_plan, tmp_path):
    with pytest.raises(RunError, match="declares adapter"):
        run_plan(smoke_plan, "comfyui", tmp_path / "runs", log=lambda *_: None)


def test_aggregate_numbers(ran, tmp_path):
    _, runs, _ = ran
    r = write_result(runs / EXP, tmp_path / "result.json")
    a, b = r["configs"]["cfg-a"], r["configs"]["cfg-b"]
    # cfg-a: SYN01 r0..2 = 40, 40.5, 41; SYN02 r0 = 40, r2 = 41 (r1 invalid) -> median 40.5
    assert a["valid_n"] == 5 and a["failure_n"] == 1 and a["failures_by_status"] == {"invalid_output": 1}
    assert a["elapsed_s"]["median"]["value"] == 40.5
    assert a["elapsed_s"]["iqr"]["value"] == pytest.approx(1.0)
    assert a["rtf"]["median"]["value"] == pytest.approx(40.5 / 5.0)
    assert a["render_fps"]["median"]["value"] == pytest.approx(120 / 40.5, abs=1e-6)
    assert b["failures_by_status"] == {"oom": 1, "timeout": 1} and b["valid_n"] == 4
    assert a["par"]["value"] is None and a["par"]["not_evaluated_n"] == 2
    assert a["cum_gpu_only"]["value"] is None and "gpu_hour_price" in a["cum_gpu_only"]["missing_reason"]
    assert a["gpu_energy_wh"]["median"]["value"] > 0
    comp = r["comparisons"][0]
    assert comp["pairs_valid"] == 2
    syn01 = comp["pairs"][0]
    assert syn01["baseline_elapsed_s"] == 40.5 and syn01["candidate_elapsed_s"] == 32.25  # cfg-b r2 timed out
    assert syn01["latency_reduction"]["value"] == pytest.approx((40.5 - 32.25) / 40.5, abs=1e-6)
    assert any("FAKE" in c for c in r["caveats"])


def test_vbench_stub_never_scores(ran, tmp_path, capsys):
    _, runs, _ = ran
    assert main(["evaluate", str(runs / EXP)]) == 0
    counts = json.loads(capsys.readouterr().out.splitlines()[0])
    assert counts["evaluated"] == 4 and counts["scored"] == 0
    r = write_result(runs / EXP, tmp_path / "result.json")
    q = r["configs"]["cfg-a"]["quality"]
    assert set(q) == {"subject_consistency", "background_consistency", "motion_smoothness", "dynamic_degree",
                      "aesthetic_quality", "imaging_quality"}
    assert all(m["value"] is None and "not pinned" in m["missing_reason"] for m in q.values())
    assert main(["evaluate", str(runs / EXP)]) == 0  # cached by output hash + evaluator identity
    assert json.loads(capsys.readouterr().out.splitlines()[0])["cached"] == 4


def test_qa_sidecar_feeds_par_and_cum(ran, tmp_path):
    plan, runs, _ = ran
    recs = [r for _, r in iter_records(runs / EXP) if r["identity"]["repeat"] == "0"]
    qa = runs / EXP / "_qa"
    qa.mkdir()
    for r in recs:
        verdict = "pass" if r["identity"]["config_id"] == "cfg-a" else "fail"
        (qa / f"{r['attempt_id']}.json").write_text(json.dumps({"attempt_id": r["attempt_id"], "acceptance": verdict}))
    res = write_result(runs / EXP, tmp_path / "result.json")
    assert res["configs"]["cfg-a"]["par"]["value"] == 1.0
    assert res["configs"]["cfg-b"]["par"]["value"] == 0
    assert res["configs"]["cfg-b"]["cum_gpu_only"]["value"] is None   # no price declared


def test_audit_passes_integrity_and_blocks_fake_publication(ran, tmp_path):
    _, runs, _ = ran
    out = tmp_path / "result.json"
    write_result(runs / EXP, out)
    rep = audit(out)
    assert rep["ok"], rep["errors"]
    pub = audit(out, "experiment")
    assert not pub["ok"] and any("FAKE" in b for b in pub["publication_blockers"])
    assert main(["audit", str(out)]) == 0
    assert main(["audit", str(out), "--publication", "experiment"]) == 1


def test_audit_detects_tampering(ran, tmp_path):
    _, runs, _ = ran
    out = tmp_path / "result.json"
    write_result(runs / EXP, out)
    att = runs / EXP / "cfg-a" / "SYN01" / "42" / "1"
    (att / "output.fake.mp4").write_text("tampered", encoding="utf-8")
    result = json.loads(out.read_text())
    result["configs"]["cfg-b"]["elapsed_s"]["median"]["value"] = 1.0
    out.write_text(json.dumps(result))
    errs = audit(out)["errors"]
    assert any("sha256 mismatch" in e for e in errs)
    assert any("recompute" in e and "elapsed_s/median" in e for e in errs)


def test_audit_detects_missing_attempt_and_record_edit(ran, tmp_path):
    _, runs, _ = ran
    import shutil
    shutil.rmtree(runs / EXP / "cfg-b" / "SYN02" / "42" / "0")
    rec = runs / EXP / "cfg-a" / "SYN01" / "42" / "0" / "record.json"
    data = json.loads(rec.read_text())
    data["timing"]["elapsed_s"] = 1.0
    rec.write_text(json.dumps(data))
    out = tmp_path / "result.json"
    write_result(runs / EXP, out)
    errs = audit(out)["errors"]
    assert any("unattempted: cfg-b/SYN02/42/0" in e for e in errs)
    assert any("changed after it was written" in e for e in errs)


def test_audit_detects_mixed_timing_boundary(ran, tmp_path):
    _, runs, _ = ran
    import hashlib
    rec = runs / EXP / "cfg-b" / "SYN01" / "42" / "1" / "record.json"
    data = json.loads(rec.read_text())
    data["environment"]["timing_boundary"] = "worker_compute"
    rec.write_text(json.dumps(data))
    rec.with_name("record.sha256").write_text(hashlib.sha256(rec.read_bytes()).hexdigest())
    out = tmp_path / "result.json"
    write_result(runs / EXP, out)
    assert any("mixed timing boundaries" in e for e in audit(out)["errors"])
