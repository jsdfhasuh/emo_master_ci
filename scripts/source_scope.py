"""Test and run the product scope selector under the original event, without a status token."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile

# Invoked with python -I; only import the adjacent pinned controller.
sys.path.insert(0, str(Path(__file__).resolve().parent))
from source_reports import LAYOUTS, matrix


def capabilities(root, mode, manual, suite="full"):
    if mode not in ("auto", "legacy6", "balanced7", "weighted11"):
        raise ValueError("Invalid layout override")
    path = root / "scripts/ci_source_layout.json"
    explicit = mode in ("balanced7", "weighted11")
    if explicit and (not manual or suite != "full" or not path.is_file()):
        raise ValueError("This layout requires a supported manual full run")
    if not manual or not path.is_file():
        return "legacy6", False
    data = json.loads(path.read_bytes())
    names = data["layouts"]
    if (data["version"] != 1 or not isinstance(names, list) or "legacy6" not in names
            or not set(names) <= LAYOUTS.keys() or type(data["quick"]) is not bool):
        raise ValueError("Invalid product capabilities")
    if explicit and mode not in names:
        raise ValueError("Unsupported product layout")
    layout = mode if mode != "auto" else ("balanced7" if "balanced7" in names else "legacy6")
    return layout, data["quick"]


def quick_scope(root, env, base):
    output = subprocess.run([sys.executable, "scripts/ci_scope.py", "--quick"], cwd=root,
                            env=dict(env, BASE=base), check=True, capture_output=True)
    selection = json.loads(output.stdout)
    reason, count, mode = selection["reason"], selection["count"], selection["mode"]
    if (mode not in ("quick", "full", "passive") or type(count) is not int or count < 0
            or (count > 0) != (mode == "quick")
            or reason not in ("mapped", "missing-tests", "missing-or-moved", "unmapped-or-shared",
                              "mixed-pairing", "verify-default-web-pair", "docs-or-no-change",
                              "unavailable-diff", "invalid-base")):
        raise ValueError("Invalid product quick selection")
    return mode, reason, count


def main():
    root = Path("product").resolve()
    target = os.environ["TARGET"]
    actual = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=root, text=True).strip()
    if actual != target:
        raise ValueError("Unexpected Source checkout")
    original = os.environ["ORIGINAL"]
    base = os.environ["BASE"]
    ref = os.environ["PRODUCT_REF"]
    manual = original == "workflow_dispatch" and os.environ.get("GITHUB_EVENT_NAME") == "workflow_dispatch"
    suite = os.environ.get("SUITE", "daily")
    requested = os.environ.get("LAYOUT") or "auto"
    layout, supported = capabilities(root, requested, manual, suite)
    quick = suite == "quick"
    if quick and not manual:
        raise ValueError("Quick requires manual Source")
    full = (os.environ["FORCE_FULL"] == "true" or not base or
            (original == "workflow_dispatch" and not (quick and supported)))
    mode, reason, count = "full", "full-or-fallback", 0
    event = {"ref": ref, "before": base} if original == "push" else {"ref": ref, "pull_request": {"base": {"sha": base}}}
    with tempfile.TemporaryDirectory() as td:
        directory = Path(td)
        eventfile = directory / "event.json"
        eventfile.write_text(json.dumps(event), encoding="utf-8")
        env = {key: value for key, value in os.environ.items() if key not in
               ("GITHUB_OUTPUT", "GITHUB_STEP_SUMMARY", "GITHUB_ENV", "GITHUB_PATH", "GITHUB_STATE")}
        env.update(GITHUB_EVENT_NAME=original, GITHUB_EVENT_PATH=str(eventfile))
        if not (root / "tests" / "test_ci_scope.py").is_file():
            raise ValueError("Product scope test is missing")
        test = subprocess.run([sys.executable, "-m", "unittest", "discover", "-s", "tests", "-p", "test_ci_scope.py"],
                              cwd=root, env=env, capture_output=True)
        if test.returncode or not any(reprline.startswith(b"Ran ") and not reprline.startswith(b"Ran 0 ")
                                      for reprline in test.stderr.splitlines()):
            raise ValueError("Product scope contract failed or collected no tests")
        if not full:
            reference = Path("base").resolve()
            full = os.environ["BASE_READY"] != "success" or subprocess.run(
                ["git", "fetch", "--no-tags", "--depth=1", reference.as_uri(), base],
                cwd=root, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).returncode != 0
        if quick and not full:
            mode, reason, count = quick_scope(root, env, base)
            full = mode == "full"
        elif not full:
            result = subprocess.run([sys.executable, "scripts/ci_scope.py"], cwd=root, env=env,
                                    check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            selected = json.loads(result.stdout)["run_full"]
            if type(selected) is not bool:
                raise ValueError("Missing boolean Source scope")
            full = selected
            mode = "full" if full else "passive"
            reason = "event-scope"
    actual = ("quick" if mode == "quick" else "full") if quick else suite
    with Path(os.environ["GITHUB_OUTPUT"]).open("a", encoding="utf-8") as stream:
        stream.write("run_full=" + str(full).lower() + "\n")
        stream.write(f"mode={mode}\nsuite={actual}\nlayout={layout}\ncount={count}\n")
        stream.write("matrix=" + json.dumps(matrix(layout, mode == "quick")) + "\n")
    why = "no Source tests executed" if mode == "passive" else "diagnostic only" if mode == "quick" else actual
    with Path(os.environ["GITHUB_STEP_SUMMARY"]).open("a", encoding="utf-8") as stream:
        stream.write(f"Product {target}, CI {os.environ.get('GITHUB_SHA')}, "
                     f"attempt {os.environ.get('GITHUB_RUN_ATTEMPT')}. Requested {suite}/{requested}, "
                     f"base {base or 'none'}, actual {why}, layout {layout}, reason {reason}, "
                     f"quick files {count}. Scope contract passed.\n")


if __name__ == "__main__":
    main()
