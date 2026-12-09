"""Legacy H3 fixture: only the values published on website main efef8c8; INT8 stays disputed."""
import json

import pytest

from lab.aggregate import aggregate
from lab.audit import audit
from lab.cli import main
from lab.legacy import import_legacy

from .conftest import ROOT

H3 = ROOT / "fixtures" / "h3"


def test_committed_fixture_audits_clean():
    rep = audit(H3 / "result.json")
    assert rep["ok"], rep["errors"]
    assert main(["audit", str(H3 / "result.json")]) == 0


def test_publication_blocked_until_evidence_and_rights():
    rep = audit(H3 / "result.json", "experiment")
    assert not rep["ok"]
    text = " ".join(rep["publication_blockers"])
    for needle in ("no attached artifacts", "disputed", "rights not confirmed", "disclosures"):
        assert needle in text


def test_known_values_and_spec_rtf():
    r = json.loads((H3 / "result.json").read_text(encoding="utf-8"))
    c = r["configs"]
    assert c["flash-nvfp4"]["elapsed_s"]["median"]["value"] == 355.99
    assert c["tela-t8-fp4"]["elapsed_s"]["median"]["value"] == 306.38
    assert round(c["flash-nvfp4"]["rtf"]["median"]["value"], 2) == 5.96    # spec p.9
    assert round(c["tela-t8-fp4"]["rtf"]["median"]["value"], 2) == 5.13    # spec p.9
    assert c["flash-nvfp4"]["peak_vram_gib"]["max"]["value"] == 31.35
    int8 = c["flash-int8"]
    assert int8["elapsed_s"]["median"]["value"] is None
    assert {d["value"] for d in int8["disputed"][0]["candidates"]} == {380.06, 379.93}
    first = r["comparisons"][0]
    assert first["baseline"] == "flash-int8" and first["latency_reduction"]["median"]["value"] is None
    nv_tela = r["comparisons"][1]
    assert nv_tela["latency_reduction"]["median"]["value"] == pytest.approx((355.99 - 306.38) / 355.99, abs=1e-6)
    assert all(cc["profile_id"] == "legacy-h3-576x1024-24fps-1433f-v1" for cc in c.values())


def test_reimport_reproduces_committed_result(tmp_path):
    runs = tmp_path / "runs"
    import_legacy(H3 / "experiment.yaml", H3 / "reported_values.yaml", runs)
    stored = json.loads((H3 / "result.json").read_text(encoding="utf-8"))
    fresh = aggregate(runs / "h3-legacy", generated_at=stored["generated_at"])
    for key in ("configs", "comparisons", "coverage", "plan_sha256", "bundle_sha256"):
        assert fresh[key] == stored[key], key
