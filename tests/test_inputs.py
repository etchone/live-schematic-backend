#!/usr/bin/env python3
"""Contract tests for live-schematic-inputs."""
from __future__ import annotations

import argparse
import contextlib
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile

import coralnpu_fixture

USAGE = "Usage: live-schematic-inputs -f <vlist> <db-path>\n"
SKIP_RETURN_CODE = 77


def fail(message: str) -> None:
    raise AssertionError(message)


def run(executable: Path, args: list[str], cwd: Path, env: dict[str, str], timeout: float = 3.0):
    try:
        return subprocess.run(
            [str(executable), *args], cwd=cwd, env=env, capture_output=True,
            text=True, encoding="utf-8", errors="strict", timeout=timeout,
            check=False)
    except subprocess.TimeoutExpired as error:
        fail(f"timed out: {args}: {error}")


def expect_ok(result, expected: list[str], label: str) -> None:
    if result.returncode != 0 or result.stderr or result.stdout.splitlines() != expected:
        fail(f"{label}: rc={result.returncode}, stdout={result.stdout!r}, stderr={result.stderr!r}, expected={expected!r}")


def expect_error(result, filelist: Path, line: int | None, label: str) -> None:
    if result.returncode != 1 or result.stdout or not result.stderr:
        fail(f"{label}: rc={result.returncode}, stdout={result.stdout!r}, stderr={result.stderr!r}")
    if line is not None and f"{filelist}:{line}:" not in result.stderr:
        fail(f"{label}: missing location in {result.stderr!r}")


def write(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)


