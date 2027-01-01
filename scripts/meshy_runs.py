"""Local records for unfinished Meshy generations, isolated by account, site, and verified card identity.

A generation is paid for when Meshy starts it, so its record is kept on disk until its result is delivered.
Only card kinds whose host canvas and node identifiers have been verified may auto-resume on the exact same
card and effective inputs (and only when one matching record exists). All other card kinds, legacy records
without card identifiers, and ambiguous matches require explicit manual selection by the user.

Raw canvas and node identifiers are never stored in plain text or sent to Meshy; only cryptographic hashes are
persisted locally. Stdlib only.
"""
from __future__ import annotations

import contextlib
import hashlib
import json
import os
import re
import secrets
import stat
import time
from datetime import datetime, timezone
from pathlib import Path

import meshy_store

KEEP_SECONDS = 30 * 24 * 3600  # how long Meshy answers a repeated request_id with its first task
NOTICE_SECONDS = 24 * 3600
ENDING_SECONDS = 20  # how long a stopped run may take to end: a get_task call and its answer, with some to spare
CONFIRM_TTL_SECONDS = 15 * 60  # one-time new-run confirmation code validity for built-in cards
NONCE_KEEP_SECONDS = 30 * 24 * 3600

KIND_LABELS = {
    "text": "Text to 3D",
    "image": "Image to 3D",
    "multiview": "Multi-View to 3D",
    "imagegen": "Image",
    "remesh": "Remesh",
    "retexture": "Retexture",
    "rig": "Auto-Rig",
    "animate": "Animate",
}

TOOL_TO_KIND = {
    "text_to_3d_preview": "text",
    "text_to_3d_refine": "text",
    "image_to_3d": "image",
    "multi_image_to_3d": "multiview",
    "text_to_image": "imagegen",
    "image_to_image": "imagegen",
    "remesh_model": "remesh",
    "texture_model": "retexture",
    "rig_model": "rig",
    "text_to_motion": "animate",
    "animate_model": "animate",
}

STATUS_LABELS = {
    "running": "In progress",
    "ready_to_download": "Ready to download",
    "awaiting_next_step": "Step 1 ready (approval required for next paid step)",
    "result_unknown": "Unconfirmed (check workspace)",
    "status_unknown": "Task ID saved (check status again)",
}

SAFE_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,120}$")
CONFIRM_CODE_RE = re.compile(r"^new-[0-9a-f]{8}$")
START_NEW_TOKEN_RE = re.compile(r"^once-[0-9a-f]{16}$")
BUILTIN_KINDS = frozenset({"imagegen", "image", "rig"})
RESERVED_FILES = frozenset({"notices.json", "legacy-refs.json", "confirmations.json", "consumed-nonces.json"})


def account_hash(account: str, site: str) -> str:
    return hashlib.sha256(f"{account}\0{site}".encode("utf-8")).hexdigest()[:24]


def card_hash(account: str, site: str, kind: str, canvas_id: str, node_id: str) -> str:
    payload = f"{account}\0{site}\0{kind}\0{canvas_id}\0{node_id}"
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def input_hash(kind: str, settings, file_hashes: list[str]) -> str:
    payload = json.dumps([kind, settings, file_hashes], sort_keys=True)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def legacy_key_hash(account: str, settings, file_hashes: list[str]) -> str:
    """The exact filename prefix used by pre-v2 run records for this account, settings and inputs."""
    payload = json.dumps([account, settings, file_hashes], sort_keys=True)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _runs_root() -> Path:
    root = meshy_store.state_dir() / "runs"
    root.mkdir(parents=True, exist_ok=True)
    return root


def account_bucket(account: str, site: str) -> Path:
    path = _runs_root() / "accounts" / account_hash(account, site)
    path.mkdir(parents=True, exist_ok=True)
    return path


def uncertain_bucket(site: str) -> Path:
    site_digest = hashlib.sha256(site.encode("utf-8")).hexdigest()[:16]
    path = _runs_root() / "uncertain" / site_digest
    path.mkdir(parents=True, exist_ok=True)
    return path


def _atomic_write(path: Path, data: dict) -> None:
    part = path.with_name(f"{path.name}.{os.getpid()}.{secrets.token_hex(4)}.part")
    part.write_text(json.dumps(data, sort_keys=True), encoding="utf-8")
    part.replace(path)


def _read_json(path: Path) -> dict | None:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return value if isinstance(value, dict) else None


READ_ERROR = ("Could not read saved Meshy tasks. Check local file access and refresh Meshy Recover Task "
              "before trying again.")


def _read_record(path: Path, *, optional: bool = False) -> dict:
    # An enumerated or selected record must still be readable, including after waiting for its lock.
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        if optional:
            return {}
        raise RuntimeError(READ_ERROR) from None
    except (OSError, ValueError):
        raise RuntimeError(READ_ERROR) from None
    if not isinstance(data, dict):
        raise RuntimeError(READ_ERROR)
    return data


def _entries(folder: Path) -> list[Path]:
    # Path.glob can silently turn a scan error into zero matches, allowing a duplicate create.
    try:
        with os.scandir(folder) as entries:
            return [Path(entry.path) for entry in entries]
    except OSError:
        raise RuntimeError(READ_ERROR) from None


