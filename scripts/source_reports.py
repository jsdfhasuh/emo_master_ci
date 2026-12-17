"""Publish only anonymous coverage fields. Reuse a report only for its latest real job."""
import argparse
from collections import Counter
import json
import os
from pathlib import Path
import re

SHARDS = {"linux": ("runtime", "other"), "windows": ("runtime-1", "runtime-2", "designer-1", "designer-2")}
HASH = re.compile("[0-9a-f]{64}")


def checked(data, platform, shard, sha, suite):
    # Reconstruct from the allowlist, never copy a private product report wholesale.
    required = {"schema": 2, "product_sha": sha, "platform": platform, "suite": suite, "shard": shard}
    if any(data.get(key) != value for key, value in required.items()):
        raise ValueError("Wrong report schema or candidate")
    if type(data.get("exitstatus")) is not int:
        raise ValueError("Missing pytest exit status")
    required["exitstatus"] = data["exitstatus"]
    for key in ("collected", "eligible", "selected"):
        ids = data[key]
        if not isinstance(ids, list) or not all(isinstance(x, str) and HASH.fullmatch(x) for x in ids):
            raise ValueError("Non-anonymous source report")
        if len(set(ids)) != len(ids):
            raise ValueError("Duplicate test identity")
        required[key] = ids
    outcomes = data["outcomes"]
    if not isinstance(outcomes, dict) or not all(isinstance(key, str) and HASH.fullmatch(key)
                                                and val in ("passed", "skipped", "failed") for key, val in outcomes.items()):
        raise ValueError("Unexpected result format")
    required["outcomes"] = outcomes
    return required


def save(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, separators=(",", ":")), encoding="utf-8")


def select(downloads, destination, jobs, attempt, sha, suite):
    """jobs comes from this run's filter=all API, including earlier attempts."""
    if attempt < 1:
        raise ValueError("Invalid workflow attempt")
    expected = {f"shard/{p}/{s}": (p, s) for p, shards in SHARDS.items() for s in shards}
    def fail_shards(reason, names):
        # Expose only known matrix names and a bounded public reason.
        note = reason + ": " + ", ".join(n.removeprefix("shard/") for n in names)
        for variable, line in (("GITHUB_STEP_SUMMARY", "**Source shard check:** " + note),
                               ("GITHUB_OUTPUT", "problems=" + note)):
            if path := os.environ.get(variable):
                with Path(path).open("a", encoding="utf-8") as stream:
                    print(line, file=stream)
        raise ValueError(note)

    latest = {}
    seen = set()
    for job in jobs:
        name = job["name"]
        if name not in expected:
            continue
        n = job["run_attempt"]
        if type(n) is not int or not 1 <= n <= attempt or (name, n) in seen:
            fail_shards("Invalid or duplicate job attempt", [name])
        seen.add((name, n))
        if name not in latest or n > latest[name]["run_attempt"]:
            latest[name] = job
    bad = [name for name in expected if latest.get(name, {}).get("conclusion") != "success"]
    if bad:
        fail_shards("Missing or unsuccessful latest job(s)", bad)
    rows = []
    directories = [d.name for d in downloads.iterdir() if d.is_dir()] if downloads.is_dir() else []
    for name, (platform, shard) in expected.items():
        n = latest[name]["run_attempt"]
        prefix = f"source-shard-{platform}-{shard}-"
        artifact_attempts = [int(d[len(prefix):]) for d in directories if d.startswith(prefix) and d[len(prefix):].isdigit()]
        if artifact_attempts and max(artifact_attempts) > n:
            fail_shards("A newer report has no matching job", [name])
        # An expired or missing report for the latest job cannot fall back to older green.
        path = downloads / f"source-shard-{platform}-{shard}-{n}" / "ci-shard.json"
        if not path.is_file():
            fail_shards(f"Missing report from attempt {n}; rerun the full workflow", [name])
        try:
            report = checked(json.loads(path.read_text(encoding="utf-8")), platform, shard, sha, suite)
        except (OSError, KeyError, TypeError, ValueError):
            fail_shards(f"Invalid anonymous coverage report from attempt {n}", [name])
        if report["exitstatus"] or "failed" in report["outcomes"].values():
            fail_shards(f"Latest report failed in attempt {n}", [name])
        save(destination / platform / (shard + ".json"), report)
        counts = Counter(report["outcomes"].values())
        rows.append(f"| {platform}/{shard} | {n} ({'executed' if n == attempt else 'reused'}) | "
                    f"{len(report['selected'])} | {counts['passed']} | {counts['skipped']} |")
    message = (f"Source shard reports for {sha} ({suite}), workflow attempt {attempt}.\n\n"
               "| Platform/shard | Attempt | Selected | Passed | Skipped |\n|---|---|---:|---:|---:|\n"
               + "\n".join(rows) + "\n")
    print(message)
    if summary := os.environ.get("GITHUB_STEP_SUMMARY"):
        with Path(summary).open("a", encoding="utf-8") as stream:
            stream.write(message)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("mode", choices=["export", "select"])
    parser.add_argument("--sha", required=True)
    parser.add_argument("--suite", choices=["daily", "full"], required=True)
    parser.add_argument("--source", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--platform", choices=tuple(SHARDS))
    parser.add_argument("--shard")
    parser.add_argument("--attempt", type=int)
    parser.add_argument("--jobs", type=Path)
    args = parser.parse_args()
    if not re.fullmatch("[0-9a-f]{40}", args.sha):
        raise ValueError("Invalid product SHA")
    if args.mode == "export":
        if args.shard not in SHARDS.get(args.platform, ()):
            raise ValueError("Unknown shard")
        save(args.output, checked(json.loads(args.source.read_text(encoding="utf-8")), args.platform, args.shard, args.sha, args.suite))
    else:
        jobs = [job for page in json.loads(args.jobs.read_text(encoding="utf-8")) for job in page["jobs"]]
        select(args.source, args.output, jobs, args.attempt, args.sha, args.suite)


if __name__ == "__main__":
    main()
