"""Resolve the original product identity for a protected public CI route."""
import json
import os
from pathlib import Path
import re
import sys


def sha(value):
    if not isinstance(value, str) or not re.fullmatch(r"[0-9a-f]{40}", value) or value == "0" * 40:
        raise ValueError("An exact product commit is required")
    return value


def resolve(route, name, event):
    if name == "workflow_dispatch":
        inputs = event["inputs"]
        target = sha(inputs["product_sha"])
        payload = {"event": name, "target": target, "ref": "refs/heads/main", "force_full": True,
                   "suite": inputs.get("suite", "full"), "package_target": inputs.get("package_target", "runtime")}
    else:
        if name != "repository_dispatch" or event.get("action") != "emo-" + route:
            raise ValueError("Unexpected dispatch route")
        payload = event["client_payload"]
        target = sha(payload["target"])
    source_event = payload["event"]
    base, head, number = "", target, ""
    if source_event == "push":
        if payload["ref"] != "refs/heads/main":
            raise ValueError("Only main accepts automatic pushes")
        base = payload.get("before", "")
    elif source_event == "pull_request":
        number = payload["pr"]
        if type(number) is not int or number < 1 or payload["ref"] != f"refs/pull/{number}/merge":
            raise ValueError("Invalid pull request")
        if sha(payload["merge"]) != target:
            raise ValueError("State target must be the tested PR merge")
        base, head = payload.get("base", ""), sha(payload["head"])
    elif source_event != "workflow_dispatch":
        raise ValueError("Unsupported product event")
    suite = payload.get("suite", "daily")
    if suite not in ("daily", "full") or (source_event != "workflow_dispatch" and suite != "daily"):
        raise ValueError("Invalid suite")
    package = payload.get("package_target", "runtime" if source_event == "workflow_dispatch" else "designer")
    if package not in ("runtime", "designer") or (route == "package" and source_event != "workflow_dispatch"
                                                 and (source_event != "pull_request" or package != "designer")):
        raise ValueError("Invalid package route")
    # A missing previous push revision broadens coverage, not the status target.
    base = base if re.fullmatch(r"[0-9a-f]{40}", str(base)) and base != "0" * 40 else ""
    return dict(product_event=source_event, ref=payload["ref"], base=base, head=head, target=target, pr=number,
                execution=head if route == "package" and source_event == "pull_request" else target,
                suite=suite, package=package, force_full="true" if payload.get("force_full") or not base else "false",
                formal="true" if source_event in ("push", "pull_request") else "false")


def main():
    outputs = resolve(sys.argv[1], os.environ["GITHUB_EVENT_NAME"],
                      json.loads(Path(os.environ["GITHUB_EVENT_PATH"]).read_text(encoding="utf-8")))
    with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as stream:
        for key, value in outputs.items():
            if "\r" in str(value) or "\n" in str(value):
                raise ValueError("Invalid multiline dispatch field")
            stream.write(f"{key}={value}\n")
    print(f"{outputs['product_event']} {outputs['execution']} (status target {outputs['target']}, formal={outputs['formal']})")


if __name__ == "__main__":
    main()