def _format_time(ts: float) -> str:
    try:
        return datetime.fromtimestamp(float(ts), tz=timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    except (OSError, OverflowError, ValueError, TypeError):
        return "unknown time"


def _infer_kind(steps: dict) -> str:
    for tool in steps:
        if tool in TOOL_TO_KIND:
            return TOOL_TO_KIND[tool]
    return "unknown"


def valid_task_id(value) -> bool:
    return isinstance(value, str) and bool(value.strip()) and value == value.strip()


def _infer_state(steps: dict, raw_state: str | None = None) -> str:
    if any(not valid_task_id(req.get("task_id")) for req in steps.values()):
        return "result_unknown"
    # Older records used result_unknown for both a lost create reply and an inconclusive poll.
    if raw_state == "result_unknown":
        return "status_unknown"
    return raw_state if raw_state in STATUS_LABELS else "running"


def _lock_path(record_path: Path) -> Path:
    return record_path.with_suffix(".lock")


def _try_lock_file(lock_path: Path):
    handle = open(lock_path, "a+b")
    if meshy_store.try_lock(handle):
        return handle
    handle.close()
    return None


def _free_lock(handle) -> None:
    meshy_store.unlock(handle)
    handle.close()


def _is_active(record_path: Path) -> bool:
    lp = _lock_path(record_path)
    if not lp.is_file():
        return False
    handle = _try_lock_file(lp)
    if handle is None:
        return True
    _free_lock(handle)
    return False


def _tidy_dir(folder: Path) -> None:
    now = time.time()
    for path in _entries(folder):
        if path.name in RESERVED_FILES or path.is_dir():
            continue
        with contextlib.suppress(OSError):
            if now - path.stat().st_mtime > KEEP_SECONDS:
                path.unlink()


class Run:
    """One unfinished run record, either v2 (account+site scoped) or legacy v1 (read-only migration compatible)."""

    def __init__(self, path: Path, *, legacy: bool = False, legacy_refs_dir: Path | None = None, fresh: bool = False):
        self.path = path
        self.archived = path.suffix in (".delivered", ".legacy-delivered")
        self.legacy = legacy
        self._legacy_refs_dir = legacy_refs_dir
        self.version = 1 if legacy else 2
        self.id = f"legacy:{path.stem}" if legacy else path.stem
        self.account_hash: str | None = None
        self.site: str = ""
        self.kind: str = "unknown"
        self.card_key: str | None = None
        self.input_hash: str = ""
        self.expected_steps: list[str] = []
        self.repeatable: bool = False
        self.makes_model: bool = True
        self.summary: dict = {}
        self.created_at: float = 0.0
        self.updated_at: float = 0.0
        self.state: str = "running"
        self.warned_at: float = 0.0
        self.steps: dict[str, dict] = {}
        self._expired_all = False
        self.reservation: contextlib.ExitStack | None = None
        if not fresh:
            self._load()
        self.resumed = bool(self.steps)

    def _load(self) -> None:
        value = _read_record(self.path)
        now = time.time()
        raw_steps = value.get("steps")
        if not isinstance(raw_steps, dict):
            raise RuntimeError(READ_ERROR)
        if self.archived:
            if self.path.suffix == ".delivered" and (value.get("version") != 2 or value.get("id") != self.path.stem):
                raise RuntimeError(READ_ERROR)
            if self.path.suffix == ".legacy-delivered" and (value.get("version", 1) != 1 or
                                                          "account_hash" in value or "site" in value):
                raise RuntimeError(READ_ERROR)
            self.snapshot = hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()
            # Select the original delivered step before filtering by age. Never substitute a preview.
            self.result_tool = next((t for t in ("text_to_3d_refine", "animate_model") if t in raw_steps),
                                    next(iter(raw_steps), None))
        for tool, req in raw_steps.items():
            if not isinstance(req, dict):
                raise RuntimeError(READ_ERROR)
            try:
                age = now - float(req["at"])
            except (KeyError, TypeError, ValueError, OverflowError):
                raise RuntimeError(READ_ERROR) from None
            if age < KEEP_SECONDS:
                self.steps[tool] = req
        self._expired_all = bool(raw_steps) and not self.steps
        if self.legacy or value.get("version") != 2:
            self.legacy = True
            self.version = 1
            self.id = f"legacy:{self.path.stem}"
            self.card_key = None  # Never fabricate a card identifier for legacy records.
            self.warned_at = float(value.get("warned_at") or 0.0)
            self.kind = _infer_kind(self.steps)
            times = [float(req["at"]) for req in self.steps.values() if isinstance(req.get("at"), (int, float))]
            self.created_at = min(times) if times else 0.0
            self.updated_at = max(times) if times else self.created_at
            self.state = _infer_state(self.steps)
            self.summary = {
                "label": KIND_LABELS.get(self.kind, self.kind),
                "detail": "legacy record",
                "output_kind": "image" if self.kind == "imagegen" else "mesh",
            }
            return
        self.version = 2
        self.id = str(value.get("id") or self.path.stem)
        self.account_hash = value.get("account_hash")
        self.site = str(value.get("site") or "")
        self.kind = str(value.get("kind") or _infer_kind(self.steps))
        self.card_key = value.get("card_key") if isinstance(value.get("card_key"), str) and value.get("card_key") else None
        self.input_hash = str(value.get("input_hash") or "")
        self.expected_steps = list(value.get("expected_steps") or [])
        self.repeatable = bool(value.get("repeatable"))
        self.makes_model = bool(value.get("makes_model", True))
        self.summary = dict(value.get("summary") or {})
        self.created_at = float(value.get("created_at") or 0.0)
        self.updated_at = float(value.get("updated_at") or self.created_at)
        self.state = _infer_state(self.steps, value.get("state"))

    def is_expired(self) -> bool:
        if self._expired_all:
            return True
        if not self.steps:
            return True
        now = time.time()
        return all(now - float(req.get("at") or 0.0) >= KEEP_SECONDS for req in self.steps.values())

    def has_unconfirmed_step(self) -> bool:
        return any(not valid_task_id(req.get("task_id")) for req in self.steps.values())

    def latest_task_id(self) -> str:
        task_id = ""
        for req in self.steps.values():
            if isinstance(req.get("task_id"), str) and req["task_id"]:
                task_id = req["task_id"]
        return task_id

    def _write(self) -> None:
        self.updated_at = time.time()
        if self.legacy:
            # Never add card_key or v2 schema fields to a legacy record.
            _atomic_write(self.path, {"warned_at": self.warned_at, "steps": self.steps})
            return
        _atomic_write(self.path, {
            "version": 2,
            "id": self.id,
            "account_hash": self.account_hash,
            "site": self.site,
            "kind": self.kind,
            "card_key": self.card_key,
            "input_hash": self.input_hash,
            "expected_steps": self.expected_steps,
            "repeatable": self.repeatable,
            "makes_model": self.makes_model,
            "summary": self.summary,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "state": self.state,
            "steps": self.steps,
        })

    def save(self, tool: str, **request) -> None:
        """Persist a step's request or confirmed task_id, keeping its original timestamp."""
        now = time.time()
        request["at"] = self.steps.get(tool, {}).get("at") or now
        if not self.created_at:
            self.created_at = request["at"]
        if request.get("task_id") and self.state == "result_unknown":
            self.state = "running"
        if self.steps.get(tool) != request:
            self.steps[tool] = request
            self._write()
            if self.reservation is not None:
                # The task record and its own lock now protect subsequent clicks.
                self.reservation.close()
                self.reservation = None

    def set_state(self, state: str) -> None:
        if not self.archived and self.state != state:
            # The required status check could not include texture approval. Keep the
            # confirmed preview available even after the card acknowledges its download.
            if (self.state == "status_unknown" and state == "awaiting_next_step"
                    and self.expected_steps == ["text_to_3d_preview", "text_to_3d_refine"]
                    and set(self.steps) == {"text_to_3d_preview"}):
                self.summary["retry_second"] = True
            self.state = state
            if not self.legacy:
                self._write()

    def drop(self, tool: str) -> None:
        names = list(self.steps)
        if tool in names:
            for name in names[names.index(tool):]:
                del self.steps[name]
            self._write()

    def drop_pending(self, tool: str) -> None:
        """Discard only an unsent or explicitly rejected create. Its paid predecessor stays retryable."""
        if tool not in self.steps or self.steps[tool].get("task_id"):
            return
        del self.steps[tool]
        if self.steps and tool in ("text_to_3d_refine", "animate_model"):
            self.summary["retry_second"] = True
            self.state = "awaiting_next_step"
        self._write()

    def retry_second_step(self, task_id: str) -> bool:
        """Only a terminal failure of a known second task can return us to step one."""
        if self.archived or self.legacy or self.has_unconfirmed_step():
            return False
        for first, second in (("text_to_3d_preview", "text_to_3d_refine"), ("text_to_motion", "animate_model")):
            if self.steps.get(first, {}).get("task_id") and self.steps.get(second, {}).get("task_id") == task_id:
                del self.steps[second]  # On disk the keys are sorted, not necessarily in step order.
                self.summary["retry_second"] = True
                self.state = "awaiting_next_step"
                self._write()
                return True
        return False

    def drop_task(self, task_id: str) -> None:
        for tool in [tool for tool, req in self.steps.items() if req.get("task_id") == task_id]:
            self.drop(tool)

    def check_image_count(self, task_id: str, count: int) -> None:
        """Keep a partial download or a shorter retry from closing an entire image task."""
        if len(self.steps) != 1 or self.latest_task_id() != task_id:
            raise RuntimeError("The saved picture task changed. Refresh and retry.")
        step = next(iter(self.steps.values()))
        if "image_count" in step:
            if step["image_count"] != count:
                raise RuntimeError("Meshy returned a different number of pictures. Retry the saved task.")
        elif not self.archived:
            # Save before the first fetch. Old archives have no count and must stay read-only.
            step["image_count"] = count
            self._write()

    def delivery_receipt(self, bucket: Path) -> str:
        """Bind the adapter's local acknowledgement to this account, record and exact saved steps."""
        kind = "mesh"
        if self.kind == "imagegen":
            count = next(iter(self.steps.values())).get("image_count")
            kind = f"image:{count}" if count else "image"
        snapshot = json.dumps([bucket.name, self.id, self.kind, self.steps], sort_keys=True)
        return kind + ":" + hashlib.sha256(snapshot.encode()).hexdigest()

    def mark_delivered(self, bucket: Path, receipt: str) -> None:
        # An old adapter could acknowledge only the first picture. Do not close an unfinished
        # image task until this worker has recorded the number to deliver.
        incomplete = self.kind == "imagegen" and not self.archived and not any(
            step.get("image_count") for step in self.steps.values())
        if incomplete or not self.steps or self.has_unconfirmed_step() or receipt != self.delivery_receipt(bucket):
            raise ValueError("The saved task changed before delivery. Refresh Meshy Recover Task.")
        # A rechecked preview or a failed refine still needs separate texture approval.
        if self.summary.get("retry_second") and set(self.steps) == {"text_to_3d_preview"}:
            return
        # An adapter return does not prove Canvas imported the file. Keep an explicit, download-only
        # retry under the same ID until normal expiry, outside *.json listing and auto-resume.
        if self.path.suffix == ".json":
            suffix = ".legacy-delivered" if self.legacy else ".delivered"
            self.path.replace(bucket / (self.path.stem + suffix))
            if self.legacy:
                _remove_legacy_ref(bucket, self.id)

    def forget(self) -> None:
        self.steps = {}
        self.warned_at = 0.0
        self.path.unlink(missing_ok=True)
        if self.legacy and self._legacy_refs_dir is not None:
            _remove_legacy_ref(self._legacy_refs_dir, self.id)

    def describe(self, *, active: bool = False) -> dict:
        type_label = KIND_LABELS.get(self.kind, self.kind)
        status_label = "In progress (active)" if active else STATUS_LABELS.get(self.state, self.state)
        created = _format_time(self.created_at or self.updated_at)
        detail = str(self.summary.get("detail") or "").strip()
        task_id = self.latest_task_id()
        short_id = task_id[-12:] if task_id else self.id[-10:]
        parts = [type_label, created, status_label]
        if detail:
            parts.append(detail[:40])
        parts.append(short_id)
        if self.legacy:
            parts.append("legacy")
        return {
            "id": self.id,
            "kind": self.kind,
            "type_label": type_label,
            "state": self.state,
            "status_label": status_label,
            "created_at": created,
            "created_ts": self.created_at,
            "updated_ts": self.updated_at,
            "detail": detail,
            "output_kind": self.summary.get("output_kind", "image" if self.kind == "imagegen" else "mesh"),
            "task_id": task_id,
            "legacy": self.legacy,
            "active": active,
            "awaiting_next_step": self.state == "awaiting_next_step",
            "result_unknown": self.has_unconfirmed_step(),
            "label": " · ".join(parts),
        }


# --- Free-plan warning ledger (separate from unfinished paid task records) -----------------------------------------

def warned(bucket: Path, notice_key: str) -> bool:
    """Whether the Free-plan download warning was shown for this key in the last day."""
    path = bucket / "notices.json"
    notices = _read_json(path) or {}
    now = time.time()
    prev = notices.get(notice_key)
    if isinstance(prev, (int, float)) and now - prev < NOTICE_SECONDS:
        return True
    pruned = {k: v for k, v in notices.items() if isinstance(v, (int, float)) and now - v < NOTICE_SECONDS}
    pruned[notice_key] = now
    _atomic_write(path, pruned)
    return False


# --- One-shot confirmation codes and nonces ------------------------------------------------------------------------

@contextlib.contextmanager
def _short_lock(lock_path: Path, timeout: float = 5.0):
    deadline = time.monotonic() + timeout
    handle = None
    while handle is None:
        handle = _try_lock_file(lock_path)
        if handle is None:
            if time.monotonic() >= deadline:
                raise RuntimeError("Local confirmation store is busy; try again in a moment")
            time.sleep(0.05)
    try:
        yield
    finally:
        _free_lock(handle)


def issue_confirm_new(bucket: Path, *, account_digest: str, site: str, kind: str, ih: str) -> str:
    """Issue a short-lived, single-use confirmation code bound to (account, site, kind, input_hash)."""
    path = bucket / "confirmations.json"
    with _short_lock(bucket / "confirmations.lock"):
        data = _read_json(path) or {}
        now = time.time()
        pruned = {
            k: v for k, v in data.items()
            if isinstance(v, dict) and now - float(v.get("issued_at") or 0.0) <= CONFIRM_TTL_SECONDS
        }
        code = f"new-{secrets.token_hex(4)}"
        while code in pruned:
            code = f"new-{secrets.token_hex(4)}"
        pruned[code] = {
            "account_hash": account_digest,
            "site": site,
            "kind": kind,
            "input_hash": ih,
            "issued_at": now,
            "consumed": False,
        }
        if len(pruned) > 32:
            keep = sorted(pruned.items(), key=lambda kv: float(kv[1].get("issued_at") or 0.0), reverse=True)[:32]
            pruned = dict(keep)
        _atomic_write(path, pruned)
    return code


def consume_confirm_new(bucket: Path, code: str, *, account_digest: str, site: str, kind: str, ih: str) -> None:
    """Atomically validate and consume a worker-issued one-time new-run confirmation code."""
    clean = code.strip() if isinstance(code, str) else ""
    if not CONFIRM_CODE_RE.fullmatch(clean):
        raise ValueError(
            "That one-time new-run code is not valid. Clear One-time new-run code for normal runs, "
            "or run with it empty to receive a fresh code."
        )
    path = bucket / "confirmations.json"
    with _short_lock(bucket / "confirmations.lock"):
        data = _read_json(path) or {}
        entry = data.get(clean)
        now = time.time()
        if not isinstance(entry, dict):
            raise ValueError(
                "That one-time new-run code is not valid or has expired. Clear One-time new-run code, "
                "or run with it empty to receive a fresh code."
            )
        if entry.get("consumed"):
            raise ValueError(
                f"That one-time new-run code ({clean}) has already been used. Nothing new was started or charged: "
                "clear One-time new-run code, or open Meshy Recover Task to finish an unfinished task."
            )
        if now - float(entry.get("issued_at") or 0.0) > CONFIRM_TTL_SECONDS:
            raise ValueError(
                f"That one-time new-run code ({clean}) has expired. Clear One-time new-run code, "
                "or run with it empty to receive a fresh code."
            )
        if (entry.get("account_hash") != account_digest or entry.get("site") != site
                or entry.get("kind") != kind or entry.get("input_hash") != ih):
            raise ValueError(
                f"That one-time new-run code ({clean}) does not match this account, card type, or settings. "
                "Nothing new was started or charged."
            )
        entry["consumed"] = True
        entry["consumed_at"] = now
        _atomic_write(path, data)


def issue_start_new_token(account: str, site: str, *, kind: str, target: str) -> str:
    """Issue a short-lived, single-use Start new once token bound to the account, site, canvas and card."""
    if kind not in KIND_LABELS:
        raise ValueError(f"Unsupported Meshy card type for new-run confirmation: {kind}")
    bucket = account_bucket(account, site)
    acct_digest = account_hash(account, site)
    path = bucket / "confirmations.json"
    with _short_lock(bucket / "confirmations.lock"):
        data = _read_json(path) or {}
        now = time.time()
        pruned = {
            k: v for k, v in data.items()
            if isinstance(v, dict) and now - float(v.get("issued_at") or 0.0) <= CONFIRM_TTL_SECONDS
        }
        token = f"once-{secrets.token_hex(8)}"
        while token in pruned:
            token = f"once-{secrets.token_hex(8)}"
        pruned[token] = {
            "type": "start_new",
            "target": target,
            "account_hash": acct_digest,
            "site": site,
            "kind": kind,
            "issued_at": now,
            "consumed": False,
        }
        if len(pruned) > 64:
            keep = sorted(pruned.items(), key=lambda kv: float(kv[1].get("issued_at") or 0.0), reverse=True)[:64]
            pruned = dict(keep)
        _atomic_write(path, pruned)
    return token


def consume_start_new_token(bucket: Path, token: str, *, account_digest: str, site: str, kind: str,
                            target: str | None) -> None:
    """Atomically validate and consume a worker-issued Start new once token bound to the account, site, canvas and card."""
    clean = token.strip() if isinstance(token, str) else ""
    if not START_NEW_TOKEN_RE.fullmatch(clean):
        raise ValueError(
            "That one-time new-run authorization is not valid for the current Meshy account and card. "
            "Nothing new was started or charged: check Start new once again if you want to start a new paid run."
        )
    path = bucket / "confirmations.json"
    with _short_lock(bucket / "confirmations.lock"):
        data = _read_json(path) or {}
        entry = data.get(clean)
        now = time.time()
        if not isinstance(entry, dict) or entry.get("type") != "start_new":
            raise ValueError(
                "That one-time new-run authorization is not valid for the current Meshy account and site. "
                "Nothing new was started or charged: check Start new once again if you want to start a new paid run."
            )
        if entry.get("consumed"):
            raise ValueError(
                "That one-time new-run authorization has already been used. Nothing new was started or charged: "
                "check Start new once again if you want to start a new paid run."
            )
        if now - float(entry.get("issued_at") or 0.0) > CONFIRM_TTL_SECONDS:
            raise ValueError(
                "That one-time new-run authorization has expired. Nothing new was started or charged: "
                "check Start new once again if you want to start a new paid run."
            )
        if (entry.get("account_hash") != account_digest or entry.get("site") != site
                or entry.get("kind") != kind or not target or entry.get("target") != target):
            raise ValueError(
                "That one-time new-run authorization does not match the current Meshy account, site or card. "
                "Nothing new was started or charged."
            )
        entry["consumed"] = True
        entry["consumed_at"] = now
        _atomic_write(path, data)


def consume_one_shot_nonce(bucket: Path, token: str, *, scope: str) -> None:
    """Atomically record a client-generated one-shot confirmation nonce so it can never be replayed."""
    clean = token.strip() if isinstance(token, str) else ""
    if not clean or len(clean) > 128 or "{{" in clean or "}}" in clean:
        raise ValueError("A fresh one-time confirmation is required before proceeding.")
    path = bucket / "consumed-nonces.json"
    key = f"{scope}:{hashlib.sha256(clean.encode('utf-8')).hexdigest()[:32]}"
    with _short_lock(bucket / "consumed-nonces.lock"):
        data = _read_record(path, optional=True)
        now = time.time()
        if any(type(v) not in (float, int) or not 0 < v <= now for v in data.values()):
            raise RuntimeError(READ_ERROR)
        pruned = {k: v for k, v in data.items() if now - v < NONCE_KEEP_SECONDS}
        if key in pruned:
            raise ValueError(
                "That one-time confirmation has already been used. Nothing new was started or charged: "
                "confirm again explicitly if you want to proceed."
            )
        pruned[key] = now
        _atomic_write(path, pruned)


# --- Legacy record index (account-scoped, never fabricates card_key) -----------------------------------------------

def _read_legacy_refs(bucket: Path) -> dict:
    return _read_record(bucket / "legacy-refs.json", optional=True)


def _write_legacy_refs(bucket: Path, refs: dict) -> None:
    _atomic_write(bucket / "legacy-refs.json", refs)


def _remove_legacy_ref(bucket: Path, legacy_id: str) -> None:
    refs = _read_legacy_refs(bucket)
    if legacy_id in refs:
        refs.pop(legacy_id, None)
        _write_legacy_refs(bucket, refs)


def link_legacy_matches(account: str, site: str, kind: str, settings, file_hashes: list[str]) -> list[str]:
    """Find pre-v2 legacy records cryptographically matching this exact account, settings and inputs, and link them
    into this account's legacy index without modifying the legacy files or fabricating card identifiers."""
    root = _runs_root()
    prefix = legacy_key_hash(account, settings, file_hashes)
    bucket = account_bucket(account, site)
    refs = _read_legacy_refs(bucket)
    matched: list[str] = []
    changed = False
    for path in sorted(p for p in _entries(root) if p.match(f"{prefix}-*.json")):
        rec = Run(path, legacy=True, legacy_refs_dir=bucket)
        if not rec.steps or rec.is_expired():
            continue
        matched.append(rec.id)
        if rec.id not in refs:
            refs[rec.id] = {
                "stem": path.stem,
                "kind": rec.kind if rec.kind != "unknown" else kind,
                "linked_at": time.time(),
            }
            changed = True
    if changed:
        _write_legacy_refs(bucket, refs)
    return matched


# --- Listing records for manual selection UI -----------------------------------------------------------------------

# Recent selections are opaque, scoped to a partition and bound to the exact archived record.
# No index or new timestamp is written. The list and the locked reader use the same eligibility rules.
def _archive_paths(bucket: Path):
    for path in _entries(bucket):
        if path.suffix in (".delivered", ".legacy-delivered") and SAFE_ID_RE.fullmatch(path.stem):
            key = hashlib.sha256(f"{bucket.name}/{path.name}".encode()).hexdigest()
            yield f"recent:{key}", path


def _recent_record(path: Path, site: str) -> tuple[Run, float] | None:
    try:
        info = path.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise RuntimeError(READ_ERROR)
        # Ambiguous names must never redirect an archived selection to a pending run.
        try:
            path.with_suffix(".json").lstat()
        except FileNotFoundError:
            pass
        else:
            return None
        run = Run(path)
    except (OSError, TypeError, ValueError, OverflowError):
        raise RuntimeError(READ_ERROR) from None
    if run.legacy != (path.suffix == ".legacy-delivered"):
        return None
    if not run.legacy and (run.account_hash != path.parent.name or run.site != site):
        return None
    if run.result_tool not in run.steps or run.is_expired() or run.has_unconfirmed_step() or run.kind not in KIND_LABELS:
        return None
    if any(TOOL_TO_KIND.get(tool) != run.kind or not isinstance(req.get("task_id"), str)
           or not req["task_id"].strip() or not 0 < float(req["at"]) <= time.time()
           for tool, req in run.steps.items()):
        return None
    if run.kind == "animate" and "animate_model" not in run.steps:
        return None
    if len(run.steps) > 1 and run.kind not in ("text", "animate"):
        return None
    return run, float(run.steps[run.result_tool]["at"])


def list_recent(account: str, site: str) -> list[dict]:
    if not account or not site:
        raise ValueError("Sign in to a confirmed account before listing recent results.")
    items = []
    for key, path in _archive_paths(account_bucket(account, site)):
        record = _recent_record(path, site)
        if record:
            run, at = record
            label = f"{KIND_LABELS[run.kind]} · Task step {_format_time(at)} · #{key[-10:]}"
            items.append((at, key + ":" + run.snapshot, label))
    return [{"id": key, "label": label} for _, key, label in sorted(items, reverse=True)]


def _bucket_runs(bucket: Path) -> list[Run]:
    out: list[Run] = []
    for path in sorted(_entries(bucket)):
        if not path.match("*.json") or path.name in RESERVED_FILES:
            continue
        rec = Run(path, legacy=False)
        if rec.steps and not rec.is_expired():
            out.append(rec)
    return out


def list_records(account: str | None, site: str, *, kind: str = "all") -> list[dict]:
    """List unfinished or undelivered records strictly for this confirmed account and site."""
    if not account:
        return []
    bucket = account_bucket(account, site)
    acct_digest = account_hash(account, site)
    items: list[dict] = []

    for rec in _bucket_runs(bucket):
        if rec.account_hash != acct_digest or rec.site != site:
            continue
        if kind != "all" and rec.kind != kind:
            continue
        items.append(rec.describe(active=_is_active(rec.path)))

    refs = _read_legacy_refs(bucket)
    root = _runs_root()
    stale = []
    for legacy_id, meta in refs.items():
        stem = meta.get("stem") if isinstance(meta, dict) else None
        if not isinstance(stem, str) or not SAFE_ID_RE.fullmatch(stem):
            stale.append(legacy_id)
            continue
        path = root / f"{stem}.json"
        if not path.is_file():
            stale.append(legacy_id)
            continue
        rec = Run(path, legacy=True, legacy_refs_dir=bucket)
        if not rec.steps or rec.is_expired():
            stale.append(legacy_id)
            continue
        if kind != "all" and rec.kind != kind:
            continue
        items.append(rec.describe(active=_is_active(path)))
    if stale:
        for sid in stale:
            refs.pop(sid, None)
        _write_legacy_refs(bucket, refs)

    items.sort(key=lambda item: (item["updated_ts"], item["id"]), reverse=True)
    return items


# --- Locking and claiming records ----------------------------------------------------------------------------------

def _acquire_with_wait(record_path: Path, pause, *, max_wait: int = ENDING_SECONDS):
    lp = _lock_path(record_path)
    for second in range(max_wait + 1):
        handle = _try_lock_file(lp)
        if handle is not None:
            return handle
        if second < max_wait:
            pause(1)
    return None


def _new_record_id() -> str:
    stamp = datetime.fromtimestamp(time.time(), tz=timezone.utc).strftime("%Y%m%d_%H%M%S")
    return f"rec_{stamp}_{secrets.token_hex(4)}"


def _create_fresh(bucket: Path, *, account_digest: str | None, site: str, kind: str, card_key: str | None,
                  ih: str, expected_steps: list[str], repeatable: bool, makes_model: bool, summary: dict):
    rec_id = _new_record_id()
    path = bucket / f"{rec_id}.json"
    handle = _try_lock_file(_lock_path(path))
    if handle is None:
        raise RuntimeError("Could not lock a new local run record; try again")
    for candidate in (path, path.with_suffix(".delivered")):
        try:
            candidate.lstat()
        except FileNotFoundError:
            continue
        except OSError:
            _free_lock(handle)
            raise RuntimeError(READ_ERROR) from None
        _free_lock(handle)
        raise RuntimeError("A saved task already uses this local ID. Try again.")
    run = Run(path, fresh=True)
    run.id = rec_id
    run.account_hash = account_digest
    run.site = site
    run.kind = kind
    run.card_key = card_key
    run.input_hash = ih
    run.expected_steps = list(expected_steps)
    run.repeatable = repeatable
    run.makes_model = makes_model
    run.summary = dict(summary)
    run.created_at = time.time()
    run.updated_at = run.created_at
    run.state = "running"
    run.resumed = False
    return run, handle


def _ambiguity_message(matches: list[Run], kind: str, confirm_code: str = "") -> str:
    first = matches[0].describe()
    is_builtin = kind in BUILTIN_KINDS
    if is_builtin:
        new_hint = (
            f" To pay for a new generation instead, enter {confirm_code} in One-time new-run code (valid once)."
            if confirm_code
            else ""
        )
        builtin_rec = f" (or enter {first['id']} in Recover saved task ID)"
    else:
        new_hint = " To pay for a new generation instead, check Start new once (this run only)."
        builtin_rec = ""
    if len(matches) == 1:
        return (
            f"An unfinished Meshy {first['type_label']} task ({first['id']}, {first['created_at']}, "
            f"{first['status_label']}) with these settings is already saved for this account. "
            f"Nothing new was started or charged. Open Meshy Recover Task to select and finish it{builtin_rec}.{new_hint}"
        )
    return (
        f"Multiple unfinished Meshy {KIND_LABELS.get(kind, kind)} tasks ({len(matches)}) with these settings "
        "are saved for this account. Nothing new was started or charged. Open Meshy Recover Task to select "
        f"which one to finish.{new_hint}"
    )


@contextlib.contextmanager
def prepare_run(
    *,
    account: str | None,
    account_uncertain: bool,
    site: str,
    kind: str,
    card_key: str | None,
    settings,
    file_hashes: list[str],
    expected_steps: list[str],
    repeatable: bool,
    makes_model: bool,
    summary: dict,
    confirm_new: str = "",
    start_new_token: str = "",
    start_new_target: str | None = None,
    pause=time.sleep,
):
    """Prepare a run record for a card execution.

    - Only a confirmed account + site with a verified ``card_key`` (currently text only) and a single matching
      unfinished record with the same effective inputs auto-resumes.
    - Explicit new-run overrides require a single-use ``confirm_new`` code (built-in cards) or one-shot
      ``start_new_token`` nonce (custom cards), atomically consumed before creating. Bare persistent booleans
      are never accepted.
    - When recovery is ambiguous and no fresh one-shot override is supplied, raises before any paid call.
    """
    ih = input_hash(kind, settings, file_hashes)
    clean_confirm = confirm_new.strip() if isinstance(confirm_new, str) else ""
    clean_token = start_new_token.strip() if isinstance(start_new_token, str) else ""

    if not account or not site or account_uncertain:
        raise RuntimeError("Sign in to a confirmed Meshy account before starting a generation.")
    bucket = account_bucket(account, site)
    _tidy_dir(bucket)
    acct_digest = account_hash(account, site)

    explicit_new = False
    if clean_confirm:
        consume_confirm_new(bucket, clean_confirm, account_digest=acct_digest, site=site, kind=kind, ih=ih)
        explicit_new = True
    elif clean_token:
        consume_start_new_token(bucket, clean_token, account_digest=acct_digest, site=site, kind=kind,
                                target=start_new_target)
        explicit_new = True

    # Reserve the card before scanning. A second dispatch must not also see an empty bucket
    # while the first is still checking the balance or uploading its inputs.
    with contextlib.ExitStack() as reservation:
        claims = bucket / "claims"
        claims.mkdir(exist_ok=True)
        claim = _try_lock_file(claims / f"{card_key or ih}.lock")
        if claim is None:
            raise RuntimeError("A run for this card is already in progress. Wait for it to finish.")
        reservation.callback(_free_lock, claim)
        with _claim_run(bucket, account, acct_digest, site, kind, card_key, ih, settings, file_hashes,
                        expected_steps, repeatable, makes_model, summary, explicit_new, pause) as run:
            if run.resumed:
                reservation.close()
            else:
                run.reservation = reservation
            yield run, bucket


@contextlib.contextmanager
def _claim_run(bucket, account, acct_digest, site, kind, card_key, ih, settings, file_hashes,
               expected_steps, repeatable, makes_model, summary, explicit_new, pause):
    if not explicit_new:
        legacy_ids = link_legacy_matches(account, site, kind, settings, file_hashes)
        if legacy_ids:
            if kind in BUILTIN_KINDS:
                code = issue_confirm_new(bucket, account_digest=acct_digest, site=site, kind=kind, ih=ih)
                override_hint = f"enter {code} in One-time new-run code (valid once)."
            else:
                override_hint = "check Start new once (this run only)."
            raise RuntimeError(
                f"Found an unfinished task from an earlier version ({legacy_ids[0]}). "
                "Nothing new was started or charged. Open Meshy Recover Task to select and finish it "
                f"without paying again, or {override_hint}"
            )

    records = [r for r in _bucket_runs(bucket) if r.account_hash == acct_digest and r.site == site]

    # Branch A: Verified card identity (currently text only).
    if card_key is not None and not explicit_new:
        card_matches = [r for r in records if r.kind == kind and r.card_key == card_key and r.input_hash == ih]
        if len(card_matches) > 1:
            raise RuntimeError(
                f"Multiple unfinished Meshy {KIND_LABELS.get(kind, kind)} tasks match this card. "
                "Nothing new was started or charged. Open Meshy Recover Task to select which one to finish, "
                "or check Start new once (this run only)."
            )
        if len(card_matches) == 1:
            target = card_matches[0]
            handle = _acquire_with_wait(target.path, pause)
            if handle is None:
                raise RuntimeError("A run for this card is already in progress. Wait for it to finish, or stop it first.")
            try:
                reloaded = Run(target.path, legacy=False)
                if (reloaded.legacy or reloaded.id != target.id or reloaded.account_hash != acct_digest
                        or reloaded.site != site or reloaded.kind != kind or reloaded.card_key != card_key
                        or reloaded.input_hash != ih or reloaded.is_expired()):
                    raise RuntimeError("The saved task changed. Refresh Meshy Recover Task.")
                yield reloaded
                return
            finally:
                _free_lock(handle)

        # Check for unidentified records (card_key is None) with the same inputs on this account.
        unidentified = [r for r in records if r.kind == kind and r.card_key is None and r.input_hash == ih]
        if unidentified:
            code = issue_confirm_new(bucket, account_digest=acct_digest, site=site, kind=kind, ih=ih)
            raise RuntimeError(_ambiguity_message(unidentified, kind, code))

    # Branch B: Unverified card kind or missing/invalid card ID (never auto-resume by params).
    elif card_key is None and not explicit_new:
        input_matches = [r for r in records if r.kind == kind and r.input_hash == ih]
        if input_matches:
            code = issue_confirm_new(bucket, account_digest=acct_digest, site=site, kind=kind, ih=ih)
            raise RuntimeError(_ambiguity_message(input_matches, kind, code))

    run, handle = _create_fresh(
        bucket,
        account_digest=acct_digest,
        site=site,
        kind=kind,
        card_key=card_key,
        ih=ih,
        expected_steps=expected_steps,
        repeatable=repeatable,
        makes_model=makes_model,
        summary=summary,
    )
    try:
        yield run
    finally:
        if not run.steps:
            run.forget()
        _free_lock(handle)


@contextlib.contextmanager
def open_for_recovery(
    *,
    account: str | None,
    site: str,
    recovery_id: str,
    expected_kind: str | None = None,
    allow_delivered: bool = False,
    pause=time.sleep,
):
    """Open a specific unfinished record for strict manual recovery under the current confirmed account and site."""
    rec_id = recovery_id.strip() if isinstance(recovery_id, str) else ""
    if not rec_id:
        raise ValueError("Select an unfinished Meshy task to recover")
    if not account:
        raise ValueError("Sign in to a confirmed Meshy account before recovering a saved task")

    bucket = account_bucket(account, site)
    acct_digest = account_hash(account, site)

    if rec_id.startswith("recent:"):
        key, _, snapshot = rec_id.rpartition(":")
        matches = [p for candidate, p in _archive_paths(bucket) if candidate == key]
        if not site or expected_kind or not allow_delivered or len(matches) != 1:
            raise ValueError("Recent result not found for this account and site. Refresh and select again.")
        path = matches[0]
        handle = _acquire_with_wait(path, pause)
        if handle is None:
            raise RuntimeError("That result is in use. Refresh and select it again.")
        try:
            record = _recent_record(path, site)
            if not record or record[0].snapshot != snapshot:
                raise ValueError("That recent result changed or expired. Refresh and select again.")
            yield record[0], bucket
        finally:
            _free_lock(handle)
        return

    if rec_id.startswith("legacy:"):
        stem = rec_id[len("legacy:"):]
        refs = _read_legacy_refs(bucket)
        if not SAFE_ID_RE.fullmatch(stem):
            raise ValueError("That saved task was not found under the current Meshy account and site")
        path = _runs_root() / f"{stem}.json"
        archived = bucket / f"{stem}.legacy-delivered"
        if allow_delivered and archived.is_file() and (rec_id not in refs or not path.is_file()):
            path = archived
        elif rec_id not in refs:
            raise ValueError("That saved task was not found under the current Meshy account and site")
        if not path.is_file():
            _remove_legacy_ref(bucket, rec_id)
            raise ValueError("That saved task has expired or is no longer available")
        is_legacy = True
    else:
        if not SAFE_ID_RE.fullmatch(rec_id):
            raise ValueError("That saved task ID is not valid")
        path = bucket / f"{rec_id}.json"
        if allow_delivered and not path.is_file():
            path = bucket / f"{rec_id}.delivered"
        if not path.is_file():
            raise ValueError("That saved task was not found under the current Meshy account and site")
        is_legacy = False

    probe = Run(path, legacy=is_legacy, legacy_refs_dir=bucket if is_legacy else None)
    if not is_legacy and (probe.account_hash != acct_digest or probe.site != site):
        raise ValueError("That saved task does not belong to the current Meshy account and site")
    if not probe.steps or probe.is_expired():
        raise ValueError("That saved task has expired or is no longer available")
    if expected_kind and probe.kind != expected_kind:
        raise ValueError(
            f"That saved task is a {KIND_LABELS.get(probe.kind, probe.kind)} task, not "
            f"{KIND_LABELS.get(expected_kind, expected_kind)}. Recover it from Meshy Recover Task"
        )

    handle = _acquire_with_wait(path, pause)
    if handle is None:
        raise RuntimeError("That task is already running right now. Wait for it to finish, or stop it first.")
    try:
        reloaded = Run(path, legacy=is_legacy, legacy_refs_dir=bucket if is_legacy else None)
        wrong_owner = not is_legacy and (reloaded.account_hash != acct_digest or reloaded.site != site)
        if reloaded.id != rec_id or reloaded.legacy != is_legacy or wrong_owner:
            raise ValueError("That saved task does not belong to the current Meshy account and site")
        if not reloaded.steps or reloaded.is_expired():
            raise ValueError("That saved task already finished or has expired")
        reloaded.resumed = True
        yield reloaded, bucket
    finally:
        _free_lock(handle)
