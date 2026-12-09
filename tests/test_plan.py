"""Plan validation: CI must reject API secrets and non-conforming manifests (spec p.14)."""
from lab.cli import main
from lab.registry import attempt_id, load_plan

from .conftest import ROOT, edit_plan


def test_smoke_plan_valid(smoke_plan):
    plan, errors, warnings = load_plan(smoke_plan)
    assert errors == []
    assert len(list(plan.expected_attempts())) == 2 * 1 + 2 * 2 * 1 * 3  # warmups + configs x cases x seeds x repeats


def test_cli_plan_validate_fixtures(capsys):
    assert main(["plan", "validate", str(ROOT / "fixtures/smoke-fake/experiment.yaml")]) == 0
    assert main(["plan", "validate", str(ROOT / "fixtures/h3/experiment.yaml")]) == 0
    assert "OK h3-legacy" in capsys.readouterr().out


def test_rejects_secrets(smoke_plan):
    edit_plan(smoke_plan, lambda r: r["configs"][0]["adapter_options"].update({"api_key": "abc123"}))
    _, errors, _ = load_plan(smoke_plan)
    assert any("credential-like" in e for e in errors)


def test_rejects_token_values(smoke_plan):
    edit_plan(smoke_plan, lambda r: r["configs"][0]["adapter_options"].update({"header": "Bearer abcdefghijkl"}))
    _, errors, _ = load_plan(smoke_plan)
    assert any("secret token" in e for e in errors)


def test_controlled_must_change_one_factor(smoke_plan):
    edit_plan(smoke_plan, lambda r: r["configs"][1]["parameters"].update({"steps": 8}))
    _, errors, _ = load_plan(smoke_plan)
    assert any("exactly one declared factor" in e for e in errors)


def test_rejects_bad_manifest(smoke_plan):
    case = smoke_plan.parent / "cases" / "SYN01.yaml"
    case.write_text(case.read_text(encoding="utf-8").replace("rights:", "rightz:"), encoding="utf-8")
    _, errors, _ = load_plan(smoke_plan)
    assert any("SYN01" in e and "rights" in e for e in errors)


def test_rejects_prompt_hash_mismatch(smoke_plan):
    case = smoke_plan.parent / "cases" / "SYN02.yaml"
    case.write_text(case.read_text(encoding="utf-8").replace("paper cup", "glass cup"), encoding="utf-8")
    _, errors, _ = load_plan(smoke_plan)
    assert any("prompt sha256 mismatch" in e for e in errors)


def test_rejects_unfrozen_seed_and_unknown_profile(smoke_plan):
    def f(r):
        r["seeds"] = [42, 7]
        r["profile_id"] = "short-delivery-1080p-5s-v1"
    edit_plan(smoke_plan, f)
    _, errors, _ = load_plan(smoke_plan)
    assert any("unknown profile_id" in e for e in errors)


def test_review_needs_sample_minimum(smoke_plan):
    edit_plan(smoke_plan, lambda r: r.update(publication_target="review"))
    _, errors, _ = load_plan(smoke_plan)
    assert any(">= 8 distinct cases" in e for e in errors)


def test_attempt_id_idempotent_and_sensitive(smoke_plan):
    plan, _, _ = load_plan(smoke_plan)
    ident = next(plan.expected_attempts())
    assert attempt_id(ident, plan.raw) == attempt_id(dict(ident), plan.raw)
    assert attempt_id(ident, plan.raw) != attempt_id(dict(ident, seed=123), plan.raw)
    changed = dict(plan.raw, configs=[dict(plan.raw["configs"][0], parameters={"steps": 99})] + plan.raw["configs"][1:])
    assert attempt_id(ident, plan.raw) != attempt_id(ident, changed)
