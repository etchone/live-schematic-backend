"""The pinned CoralNPU checkout the graph tests read real RTL from.

The checkout is a test input, not a build dependency: nothing in CMakeLists or
the production targets names it. A test that needs it asks here; the first one
to ask fetches it silently into build/fixtures/coralnpu at the pinned revision
and every later one reuses it. A machine without network access skips those
tests with a reason instead of failing a build that has nothing to do with
them.

The proxy is the caller's: git reads the usual http_proxy/https_proxy and
ALL_PROXY variables, so a host behind one exports it as it does for any clone.
"""
from __future__ import annotations

import os
from pathlib import Path
import shutil
import subprocess

REVISION = "a53eaab1f191544d3a7e5052b0aeb4722d29aaee"
URL = "https://github.com/google-coral/coralnpu.git"
# tests/ -> backend/
ROOT = Path(__file__).resolve().parent.parent
CHECKOUT = ROOT / "build" / "fixtures" / "coralnpu"
TIMEOUT_SECONDS = 600


class Unavailable(Exception):
    """The checkout is missing and could not be fetched; skip the test."""


def _revision(path: Path) -> str | None:
    try:
        return subprocess.run(
            ["git", "-C", str(path), "rev-parse", "HEAD"],
            capture_output=True, text=True, encoding="utf-8", check=True,
            timeout=30).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return None


def _fetch(destination: Path) -> None:
    if shutil.which("git") is None:
        raise Unavailable("git is not installed, so CoralNPU cannot be fetched")
    destination.parent.mkdir(parents=True, exist_ok=True)
    # blob:none + depth 1 + an explicit revision fetches this commit only: a
    # few seconds and about 30 MB, against the full history.
    partial = destination.with_name(destination.name + ".partial")
    shutil.rmtree(partial, ignore_errors=True)
    try:
        subprocess.run(
            ["git", "clone", "--quiet", "--filter=blob:none", "--depth", "1",
             "--revision", REVISION, URL, str(partial)],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=TIMEOUT_SECONDS, check=True)
    except subprocess.TimeoutExpired:
        shutil.rmtree(partial, ignore_errors=True)
        raise Unavailable(f"fetching CoralNPU {REVISION} exceeded {TIMEOUT_SECONDS} s")
    except subprocess.CalledProcessError as error:
        shutil.rmtree(partial, ignore_errors=True)
        detail = (error.stderr or error.stdout or "").strip().splitlines()
        reason = detail[-1] if detail else f"git clone exited {error.returncode}"
        proxy = " Is http_proxy/https_proxy set if this host needs one?" if "proxy" not in os.environ else ""
        raise Unavailable(f"could not fetch CoralNPU {REVISION}: {reason}.{proxy}")
    shutil.rmtree(destination, ignore_errors=True)
    partial.rename(destination)


def checkout() -> Path:
    """The checkout at the pinned revision, fetched if it is absent or stale.

    Called only by prepare_coralnpu.py, the CTest fixture setup step: fetching
    is network IO and must not run inside a test's time budget.

    Raises Unavailable when it cannot be fetched.
    """
    if _revision(CHECKOUT) == REVISION:
        return CHECKOUT
    # A directory at the wrong revision is replaced: the tests assert on the
    # exact commit, so keeping a stale one would only fail later and further
    # from the cause.
    _fetch(CHECKOUT)
    fetched = _revision(CHECKOUT)
    if fetched != REVISION:
        raise Unavailable(f"fetched CoralNPU is at {fetched}, expected {REVISION}")
    return CHECKOUT


def ready() -> Path:
    """The checkout when it is already at the pinned revision; never fetches.

    Raises Unavailable with what to run instead, so a test skips without
    spending its time budget on the network.
    """
    if _revision(CHECKOUT) != REVISION:
        raise Unavailable(
            f"no CoralNPU checkout at {REVISION} in {CHECKOUT}; "
            "run `ctest -R backend_coralnpu_checkout` or `python3 tests/prepare_coralnpu.py`")
    return CHECKOUT
