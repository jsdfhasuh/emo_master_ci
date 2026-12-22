"""Publish only anonymous coverage fields. Reuse a report only for its latest real job."""
import argparse
from collections import Counter
from datetime import datetime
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


def timestamp(value):
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def executions(history, attempts):
    """A retry also returns new job IDs for successful work completed before that retry."""
    actual = {}
    for n, job in sorted(history.items()):
        if job["conclusion"] != "success" or n == 1:
            actual[n] = job
            continue
        start = timestamp(attempts[n]["run_started_at"])
        began, ended = timestamp(job["started_at"]), timestamp(job["completed_at"])
        if began >= start and ended >= began:
            actual[n] = job
            continue
        previous = actual[max(actual)] if actual else None
        if (ended >= start or not previous or not job.get("runner_id")
                or any(previous[k] != job[k] for k in ("started_at", "completed_at", "runner_id", "conclusion"))):
            raise ValueError("Cannot verify carried job")
        # A carried row does not change the producer, even across multiple retries.
    return actual[max(actual)] if actual else None


def select(downloads, destination, jobs, attempt, sha, suite, attempts=(), run_id=None):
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

    history = {name: {} for name in expected}
    starts = {}
    for row in attempts:
        n = row["run_attempt"]
        if (row["id"] != run_id or n in starts or not 1 <= n <= attempt
                or row["head_sha"] != attempts[0]["head_sha"]):
            raise ValueError("Wrong workflow attempt metadata")
        starts[n] = row
    for job in jobs:
        name = job["name"]
        if name not in expected:
            continue
        n = job["run_attempt"]
        if run_id is not None and job.get("run_id") != run_id:
            fail_shards("Wrong workflow run", [name])
        if type(n) is not int or not 1 <= n <= attempt or n in history[name]:
            fail_shards("Invalid or duplicate job attempt", [name])
        history[name][n] = job

    directories = [d.name for d in downloads.iterdir() if d.is_dir()] if downloads.is_dir() else []
    rows, errors = [], {}
    for name, (platform, shard) in expected.items():
        prefix = f"source-shard-{platform}-{shard}-"
        found = sorted(int(d[len(prefix):]) for d in directories
                       if d.startswith(prefix) and d[len(prefix):].isdigit())
        error, count = "", "—"
        try:
            job = executions(history[name], starts)
        except (ValueError, TypeError, KeyError, AttributeError):
            job = None
            error = "Cannot verify execution history"
        n = job["run_attempt"] if job else None
        source = f"{n} ({'executed' if n == attempt else 'reused'})" if n else "unknown"
        if job and job.get("started_at"):
            source += f" {job['started_at']} – {job.get('completed_at')}"
        state = job["conclusion"] if job else "missing"
        path = downloads / f"{prefix}{n}" / "ci-shard.json"
        if state != "success":
            error = error or "Missing or unsuccessful latest job(s)"
        elif found and found[-1] > n:
            error = "A newer report has no matching job"
        elif not path.is_file():
            error = f"Missing report from attempt {n}; check download or rerun the affected shard"
        else:
            try:
                report = checked(json.loads(path.read_text(encoding="utf-8")), platform, shard, sha, suite)
            except (OSError, KeyError, TypeError, ValueError, AttributeError):
                error = f"Invalid anonymous coverage report from attempt {n}"
            else:
                if report["exitstatus"] or "failed" in report["outcomes"].values():
                    error = f"Latest report failed in attempt {n}"
                else:
                    save(destination / platform / (shard + ".json"), report)
                    counts = Counter(report["outcomes"].values())
                    count = f"{len(report['selected'])} / {counts['passed']} / {counts['skipped']}"
        if error:
            errors.setdefault(error, []).append(name)
        rows.append(f"| {platform}/{shard} | {source} | {state} | {prefix}{n or '?'} | "
                    f"{', '.join(map(str, found)) or '—'} | {error or count} |")
    message = (f"Source reports for {sha} ({suite}), workflow attempt {attempt}.\n\n"
               "| Group | Producer | Job | Expected report | Received attempts | Selected / passed / skipped or problem |\n"
               "|---|---|---|---|---|---|\n" + "\n".join(rows) + "\n")
    print(message)
    if summary := os.environ.get("GITHUB_STEP_SUMMARY"):
        with Path(summary).open("a", encoding="utf-8") as stream:
            stream.write(message)
    if errors:
        reason = next(iter(errors))
        fail_shards(reason, errors[reason])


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
    parser.add_argument("--run-id", type=int)
    parser.add_argument("--attempts", type=Path)
    args = parser.parse_args()
    if not re.fullmatch("[0-9a-f]{40}", args.sha):
        raise ValueError("Invalid product SHA")
    if args.mode == "export":
        if args.shard not in SHARDS.get(args.platform, ()):
            raise ValueError("Unknown shard")
        save(args.output, checked(json.loads(args.source.read_text(encoding="utf-8")), args.platform, args.shard, args.sha, args.suite))
    else:
        jobs = [job for page in json.loads(args.jobs.read_text(encoding="utf-8")) for job in page["jobs"]]
        attempts = json.loads(args.attempts.read_text(encoding="utf-8")) if args.attempts else []
        if any(row["head_sha"] != os.environ.get("GITHUB_SHA", row["head_sha"]) for row in attempts):
            raise ValueError("Attempt is from a different workflow revision")
        select(args.source, args.output, jobs, args.attempt, args.sha, args.suite, attempts, args.run_id)


if __name__ == "__main__":
    main()
