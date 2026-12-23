"""Resolve the original product identity for a protected public CI route."""
import json
import os
from pathlib import Path
import re
import subprocess
import sys


def sha(value):
    if not isinstance(value, str) or not re.fullmatch(r"[0-9a-f]{40}", value) or value == "0" * 40:
        raise ValueError("An exact product commit is required")
    return value


def resolve(route, name, event):
    web = ""
    if name == "workflow_dispatch":
        inputs = event["inputs"]
        if route == "web" and inputs.get("web_sha"):
            web = sha(inputs["web_sha"])
        product = inputs.get("product_sha", "")
        target = "" if web and product == "" else sha(product)
        payload = {"event": name, "target": target, "ref": "refs/heads/main", "force_full": True,
                   "suite": inputs.get("suite", "full"), "package_target": inputs.get("package_target", "runtime")}
    else:
        if name != "repository_dispatch" or event.get("action") != "emo-" + route:
            raise ValueError("Unexpected dispatch route")
        payload = event["client_payload"]
        if route == "web" and ("web_sha" in payload or "product_sha" in payload):
            raise ValueError("Manual overrides require workflow_dispatch")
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
    if suite == "quick" and name == "workflow_dispatch" and route == "source":
        base = sha(inputs["base_sha"]) if inputs.get("base_sha") else ""
        payload["force_full"] = not base
    elif suite not in ("daily", "full") or (source_event != "workflow_dispatch" and suite != "daily"):
        raise ValueError("Invalid suite")
    if name == "workflow_dispatch" and inputs.get("base_sha") and suite != "quick":
        raise ValueError("base_sha is only supported for manual quick checks")
    package = payload.get("package_target", "runtime" if source_event == "workflow_dispatch" else "designer")
    if package not in ("runtime", "designer") or (route == "package" and source_event != "workflow_dispatch"
                                                 and (source_event != "pull_request" or package != "designer")):
        raise ValueError("Invalid package route")
    # A missing previous push revision broadens coverage, not the status target.
    base = base if re.fullmatch(r"[0-9a-f]{40}", str(base)) and base != "0" * 40 else ""
    return dict(web=web, product_event=source_event, ref=payload["ref"], base=base, head=head, target=target, pr=number,
                execution=head if route == "package" and source_event == "pull_request" else target,
                suite=suite, package=package, force_full="true" if payload.get("force_full") or not base else "false",
                formal="true" if source_event in ("push", "pull_request") else "false")


def web_matrix(product, web):
    profiles = [dict(os="ubuntu-latest", profile="linux-web"),
                dict(os="windows-latest", profile="windows-web")]
    if product:
        profiles.append(dict(os="windows-latest", profile="windows-owning-runtime"))
    for row in profiles:
        row["environment"] = ("emo-product-source-direct-readonly"
                              if not web or row["profile"] == "windows-owning-runtime"
                              else "emo-web-source-direct-readonly")
    return {"include": profiles}


def resolve_web(product, web):
    if product and not web:
        def git(*args):
            return subprocess.check_output(["git", "-C", "product", *args], text=True).strip()

        if git("rev-parse", "HEAD") != product:
            raise ValueError("Wrong product checkout")
        pairing = "docs/ci/web-compat.json"
        if git("ls-tree", "HEAD", "--", pairing):
            web = sha(json.loads(git("show", "HEAD:" + pairing))["webSha"])
        else:
            for path in ("scripts/ci_owning_runtime.sh", "scripts/ci_web_checks.sh",
                         "contracts/panel-contract-v1/contract-manifest.json"):
                if not git("ls-tree", "HEAD", "--", "web_panel/" + path):
                    raise ValueError("Incomplete legacy recipe")
    return dict(web=web, matrix=json.dumps(web_matrix(product, web)))


def sdk_identity():
    lock = json.loads(Path("web/web_panel/sdk.lock.json").read_bytes())
    version = lock["sdkVersion"]
    if (not re.fullmatch(r"\d+\.\d+\.\d+", version)
            or lock["assetRepo"] != "jsdfhasuh/emo_master_web"
            or lock["sourceRepo"] != "jsdfhasuh/emo_master"
            or lock["releaseTag"] != "sdk-v" + version
            or lock["assetName"] != "panel-sdk-" + version + ".zip"
            or not re.fullmatch("[a-f0-9]{64}", lock["archiveSha256"])):
        raise ValueError("Unexpected SDK identity")
    return dict(tag="sdk-ci-v" + version, asset=lock["assetName"], digest=lock["archiveSha256"],
                source=sha(lock["sourceSha"]))


def preflight(product, requested, web):
    if product:
        sha(product)
    if requested and requested != web:
        raise ValueError("Unexpected resolved Web revision")
    rows = web_matrix(product, web)["include"]
    lines = [f"Product {product or 'none'} · Web input {requested or 'default'} · resolved {web or 'legacy'}",
             "Required jobs: " + ", ".join(row["profile"] for row in rows)]
    if web:
        actual = subprocess.check_output(["git", "-C", "web", "rev-parse", "HEAD"], text=True).strip()
        if actual != sha(web):
            raise ValueError("Wrong Web checkout")
        sdk = sdk_identity()
        lines.append(f"SDK {sdk['tag']} · source {sdk['source']} · SHA256 {sdk['digest']}")
    return "\n\n".join(lines)


def main():
    if sys.argv[1] == "preflight":
        summary = preflight(os.environ["PRODUCT"], os.environ["REQUESTED_WEB"], os.environ["WEB"])
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as stream:
            print("Web input check only · CI " + os.environ["GITHUB_SHA"], summary, sep="\n\n", file=stream)
        return
    if sys.argv[1] == "sdk":
        write_outputs(sdk_identity())
        return
    if sys.argv[1] == "pair":
        write_outputs(resolve_web(os.environ["PRODUCT"], os.environ["WEB"]))
        return
    outputs = resolve(sys.argv[1], os.environ["GITHUB_EVENT_NAME"],
                      json.loads(Path(os.environ["GITHUB_EVENT_PATH"]).read_text(encoding="utf-8")))
    write_outputs(outputs)
    print(f"{outputs['product_event']} {outputs['execution']} (status target {outputs['target']}, formal={outputs['formal']})")


def write_outputs(outputs):
    with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as stream:
        for key, value in outputs.items():
            if "\r" in str(value) or "\n" in str(value):
                raise ValueError("Invalid multiline dispatch field")
            stream.write(f"{key}={value}\n")


if __name__ == "__main__":
    main()
