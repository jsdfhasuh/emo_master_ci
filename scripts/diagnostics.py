"""Format failed CI phases for Actions. Never upload the product build directory."""
import argparse
import json
import os
from pathlib import Path
import re
import shlex
import sys
import tempfile
import time
import xml.etree.ElementTree as ET

SECRET = re.compile(
    r"""(?ix)(["']?\b(?:[\w-]*(?:password|passwd|secret|token|api[_-]?key|private[_-]?key)|"""
    r"""authorization|cookie|connectionstring|site_data|production_data|pwd)["']?\s*[:=]\s*)"""
    r"""(?:bearer\s+|basic\s+)?(?:"[^"\r\n]*"|'[^'\r\n]*'|[^\r\n,;]+)"""
)


def clean(text):
    text = re.sub(r"(?s)-----BEGIN [^-]*PRIVATE KEY-----.*?(?:-----END [^-]*PRIVATE KEY-----|\Z)",
                  "[private key removed]", text)
    text = re.sub(r"(?i)(\w+://)[^/\s@]+@", r"\1[redacted]@", text)
    text = re.sub(r"(?i)\b(?:gh[pousr]_|github_pat_)[\w-]+|\bBearer\s+[\w.~-]+", "[redacted]", text)
    text = SECRET.sub(r"\1[redacted]", text)
    for key in ("GITHUB_WORKSPACE", "RUNNER_TEMP", "HOME", "USERPROFILE"):
        if root := os.environ.get(key):
            text = text.replace(root, f"<{key}>")
    return text


def read(path):
    if not path.is_file() or path.is_symlink():
        return ""
    return path.read_text(encoding="utf-8", errors="replace")


def progress(path):
    recent = []
    for line in read(path).splitlines()[-20:]:
        try:
            recent.append(json.loads(line))
        except json.JSONDecodeError:
            continue  # The process may have died mid-write.
    if not recent:
        return "", ""
    when, count, total, phase, node = recent[-1]
    previous = next((row[-1] for row in reversed(recent) if row[3] == "finished"), "unknown")
    order = "\n".join(f"{row[0]:.3f} {row[3]} {row[4]}" for row in recent)
    return (f"Completed {count}/{total}, last finished: {previous}\n"
            f"Last activity: {phase} {node} ({max(0, time.time()-when):.1f}s before diagnostics)\n"
            f"Recent activity (UTC epoch):\n{order}"), node if phase not in ("collect", "finished") else ""


def junit(source, output):
    xml = read(source)
    if not xml:
        return ""
    try:
        tree = ET.fromstring(xml)
    except ET.ParseError:
        return "Incomplete JUnit XML"
    failures = ET.Element("testsuite", name="failed-cases")
    for case in tree.iter("testcase"):
        issues = [e for e in case if e.tag in ("failure", "error")]
        if issues:
            item = ET.SubElement(failures, "testcase", {k: clean(case.get(k, ""))
                                                      for k in ("classname", "name", "time")})
            for issue in issues:
                ET.SubElement(item, issue.tag, message=clean(issue.get("message", ""))).text = clean(issue.text or "")
    failures.set("tests", str(len(failures)))
    ET.ElementTree(failures).write(output, encoding="utf-8", xml_declaration=True)
    return f"JUnit: {len(failures)} failing cases"


def commands(node, stage):
    env = os.environ
    if stage == "static":
        return "python scripts/ci_check.py --static-only"
    if stage != "pytest":
        return ""
    platform = env["PLATFORM"]
    config = f"export EMO_PRODUCT_SHA={env['EMO_PRODUCT_SHA']} QT_QPA_PLATFORM={env['QT_QPA_PLATFORM']}"
    cmd = [config]
    if node:
        cmd.append("python -m pytest -vv --tb=long --timeout=120 --timeout-method=thread "
                   "-o faulthandler_timeout=60 -- " + shlex.quote(node))
        cmd.append("python -m pytest -vv --tb=long --timeout=120 --timeout-method=thread "
                   "-- " + shlex.quote(node.split("::", 1)[0]))
    if env["SUITE"] == "quick":
        cmd.append(f"python scripts/ci_check.py --quick --base {env['BASE']}")
    else:
        layout = env.get("LAYOUT", "legacy6")
        flag = "" if layout == "legacy6" else " --layout " + layout
        cmd.append(f"python scripts/ci_check.py --pytest-only --platform {platform} "
                   f"--suite {env['SUITE']} --shard {env['SHARD']}{flag}")
    return "\n".join(cmd)


