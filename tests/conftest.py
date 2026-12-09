import shutil
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parent.parent
SMOKE = ROOT / "fixtures" / "smoke-fake"


@pytest.fixture
def smoke_plan(tmp_path) -> Path:
    """A private copy of the smoke-fake fixture plan and its case manifests."""
    dst = tmp_path / "plan"
    shutil.copytree(SMOKE, dst)
    return dst / "experiment.yaml"


def edit_plan(path: Path, fn) -> Path:
    raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    fn(raw)
    path.write_text(yaml.safe_dump(raw, sort_keys=False, allow_unicode=True), encoding="utf-8")
    return path
