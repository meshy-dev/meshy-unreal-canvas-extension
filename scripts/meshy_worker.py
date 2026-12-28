"""Unreal Canvas worker for Meshy: runs each Canvas job against Meshy's hosted MCP server.

Jobs (the worker spec maps each service schema to one): ``image`` (image to 3D from one picture), ``multiview``
(two to four views of one object),
``text`` (text to 3D: a preview, then a texture when asked), ``imagegen`` (text to image, or image to image with a
reference picture), ``rig`` (auto-rig a character this extension made), ``animate`` (play library actions or a motion
made from words on a rigged character), ``animations`` (search the animation library, for the Animate card's
settings), ``remesh``, ``retexture``, ``login`` and ``status``. A job's fields are what its schema's
``transport.inputs`` rendered, plus ``out_dir``.
A paid task is on record until its result is downloaded (meshy_runs), so a run that ends early is picked up by the next.
Stdlib only; ``_worker_host`` comes from Unreal Canvas on PYTHONPATH.
"""
from __future__ import annotations

import contextlib
import hashlib
import json
import re
import struct
import time
import uuid
from pathlib import Path
from urllib.error import URLError
from urllib.parse import urlsplit
from urllib.request import Request, urlopen

import meshy_auth
import meshy_runs
import meshy_store
from meshy_mcp import INVALID_PARAMS, Client, NetworkError, RpcError, ToolError, ToolUnavailable

WAIT_SECONDS = 10  # get_task answers as soon as the task finishes, or after this long; Stop is checked in between
POLL_SECONDS = 3  # the least time between two get_task calls
TASK_TIMEOUT = 30 * 60
NETWORK_PATIENCE = 120  # ride out an outage this long before giving up on a finished model's download link
UNKNOWN_PATIENCE = 120  # and a task Meshy cannot say it started
CREATE_TRIES = 4
IMAGE_FORMATS = {".png": "png", ".jpg": "jpg", ".jpeg": "jpeg", ".webp": "webp"}
MODEL_FORMATS = {".glb": "glb", ".gltf": "gltf", ".obj": "obj", ".fbx": "fbx", ".stl": "stl"}
MAX_BYTES = {"image": 20_000_000, "model": 104_857_600}
IMAGE_MAGIC = ((b"\x89PNG", ".png"), (b"\xff\xd8\xff", ".jpg"), (b"RIFF", ".webp"))
ASPECT_RATIOS = ("1:1", "16:9", "9:16", "4:3", "3:4", "3:2", "2:3")
TRUSTED_DOWNLOAD_SUFFIXES = (".meshy.ai", ".meshy.cn")
DONE = "SUCCEEDED"
FAILED = ("FAILED", "CANCELED")
UNKNOWN = "RESULT_UNKNOWN"
WORKSPACE_URL = "https://www.meshy.ai/workspace"
PRICING_URL = "https://www.meshy.ai/pricing"
# What the server's answers say, as its tools word them.
NOT_NOW = "temporarily unavailable"
NOT_FOUND = "Task not found"
SHORT_OF_CREDITS = "Not enough Meshy credits"
NOTHING_MADE = "No model was created"
SPENT = NOTHING_MADE + "; trying again needs a new request_id."  # a repeat of this request_id gets the same answer
UNSPENT = NOTHING_MADE + ", and this request_id may be sent again."
OUTAGES = (NetworkError, meshy_auth.TransientAuthError, TimeoutError)


class Gone(RuntimeError):
    """A request_id whose result is not there: its task was deleted, or its create failed. It takes a new one."""


class NotMade(Gone):
    """A create Meshy says made nothing, whose request_id is spent."""


# --- small helpers -------------------------------------------------------------------------------------------------

def _text(value) -> str:
    return value.strip() if isinstance(value, str) else ""


def _int(value) -> int | None:
    try:
        number = int(float(value))
    except (TypeError, ValueError):
        return None
    return number if number > 0 else None


def _flag(value, default: bool) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str) and value.strip():
        return value.strip().lower() in ("1", "true", "yes", "on")
    return default


MAX_PROMPT = 800
MAX_MOTION_PROMPT = 400
MAX_ACTIONS = 10
# The credits the animation tools' descriptions state, for a get_balance answer without other_prices: a motion by mode,
# and each action animate_model plays, a motion counting as one.
MOTION_CREDITS = {"prime": 10, "swift": 3}
ACTION_CREDITS = 3
# The models each setting offers, by the names the cards show.
GEOMETRY_MODELS = {"latest": "Meshy latest", "meshy-7.5": "Meshy 7.5", "meshy-7.1": "Meshy 7.1",
                   "meshy-t2.5": "Meshy T2.5", "meshy-t2": "Meshy T2"}
MULTIVIEW_MODELS = {"latest": "Meshy latest", "meshy-7.5": "Meshy 7.5"}
TEXTURE_MODELS = {"meshy-7": "Meshy 7 texture", "meshy-n1": "Meshy N1 texture"}
TEXTURE_RESOLUTIONS = ("2k", "4k", "8k")
FORMER_MODELS = {"meshy-7": "Meshy 7", "meshy-6": "Meshy 6", "meshy-6-lite": "Meshy 6 Lite"}
FINE_DETAIL_MODELS = ("latest", "meshy-7.5", "meshy-7.1")
SMART_MAX_FACES = {"meshy-t2": 15000, "meshy-t2.5": 30000}
SKELETONS = ("meshyrig", "mixamo", "ue5_mannequin", "max_biped", "unity_humanoid", "maya_human_ik",
             "blender_rigify_basic_human", "cc5_hd_neutral_base", "daz_genesis9")


def _offered(value: str, models: dict[str, str], setting: str) -> str:
    """A model its setting offers. A card saved with one Meshy has since stopped offering is refused here, before
    anything is uploaded, naming those it can pick instead."""
    if value in models:
        return value
    names = list(models.values())
    raise ValueError(f"This card's {setting} is set to {FORMER_MODELS.get(value, value)}, which is no longer available "
                     f"here. Choose {', '.join(names[:-1])} or {names[-1]} in its settings")


def _prompt(value, what: str = "prompt", required: bool = False) -> str | None:
    """A prompt within Meshy's limit. A longer one is refused rather than cut: a silently shortened prompt makes
    something other than what was asked for."""
    text = _text(value)
    if required and not text:
        raise ValueError("Write a prompt for Meshy")
    if len(text) > MAX_PROMPT:
        raise ValueError(f"Meshy takes a {what} of up to {MAX_PROMPT} characters; this one has {len(text)}")
    return text or None


