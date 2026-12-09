"""Registry: case manifests + profiles + experiment plan -> validated frozen plan (spec p.10)."""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterator

from .util import PROFILES, canonical_json, load_yaml, schema_errors, sha256_bytes, sha256_file

SECRET_KEY = re.compile(r"(token|api[_-]?key|secret|password|passwd|authorization|bearer|cookie|credential)", re.I)
SECRET_VALUE = re.compile(r"^(Bearer\s+\S+|sk-[A-Za-z0-9]{16,}|hf_[A-Za-z0-9]{20,}|ghp_[A-Za-z0-9]{20,})$")


def load_profiles(directory: Path = PROFILES) -> dict[str, dict]:
    profiles: dict[str, dict] = {}
    for p in sorted(directory.glob("*.yaml")):
        prof = load_yaml(p)
        profiles[prof["id"]] = prof
    return profiles


def profile_errors(prof: dict, filename: str | None = None) -> list[str]:
    errs = [f"profile {prof.get('id')}: {e}" for e in schema_errors("profile", prof)]
    if errs:
        return errs
    pid = prof["id"]
    if filename and Path(filename).stem != pid:
        errs.append(f"profile {pid}: file name {filename} does not match id")
    expected = prof["frames"] / prof["fps"]
    if abs(expected - prof["duration_s"]) > 1e-3:
        errs.append(f"profile {pid}: duration_s {prof['duration_s']} != frames/fps {expected:.6f}")
    for dim in ("width", "height"):
        if prof[dim] is None and dim not in (prof.get("missing") or {}):
            errs.append(f"profile {pid}: {dim} is null without a missing reason")
    if prof["kind"] == "delivery" and (prof["width"] is None or prof["height"] is None):
        errs.append(f"profile {pid}: delivery profiles need exact dimensions")
    return errs


@dataclass
class Plan:
    path: Path
    raw: dict
    sha256: str
    profiles: dict[str, dict]
    cases: dict[str, dict] = field(default_factory=dict)

    @property
    def experiment_id(self) -> str:
        return self.raw["experiment_id"]

    def config(self, config_id: str) -> dict:
        for c in self.raw["configs"]:
            if c["id"] == config_id:
                return c
        raise KeyError(config_id)

    def profile_for(self, config: dict) -> dict:
        return self.profiles[config.get("profile_id") or self.raw["profile_id"]]

    def repeat_ids(self) -> list[str]:
        r = self.raw["repeats"]
        return [str(i) for i in range(r["measured"])]

    def expected_attempts(self) -> Iterator[dict]:
        """Every attempt the frozen plan promises, warmups included (stable order)."""
        r = self.raw["repeats"]
        case_ids = [c["id"] for c in self.raw["cases"]]
        for cfg in self.raw["configs"]:
            for w in range(r["warmup"]):
                yield self.identity(cfg, case_ids[0], self.raw["seeds"][0], f"warmup-{w}")
        for case_id in case_ids:
            for seed in self.raw["seeds"]:
                for rep in self.repeat_ids():
                    for cfg in self.raw["configs"]:
                        yield self.identity(cfg, case_id, seed, rep)

    def identity(self, cfg: dict, case_id: str, seed: int, repeat: str) -> dict:
        return {
            "experiment_id": self.experiment_id,
            "config_id": cfg["id"],
            "case_id": case_id,
            "profile_id": self.profile_for(cfg)["id"],
            "dataset_revision": self.raw["dataset_revision"],
            "protocol_version": self.raw["protocol_version"],
            "comparison_class": self.raw["comparison_class"],
            "seed": int(seed),
            "repeat": str(repeat),
        }


def evaluator_revision(plan_raw: dict) -> str:
    revs = sorted(f"{k}@{(v or {}).get('revision')}" for k, v in (plan_raw.get("evaluators") or {}).items())
    return ";".join(revs) or "none"


