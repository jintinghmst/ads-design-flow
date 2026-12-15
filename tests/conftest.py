import os
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))


def pytest_collection_modifyitems(config, items):
    if os.environ.get("HPEESOF_DIR"):
        return
    skip = pytest.mark.skip(reason="needs Keysight ADS (HPEESOF_DIR not set)")
    for item in items:
        if "ads" in item.keywords:
            item.add_marker(skip)
