"""Test and run the product scope selector under the original event, without a status token."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile


def main():
    root = Path("product").resolve()
    target = os.environ["TARGET"]
    actual = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=root, text=True).strip()
    if actual != target:
        raise ValueError("Unexpected Source checkout")
    original = os.environ["ORIGINAL"]
    base = os.environ["BASE"]
    ref = os.environ["PRODUCT_REF"]
    full = os.environ["FORCE_FULL"] == "true" or original == "workflow_dispatch" or not base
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
        if not full:
            result = subprocess.run([sys.executable, "scripts/ci_scope.py"], cwd=root, env=env,
                                    check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            selected = json.loads(result.stdout)["run_full"]
            if type(selected) is not bool:
                raise ValueError("Missing boolean Source scope")
            full = selected
    with Path(os.environ["GITHUB_OUTPUT"]).open("a", encoding="utf-8") as stream:
        stream.write("run_full=" + str(full).lower() + "\n")
    why = "Source checks required" if full else "Only passive documentation or separately covered Web changes"
    with Path(os.environ["GITHUB_STEP_SUMMARY"]).open("a", encoding="utf-8") as stream:
        stream.write(f"{target}: {why}. Scope contract passed.\n")


if __name__ == "__main__":
    main()