def attempt_id(identity: dict, plan_raw: dict) -> str:
    """Idempotent ID: identical comparison key -> identical ID (spec p.4 comparison key)."""
    key = dict(identity)
    key["evaluator_revision"] = evaluator_revision(plan_raw)
    cfg = next(c for c in plan_raw["configs"] if c["id"] == identity["config_id"])
    key["config_fingerprint"] = sha256_bytes(canonical_json(cfg))
    return sha256_bytes(canonical_json(key))[:24]


def run_dir(runs_root: Path, identity: dict) -> Path:
    i = identity
    return Path(runs_root) / i["experiment_id"] / i["config_id"] / i["case_id"] / str(i["seed"]) / i["repeat"]


def _scan_secrets(obj: Any, path: str = "") -> list[str]:
    found = []
    if isinstance(obj, dict):
        for k, v in obj.items():
            here = f"{path}.{k}" if path else str(k)
            if SECRET_KEY.search(str(k)) and v not in (None, "", False):
                found.append(f"{here}: credential-like field must not be stored in a plan (use an environment variable)")
            found += _scan_secrets(v, here)
    elif isinstance(obj, list):
        for i, v in enumerate(obj):
            found += _scan_secrets(v, f"{path}[{i}]")
    elif isinstance(obj, str) and SECRET_VALUE.match(obj.strip()):
        found.append(f"{path}: value looks like a secret token")
    return found


