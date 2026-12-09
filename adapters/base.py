"""Adapter contract: plan attempt in -> status, media, logs out (spec p.10)."""
from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol


@dataclass
class AttemptRequest:
    identity: dict
    config: dict
    case: dict
    profile: dict
    plan_dir: Path
    work_dir: Path          # temporary directory; the runner moves it into place atomically
    timeout_s: float
    timing_boundary: str


@dataclass
class AttemptResult:
    status: str                         # success | oom | timeout | invalid_output | failed
    failure_reason: str | None = None
    output_path: Path | None = None
    # Real adapters give time.perf_counter() at client submission; the runner
    # stops the clock after the output is retrieved AND verified (warm E2E boundary).
    clock_start: float | None = None
    # Fake adapter only: deterministic simulated elapsed time (labelled fake in the record).
    simulated_elapsed_s: float | None = None
    submitted_at: str | None = None
    stages: dict[str, float | None] = field(default_factory=dict)
    stage_missing: dict[str, str] = field(default_factory=dict)
    telemetry: dict | None = None
    environment: dict[str, Any] = field(default_factory=dict)
    provenance: dict[str, Any] = field(default_factory=dict)
    submitted_workflow: dict | None = None
    log: list[str] = field(default_factory=list)


class Adapter(Protocol):
    name: str
    version: str
    kind: str                     # "real" | "fake"
    timing_boundaries: tuple[str, ...]

    def validator(self) -> Any: ...

    def run(self, req: AttemptRequest) -> AttemptResult: ...