def _pose(value) -> str | None:
    pose = _text(value)
    return pose if pose in ("t-pose", "a-pose") else None


def geometry_detail(ai_model: str, value, *, one_picture: bool) -> str | None:
    """Meshy's finer geometry passes, 2k and 4k, as the create tools take geometry_resolution; standard sends none.
    They cost more credits and need a paid plan, which Meshy checks. 4k is made from one picture."""
    detail = _text(value)
    if detail not in ("2k", "4k"):
        return None
    if ai_model not in FINE_DETAIL_MODELS:
        raise ValueError(f"{detail.upper()} geometry needs Meshy latest, 7.5 or 7.1: choose one, or Standard detail")
    if detail == "4k" and not one_picture:
        raise ValueError("4K geometry is made from one picture: choose 2K or Standard detail")
    return detail


def geometry_args(ai_model: str, topology, polycount, detail: str | None = None) -> dict:
    """Topology and face count as Meshy's create tools take them. Smart topology (meshy-t2, meshy-t2.5) builds the
    mesh at the face count and makes triangles only. On the other models both are the remesh's, which the server runs
    unless told not to at Standard detail, and leaves out at 2K or 4K: it would discard the faces those are paid for."""
    topology = _text(topology) or "triangle"
    count = _int(polycount)
    if count is not None and count < 100:
        raise ValueError("Face count must be at least 100 (0 keeps the model's default)")
    if ai_model in SMART_MAX_FACES:
        if topology == "quad":
            raise ValueError(f"{ai_model} makes triangles only; turn the result into quads with Meshy Remesh")
        if count and count > SMART_MAX_FACES[ai_model]:
            raise ValueError(f"{ai_model} makes 100 to {SMART_MAX_FACES[ai_model]:,} faces")
        return {"target_polycount": count}
    if count and count > 300000:
        raise ValueError("Face count must be at most 300,000")
    if topology == "quad" or count:
        if detail:
            raise ValueError(f"Quads or a face count would remesh away the {detail.upper()} detail you pay extra for: "
                             "choose Standard detail, or triangles with a face count of 0")
        return {"should_remesh": True, "topology": topology, "target_polycount": count}
    return {}


# --- credits and downloads, as get_balance answers them ------------------------------------------------------------

def _price(answer: dict, *path: str) -> int | None:
    for key in path:
        answer = answer.get(key) if isinstance(answer, dict) else None
    return answer if isinstance(answer, int) else None


def _total(prices: list[int | None]) -> int | None:
    return None if None in prices else sum(prices)


def _model_price(ai_model: str, detail: str | None, texture_model: str | None):
    """What a model costs: its geometry, a finer pass's surcharge, and its texture at 2K."""
    def price(answer: dict) -> int | None:
        parts = [_price(answer, "prices", "geometry", ai_model)]
        if detail:
            parts.append(_price(answer, "prices", "geometry_resolution", detail))
        if texture_model:
            parts.append(_price(answer, "prices", "texture", texture_model, "2k"))
        return _total(parts)
    return price


def _cannot_save(downloads) -> bool:
    """Whether the plan may be unable to download a model made here: the Free plan without extra downloads. Its count
    for the period is not a promise, since Meshy decides for each model."""
    return isinstance(downloads, dict) and downloads.get("plan") == "free" and not downloads.get("unlimited") \
        and not downloads.get("extra_left")


def _downloads_left(downloads) -> str:
    if not isinstance(downloads, dict):
        return ""
    extra = downloads.get("extra_left") or 0
    extras = f"{extra} extra download{'' if extra == 1 else 's'} left"
    if downloads.get("unlimited"):
        return "Unlimited downloads"
    if downloads.get("plan") == "free":
        return extras if extra else "Saving a model may need a paid plan or extra downloads"
    left = f"{downloads.get('period_left')} of {downloads.get('period_limit')} downloads left this period"
    return f"{left}, {extras}" if extra else left


def _reason(error: Exception) -> str:
    """The server's reason alone: without the tool's name, and what it says about request_ids, which the worker
    handles."""
    text = re.sub(r"^\w+: ", "", str(error)).replace(SPENT, "").replace(UNSPENT, "").strip()
    return text[:1].upper() + text[1:] + ("" if text.endswith((".", "!", "?")) else ".")


def _paths(value) -> list[Path]:
    """Canvas renders an input as a path, a list of paths, or a JSON list in a string."""
    if isinstance(value, str) and value.strip().startswith("["):
        try:
            value = json.loads(value)
        except ValueError:
            pass
    items = value if isinstance(value, list) else [value]
    # An input nothing feeds renders empty (or, on some hosts, as its own template): neither is a file.
    return [Path(item) for item in items if isinstance(item, str) and item.strip() and "{{" not in item]


def _actions(value) -> list[str | int]:
    """The Animate card's actions: comma-separated library action ids, names, or "Name (id)" as Find adds them."""
    if isinstance(value, list):
        value = ",".join(str(item) for item in value)
    actions = []
    for token in (part.strip() for part in _text(value).split(",")):
        if not token:
            continue
        named = re.fullmatch(r".*\((\d+)\)", token)
        actions.append(int(token) if token.isdigit() else int(named.group(1)) if named else token)
    if len(actions) > MAX_ACTIONS:
        raise ValueError(f"Meshy plays at most {MAX_ACTIONS} actions in one clip; this has {len(actions)}")
    return actions


def _duration(value) -> float:
    try:
        seconds = float(value) if value not in (None, "") else 4.0
    except (TypeError, ValueError):
        raise ValueError("Set the motion's length in seconds, 2 to 10") from None
    if not 2 <= seconds <= 10 or not (seconds * 2).is_integer():
        raise ValueError("A motion lasts 2 to 10 seconds, in steps of half a second")
    return seconds


