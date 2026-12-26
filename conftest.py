import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent))

from tests.fake_virtax import FakeCluster  # noqa: E402


@pytest.fixture()
def cluster() -> FakeCluster:
    return FakeCluster()
