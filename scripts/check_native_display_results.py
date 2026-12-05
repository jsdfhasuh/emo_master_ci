"""Verify the original native Display reports on the Worker, without publishing private files."""
import json
import os
from pathlib import Path
import re
import sys
from xml.etree import ElementTree


def validate(root, expected_sha):
    if not re.fullmatch(r"[0-9a-f]{40}", expected_sha) or (root / "source-sha.txt").read_text("ascii").strip() != expected_sha:
        raise ValueError("Display checkout marker mismatch")
    junit = (root / "junit.xml").read_bytes()
    if re.search(br"<!\s*(DOCTYPE|ENTITY)", junit, re.I):
        raise ValueError("unexpected JUnit declaration")
    document = ElementTree.fromstring(junit)
    suites = [document] if document.tag == "testsuite" else list(document)
    if document.tag not in {"testsuite", "testsuites"} or not suites:
        raise ValueError("unexpected Display JUnit shape")
    cases = []
    for suite in suites:
        rows = suite.findall("testcase")
        if suite.tag != "testsuite" or int(suite.attrib["tests"]) != len(rows) or any(
                int(suite.get(k, "0")) for k in ("errors", "failures", "skipped")):
            raise ValueError("Display suite incomplete")
        for row in rows:
            if any(row.find(k) is not None for k in ("error", "failure", "skipped")):
                raise ValueError("Display testcase did not pass")
            cases.append((row.attrib["classname"], row.attrib["name"]))
    # The previous private verifier requires exactly 72 unique cases for this recipe.
    if len(cases) != 72 or len(set(cases)) != len(cases):
        raise ValueError("unexpected Display testcase set")
    for name in ("five-sessions.json", "changing-96.json", "full-lifecycle/five-native-sessions.json",
                 "close-while-running/five-native-sessions.json"):
        if not json.loads((root / name).read_bytes()):
            raise ValueError("empty Display structured evidence")
    for i in range(5):
        with (root / "full-lifecycle" / f"tab-{i}.png").open("rb") as stream:
            if stream.read(8) != b"\x89PNG\r\n\x1a\n":
                raise ValueError("unexpected Display screenshot format")


if __name__ == "__main__":
    validate(Path(sys.argv[1]), os.environ["EXPECTED_SOURCE_SHA"])
    print("Display contract: 72 passed, 4 structured reports and 5 PNG signatures verified")
