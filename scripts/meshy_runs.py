"""What a run needs to pick up a generation Meshy already started, kept until its result is downloaded.

A generation is paid for when Meshy starts it, so its request_id and task id are written down first and forgotten only
once the file is on disk. When a run ends in between (a lost connection, Stop, a refused download), the next run of a
card with the same settings and inputs goes on with that task instead of paying for another. Stdlib only.
"""
from __future__ import annotations

import contextlib
import hashlib
import json
import os
import time
from pathlib import Path

import meshy_store

KEEP_SECONDS = 30 * 24 * 3600  # how long Meshy answers a repeated request_id with its first task
NOTICE_SECONDS = 24 * 3600
MAX_AT_ONCE = 100
ENDING_SECONDS = 20  # how long a stopped run may take to end: a get_task call and its answer, with some to spare


class Run:
    """One run's record. ``steps`` maps each paid tool the run called to its request, in order: ``arguments`` (with the
    request_id) until Meshy names the task, then ``task_id``, and ``at``, when the request was made."""

    def __init__(self, path: Path):
        self.path = path
        self.steps: dict[str, dict] = {}
        self.warned_at = 0.0
        try:
            value = json.loads(path.read_text(encoding="utf-8"))
            self.warned_at = float(value["warned_at"])
            self.steps = {tool: request for tool, request in value["steps"].items()
                          if time.time() - request["at"] < KEEP_SECONDS}
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            pass
        self.resumed = bool(self.steps)

    def _write(self) -> None:
        part = self.path.with_suffix(".part")
        part.write_text(json.dumps({"warned_at": self.warned_at, "steps": self.steps}), encoding="utf-8")
        part.replace(self.path)

    def save(self, tool: str, **request) -> None:
        """Note a step's request, or the task Meshy named for it, which is as old as its request."""
        request["at"] = self.steps.get(tool, {}).get("at") or time.time()
        if self.steps.get(tool) != request:
            self.steps[tool] = request
            self._write()

    def drop(self, tool: str) -> None:
        """Forget a step, and those after it, which were made from its result."""
        names = list(self.steps)
        if tool in names:
            for name in names[names.index(tool):]:
                del self.steps[name]
            self._write()

    def drop_task(self, task_id: str) -> None:
        for tool in [tool for tool, request in self.steps.items() if request.get("task_id") == task_id]:
            self.drop(tool)

    def forget(self) -> None:
        self.steps, self.warned_at = {}, 0.0
        self.path.unlink(missing_ok=True)

    def warned(self) -> bool:
        """Whether the user was warned about this run in the last day; if not, note that they are now."""
        if time.time() - self.warned_at < NOTICE_SECONDS:
            return True
        self.warned_at = time.time()
        self._write()
        return False


def _tidy(folder: Path) -> None:
    for path in folder.iterdir():
        with contextlib.suppress(OSError):
            if time.time() - path.stat().st_mtime > KEEP_SECONDS:
                path.unlink()


def _lock(folder: Path, slot: str):
    """The slot's lock file, locked for this run, or None while another run has it."""
    handle = open(folder / f"{slot}.lock", "a+b")
    if meshy_store.try_lock(handle):
        return handle
    handle.close()
    return None


def _free(handle) -> None:
    meshy_store.unlock(handle)
    handle.close()


def _left_behind(folder: Path, slots: list[str], pause):
    """The slot, locked, of a request an ended run left. A run that was just stopped holds on to its own until its last
    call returns, so a record in use is given ENDING_SECONDS to come free."""
    slots = [slot for slot in slots if (folder / f"{slot}.json").is_file()]
    for second in range(ENDING_SECONDS + 1):
        busy = False
        for slot in slots:
            handle = _lock(folder, slot)
            if not handle:
                busy = True
            elif Run(folder / f"{slot}.json").steps:
                return slot, handle
            else:
                _free(handle)
        if not busy:
            break
        if second < ENDING_SECONDS:
            pause(1)
    return None


@contextlib.contextmanager
def claim(key: str, pause=time.sleep):
    """The record for a run of ``key`` (its card, settings and inputs), this run's alone while it lasts: one an ended
    run left behind, else a new one. So cards with the same settings that run at once each make their own. ``pause``
    waits a number of seconds for a record in use, and may raise to give up."""
    folder = meshy_store.state_dir() / "runs"
    folder.mkdir(parents=True, exist_ok=True)
    _tidy(folder)
    name = hashlib.sha256(key.encode()).hexdigest()
    slots = [f"{name}-{n}" for n in range(MAX_AT_ONCE)]
    found = _left_behind(folder, slots, pause)
    if not found:
        slots.sort(key=lambda slot: not (folder / f"{slot}.json").is_file())
        found = next(((slot, handle) for slot in slots if (handle := _lock(folder, slot))), None)
    if not found:
        raise RuntimeError("Too many Meshy cards with the same settings are running; wait for one to finish")
    slot, handle = found
    try:
        with contextlib.suppress(OSError):
            os.utime(folder / f"{slot}.lock")
        yield Run(folder / f"{slot}.json")
    finally:
        _free(handle)
