"""scripts/cleanup.py: only this project's Python/adk processes, only runtime files (no cloud, nothing stopped)."""

from __future__ import annotations

import subprocess

from scripts import cleanup


def test_only_python_or_adk_processes_of_this_project_match(monkeypatch):
    listing = "\n".join([
        " 101 python -W ignore -m web.server",
        " 102 /bin/zsh -c source x && python -m web.server",           # a shell that mentions a module
        " 103 /Users/x/.venv/bin/adk web /p/dev_ui --port 8000",
        " 104 python -m web.server",                                    # another project's server
    ])

    def fake_run(args, capture_output=True, text=True):
        if args[0] == "ps":
            return subprocess.CompletedProcess(args, 0, stdout=listing)
        if args[0] == "lsof" and "-d" in args:                           # the working directory of a pid
            pid = int(args[args.index("-p") + 1])
            return subprocess.CompletedProcess(args, 0, stdout=f"p{pid}\nn{cleanup.ROOT if pid != 104 else '/elsewhere'}\n")
        return subprocess.CompletedProcess(args, 0, stdout="")          # nothing listening on the ports

    monkeypatch.setattr(cleanup.subprocess, "run", fake_run)
    assert sorted(cleanup.process_targets()) == [101, 103]


def test_runtime_files_only_never_data_or_settings():
    names = {p.name for p in cleanup.RUNTIME_FILES} | {p.name for p in cleanup.CACHES}
    assert not names & {"data", ".venv", "lab.env", "document_ai_processor_id"}
    assert all(p.parent == cleanup.OUTPUT for p in cleanup.RUNTIME_FILES + cleanup.CACHES)
