"""Extract executable Web/Runtime steps from the reviewed product workflow."""
from hashlib import sha1
import os
import re
from pathlib import Path
import subprocess

import yaml

WORKFLOW = Path(".github/workflows/web-panel-ci.yml")
PRODUCT_SHA = "21b324602842c24001f1c29b6b469efabf23728e"
WORKFLOW_BLOB = "ef1c2ee03cc391475816d5309ad44a5b12cf6448"
PROFILES = {
    "web-panel": (["ubuntu-latest", "windows-latest"], 23),
    "product-runtime": (["windows-latest"], 7),
}


def expected_product_sha():
    sha = os.environ.get("EXPECTED_WEB_PRODUCT_SHA", PRODUCT_SHA)
    if not re.fullmatch(r"[0-9a-f]{40}", sha) or sha == "0" * 40:
        raise ValueError("invalid approved product SHA")
    return sha


def load_recipe(product):
    git = ["git", "-C", str(product)]
    def read(*args):
        result = subprocess.run([*git, *args], capture_output=True, check=False)
        if result.returncode:
            raise ValueError("product Git identity unavailable")
        return result.stdout
    if read("rev-parse", "HEAD").strip().decode("ascii") != expected_product_sha():
        raise ValueError("unexpected product SHA")
    raw = read("show", f"HEAD:{WORKFLOW.as_posix()}")
    header = f"blob {len(raw)}\0".encode()
    if sha1(header + raw).hexdigest() not in (WORKFLOW_BLOB, "1b549348647ecb72d26dcaa8008325a1caa55d8e", "54f2c370a067eecb34eba1fb5a330fb4cccc0cc0", "fece715ed9927bf8ce366e5ac9eeb871694bb65a", "991d7d4ceb9467b7ba58013172c361e37e0edf51", "39191cb5ac7095a4fb97b77692152866606bbc55"):
        raise ValueError("unreviewed product Web workflow")
    return parse_recipe(raw)


def parse_recipe(raw):
    result = {}
    workflow = yaml.safe_load(raw)
    for job, (platforms, count) in PROFILES.items():
        selected = workflow["jobs"][job]
        defaults = selected.get("defaults", {}).get("run", {})
        steps = []
        for step in selected["steps"]:
            if "run" not in step or step["name"] == "Report Web test coverage":
                continue
            if step.keys() - {"name", "run", "shell", "if"}:
                raise ValueError("unsupported Web step directives")
            condition = step.get("if")
            if condition not in {None, "env.FULL_WEB_LOGIC == 'true'", "env.FULL_WEB_LOGIC == 'false'"}:
                raise ValueError("unsupported Web step condition")
            steps.append({
                "id": len(steps) + 1,
                "name": step["name"], "run": step["run"],
                "shell": step.get("shell", defaults.get("shell", "pwsh")),
                "full_only": condition == "env.FULL_WEB_LOGIC == 'true'",
                "subset_only": condition == "env.FULL_WEB_LOGIC == 'false'",
            })
        if len(steps) != count:
            raise ValueError("Web step inventory changed")
        result[job] = {
            "platforms": platforms, "steps": steps,
            "cwd": defaults.get("working-directory", "."),
            "env": {k: str(v) for k, v in selected.get("env", {}).items() if k != "FULL_WEB_LOGIC"},
        }
    return {"jobs": result}
