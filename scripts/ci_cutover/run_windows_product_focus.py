"""Temporary focused Windows Qt comparison; never emit captured tracebacks."""
import os
from pathlib import Path
import re
import subprocess
import sys
from tempfile import TemporaryDirectory

NODES = (
    "tests/designer/test_runtime_job_workbench.py::testNativeWhileLogsWarningDeviceReturnAndTimeline",
    "tests/ui/operator_view/test_production_window.py::testCompactBusinessOverlayDoesNotResizePageAndCanStop",
)


def display_node(nodeid):
    base, _, parameter = nodeid.partition("[")
    if parameter in {"compact]", "hidden]"} and base == NODES[1]:
        return base + " mode=" + parameter[:-1]
    return base


def run_tests():
    root = Path.cwd().resolve()
    sys.path.insert(0, str(root))
    import pytest

    summary = open(sys.argv[2], 'w', encoding='utf-8', buffering=1)

    def known(nodeid):
        return nodeid.split("[", 1)[0] in NODES

    class FocusNotes:
        def pytest_runtest_logstart(self, nodeid, location):
            if known(nodeid):
                print(f"focus started={display_node(nodeid)}", file=summary, flush=True)

        @pytest.hookimpl(hookwrapper=True)
        def pytest_runtest_makereport(self, item, call):
            outcome = yield
            result = outcome.get_result()
            if not known(item.nodeid) or not result.failed or call.excinfo is None:
                return
            category = call.excinfo.type.__name__
            if not re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{0,79}", category):
                category = "OtherException"
            locations = []
            for entry in reversed(list(call.excinfo.traceback)):
                try:
                    relative = Path(entry.path).resolve().relative_to(root).as_posix()
                except (TypeError, ValueError, OSError):
                    continue
                if re.fullmatch(r"(?:src|tests)/(?:[A-Za-z0-9_]+/)*[A-Za-z0-9_]+\.py", relative):
                    location = f"{relative}:{entry.lineno + 1}"
                    if location not in locations:
                        locations.append(location)
                if len(locations) >= 2:
                    break
            print(f"focus failure={display_node(item.nodeid)} phase={result.when} category={category} "
                  f"location={','.join(locations) or 'not-recorded'}", file=summary, flush=True)

        def pytest_runtest_logreport(self, report):
            if known(report.nodeid) and report.when == "call" and report.passed:
                print(f"focus passed={display_node(report.nodeid)}", file=summary, flush=True)

    with summary:
        return pytest.main(["-q", "--tb=no", *NODES], plugins=[FocusNotes()])


def main():
    if len(sys.argv) == 3 and sys.argv[1] == "--child":
        return run_tests()
    actual = subprocess.check_output(["git", "rev-parse", "HEAD"], text=True).strip()
    if actual != os.environ["SOURCE_SHA"] or not re.fullmatch(r"[0-9a-f]{40}", actual):
        print("focus source_pin_mismatch")
        return 1
    print(f"focus qt={os.environ['QT_QPA_PLATFORM']} source={actual}", flush=True)
    install = subprocess.run([sys.executable, "-m", "pip", "install", "-r", "requirements-dev.txt"],
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False)
    if install.returncode:
        print(f"focus dependencies_exit={install.returncode}", flush=True)
        return 1
    with TemporaryDirectory(prefix="emo-focus-") as temp:
        summary = Path(temp) / "phases.txt"
        try:
            result = subprocess.run([sys.executable, "-I", __file__, "--child", str(summary)],
                                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                    timeout=8 * 60, check=False)
            exit_code = result.returncode
        except subprocess.TimeoutExpired:
            exit_code = 124
        if summary.is_file():
            for line in summary.read_text(encoding="utf-8").splitlines():
                if re.fullmatch(r"focus (?:started|passed|failure)=[A-Za-z0-9_./:=, -]{1,470}", line):
                    print(line, flush=True)
    print(f"focus pytest_exit={exit_code} (0x{exit_code & 0xffffffff:08X})", flush=True)
    return 0 if exit_code == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
