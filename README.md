# alchemybench — OpenAlchemy Video Test Bench (v0.1.0, draft)

The test bench behind [OpenAlchemy Lab](https://openalchemy.io/en/lab). It covers backend stages
S0–S3 of the *OpenAlchemy Lab Implementation Spec v0.1* (2026-12-08): registry and frozen plans,
the ComfyUI and fake adapters with an idempotent runner, NVML and ffprobe telemetry, aggregation
and audit.

> **Status:** the protocol is a draft and has not been approved or calibrated. No GPU run,
> VBench evaluation or licensed case media went into this repository. Every number in it is either
> **simulated** (fake adapter, labelled `fake`) or **copied from a published source**
> (legacy H3 fixture, labelled `legacy_import`). Nothing here is a new measurement.

## Layout

| Folder | Contents |
| --- | --- |
| `specs/` | Versioned protocol (`protocol-0.1.0.yaml`): comparison key, classes, formulas, sampling minimums |
| `datasets/` | Golden dataset index (`pilot-0.1.0.yaml`, assets pending) |
| `profiles/` | Output profile registry (p.4) |
| `adapters/` | `comfyui` (local worker HTTP API), `fake` (CI only) |
| `evaluators/` | Pinned quality evaluators: VBench custom_input **stub** + `vbench.lock.yaml` |
| `telemetry/` | NVML sampler (target 200 ms, actual interval recorded), GPU Wh, ffprobe + full-decode validation |
| `schemas/` | JSON Schemas: run record (p.11), case manifest (p.5), profile, experiment plan; `MIGRATIONS.md` |
| `lab/` | CLI, registry, runner, aggregator, audit, legacy import |
| `runs/` | Immutable attempt artifacts `runs/{experiment}/{config}/{case}/{seed}/{repeat}/` (git-ignored) |
| `reports/` | Approved bundles and article drafts (none yet) |
| `fixtures/` | `smoke-fake/` (fake adapter plan) and `h3/` (legacy H3 experiment) |

## Install and test

```powershell
pip install -e ".[test]"        # editable install: the CLI reads schemas/ and profiles/ from this checkout
pytest -q                       # unit + fake-adapter + fake-ComfyUI-server tests; no GPU needed
```

Optional: `pip install -e ".[nvml]"` for real NVML sampling, plus `ffmpeg` and `ffprobe` on PATH for
real output validation. The test that decodes a real clip is skipped when ffmpeg is missing.

**Windows:** attempt paths are deep. Keep the checkout at a short path or turn on Windows long paths,
otherwise file operations fail beyond 260 characters.

## Commands (spec p.10)

```powershell
lab plan validate fixtures/smoke-fake/experiment.yaml
lab run fixtures/smoke-fake/experiment.yaml --adapter fake --runs-root runs
lab evaluate runs/smoke-fake-001 --suite vbench-custom
lab aggregate runs/smoke-fake-001 --out reports/smoke-fake-001.result.json
lab audit reports/smoke-fake-001.result.json                         # integrity: PASS
lab audit reports/smoke-fake-001.result.json --publication experiment  # FAIL: fake data is never publishable
```

Real ComfyUI run (not yet exercised against a real server):

```powershell
$env:COMFYUI_URL = "http://127.0.0.1:8188"
lab run path/to/experiment.yaml --adapter comfyui
```

Legacy fixture (committed, including `fixtures/h3/runs/` and `fixtures/h3/result.json`):

```powershell
lab plan validate fixtures/h3/experiment.yaml
lab audit fixtures/h3/result.json                          # integrity: PASS
lab audit fixtures/h3/result.json --publication experiment # FAIL, with the blockers listed below
```

## How it behaves

- **Frozen plans.** `lab run` refuses a plan that is unfrozen or invalid. On the first run it copies
  the plan, its case manifests and workflows into `runs/{experiment}/frozen/` together with their
  hashes and profile fingerprints. If any of them changes later, the run is refused: a changed plan
  needs a new `experiment_id`.
- **Plan checks.** Validation rejects credential-like fields and token values, manifests that break
  the schema, prompt or media hashes that don't match, seeds not frozen in the case manifest, a
  `controlled` comparison that changes more than one factor, legacy cases or profiles outside legacy
  experiments, and review or benchmark targets below 8 cases × 3 seeds.
- **Idempotent, resumable runs.** `attempt_id` hashes the comparison key (protocol, dataset, profile,
  class, evaluator revision, case, seed, config, repeat) and the config fingerprint. Each attempt is
  built in a hidden temporary directory and renamed into place only when complete. Completed attempts
  are skipped and never rewritten, and stale partial directories are discarded.
- **Every outcome is recorded.** `success`, `oom`, `timeout`, `invalid_output` (decode or profile
  mismatch) and `failed` each produce a record, and all of them stay in the denominators.
- **Hashes.** Every artifact (output, log, telemetry, validation, submitted workflow) carries a
  SHA-256 in the record. `record.json` has a `record.sha256` sidecar.
- **Aggregation (p.9).** Computes RTF, render FPS, latency reduction and speedup per paired
  (case, seed, profile), using the median over repeats. Reports median, IQR (n ≥ 3), range (n ≥ 2),
  valid n, failure n by status and unattempted n. p95 is reported only at n ≥ 100. Also computes PAR
  (failed generation counts as fail; null while any output lacks a QA verdict), GPU-only CUM (null
  for a zero denominator or when no price is declared), peak VRAM and GPU Wh. Quality is averaged
  over seeds within each case, then weighted equally across cases. Configs on different profiles are
  never compared. **Missing values are `null` with a `missing_reason`, never 0.**
- **Audit (p.11).** Checks the frozen bundle hashes, record schemas, that each record's identity
  matches its path and attempt_id, record and artifact hashes, duplicate IDs, that every expected
  attempt is present, a single timing boundary, no pooling of cold and warm runs, evaluator revisions
  and pins, null-without-reason, and recomputes every number. `--publication LEVEL` adds the gate:
  fake data, legacy values without artifacts, disputed values, rights, license, consent,
  disclosures, sample policy and quality evidence.

## Legacy H3 fixture (`fixtures/h3/`)

The numbers come from the published Lab article *HyperFlow Flash NVFP4 and Tela on one RTX 5090*,
as it stands on `openalchemy/website` main at commit `efef8c8` (`app/[locale]/lab/[slug]/page.tsx`,
`H3_BENCHMARK_RUNS`): six configurations, one 1,433-frame 576×1024 24 fps clip (59.71 s), seed 42,
one warm run each on one RTX 5090, plus the observed peak whole-GPU VRAM. They are recorded under
the exact profile `legacy-h3-576x1024-24fps-1433f-v1`, never as the 1440-frame / 60 s profile.

| Config | Reported time (s) | RTF (recomputed) | Peak VRAM (GiB) |
| --- | --- | --- | --- |
| Tela Turbo 8 / FP4 | 306.38 | 5.13 | 26.28 |
| Flash NVFP4 6 | 355.99 | 5.96 | 31.35 |
| Flash INT8 6 | **disputed: null** | null | 31.27 |
| Tela Base 15 / Auto | 445.84 | 7.47 | 24.55 |
| Tela Base 15 / V3 | 446.07 | 7.47 | 24.55 |
| Tela Turbo 8 / A8 | 475.91 | 7.97 | 26.28 |

**Flash INT8 is disputed.** The article reports 380.06 s, and its own "24.07 seconds" saving agrees
with that. The Implementation Spec p.9 gives about 379.93 s, marked as reconstructed. The record
keeps both candidates and sets the value to `null`, so every comparison against the INT8 baseline
(including the article's 6.3%) is null with that reason until a raw log settles it.

The publication audit blocks this fixture. No logs or media hashes are attached, the INT8 value is
disputed, the case rights, license and consent are not recorded, and the plan has no disclosures.
This is the honest state of the evidence and does not judge the article. A 15.08 s screening run
that the article mentions was not imported, because it used a different clip length.

## Still stubbed or not done

- **Real ComfyUI endpoint.** The adapter has only been tested against a local fake HTTP server that
  imitates `/prompt`, `/history`, `/view`, `/interrupt` and `/system_stats`. Output-node keys,
  history message timestamps and OOM strings must be checked against the team's ComfyUI version and
  workflows. No workflow files are included.
- **VBench install.** `evaluators/vbench.lock.yaml` is unpinned: there is no commit, package
  version, weight hashes or `--help` hash. `lab evaluate` writes every dimension as null with a
  reason and never produces a score. Running and parsing the real CLI is deliberately left
  unimplemented until the pinned revision has been inspected. I2V, Long and the 5-second windows,
  AVGen and SyncNet are not started.
- **Licensed case media.** `datasets/pilot-0.1.0.yaml` lists T01–T04, I01–I04 and A01–A04 (plus
  A03 and A04 long overlays) with no manifests. The team must supply media, prompts, SHA-256s and
  rights before any formal run. The smoke fixture's two cases are synthetic text prompts.
- **Not yet built:**
  - the OpenAlchemy API adapter (product E2E path);
  - cold-start runs;
  - human QA tooling (verdicts are read from `runs/{exp}/_qa/{attempt_id}.json` sidecars);
  - bootstrap intervals;
  - real power and NVML on CI;
  - publisher and site integration (S3 frontend);
  - a remote artifact store (R2).
- **Not pushed.** This is a local git repository only. No GitHub repository has been created.