def fingerprint(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def _account_subdir(base: Path, account: str | None = None) -> Path:
    account = meshy_auth.account_id() if account is None else account
    path = base / hashlib.sha256(account.encode()).hexdigest()[:16] if account else base
    path.mkdir(parents=True, exist_ok=True)
    return path


def _assets_dir(account: str | None = None) -> Path:
    base = meshy_store.state_dir() / "assets"
    base.mkdir(parents=True, exist_ok=True)
    return _account_subdir(base, account)


def remember(glb: Path, task_id: str, account: str | None = None) -> None:
    """Remember which Meshy task made a file, so Auto-Rig can name that task (rig_model takes a task id)."""
    (_assets_dir(account) / fingerprint(glb)).write_text(task_id, encoding="utf-8")


def task_for(mesh: Path, account: str | None = None) -> str | None:
    digest = fingerprint(mesh)
    scoped = _assets_dir(account) / digest
    if scoped.is_file():
        return scoped.read_text(encoding="utf-8").strip()
    # Read-only fallback for models saved by an earlier single-account release.
    legacy = meshy_store.state_dir() / "assets" / digest
    return legacy.read_text(encoding="utf-8").strip() if legacy.is_file() else None


def _retakes_record(key: str, account: str | None = None) -> Path:
    base = meshy_store.state_dir() / "retakes"
    base.mkdir(parents=True, exist_ok=True)
    return _account_subdir(base, account) / hashlib.sha256(key.encode()).hexdigest()


def retakes(key: str, account: str | None = None) -> int:
    """How many takes of a repeatable operation ended failed or canceled."""
    record = _retakes_record(key, account)
    if not record.is_file():
        legacy = meshy_store.state_dir() / "retakes" / hashlib.sha256(key.encode()).hexdigest()
        record = legacy if legacy.is_file() else record
    try:
        return int(record.read_text(encoding="utf-8").strip())
    except (OSError, ValueError):
        return 0


def note_failed_take(key: str, take: int, account: str | None = None) -> None:
    """Take ``take`` of a repeatable operation failed: the next run asks for the take after it. Never moves back, so a
    late report of an old failure does not skip a later take that succeeded."""
    if retakes(key, account) <= take:
        _retakes_record(key, account).write_text(str(take + 1), encoding="utf-8")


def _trusted_download(url: str) -> str:
    parts = urlsplit(url)
    host = (parts.hostname or "").lower()
    if parts.scheme != "https" or parts.username or not host.endswith(TRUSTED_DOWNLOAD_SUFFIXES):
        raise ValueError("Meshy returned a download link on an unexpected host")
    return url


def _image_suffix(path: Path) -> str:
    with path.open("rb") as stream:
        head = stream.read(12)
    for magic, suffix in IMAGE_MAGIC:
        if head.startswith(magic) and (suffix != ".webp" or head[8:12] == b"WEBP"):
            return suffix
    raise ValueError("Meshy returned a file that is not a picture")


def _check_glb(path: Path) -> None:
    with path.open("rb") as stream:
        header = stream.read(12)
    if len(header) < 12:
        raise ValueError("Meshy returned an empty model")
    magic, version, length = struct.unpack("<4sII", header)
    if magic != b"glTF" or version != 2 or length != path.stat().st_size:
        raise ValueError("Meshy returned a file that is not a GLB model")


# --- the jobs ------------------------------------------------------------------------------------------------------

class Jobs:
    def __init__(self, job, client: Client | None = None, *, sleep=time.sleep, opener=urlopen,
                 clock=time.monotonic):
        self.job = job
        self.client = client or Client(self.tick, pause=self.pause)
        self.sleep = sleep
        self.opener = opener
        self.clock = clock
        self.waits = True  # get_task takes wait_seconds
        self.repeatable: dict[str, tuple[str, int]] = {}  # task id -> the key and take its request_id came from
        self.run: meshy_runs.Run | None = None
        self.costs: dict = {}  # paid tool -> its price in a get_balance answer
        self.checked = True
        self.account_uncertain = False

    def tick(self, message: str, frac: float = 0.0) -> None:
        # Canvas 0.21 forwards only worker stages that carry a fraction, so every stage carries one.
        self.job.progress(frac, message)

    def pause(self, seconds: float) -> None:
        """Sleep, but end the run within a second of Stop, so that the next run can pick up its record."""
        self.job.raise_if_cancelled()
        while seconds > 0:
            self.sleep(min(seconds, 1))
            seconds -= 1
            self.job.raise_if_cancelled()

    # --- Meshy calls ---

    def _account(self) -> tuple[str | None, bool]:
        """The active account's local partition key, and whether a signed-in session lacks a confirmed identity."""
        acct = meshy_auth.account_id()
        if acct is None and isinstance(self.client, Client):
            meshy_auth.access_token(self.tick, interactive=True)
            acct = meshy_auth.account_id()
        return acct, acct is None and meshy_auth.signed_in()

    @contextlib.contextmanager
    def paid_run(self, settings, files: list[Path], costs: dict, *, model: bool = True, repeatable: bool = False):
        """The record of a run that spends credits, kept until the run ends with its result (meshy_runs). ``costs``
        are its paid tools' prices; ``model``: it downloads a model, which a plan may not allow."""
        acct, self.account_uncertain = self._account()
        key = json.dumps([acct or "", settings, [fingerprint(path) for path in files]], sort_keys=True)

        def pause(seconds: float) -> None:
            self.tick("Waiting for another run with these settings to end")
            self.pause(seconds)

        with meshy_runs.claim(key, pause) as self.run:
            self.costs, self.makes_model, self.rerun_is_free, self.checked = costs, model, repeatable, False
            yield
            self.run.forget()

    def balance(self) -> dict:
        try:
            return self.client.call("get_balance", {})
        except (ToolError, ToolUnavailable, RpcError, *OUTAGES):
            return {}  # nothing to compare: Meshy decides

    def check_first(self) -> None:
        """Before a run's first paid call, and its uploads: stop when the balance does not cover what is left to pay,
        so no part is paid for without the rest, and warn once when the plan may not let the model be saved. A
        repeatable operation may be a free repeat, so Meshy itself judges its credits."""
        if self.checked:
            return
        self.checked = True
        answer = self.balance()
        if not self.rerun_is_free:
            self.check_credits(answer)
        if self.makes_model and not self.run.steps and _cannot_save(answer.get("downloads")) \
                and not self.run.warned():
            raise ValueError("No credits were spent. Saving a model may need a paid plan or extra downloads, and your "
                             "Meshy account is on the Free plan with no extra downloads. Run this card again to make "
                             f"the model anyway and open it at {WORKSPACE_URL}, or see the plans at {PRICING_URL}")

    def check_credits(self, answer: dict) -> None:
        need = _total([price(answer) for tool, price in self.costs.items() if tool not in self.run.steps])
        balance = _price(answer, "balance")
        if len(self.costs) > 1 and not self.run.steps and (need is None or balance is None):
            raise RuntimeError("Could not confirm your Meshy balance and combined cost for both steps. Nothing was "
                               "started: try again in a moment")
        if need is not None and balance is not None and balance < need:
            if self.run.steps:
                raise ValueError(f"The next step costs {need} credits and the Meshy balance is {balance}. What is "
                                 f"already made is kept: add credits at {PRICING_URL} and run this card again to go on")
            raise ValueError(f"This costs {need} credits and the Meshy balance is {balance}. Nothing was started. "
                             f"Add credits at {PRICING_URL}")

    def step(self, tool: str, arguments: dict, label: str, start: float, end: float, *, uploads=None,
             repeatable: bool = False) -> dict:
        """One paid task from its create to its success; returns it as get_task answers it. The task an earlier run
        of this card left is picked up. ``uploads`` makes the arguments that name uploaded files, only when needed."""
        task = self.pick_up(tool, label, start, end)
        if task:
            return task
        self.check_first()
        self.job.raise_if_cancelled()
        arguments = {**arguments, **(uploads() if uploads else {})}
        for last in (False, True):
            self.tick(f"Starting Meshy {label.lower()}", start)
            self.job.raise_if_cancelled()  # Stop during the uploads: nothing is paid for yet
            try:
                task_id = self.create(tool, arguments, repeatable=repeatable)
                return self.wait(task_id, label, start, end)
            except Gone as error:
                # Nothing was made, or a repeatable operation answered with a task deleted since: ask anew, once.
                if last or not (repeatable or isinstance(error, NotMade)):
                    raise
                self.pause(2)

    def pick_up(self, tool: str, label: str, start: float, end: float) -> dict | None:
        """The task an earlier run of this card left for ``tool``, once it succeeds; None when there is none, or it is
        gone. A run of two steps asks for its last one first: it needs nothing more from the step before."""
        request = self.run.steps.get(tool)
        if not request:
            return None
        self.tick("Picking up what Meshy already started", start)
        try:
            self.job.raise_if_cancelled()
            task_id = request.get("task_id") or self.send(tool, request["arguments"], earlier=True)
            self.run.save(tool, task_id=task_id)
            return self.wait(task_id, label, start, end)
        except Gone:
            self.run.drop(tool)
            return None

    def create(self, tool: str, arguments: dict, *, repeatable: bool = False) -> str:
        """Start one Meshy task. A generation gets a new request_id, so running a card again makes a new take; it is
        written down before the call, so a run that never hears back asks about the same request next time.
        A ``repeatable`` operation (a remesh or a rig: the same model and settings give the same result) gets a
        request_id derived from them, so running it again answers from the first task for 30 days, uncharged.
        Meshy answers a request_id the same way even when its task failed or was deleted, or its create made nothing,
        so such a take moves the derivation on, and the next one starts anew."""
        arguments = {k: v for k, v in arguments.items() if v is not None and v != ""}
        if not repeatable:
            arguments["request_id"] = str(uuid.uuid4())
            self.run.save(tool, arguments=arguments)
            task_id = self.send(tool, arguments)
            self.run.save(tool, task_id=task_id)
            return task_id
        key = json.dumps({"tool": tool, **arguments}, sort_keys=True)
        take = retakes(key)
        arguments["request_id"] = str(uuid.uuid5(uuid.NAMESPACE_URL, "meshy-unreal-canvas:" + key +
                                                  (f"#{take}" if take else "")))
        try:
            task_id = self.send(tool, arguments)
        except NotMade:
            note_failed_take(key, take)
            raise
        self.repeatable[task_id] = (key, take)
        return task_id

    def send(self, tool: str, arguments: dict, *, earlier: bool = False) -> str:
        """Call a create until Meshy names its task. Repeating the same request_id never makes a second task, so an
        answer that is lost, or that says the outcome is unknown, is asked for again. ``earlier``: the request is one
        an earlier run made."""
        for attempt in range(CREATE_TRIES):
            self.job.raise_if_cancelled()
            if attempt:
                self.tick("Reconnecting to Meshy")
                self.pause(2 ** attempt)
            self.job.raise_if_cancelled()
            try:
                result = self.client.call(tool, arguments)
            except (*OUTAGES, URLError, OSError):
                continue
            except ToolError as error:
                if SPENT in str(error):
                    self.drop(tool)
                    raise NotMade(f"{_reason(error)} Nothing was made: run this card again") from None
                if NOT_NOW in str(error):
                    continue
                raise self.refused(tool, error, earlier) from None
            except (ToolUnavailable, RpcError) as error:
                if isinstance(error, ToolUnavailable) or error.code == INVALID_PARAMS:
                    self.drop(tool)
                raise
            if result.get("task_id"):
                return result["task_id"]
            if result.get("status") != UNKNOWN:
                raise RuntimeError(f"Meshy did not start {tool}")
        raise RuntimeError("Meshy has not confirmed that this started, and it may still finish. Run this card again: "
                           "it asks about the same request, so Meshy makes it, and charges for it, at most once")

    def drop(self, tool: str) -> None:
        if self.run:
            self.run.drop(tool)

    def refused(self, tool: str, error: ToolError, earlier: bool) -> Exception:
        """What to raise for a create Meshy refused, which started nothing."""
        text = str(error)
        if earlier and self.account_uncertain:
            return RuntimeError("Meshy refused a saved request while the account could not be confirmed. The local "
                                "record is kept so nothing is charged twice: sign in again with the original Meshy "
                                "account, then run this card again")
        self.drop(tool)
        if earlier and (NOTHING_MADE in text or NOT_FOUND in text or "upload" in text):
            return Gone(_reason(error))  # it never started, and what it names may be gone since: ask anew
        if self.run and self.run.resumed and not re.search(r"credit|Too many", text):
            self.run.forget()  # an earlier run's step may be what Meshy refuses, so the next run begins again
        if self.run and SHORT_OF_CREDITS in text:
            try:
                self.check_credits(self.balance())
            except ValueError as short:
                return short
        return RuntimeError(_reason(error))

    def patient(self, tool: str, arguments: dict, frac: float = 0.0, deadline: float | None = None) -> dict:
        """A read call about a task that already exists (and is paid for): an outage, or an answer that Meshy is
        unavailable just now, is waited out until ``deadline`` (NETWORK_PATIENCE from now), instead of failing the
        run."""
        deadline = self.clock() + NETWORK_PATIENCE if deadline is None else deadline
        delay = 2
        while True:
            try:
                return self.client.call(tool, arguments)
            except OUTAGES:
                pass
            except ToolError as error:
                if NOT_NOW not in str(error):
                    raise
            if self.clock() + delay > deadline:
                raise NetworkError(f"Lost the connection to Meshy; task {arguments.get('task_id', '')} keeps going on "
                                   "Meshy. Run this card again to pick it up")
            self.tick("Reconnecting to Meshy", frac)
            self.pause(delay)
            delay = min(delay * 2, 20)

    def spent(self, task_id: str) -> None:
        """A task that gives no result: the next run starts a new one."""
        if task_id in self.repeatable:
            note_failed_take(*self.repeatable[task_id])
        elif self.run:
            self.run.drop_task(task_id)

    def wait(self, task_id: str, label: str, start: float, end: float) -> dict:
        deadline = self.clock() + TASK_TIMEOUT
        first, unknown_since = True, None
        while self.clock() < deadline:
            self.job.raise_if_cancelled()
            asked = self.clock()
            arguments = {"task_id": task_id, **({"wait_seconds": WAIT_SECONDS} if self.waits else {})}
            try:
                task = self.patient("get_task", arguments, start, deadline)
            except ToolError as error:
                if self.waits and "wait_seconds" in str(error):
                    self.waits = False  # the server does not take it just now: poll instead
                    continue
                if NOT_FOUND in str(error):
                    if self.account_uncertain:
                        raise RuntimeError("Meshy did not find this task under the current sign-in, and the account "
                                           "could not be confirmed. The local record is kept so nothing is charged "
                                           "twice: sign in again with the original Meshy account, then run this card "
                                           "again") from None
                    self.spent(task_id)
                    raise (Gone if first else RuntimeError)(
                        "Meshy no longer has this task: it was deleted, or never started. Run this card again to make "
                        "a new one") from None
                raise
            first = False
            status = task.get("status", "")
            progress = max(0, min(100, int(task.get("progress") or 0)))
            if status == DONE:
                self.tick(f"{label}: done", end)
                return task
            if status in FAILED:
                self.spent(task_id)
                reason = _text(task.get("error"))
                raise RuntimeError(f"Meshy {label.lower()} {status.lower()}" + (f": {reason}" if reason else ""))
            if status == UNKNOWN:
                unknown_since = asked if unknown_since is None else unknown_since
                if self.clock() - unknown_since > UNKNOWN_PATIENCE:
                    self.spent(task_id)
                    raise RuntimeError("Meshy cannot say whether this started. Running this card again starts, and "
                                       f"pays for, a new one, so look for it at {WORKSPACE_URL} first")
            self.tick(f"{label}: {progress}%", start + (end - start) * progress / 100)
            self.pause(max(0.0, POLL_SECONDS - (self.clock() - asked)))
        raise RuntimeError(f"Meshy {label.lower()} took longer than {TASK_TIMEOUT // 60} minutes. Run this card again "
                           "to go on waiting for it")

    def check_file(self, path: Path, purpose: str) -> str:
        """The format of a file Meshy takes; any other is refused before anything is sent."""
        if not path.is_file():
            raise ValueError("Connect an image" if purpose == "image" else "Connect a mesh")
        fmt = (IMAGE_FORMATS if purpose == "image" else MODEL_FORMATS).get(path.suffix.lower())
        if not fmt:
            raise ValueError("Meshy takes PNG, JPEG or WebP images" if purpose == "image" else
                             "Meshy takes GLB, glTF, OBJ, FBX or STL models")
        if path.stat().st_size > MAX_BYTES[purpose]:
            raise ValueError(f"The file is larger than Meshy's {MAX_BYTES[purpose] // 1_000_000} MB limit")
        return fmt

    def upload(self, path: Path, purpose: str) -> str:
        fmt, size = self.check_file(path, purpose), path.stat().st_size
        slot = self.client.call("create_upload", {"purpose": purpose, "format": fmt, "size_bytes": size})
        if slot.get("upload_method", "PUT") != "PUT" or urlsplit(slot.get("upload_url", "")).scheme != "https":
            raise RuntimeError("Meshy returned an unexpected upload")
        headers = {str(k): str(v) for k, v in (slot.get("upload_headers") or {}).items()}
        headers.setdefault("Content-Length", str(size))
        with path.open("rb") as body:
            request = Request(slot["upload_url"], data=body, headers=headers, method="PUT")
            with self.opener(request, timeout=120) as response:
                if not 200 <= response.status < 300:
                    raise RuntimeError("Uploading the file to Meshy failed")
        return slot["upload_id"]

    def download(self, task: dict, name: str, animation: str | None = None) -> Path:
        """Download a succeeded task (as get_task answered it) as GLB. Meshy decides for each download whether the
        user's plan covers it; the model stays in their account either way."""
        self.job.raise_if_cancelled()
        self.tick("Downloading the model", 0.96)
        task_id = task["task_id"]
        arguments = {"task_id": task_id, "format": "glb"}
        if animation:
            arguments["animation"] = animation
        try:
            link = self.patient("download_model", arguments, 0.96)
        except ToolError as error:
            if NOT_FOUND in str(error):
                if self.account_uncertain:
                    raise RuntimeError("Meshy did not find this model under the current sign-in, and the account "
                                       "could not be confirmed. The local record is kept so nothing is charged twice: "
                                       "sign in again with the original Meshy account, then run this card again") from None
                self.spent(task_id)
                raise RuntimeError("The model is no longer in your Meshy account") from None
            raise RuntimeError(f"Meshy made the model but did not let it be downloaded: {_reason(error)} It is kept in "
                               f"your Meshy account at {WORKSPACE_URL}?select_task={task_id} and saving it may need a "
                               f"paid plan or extra downloads, see {PRICING_URL} for the plans. Then run this card "
                               "again to download it without paying for it again. To make a different one instead, "
                               "change a setting or the prompt, or delete this one on meshy.ai first") from None
        return self.fetch(link.get("url", ""), name, _check_glb)

    def fetch(self, url: str, name: str, check) -> Path:
        """Download a Meshy link into the job's out_dir; ``check`` vets the file and may return a better suffix. A task
        an earlier run left, whose file is refused again, is given up, so the next run makes a new one."""
        try:
            return self._fetch(url, name, check)
        except ValueError:
            if self.run and self.run.resumed:
                self.run.forget()
            raise

    def _fetch(self, url: str, name: str, check) -> Path:
        self.job.raise_if_cancelled()
        url = _trusted_download(url)
        out = Path(self.job["out_dir"])
        out.mkdir(parents=True, exist_ok=True)
        dest = out / name
        part = dest.with_suffix(".part")
        try:
            for attempt in range(4):
                self.job.raise_if_cancelled()
                try:
                    with self.opener(Request(url, headers={"User-Agent": meshy_auth.USER_AGENT}), timeout=120) \
                            as response, part.open("wb") as file:
                        while block := response.read(1 << 20):
                            self.job.raise_if_cancelled()
                            file.write(block)
                    self.job.raise_if_cancelled()
                    break
                except (URLError, OSError, TimeoutError):
                    self.job.raise_if_cancelled()
                    if attempt == 3:
                        raise NetworkError("Could not download the result from Meshy. Run this card again to download "
                                           "it without paying for it again") from None
                    self.tick("Reconnecting to Meshy", 0.96)
                    self.pause(2 ** (attempt + 1))
            suffix = check(part)
            if suffix:
                dest = dest.with_suffix(suffix)
            part.replace(dest)
        finally:
            part.unlink(missing_ok=True)
        return dest.resolve()

    # --- handlers ---

    def image(self) -> dict:
        images = _paths(self.job.get("images")) or _paths(self.job.get("image"))
        if not images:
            raise ValueError("Connect an image")
        return self._from_images(images[:4])

    def multiview(self) -> dict:
        """Two to four views of one object, front first, from the Multi-View card's view pins (or a list)."""
        views = [path for key in ("view1", "view2", "view3", "view4") for path in _paths(self.job.get(key))]
        views += _paths(self.job.get("images"))
        if len(views) < 2:
            raise ValueError("Connect two to four views of the same object, front first")
        if len(views) > 4:
            raise ValueError("Meshy takes at most four views")
        return self._from_images(views)

    def _from_images(self, images: list[Path]) -> dict:
        job = self.job
        textured = _flag(job.get("should_texture"), True)
        pbr = _flag(job.get("enable_pbr"), False) if textured else None
        texture_prompt = _prompt(job.get("texture_prompt"), "texture prompt") if textured else None
        ai_model = _text(job.get("ai_model")) or "latest"
        common = {"should_texture": textured, "enable_pbr": pbr, "texture_prompt": texture_prompt,
                  "pose_mode": _pose(job.get("pose_mode"))}
        detail = job.get("geometry_resolution")
        if len(images) > 1:
            if ai_model in GEOMETRY_MODELS and ai_model not in MULTIVIEW_MODELS:
                raise ValueError(f"{GEOMETRY_MODELS[ai_model]} does not take several views; choose Meshy latest or 7.5")
            _offered(ai_model, MULTIVIEW_MODELS, "model")
            if geometry_detail(ai_model, detail, one_picture=True):
                raise ValueError("Several views make Standard detail only: choose it")
            tool, detail, texture_model = "multi_image_to_3d", None, ""
            arguments = {**common, **geometry_args(ai_model, job.get("topology"), job.get("target_polycount")),
                         "ai_model": ai_model}
        else:
            _offered(ai_model, GEOMETRY_MODELS, "model")
            detail = geometry_detail(ai_model, detail, one_picture=True)
            texture_model = _text(job.get("texture_model")) if textured else ""
            if texture_model:
                _offered(texture_model, TEXTURE_MODELS, "texture model")
            geometry = geometry_args(ai_model, job.get("topology"), job.get("target_polycount"), detail)
            if texture_model == "meshy-n1":
                # Meshy N1 makes a 2K base color texture from the picture alone (the API answers 400 otherwise).
                if pbr:
                    raise ValueError("Meshy N1 makes a base color texture only: turn PBR maps off")
                if texture_prompt:
                    raise ValueError("Meshy N1 textures from the picture alone: clear the texture prompt")
                if geometry.get("topology") == "quad":
                    raise ValueError("Meshy N1 takes no quad remesh: choose triangles, or use Meshy Remesh afterwards")
            tool = "image_to_3d"
            arguments = {**common, **geometry, "ai_model": ai_model, "texture_model": texture_model or None,
                         "geometry_resolution": detail}

        def uploads() -> dict:
            self.tick("Uploading to Meshy")
            ids = [self.upload(path, "image") for path in images]
            return {"image_upload_ids": ids} if len(ids) > 1 else {"image_upload_id": ids[0]}

        for path in images:
            self.check_file(path, "image")
        price = _model_price(ai_model, detail, (texture_model or "meshy-7") if textured else None)
        with self.paid_run([tool, arguments], images, {tool: price}):
            task = self.step(tool, arguments, "Image to 3D", 0.05, 0.95, uploads=uploads)
            return self.deliver(task, "meshy.glb")

    def deliver(self, task: dict, name: str, animation: str | None = None) -> dict:
        """Download a step's model and remember the task that made it, for the cards that work on a Meshy model."""
        glb = self.download(task, name, animation)
        remember(glb, task["task_id"])
        return {"glb_path": str(glb), "task_id": task["task_id"]}

    def text(self) -> dict:
        job = self.job
        prompt = _prompt(job.get("prompt"), required=True)
        textured = _flag(job.get("should_texture"), True)
        texture_prompt = _prompt(job.get("texture_prompt"), "texture prompt") if textured else None
        ai_model = _offered(_text(job.get("ai_model")) or "latest", GEOMETRY_MODELS, "model")
        detail = geometry_detail(ai_model, job.get("geometry_resolution"), one_picture=False)
        preview_args = {"prompt": prompt, "ai_model": ai_model, "pose_mode": _pose(job.get("pose_mode")),
                        "geometry_resolution": detail,
                        **geometry_args(ai_model, job.get("topology"), job.get("target_polycount"), detail)}
        refine_args = {"enable_pbr": _flag(job.get("enable_pbr"), False), "texture_prompt": texture_prompt}
        costs = {"text_to_3d_preview": _model_price(ai_model, detail, None)}
        if textured:
            costs["text_to_3d_refine"] = lambda answer: _price(answer, "prices", "text_to_3d_refine")
        with self.paid_run(["text", preview_args, refine_args if textured else None], [], costs):
            task = self.pick_up("text_to_3d_refine", "Texture", 0.52, 0.95) if textured else None
            if not task:
                task = self.step("text_to_3d_preview", preview_args, "Preview", 0.03, 0.5 if textured else 0.95)
                if textured:
                    task = self.step("text_to_3d_refine", {"preview_task_id": task["task_id"], **refine_args},
                                     "Texture", 0.52, 0.95)
            return self.deliver(task, "meshy.glb")

    def rig(self) -> dict:
        job = self.job
        meshes = _paths(job.get("mesh"))
        if not meshes or not meshes[0].is_file():
            raise ValueError("Connect a mesh")
        task_id = task_for(meshes[0])
        if not task_id:
            raise ValueError("Auto-Rig takes a textured character this Meshy extension made on this computer")
        height = job.get("height_meters")
        try:
            height = float(height) if height not in (None, "") else None
        except (TypeError, ValueError):
            height = None
        skeleton = _text(job.get("skeleton_template"))
        if skeleton and "{{" not in skeleton and skeleton not in SKELETONS:
            raise ValueError(f"Meshy has no {skeleton} skeleton: choose one in the card's settings")
        arguments = {"task_id": task_id, "height_meters": height if height and height > 0 else None,
                     "skeleton_template": skeleton if skeleton in SKELETONS else None}
        animation = _text(job.get("animation"))
        costs = {"rig_model": lambda answer: _price(answer, "other_prices", "rig_model")}
        with self.paid_run(["rig", arguments], [], costs, repeatable=True):
            task = self.step("rig_model", arguments, "Rigging", 0.05, 0.95, repeatable=True)
            # Meshy Animate names the rig, whichever of its files it is given.
            return self.deliver(task, "meshy-rig.glb", animation if animation in ("walking", "running") else None)

    def animations(self) -> dict:
        """The animation library's actions that match a search, for characters Auto-Rig makes (biped). Free."""
        search = _text(self.job.get("search"))
        found = self.client.call("list_animations", {"search": search, "limit": 200} if search else {"limit": 200})
        actions = [{"id": a["action_id"], "name": _text(a.get("name")), "category": _text(a.get("category"))}
                   for a in found.get("animations") or []
                   if isinstance(a.get("action_id"), int) and a.get("rig_type", "biped") == "biped"]
        return {"actions": actions, "text": f"{len(actions)} actions"}

    def _action_ids(self, actions: list[str | int]) -> list[int]:
        """Action ids for animate_model: a name is looked up in the library, by its whole name."""
        ids = []
        for action in actions:
            if isinstance(action, str):
                found = self.client.call("list_animations", {"search": action, "limit": 200})
                match = next((a["action_id"] for a in found.get("animations") or []
                              if _text(a.get("name")).lower() == action.lower() and a.get("rig_type", "biped") == "biped"),
                             None)
                if match is None:
                    raise ValueError(f"Meshy's animation library has no action called {action!r}: pick one with Find")
                action = match
            ids.append(action)
        if len(set(ids)) != len(ids):
            raise ValueError("An action is listed twice: Meshy plays each one once per clip")
        return ids

    def animate(self) -> dict:
        """Play actions of Meshy's animation library, in order, or a motion made from words, on a rigged character
        Auto-Rig made, as one clip."""
        job = self.job
        meshes = _paths(job.get("mesh"))
        if not meshes or not meshes[0].is_file():
            raise ValueError("Connect a rigged character")
        rig = task_for(meshes[0])
        if not rig:
            raise ValueError("Meshy Animate takes a character Meshy Auto-Rig made on this computer")
        motion = _text(job.get("source")) == "motion"
        if motion:
            prompt = _text(job.get("motion_prompt"))
            if not prompt:
                raise ValueError("Describe the motion, such as: a person jumps twice and waves")
            if len(prompt) > MAX_MOTION_PROMPT:
                raise ValueError(f"Meshy takes a motion prompt of up to {MAX_MOTION_PROMPT} characters; "
                                 f"this one has {len(prompt)}")
            duration = _duration(job.get("duration"))
            mode = "swift" if _text(job.get("mode")) == "swift" else "prime"
        else:
            actions = _actions(job.get("actions"))
            if not actions:
                raise ValueError("Add at least one action (search the library in the settings), or describe a motion")
        if self.client.call("get_task", {"task_id": rig}).get("task_type") != "rigging":
            raise ValueError("Meshy Animate takes the character Meshy Auto-Rig made: wire Auto-Rig's result")

        def play_price(answer: dict) -> int:
            each = _price(answer, "other_prices", "animate_model")
            return (ACTION_CREDITS if each is None else each) * (1 if motion else len(action_ids))

        def motion_price(answer: dict) -> int:
            listed = _price(answer, "other_prices", "text_to_motion", mode)
            return MOTION_CREDITS[mode] if listed is None else listed

        if motion:
            # Two charges: the balance is checked for both, so a motion is never paid for without its clip.
            motion_args = {"prompt": prompt, "duration": duration, "mode": mode}
            costs = {"text_to_motion": motion_price, "animate_model": play_price}
            with self.paid_run(["motion", rig, motion_args], [], costs):
                task = self.pick_up("animate_model", "Animation", 0.52, 0.95)
                if not task:
                    made = self.step("text_to_motion", motion_args, "Motion", 0.03, 0.5)
                    task = self.step("animate_model", {"task_id": rig, "motion_task_id": made["task_id"]},
                                     "Animation", 0.52, 0.95)
                glb = self.download(task, "meshy-animation.glb")
        else:
            action_ids = self._action_ids(actions)
            arguments = {"task_id": rig, "action_ids": action_ids}
            with self.paid_run(["animate", arguments], [], {"animate_model": play_price}, repeatable=True):
                task = self.step("animate_model", arguments, "Animation", 0.04, 0.95, repeatable=True)
                glb = self.download(task, "meshy-animation.glb")
        return {"glb_path": str(glb), "task_id": task["task_id"]}

    def imagegen(self) -> dict:
        """Text to image, or image to image when the Image card has a reference picture connected."""
        job = self.job
        prompt = _text(job.get("prompt"))
        if not prompt:
            raise ValueError("Write a prompt for Meshy")
        ratio = _text(job.get("aspect_ratio"))
        arguments = {"prompt": prompt, "aspect_ratio": ratio if ratio in ASPECT_RATIOS else None}
        references = _paths(job.get("image"))[:1]
        for path in references:
            self.check_file(path, "image")
        tool, label = ("image_to_image", "Image to image") if references else ("text_to_image", "Text to image")

        def uploads() -> dict:
            self.tick("Uploading the picture to Meshy")
            return {"image_upload_id": self.upload(references[0], "image")}

        with self.paid_run([tool, arguments], references, {tool: lambda a: _price(a, "prices", tool)}, model=False):
            task = self.step(tool, arguments, label, 0.05, 0.9, uploads=uploads if references else None)
            links = [url for url in task.get("image_urls") or [] if isinstance(url, str) and url]
            if not links:
                self.spent(task["task_id"])
                raise RuntimeError("Meshy returned no picture")
            self.tick("Downloading the picture", 0.92)
            paths = [str(self.fetch(url, f"meshy-image-{i + 1}.png", _image_suffix)) for i, url in enumerate(links)]
            return {"image_paths": paths, "task_id": task["task_id"]}

    def remesh(self) -> dict:
        meshes = _paths(self.job.get("mesh"))
        if not meshes or not meshes[0].is_file():
            raise ValueError("Connect a mesh")
        task_id = task_for(meshes[0])
        if not task_id:
            raise ValueError("Remesh takes a model this Meshy extension made on this computer")
        topology = _text(self.job.get("topology"))
        count = _int(self.job.get("target_polycount"))
        if count is not None and not 100 <= count <= 300000:
            raise ValueError("Face count must be between 100 and 300,000")
        arguments = {"task_id": task_id, "topology": topology if topology in ("triangle", "quad") else None,
                     "target_polycount": count}
        costs = {"remesh_model": lambda answer: _price(answer, "other_prices", "remesh_model")}
        with self.paid_run(["remesh", arguments], [], costs, repeatable=True):
            task = self.step("remesh_model", arguments, "Remesh", 0.05, 0.95, repeatable=True)
            return self.deliver(task, "meshy-remesh.glb")

    def retexture(self) -> dict:
        """Texture a mesh from a prompt or a reference picture, not both. A Meshy model that is still
        untextured is named by its task; anything else (a textured model, a file from elsewhere) is uploaded."""
        job = self.job
        meshes = _paths(job.get("mesh"))
        if not meshes or not meshes[0].is_file():
            raise ValueError("Connect a mesh")
        prompt = _prompt(job.get("texture_prompt"), "texture prompt")
        references = _paths(job.get("image"))[:1]
        ai_model = _offered(_text(job.get("ai_model")) or "meshy-7", TEXTURE_MODELS, "texture model")
        if ai_model == "meshy-n1":
            if not references:
                raise ValueError("Meshy N1 textures from a reference picture: connect one")
            # The card hides the settings Meshy N1 does not take.
            arguments = {"ai_model": ai_model, "enable_pbr": False}
        else:
            if not prompt and not references:
                raise ValueError("Give Meshy a texture prompt or connect a reference picture")
            if prompt and references:
                raise ValueError("Meshy textures from words or from a picture, not both: clear the texture prompt, or "
                                 "disconnect the reference picture")
            resolution = _text(job.get("texture_resolution"))
            if resolution and resolution not in TEXTURE_RESOLUTIONS:
                raise ValueError(f"{TEXTURE_MODELS[ai_model]} is made at 2K, 4K or 8K")
            arguments = {"ai_model": ai_model, "texture_prompt": prompt, "texture_resolution": resolution or None,
                         "enable_pbr": _flag(job.get("enable_pbr"), True)}
        if not task_for(meshes[0]):
            self.check_file(meshes[0], "model")
        for path in references:
            self.check_file(path, "image")

        def uploads() -> dict:
            known = task_for(meshes[0])
            try:
                texturable = known and self.client.call("get_task", {"task_id": known}).get("texturable")
            except ToolError as error:
                if NOT_FOUND not in str(error):
                    raise
                texturable = False  # deleted on meshy.ai since: the file is still here
            if texturable:
                named = {"task_id": known}
            else:
                self.tick("Uploading the mesh to Meshy")
                named = {"model_upload_id": self.upload(meshes[0], "model")}
            if references:
                named["texture_image_upload_id"] = self.upload(references[0], "image")
            return named

        def price(answer: dict) -> int | None:
            return _price(answer, "prices", "texture", ai_model, arguments.get("texture_resolution") or "2k")

        with self.paid_run(["retexture", arguments], [meshes[0], *references], {"texture_model": price}):
            task = self.step("texture_model", arguments, "Texture", 0.06, 0.95, uploads=uploads)
            return self.deliver(task, "meshy-texture.glb")

    def login(self) -> dict:
        meshy_auth.access_token(self.tick, interactive=True)
        self.tick("Signed in to Meshy", 1.0)
        return {"text": "Signed in to Meshy"}

    def status(self) -> dict:
        if not meshy_auth.signed_in():
            return {"text": "Sign-in required: run the Meshy Sign In card"}
        client = Client(self.tick, interactive=False, pause=self.pause)
        try:
            answer = client.call("get_balance", {})
        except meshy_auth.SignInRequired:
            return {"text": "Sign-in required: run the Meshy Sign In card"}
        balance = answer.get("balance")
        parts = ["Signed in to Meshy", f"{balance} credits" if balance is not None else "",
                 _downloads_left(answer.get("downloads"))]
        return {"text": " · ".join(part for part in parts if part)}


def handle(kind: str):
    def run(job):
        try:
            return getattr(Jobs(job), kind)()
        except (OSError, KeyError, json.JSONDecodeError, struct.error) as error:
            # The host prints the traceback; keep links and tokens out of the card's message.
            raise RuntimeError(f"Meshy {kind} failed ({type(error).__name__})") from None
    return run


if __name__ == "__main__":
    from _worker_host import serve

    serve("MESHYCANVAS", {kind: handle(kind) for kind in ("image", "multiview", "text", "imagegen", "rig", "animate",
                                                    "animations", "remesh", "retexture", "login", "status")})
