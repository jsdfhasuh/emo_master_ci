"""Build the native event view for the unmodified product scripts/ci_scope.py."""
import re


def scope_event(event, *, ref, before, base, head, execution, parents=()):
    """Caller admits repo, origin run and exact checked-out SHA first. Unknown -> full."""
    valid = lambda s: isinstance(s, str) and re.fullmatch(r"[0-9a-f]{40}", s) and s != "0" * 40
    if event == "push" and valid(before) and valid(execution) and head == execution:
        return {"ref": ref, "before": before}
    if (event == "pull_request" and valid(base) and valid(head)
            and valid(execution) and tuple(parents) == (base, head)):
        return {"pull_request": {"base": {"sha": base}}}
    return {}


def push_before(run, *, reviewed_title_contract):
    # A legacy workflow without run-name displays an attacker-chosen commit subject;
    # its title must not be used as event metadata.
    if not reviewed_title_contract or run.get("event") != "push":
        return None
    fields = str(run.get("display_title", "")).split()
    if len(fields) != 4 or fields[:2] != ["source-range-v1", "refs/heads/" + run["head_branch"]]:
        return None
    if fields[3] != run["head_sha"] or not re.fullmatch(r"[0-9a-f]{40}", fields[2]):
        return None
    return fields[2]

def select():
    import hashlib
    import json
    import os
    from pathlib import Path
    import subprocess
    import sys

    product = Path("product").resolve()
    wire = json.loads(os.environ["WORKER_REQUEST"])
    event = wire["source_event"]
    execution = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=product, text=True).strip()
    if execution != wire["execution"]:
        raise ValueError("source selector checkout differs")
    selector = product / "scripts/ci_scope.py"
    if not selector.is_file() or hashlib.sha256(selector.read_bytes()).hexdigest() != "c73dbd0dd1c5a97d121d1993a41659ffbc7e24d30e86155fd1e4585bf1ee513f":
        with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as output:
            output.write("run_full=true\n")
        print("Unreviewed selector revision: full Source checks.")
        return
    parents = subprocess.check_output(["git", "rev-list", "--parents", "-1", "HEAD"], cwd=product, text=True).split()[1:]
    before = wire.get("scope_before") if os.environ.get("BASE_CHECKOUT") == "success" else None
    env = dict(os.environ)
    if before:
        alt = Path("scope-base/.git/objects").resolve()
        env["GIT_ALTERNATE_OBJECT_DIRECTORIES"] = str(alt)
    event_doc = scope_event(event, ref=wire.get("scope_ref"), before=before,
                           base=wire["base"], head=wire["head"], execution=execution, parents=parents)
    event_file = Path(os.environ["RUNNER_TEMP"]) / "emo-native-source-event.json"
    event_file.write_text(json.dumps(event_doc), encoding="utf-8")
    env.update(GITHUB_EVENT_NAME=event, GITHUB_EVENT_PATH=str(event_file))
    subprocess.run([sys.executable, "-I", "scripts/ci_scope.py"], cwd=product, env=env, check=True)


if __name__ == "__main__":
    import sys
    if sys.argv[1:] != ["select"]:
        raise SystemExit("expected select")
    select()
