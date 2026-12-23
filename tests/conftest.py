import shutil
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))


@pytest.fixture
def project(tmp_path):
    """A throwaway project folder with a copy of the real config.toml."""
    shutil.copy(ROOT / "config.toml", tmp_path / "config.toml")
    return tmp_path
