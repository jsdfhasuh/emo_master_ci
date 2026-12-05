"""Run product Web CI in a guarded execution environment, not as a trust boundary."""
import argparse
import os
import shutil
from pathlib import Path
import subprocess
import tempfile


REQUIRED_HOST = {"ubuntu-latest": "Linux", "windows-latest": "Windows"}
FULL_EVENTS = {"push", "pull_request", "workflow_dispatch"}


def select(recipe, job, platform, source_event):
    selected = recipe["jobs"][job]
    if platform not in selected["platforms"] or source_event not in FULL_EVENTS:
        raise ValueError("invalid job host or source event")
    full = platform == "ubuntu-latest" or source_event == "workflow_dispatch"
    return selected, [
        step for step in selected["steps"]
        if (not step["full_only"] or full) and (not step["subset_only"] or not full)
    ]


def private_environment(extra):
    env = os.environ.copy()
    # Accidental injection defense, not an isolation mechanism. The controller
    # must already start a process with no credentials or runner-control access.
    for name in ("GITHUB_ENV", "GITHUB_OUTPUT", "GITHUB_PATH", "GITHUB_STATE",
                 "GITHUB_STEP_SUMMARY"):
        env.pop(name, None)
    env.update(extra)
    return env


def windows_program_files(env):
    # CPython exposes Windows environment names in uppercase; env is now a dict.
    return [Path(env[key]) for key in ("PROGRAMW6432", "PROGRAMFILES", "PROGRAMFILES(X86)")
            if env.get(key)]


def resolve_windows_git_bash(env):
    """Find Git for Windows, not System32's Windows Subsystem for Linux shim."""
    for root in windows_program_files(env):
        candidate = root / "Git" / "bin" / "bash.exe"
        if candidate.is_file():
            return str(candidate.resolve())
    if git := shutil.which("git", path=env.get("PATH", "")):
        git_root = Path(git).resolve().parent.parent
        candidate = git_root / "bin" / "bash.exe"
        if (git_root / "usr" / "bin" / "bash.exe").is_file() and candidate.is_file():
            return str(candidate.resolve())
    return None


def resolve_windows_powershell(env):
    for root in windows_program_files(env):
        candidate = root / "PowerShell" / "7" / "pwsh.exe"
        if candidate.is_file():
            return str(candidate.resolve())
    return shutil.which("pwsh.exe", path=env.get("PATH", ""))


def shell_command(step, platform, env):
    if step["shell"] == "bash":
        if platform == "windows-latest":
            bash = resolve_windows_git_bash(env)
        else:
            bash = shutil.which("bash", path=env.get("PATH", ""))
        return ([bash, "--noprofile", "--norc", "-eo", "pipefail"] if bash else None,
                ".sh", step["run"])
    if step["shell"] == "pwsh":
        pwsh = (resolve_windows_powershell(env) if platform == "windows-latest"
                else shutil.which("pwsh", path=env.get("PATH", "")))
        script = ("$ErrorActionPreference = 'Stop'\n" + step["run"]
                  + "\nif (Test-Path variable:LASTEXITCODE) { exit $LASTEXITCODE }")
        return ([pwsh, "-NoProfile", "-NonInteractive", "-File"] if pwsh else None,
                ".ps1", script)
    raise ValueError("unknown shell")


def failure(category, step=None):
    suffix = "" if step is None else f":{step:02d}"
    print(f"WEB_RECIPE_FAILURE:{category}{suffix}", flush=True)
    return 1


def verify_native_coverage(job, platform, event, steps):
    expected = (7 if job == "product-runtime" else
                22 if platform == "ubuntu-latest" or event == "workflow_dispatch" else 19)
    if len(steps) != expected:
        raise ValueError("unexpected native Web step coverage")


def log_native_failure(tail):
    # Prefix each line so child text is not interpreted as an Actions command.
    for line in tail[-32 * 1024:].decode("utf-8", errors="replace").splitlines():
        print("  | " + line.replace("\x1b", ""), flush=True)


def execute(recipe, job, platform, event, product, evidence, *, native=False):
    selected, steps = select(recipe, job, platform, event)
    if native:
        verify_native_coverage(job, platform, event, steps)
    if os.environ.get("RUNNER_OS") != REQUIRED_HOST[platform]:
        raise ValueError("runner does not match requested platform")
    cwd = product.joinpath(selected["cwd"])
    if not cwd.is_dir():
        raise ValueError("missing verified product directory")
    env = private_environment(selected["env"])
    if not native:
        evidence.mkdir(parents=True, exist_ok=False)
    with tempfile.TemporaryDirectory(prefix="emo-web-recipe-") as temp:
        for step in steps:
            number = step["id"]
            shell, extension, script = shell_command(step, platform, env)
            if shell is None:
                return failure("shell-unavailable", number)
            script_path = Path(temp) / f"step-{number:02d}{extension}"
            script_path.write_text(script, encoding="utf-8", newline="\n")
            if native:
                print(f"Web recipe step {step['id']:02d}: {step['name']}", flush=True)
            try:
                with subprocess.Popen(
                    [*shell, script_path.as_posix()], cwd=cwd, env=env,
                    stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                ) as child:
                    cap = 32 * 1024 if native else 512 * 1024
                    tail = bytearray()
                    while chunk := child.stdout.read(64 * 1024):
                        tail.extend(chunk)
                        if len(tail) > cap:
                            del tail[:-cap]
                    returncode = child.wait()
            except OSError:
                return failure("shell-launch", number)
            if not native:
                (evidence / f"step-{number:02d}.log").write_bytes(tail)
            if returncode != 0:
                if native:
                    log_native_failure(tail)
                return failure("command-failed", number)
    print(f"Web job completed: {len(steps)} reviewed commands.")
    return 0


def main():
    from load_product_web_workflow import load_recipe

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--job", required=True)
    parser.add_argument("--platform", required=True)
    parser.add_argument("--source-event", required=True)
    parser.add_argument("--product", required=True, type=Path)
    collection = parser.add_mutually_exclusive_group(required=True)
    collection.add_argument("--evidence", type=Path)
    collection.add_argument("--verify-native-coverage", action="store_true")
    args = parser.parse_args()
    try:
        return execute(load_recipe(args.product), args.job, args.platform,
                       args.source_event, args.product.resolve(),
                       args.evidence.resolve() if args.evidence else None,
                       native=args.verify_native_coverage)
    except (KeyError, OSError, ValueError):
        return failure("setup")


if __name__ == "__main__":
    raise SystemExit(main())
