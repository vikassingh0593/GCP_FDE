"""Free the local disk space and stop the processes a session of this project leaves behind.

    python -m scripts.cleanup             stop leftover servers, delete runtime files, print the space freed
    python -m scripts.cleanup --dry-run   only show what would be stopped and deleted
    python -m scripts.cleanup --caches    also delete ingest's caches (the next ingest then re-parses: paid)

Stops: processes of THIS project only: the specialist, the web app, adk web, an eval or CLI run
(a Python or adk process, matched by module name AND by working directory, so another project's
server on the same port, or a shell that only mentions a module, is never touched).
Deletes: output/sessions.db, output/logs, output/traces, output/evals, every __pycache__, .pytest_cache.
Never: data/ (the synthetic data), .venv, lab.env, output/document_ai_processor_id, anything in the cloud.
"""

from __future__ import annotations

import argparse
import os
import shutil
import signal
import subprocess
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
OUTPUT = ROOT / "output"
PORTS = (8000, 8001, 8080)
MODULES = ("fulfilment_specialist.server", "web.server", "dev_ui", "evals.run_evals", "orchestrator.cli",
           "adk web", "scripts.run_all")
RUNTIME_FILES = [OUTPUT / name for name in ("sessions.db", "sessions.db-journal", "sessions.db-wal", "sessions.db-shm",
                                            "logs", "traces", "evals")]
CACHES = [OUTPUT / "parsed", OUTPUT / "cache"]


def size(path: Path) -> int:
    if path.is_file():
        return path.stat().st_size
    return sum(p.stat().st_size for p in path.rglob("*") if p.is_file()) if path.is_dir() else 0


def human(n: float) -> str:
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024
    return f"{n:.1f} GB"


def file_targets(caches: bool) -> list[Path]:
    """Runtime files (and caches if asked) that exist now."""
    pycache = [p for p in ROOT.rglob("__pycache__") if ".venv" not in p.parts]
    targets = RUNTIME_FILES + pycache + [ROOT / ".pytest_cache"] + (CACHES if caches else [])
    return [p for p in targets if p.exists()]


def _cwd(pid: int) -> Path | None:
    out = subprocess.run(["lsof", "-a", "-d", "cwd", "-p", str(pid), "-Fn"], capture_output=True, text=True).stdout
    line = next((l for l in out.splitlines() if l.startswith("n")), None)
    return Path(line[1:]).resolve() if line else None


def process_targets() -> dict[int, str]:
    """{pid: command} of this project's processes: our modules or our ports, run from this folder."""
    mine = {os.getpid(), os.getppid()}
    found: dict[int, str] = {}
    listing = subprocess.run(["ps", "-axo", "pid=,command="], capture_output=True, text=True).stdout
    for line in listing.splitlines():
        pid_text, _, command = line.strip().partition(" ")
        program = Path(command.split()[0]).name.lower() if command.split() else ""
        # Only Python or adk itself: a shell whose command line merely mentions a module is never stopped.
        if pid_text.isdigit() and (program.startswith("python") or program == "adk") and any(m in command for m in MODULES):
            found[int(pid_text)] = command.strip().replace(f"{ROOT}/", "")     # shown relative to the project
    for port in PORTS:
        out = subprocess.run(["lsof", "-ti", f"tcp:{port}", "-sTCP:LISTEN"], capture_output=True, text=True).stdout
        for pid_text in out.split():
            found.setdefault(int(pid_text), f"(listening on {port})")
    return {pid: cmd for pid, cmd in found.items() if pid not in mine and _cwd(pid) == ROOT}


def stop(pids: list[int], grace_seconds: float = 5) -> None:
    for pid in pids:
        try:
            os.kill(pid, signal.SIGTERM)
        except ProcessLookupError:
            pass
    deadline = time.monotonic() + grace_seconds
    while time.monotonic() < deadline and any(_alive(p) for p in pids):
        time.sleep(0.2)
    for pid in pids:
        if _alive(pid):
            os.kill(pid, signal.SIGKILL)


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False


def run(*, dry_run: bool = False, caches: bool = False, keep: tuple[Path, ...] = (), stop_processes: bool = True) -> int:
    """Stop this project's processes, delete the runtime files; returns the bytes freed (or that would be).

    stop_processes=False (run_all on exit): it has stopped its own services already, and must not stop
    an eval or a CLI run started separately."""
    processes = process_targets() if stop_processes else {}
    files = [p for p in file_targets(caches) if p not in keep]
    total = sum(size(p) for p in files)
    for pid, command in processes.items():
        print(f"{'would stop' if dry_run else 'stopping'}  {pid}  {command[:100]}")
    for path in files:
        print(f"{'would delete' if dry_run else 'deleting'}  {human(size(path)):>8}  {path.relative_to(ROOT)}")
    if not dry_run:
        stop(list(processes))
        for path in files:
            shutil.rmtree(path, ignore_errors=True) if path.is_dir() else path.unlink(missing_ok=True)
    print(f"\n{'Would free' if dry_run else 'Freed'} {human(total)}; {len(processes)} process(es) "
          f"{'to stop' if dry_run else 'stopped'}." + ("" if caches else " Ingest caches kept (--caches to delete)."))
    return total


def main() -> None:
    parser = argparse.ArgumentParser(description="Stop this project's leftover processes and free local disk space.")
    parser.add_argument("--dry-run", action="store_true", help="show what would be stopped and deleted")
    parser.add_argument("--caches", action="store_true", help="also delete ingest caches (output/parsed, output/cache)")
    args = parser.parse_args()
    run(dry_run=args.dry_run, caches=args.caches)


if __name__ == "__main__":
    main()