def diagnose(stage, build, temp, output):
    env = os.environ
    output.mkdir(parents=True, exist_ok=True)
    header = (f"{stage} | {env.get('PLATFORM', sys.platform)}/{env.get('SHARD', '-')}"
              f" | {env.get('SUITE', '-')} | product {env.get('EMO_PRODUCT_SHA', '-')}"
              f" | CI {env.get('GITHUB_SHA', '-')} | attempt {env.get('GITHUB_RUN_ATTEMPT', '-')}\n"
              f"{env.get('ImageOS', '-')} {env.get('ImageVersion', '-')} | Python {sys.version.split()[0]}")
    node, detail, activity = "", "", ""
    log = clean(read(temp / f"{stage}.log"))
    if stage in ("pytest", "static"):
        versions = read(build / "ci-versions.txt")
        if versions:
            header += "\n" + versions.strip()
        tools = re.findall(r"^\[ci-check\] running (proto-drift|ruff|mypy|pytest)$", log, re.M)
        if tools:
            header += f"\nLast tool: {tools[-1]}"
            detail = clean(read(build / f"ci-{tools[-1]}.log"))
    if stage == "pytest":
        quick = env.get("SUITE") == "quick"
        if quick:
            build = build / "quick"
            header += "\nDevelopment only. No coverage manifest."
        else:
            activity, node = progress(build / "ci-shard.progress")
        failures = read(build / "ci-failures.log")
        first = re.search(r"^\[ci-check\] (.+) \((setup|call|teardown)\)", failures, re.M)
        if first:
            node = first[1]
        header += "\n" + junit(build / ("results.xml" if quick else "ci-results.xml"), output / "failures.xml")
        header += "\nPer-test timeout: 120s (thread)"
        if not quick and not (build / "ci-shard.json").is_file():
            header += "\nNo final manifest. Last activity alone does not establish cause."
        if failures:
            detail = failures + "\n\nPytest output tail:\n" + detail[-24000:]
        else:
            detail = detail[-24000:]
    elif stage != "static":
        # Dependency installers and Web scripts can contain unrelated application output.
        log = log[-12000:]
    command = commands(node, stage)
    if command:
        command = "Reproduce in product root at the SHA above (bash):\n" + command
    sections = [clean(s) for s in (header, log, command, activity, detail)]
    (output / "diagnostic.txt").write_text("\n\n".join(sections), encoding="utf-8")
    head, wrapper, repro, trace, error = sections
    if stage == "static":
        errors = [line for line in error.splitlines() if ": error:" in line]
        if errors:
            error = "\n".join(errors)
    preview = "\n".join([head, wrapper[-1800:], repro, trace[:1000], error[:4000]])
    if len(error) > 4000:
        preview += "\n...\n" + error[max(4000, len(error)-1500):]
    # Indent every line in Markdown. Do not render product content as workflow commands.
    lines = preview.splitlines()
    for line in lines:
        print("| " + line.replace("##[", "# ["))
    if summary := env.get("GITHUB_STEP_SUMMARY"):
        with open(summary, "a", encoding="utf-8") as stream:
            print(f"### Failure in {stage}\n", file=stream)
            print("\n".join("    " + line for line in lines), file=stream)


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8", errors="backslashreplace")
    parser = argparse.ArgumentParser()
    parser.add_argument("stage", choices=["static-deps", "static", "shard-deps", "display", "pytest",
                                           "sdk", "web", "owning", "coverage-linux", "coverage-windows"])
    parser.add_argument("--build", type=Path, default=Path("product/build"))
    args = parser.parse_args()
    temp = Path(os.environ["RUNNER_TEMP"])
    output = Path(tempfile.mkdtemp(dir=temp, prefix="source-diagnostics-"))
    diagnose(args.stage, args.build, temp, output)
    if target := os.environ.get("GITHUB_OUTPUT"):
        with open(target, "a", encoding="utf-8") as stream:
            print(f"directory={output.as_posix()}", file=stream)