def load_plan(path: str | Path, profiles: dict[str, dict] | None = None) -> tuple[Plan | None, list[str], list[str]]:
    """Load and validate a plan. Returns (plan, errors, warnings)."""
    path = Path(path)
    errors: list[str] = []
    warnings: list[str] = []
    raw = load_yaml(path)
    if not isinstance(raw, dict):
        return None, [f"{path}: not a YAML mapping"], []
    errors += [f"plan: {e}" for e in schema_errors("experiment", raw)]
    errors += [f"plan: {e}" for e in _scan_secrets(raw)]
    if errors:
        return None, errors, warnings

    profiles = profiles if profiles is not None else load_profiles()
    for pid, prof in profiles.items():
        errors += profile_errors(prof)
    plan = Plan(path=path, raw=raw, sha256=sha256_file(path), profiles=profiles)
    base = path.parent

    if not raw["frozen"]:
        warnings.append("plan is not frozen; `lab run` refuses unfrozen plans")
    origin = raw.get("record_origin", "runner")

    # configs
    ids = [c["id"] for c in raw["configs"]]
    if len(ids) != len(set(ids)):
        errors.append("duplicate config ids")
    if raw["baseline_config"] not in ids:
        errors.append(f"baseline_config {raw['baseline_config']} is not a config id")
    for comp in raw.get("comparisons") or []:
        for side in ("baseline", "candidate"):
            if comp[side] not in ids:
                errors.append(f"comparison refers to unknown config {comp[side]}")
    if raw["profile_id"] not in profiles:
        errors.append(f"unknown profile_id {raw['profile_id']}")
    for cfg in raw["configs"]:
        pid = cfg.get("profile_id") or raw["profile_id"]
        if pid not in profiles:
            errors.append(f"config {cfg['id']}: unknown profile {pid}")
            continue
        if cfg.get("profile_id") and cfg["profile_id"] != raw["profile_id"] and raw["comparison_class"] != "native":
            errors.append(f"config {cfg['id']}: per-config profile only allowed in a native comparison")
        if profiles[pid]["status"] == "example":
            warnings.append(f"config {cfg['id']}: profile {pid} is an EXAMPLE profile")
        if profiles[pid]["kind"] == "legacy" and origin != "legacy_import":
            errors.append(f"config {cfg['id']}: legacy profile {pid} is only for legacy_import experiments")
        wf = cfg.get("workflow")
        if wf:
            wf_path = (base / wf)
            if not wf_path.exists():
                errors.append(f"config {cfg['id']}: workflow file {wf} not found")
            else:
                actual = sha256_file(wf_path)
                if cfg.get("workflow_sha256") and cfg["workflow_sha256"] != actual:
                    errors.append(f"config {cfg['id']}: workflow_sha256 does not match {wf}")
        elif raw["execution"]["adapter"] == "comfyui":
            errors.append(f"config {cfg['id']}: comfyui adapter needs a workflow file")

    if raw["comparison_class"] == "controlled":
        keys = set().union(*(c["parameters"].keys() for c in raw["configs"]))
        differing = sorted(k for k in keys if len({repr(c["parameters"].get(k)) for c in raw["configs"]}) > 1)
        wfs = {c.get("workflow_sha256") for c in raw["configs"]}
        if len(wfs) > 1 and "workflow" not in differing:
            differing.append("workflow")
        if len(differing) != 1:
            errors.append(f"controlled comparison must change exactly one declared factor; differing: {differing or 'none'}")

    # cases
    for entry in raw["cases"]:
        mpath = base / entry["manifest"]
        if not mpath.exists():
            errors.append(f"case {entry['id']}: manifest {entry['manifest']} not found")
            continue
        case = load_yaml(mpath)
        errors += [f"case {entry['id']}: {e}" for e in schema_errors("case", case)]
        if case.get("id") != entry["id"]:
            errors.append(f"case {entry['id']}: manifest id is {case.get('id')}")
        plan.cases[entry["id"]] = case
        if case.get("status") == "placeholder":
            errors.append(f"case {entry['id']}: placeholder manifest cannot be executed")
        if case.get("status") == "legacy" and origin != "legacy_import":
            errors.append(f"case {entry['id']}: legacy case only allowed in legacy_import experiments")
        for cfg in raw["configs"]:
            pid = cfg.get("profile_id") or raw["profile_id"]
            if pid not in case.get("profile_ids", []):
                errors.append(f"case {entry['id']}: profile {pid} not in case profile_ids")
        not_listed = sorted(set(raw["seeds"]) - set(case.get("seeds", [])))
        if not_listed:
            errors.append(f"case {entry['id']}: seeds {not_listed} not frozen in the case manifest")
        inp = case.get("input", {})
        shas = inp.get("sha256s", {})
        for name, sha in shas.items():
            if sha is None and name not in (inp.get("missing") or {}):
                errors.append(f"case {entry['id']}: sha256 of {name} is null without a missing reason")
        if inp.get("prompt") is not None and shas.get("prompt"):
            if sha256_bytes(inp["prompt"].encode("utf-8")) != shas["prompt"]:
                errors.append(f"case {entry['id']}: prompt sha256 mismatch")
        for kind in ("image", "audio"):
            uri = inp.get(f"{kind}_uri")
            if uri and not re.match(r"^[a-z]+://", uri):
                fp = mpath.parent / uri
                if fp.exists() and shas.get(kind) and sha256_file(fp) != shas[kind]:
                    errors.append(f"case {entry['id']}: {kind} sha256 mismatch")
        if raw["publication_target"] != "none" and case.get("rights", {}).get("public_release") is not True:
            warnings.append(f"case {entry['id']}: public release rights not confirmed; audit will block publication")

    # sample policy (skill step 2 / spec p.5)
    if raw["publication_target"] in ("review", "benchmark"):
        if len(raw["cases"]) < 8 or len(raw["seeds"]) < 3:
            errors.append("review/benchmark target needs >= 8 distinct cases x 3 seeds per track/profile; "
                          "downgrade publication_target to experiment")
    if raw["repeats"]["quality_repeat"] >= raw["repeats"]["measured"]:
        errors.append("repeats.quality_repeat must be one of the measured repeats")
    if raw["execution"]["adapter"] == "fake" and raw["publication_target"] != "none":
        warnings.append("fake adapter output can never be published; set publication_target: none")
    return plan, errors, warnings
