"""Print bounded test identifiers from the phase journal, never assertion text or parameters."""
import json
import re
import sys
from pathlib import Path


def report(path):
    seen = set()
    if not path.is_file():
        print("diagnostic journal=unavailable")
        return
    with path.open(encoding="ascii") as stream:
        for line in stream:
            try:
                row = json.loads(line)
            except ValueError:
                # A process killed while writing can leave an incomplete final line.
                break
            if not isinstance(row, dict) or row.get("event") != "report" or row.get("outcome") != "failed":
                continue
            phase = row.get("phase")
            node = str(row.get("nodeid", "")).partition("[")[0]
            if phase not in ("setup", "call", "teardown") or not re.fullmatch(
                r"tests/(?:[A-Za-z0-9_]+/)*[A-Za-z0-9_]+\.py(?:::[A-Za-z0-9_]+)+", node
            ):
                continue
            if (phase, node) not in seen:
                print(f"diagnostic failed_test={node} phase={phase}")
                seen.add((phase, node))
                if len(seen) == 10:
                    break
    if not seen:
        print("diagnostic failed_test=not_recorded")


if __name__ == "__main__":
    report(Path(sys.argv[1]))