def test_contract(executable: Path) -> None:
    with tempfile.TemporaryDirectory(prefix="live-schematic-inputs-") as root_name:
        root = Path(root_name)
        source = root / "sources"
        first, second = source / "first.sv", source / "second.sv"
        unicode_file = source / "space name" / "信号.sv"
        outside = root / "outside.sv"
        for path, body in ((first, b"module first; endmodule\n"), (second, b"module second; endmodule\n"), (unicode_file, b"module unicode; endmodule\n"), (outside, b"module outside; endmodule\n")):
            write(path, body)
        db = root / "state" / "project.sqlite"
        env = os.environ.copy()
        env["PWD"] = str(root / "filelists")

        result = run(executable, ["--help"], root, env)
        if result.returncode != 0 or result.stdout != USAGE or result.stderr or db.exists():
            fail(f"--help contract failed: {result}")
        for args in ([], ["--help", "extra"], ["-f"], ["-f", "list"], ["-x", "list", "db"], ["-f", "list", ""]):
            result = run(executable, args, root, env)
            if result.returncode != 2 or result.stdout or result.stderr != USAGE:
                fail(f"argv contract failed for {args!r}: {result}")

        filelist = root / "filelists" / "mixed.f"
        filelist.parent.mkdir()
        filelist.write_bytes(b"\xef\xbb\xbf\r\n  sources/first.sv  \r\n\r\n" + str(outside).encode() + b"\n" + b"sources/space name/\xe4\xbf\xa1\xe5\x8f\xb7.sv\r\nsources/first.sv\n")
        expected = [str(first.resolve()), str(outside.resolve()), str(unicode_file.resolve()), str(first.resolve())]
        expect_ok(run(executable, ["-f", str(filelist), str(db)], root, env), expected, "mixed paths")
        if db.exists():
            fail("input processing created the database")

        cwd_list = root / "cwd.f"
        cwd_list.write_text("sources/second.sv\n", encoding="utf-8")
        expect_ok(run(executable, ["-f", str(cwd_list), str(db)], root, {**env, "PWD": str(cwd_list.parent)}), [str(second.resolve())], "PWD and cwd")
        no_final_lf = root / "no-final-lf.f"
        no_final_lf.write_bytes(b"sources/second.sv")
        expect_ok(run(executable, ["-f", str(no_final_lf), str(db)], root, env), [str(second.resolve())], "no final LF")

        # Whole-line // comments are never paths, however indented or unterminated.
        commented = root / "commented.f"
        commented.write_bytes(b"// Filelist for X\n\n   // --- RTL Defines ---\n"
                              b"sources/first.sv\nsources/second.sv\n// tail comment")
        expect_ok(run(executable, ["-f", str(commented), str(db)], root, env),
                  [str(first.resolve()), str(second.resolve())], "comment lines")

        # C/C++ files are DPI sources, not RTL: skipped, never listed.
        write(source / "dpi.cc", b"int dpi_entry(void);\n")
        write(source / "dpi2.C", b"int dpi_other(void);\n")
        dpi = root / "filelists" / "dpi.f"
        dpi.write_text("sources/first.sv\nsources/dpi.cc\nsources/dpi2.C\nsources/second.sv\n",
                       encoding="utf-8")
        expect_ok(run(executable, ["-f", str(dpi), str(db)], root, env),
                  [str(first.resolve()), str(second.resolve())], "C/C++ entries skipped")

        empty = root / "empty.f"
        empty.write_bytes(b"\xef\xbb\xbf\n\r\n \t\r\n")
        expect_error(run(executable, ["-f", str(empty), str(db)], root, env), empty, None, "empty list")
        missing_list = root / "does-not-exist.f"
        expect_error(run(executable, ["-f", str(missing_list), str(db)], root, env), missing_list, None, "missing file list")
        unreadable_list = root / "unreadable.f"
        unreadable_list.write_text("sources/first.sv\n", encoding="utf-8")
        unreadable_list.chmod(0)
        try:
            if not os.access(unreadable_list, os.R_OK):
                expect_error(run(executable, ["-f", str(unreadable_list), str(db)], root, env), unreadable_list, None, "unreadable file list")
        finally:
            unreadable_list.chmod(0o600)
        unreadable_source = source / "unreadable.sv"
        write(unreadable_source, b"module unreadable; endmodule\n")
        unreadable_source.chmod(0)
        unreadable_source_list = root / "unreadable-source.f"
        unreadable_source_list.write_text("sources/unreadable.sv\n", encoding="utf-8")
        try:
            if not os.access(unreadable_source, os.R_OK):
                expect_error(run(executable, ["-f", str(unreadable_source_list), str(db)], root, env), unreadable_source_list, 1, "unreadable source")
        finally:
            unreadable_source.chmod(0o600)
        list_directory = root / "list-directory"
        list_directory.mkdir()
        expect_error(run(executable, ["-f", str(list_directory), str(db)], root, env), list_directory, None, "non-regular file list")
        missing = root / "missing.f"
        missing.write_text("sources/first.sv\nsources/missing.sv\n", encoding="utf-8")
        expect_error(run(executable, ["-f", str(missing), str(db)], root, env), missing, 2, "missing source")
        directory = root / "directory.f"
        directory.write_text("sources\n", encoding="utf-8")
        expect_error(run(executable, ["-f", str(directory), str(db)], root, env), directory, 1, "directory source")
        unknown = root / "unknown-option.f"
        unknown.write_text("+bogus+FEATURE\n", encoding="utf-8")
        expect_error(run(executable, ["-f", str(unknown), str(db)], root, env), unknown, 1,
                     "unsupported option")
        short = root / "short-option.f"
        short.write_text("-bogus\n", encoding="utf-8")
        expect_error(run(executable, ["-f", str(short), str(db)], root, env), short, 1,
                     "unsupported short option")
        # +undefine+ is accepted and defines nothing; malformed forms keep their line.
        undefine = root / "undefine.f"
        undefine.write_text("sources/first.sv\n+undefine+VCS\n", encoding="utf-8")
        expect_ok(run(executable, ["-f", str(undefine), str(db)], root, env),
                  [str(first.resolve())], "+undefine+ in the list")
        bare = root / "bare-undefine.f"
        bare.write_text("sources/first.sv\n+undefine+\n", encoding="utf-8")
        bare_result = run(executable, ["-f", str(bare), str(db)], root, env)
        expect_error(bare_result, bare, 2, "bare +undefine+")
        if "unsupported file list option" not in bare_result.stderr:
            fail(f"bare +undefine+ must be an unsupported option: {bare_result.stderr!r}")
        invalid = root / "bad-undefine.f"
        invalid.write_text("sources/first.sv\n+undefine+BAD-NAME\n", encoding="utf-8")
        invalid_result = run(executable, ["-f", str(invalid), str(db)], root, env)
        expect_error(invalid_result, invalid, 2, "invalid +undefine+ name")
        if "invalid undefine" not in invalid_result.stderr:
            fail(f"invalid +undefine+ name diagnostic: {invalid_result.stderr!r}")
        if db.exists():
            fail("+undefine+ rejection created the database")
        # Options are part of this loader now: +define+ and a nested -f list are
        # accepted and the sources are still listed in order.
        options = root / "options.f"
        options.write_text("+define+FEATURE\n+incdir+sources\n", encoding="utf-8")
        mixed = root / "mixed-options.f"
        mixed.write_text("sources/first.sv\n+define+OTHER\n-f options.f\nsources/second.sv\n",
                         encoding="utf-8")
        expect_ok(run(executable, ["-f", str(mixed), str(db)], root, env),
                  [str(first.resolve()), str(second.resolve())], "options in the top list")
        nul = root / "nul.f"
        nul.write_bytes(b"sources/first.sv\nsource\0broken.sv\n")
        expect_error(run(executable, ["-f", str(nul), str(db)], root, env), nul, 2, "NUL")
        fifo = root / "fifo"
        if hasattr(os, "mkfifo"):
            os.mkfifo(fifo)
            fifo_list = root / "fifo.f"
            fifo_list.write_text("fifo\n", encoding="utf-8")
            expect_error(run(executable, ["-f", str(fifo_list), str(db)], root, env, 1.0), fifo_list, 1, "FIFO source")
            fifo_manifest = root / "fifo-manifest.f"
            os.mkfifo(fifo_manifest)
            expect_error(run(executable, ["-f", str(fifo_manifest), str(db)], root, env, 1.0), fifo_manifest, None, "FIFO file list")


