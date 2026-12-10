#!/usr/bin/env python3
"""Prepare the CoralNPU checkout the graph tests read real RTL from.

This is a CTest fixture setup step, not a test: it runs before the tests that
require it, with its own timeout, and its time never counts against theirs. A
test never waits on the network; it either finds the checkout ready or skips.

Missing network access is not a failure here either. The checkout is a test
input, and a machine without it cannot run those two tests, which then skip with
the reason this step printed.
"""
from __future__ import annotations

import sys

import coralnpu_fixture


def main() -> int:
    try:
        path = coralnpu_fixture.checkout()
    except coralnpu_fixture.Unavailable as error:
        # Exit 0: the tests that need it skip themselves with the same message.
        print(f"SKIP: CoralNPU checkout unavailable: {error}", file=sys.stderr)
        return 0
    print(f"CoralNPU checkout ready: {path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
