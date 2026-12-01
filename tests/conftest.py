"""Test setup: every test run uses its own empty settings/data folder (never the
real config.json or data/) and talks to no console. Network calls that would
reach a PS4 are replaced with fakes inside the tests that need them."""
import os
import sys
import tempfile
from pathlib import Path

import pytest

HOME = tempfile.mkdtemp(prefix="pshd-test-")
os.environ["PSHD_HOME"] = HOME                     # must be set before app is imported
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import app as A          # noqa: E402
import features as F     # noqa: E402

BASE = f"http://127.0.0.1:{A.PORT}"


@pytest.fixture
def client():
    return A.app.test_client()


@pytest.fixture
def base():
    return BASE


@pytest.fixture(autouse=True)
def fresh_files():
    """Each test starts with default settings and empty lists."""
    for p in (A.CONFIG_PATH, F.DATA / "cheats.json", F.DATA / "payloads.json",
              F.DATA / "activity.json", F.DATA / "tools_custom.json"):
        try:
            p.unlink()
        except FileNotFoundError:
            pass
    for p in list(A.HOME_DIR.glob("config.json.bad-*")) + list(F.DATA.glob("*.bad-*")):
        p.unlink()
    F.FREEZER._thread = object()           # never start the real writer thread in tests
    with F.FREEZER.lock:
        F.FREEZER.items = []
        F.FREEZER.errors = {}
    yield