def test_coral(executable: Path, coral_root: Path) -> None:
    manifest = Path(__file__).parent / "fixtures" / "coralnpu" / "rvv_design.f"
    design = coral_root / "hdl" / "verilog" / "rvv" / "design"
    actual = sorted(path.relative_to(coral_root).as_posix() for path in design.rglob("*") if path.is_file() and path.suffix in {".v", ".sv"})
    entries = [line.strip() for line in manifest.read_text(encoding="utf-8").splitlines() if line.strip()]
    if len(entries) != 83 or sorted(entries) != actual:
        fail(f"CoralNPU manifest has {len(entries)} entries, design tree has {len(actual)}")
    with tempfile.TemporaryDirectory(prefix="live-schematic-coral-") as db_dir:
        result = run(executable, ["-f", str(manifest), str(Path(db_dir) / "layout.sqlite")], coral_root, os.environ.copy(), timeout=10.0)
        expect_ok(result, [str((coral_root / entry).resolve()) for entry in entries], "CoralNPU manifest")


def test_skip_contract(executable: Path) -> None:
    """An unavailable checkout must end in CTest's skip code, not success."""
    import prepare_coralnpu
    import test_coralnpu_graph

    reason = "simulated unavailable CoralNPU checkout"

    def unavailable(*_args, **_kwargs):
        raise coralnpu_fixture.Unavailable(reason)

    saved = coralnpu_fixture.checkout, coralnpu_fixture.ready, sys.argv
    coralnpu_fixture.checkout = coralnpu_fixture.ready = unavailable
    try:
        runs = (
            ("prepare_coralnpu.py", prepare_coralnpu.main, []),
            ("test_coralnpu_graph.py", test_coralnpu_graph.main,
             ["--executable", str(executable)]),
            ("test_inputs.py --coral", main, ["--executable", str(executable), "--coral"]),
        )
        for label, function, arguments in runs:
            sys.argv = [label.split()[0], *arguments]
            stderr = io.StringIO()
            with contextlib.redirect_stderr(stderr):
                code = function()
            if code != SKIP_RETURN_CODE:
                fail(f"{label}: return code {code!r}, expected skip code {SKIP_RETURN_CODE}")
            if "SKIP" not in stderr.getvalue() or reason not in stderr.getvalue():
                fail(f"{label}: skip reason missing from {stderr.getvalue()!r}")
    finally:
        coralnpu_fixture.checkout, coralnpu_fixture.ready, sys.argv = saved


def test_skip_properties(ctest: Path, build_dir: Path) -> None:
    """CTest must be configured to treat the skip return code as Skipped."""
    result = subprocess.run(
        [str(ctest), "--test-dir", str(build_dir), "--show-only=json-v1"],
        capture_output=True, text=True, encoding="utf-8", timeout=30, check=False)
    if result.returncode != 0 or result.stderr:
        fail(f"ctest --show-only failed: rc={result.returncode}, stderr={result.stderr!r}")
    tests = {test["name"]: {row["name"]: row["value"] for row in test.get("properties", [])}
             for test in json.loads(result.stdout)["tests"]}
    required = {"backend_coralnpu_checkout", "backend_coralnpu_manifest"}
    missing = required - set(tests)
    if missing:
        fail(f"CTest is missing {sorted(missing)}")
    for name in (required | {"backend_coralnpu_graph"}) & set(tests):
        code = tests[name].get("SKIP_RETURN_CODE")
        if code != SKIP_RETURN_CODE:
            fail(f"{name}: SKIP_RETURN_CODE is {code!r}, expected {SKIP_RETURN_CODE}")


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--executable", type=Path, required=True)
    # The contract cases never touch CoralNPU; only the manifest case does, and
    # it is registered separately so a missing checkout skips one test instead
    # of taking the contract cases with it.
    parser.add_argument("--coral", action="store_true", help="Also check the CoralNPU manifest.")
    parser.add_argument("--verify-skip", action="store_true",
                        help="Check the CoralNPU scripts and CTest registration skip when unavailable.")
    parser.add_argument("--ctest", type=Path, help="ctest executable used by --verify-skip.")
    parser.add_argument("--build-dir", type=Path, help="Configured build directory for --verify-skip.")
    args = parser.parse_args()
    executable = args.executable.resolve()
    if args.verify_skip:
        if args.ctest is None or args.build_dir is None:
            fail("--verify-skip requires --ctest and --build-dir")
        test_skip_contract(executable)
        test_skip_properties(args.ctest, args.build_dir)
        print("CoralNPU skip contract tests passed")
        return 0
    if args.coral:
        try:
            coral_root = coralnpu_fixture.ready()
        except coralnpu_fixture.Unavailable as error:
            print(f"SKIP: CoralNPU manifest: {error}", file=sys.stderr)
            return SKIP_RETURN_CODE
        test_coral(executable, coral_root)
    test_contract(executable)
    print("input contract tests passed")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except AssertionError as error:
        print(f"FAIL: {error}", file=sys.stderr)
        raise SystemExit(1)
