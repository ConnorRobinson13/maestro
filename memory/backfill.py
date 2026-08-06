#!/usr/bin/env python3
"""SessionStart hook: catch sessions whose SessionEnd capture never fired.

The hook itself returns instantly — it spawns a detached worker so it never delays
session start. The worker baselines pre-existing transcripts on first run (so the 50
historical sessions are never reprocessed), then captures any recent, uncaptured session.

Always silent, always exits 0.
"""

import json
import pathlib
import subprocess
import sys
import time

REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]

# Safety bounds for the worker.
MAX_SESSIONS = 3                  # never process more than this per start
WINDOW_SECONDS = 7 * 24 * 3600    # ignore transcripts older than a week


def _transcript_dir(transcript_path: str, cwd: str) -> pathlib.Path | None:
    """Locate the project's transcript directory."""
    if transcript_path:
        p = pathlib.Path(transcript_path).parent
        if p.is_dir():
            return p
    if cwd:  # fallback: ~/.claude/projects/<cwd with / -> ->
        encoded = cwd.replace("/", "-")
        p = pathlib.Path.home() / ".claude" / "projects" / encoded
        if p.is_dir():
            return p
    return None


def _spawn_worker(tdir: str, current_session: str) -> None:
    subprocess.Popen(
        [sys.executable, "-m", "memory.backfill", "--worker", tdir, current_session],
        cwd=str(REPO_ROOT),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,  # survive parent exit
    )


def _worker(tdir: str, current_session: str) -> None:
    from .capture import _run
    from .db import baseline_sessions, captured_session_ids, ledger_is_empty

    d = pathlib.Path(tdir)
    files = list(d.glob("*.jsonl"))

    # First run: baseline everything that already exists, then do nothing else.
    if ledger_is_empty():
        baseline_sessions([f.stem for f in files])
        return

    done = captured_session_ids()
    now = time.time()
    candidates = [
        f for f in files
        if f.stem not in done
        and f.stem != current_session
        and (now - f.stat().st_mtime) <= WINDOW_SECONDS
    ]
    candidates.sort(key=lambda f: f.stat().st_mtime, reverse=True)
    for f in candidates[:MAX_SESSIONS]:
        try:
            _run(str(f), f.stem)  # _run marks the session captured when done
        except Exception:
            continue


def main() -> None:
    try:
        if len(sys.argv) >= 4 and sys.argv[1] == "--worker":
            _worker(sys.argv[2], sys.argv[3])
            return
        data = json.load(sys.stdin)
        tdir = _transcript_dir(data.get("transcript_path", ""), data.get("cwd", ""))
        if tdir:
            _spawn_worker(str(tdir), data.get("session_id", ""))
    except Exception:
        pass  # never block session start


if __name__ == "__main__":
    main()
    sys.exit(0)
