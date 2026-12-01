"""Unreal Canvas worker for Meshy: runs each Canvas job against Meshy's hosted MCP server.

Jobs (the worker spec maps each service schema to one): ``image`` (image to 3D from one picture), ``multiview``
(two to four views of one object),
``text`` (text to 3D: a preview, then a texture when asked), ``imagegen`` (text to image, or image to image with a
reference picture), ``rig`` (auto-rig a character this extension made), ``animate`` (play library actions or a motion
made from words on a rigged character), ``animations`` (search the animation library, for the Animate card's
settings), ``remesh``, ``retexture``, ``login`` and ``status``. A job's fields are what its schema's ``transport.inputs`` rendered, plus ``out_dir``.
Stdlib only; ``_worker_host`` comes from Unreal Canvas on PYTHONPATH.
"""
from __future__ import annotations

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
import meshy_store
from meshy_mcp import Client, NetworkError, ToolError

POLL_SECONDS = 3
TASK_TIMEOUT = 30 * 60
NETWORK_PATIENCE = 120  # once a task is paid for, ride out a network outage this long before giving up
IMAGE_FORMATS = {".png": "png", ".jpg": "jpg", ".jpeg": "jpeg", ".webp": "webp"}
MODEL_FORMATS = {".glb": "glb", ".gltf": "gltf", ".obj": "obj", ".fbx": "fbx", ".stl": "stl"}
MAX_BYTES = {"image": 20_000_000, "model": 104_857_600}
IMAGE_MAGIC = ((b"\x89PNG", ".png"), (b"\xff\xd8\xff", ".jpg"), (b"RIFF", ".webp"))
ASPECT_RATIOS = ("1:1", "16:9", "9:16", "4:3", "3:4", "3:2", "2:3")
TRUSTED_DOWNLOAD_SUFFIXES = (".meshy.ai", ".meshy.cn")
DONE = "SUCCEEDED"
FAILED = ("FAILED", "CANCELED")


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
# The credits the animation tools' descriptions state (get_balance does not list them): a motion by mode, and each
# action animate_model plays, a motion counting as one.
MOTION_CREDITS = {"prime": 10, "swift": 3}
ACTION_CREDITS = 3
SMART_MAX_FACES = {"meshy-t2": 15000, "meshy-t2.5": 30000}
TEXTURE_RESOLUTIONS = {"meshy-7": ("2k", "4k", "8k"), "meshy-6": ("2k", "4k"), "meshy-6-lite": ("2k",),
                       "meshy-n1": ("2k",)}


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
    """Meshy 7's finer geometry passes, 2k and 4k, as the create tools take geometry_resolution; standard sends none.
    They cost more credits and need a paid plan, which Meshy checks. 4k is made from one picture, on Meshy 7.1."""
    detail = _text(value)
    if detail not in ("2k", "4k"):
        return None
    if ai_model not in ("latest", "meshy-7.1", "meshy-7"):
        raise ValueError(f"{detail.upper()} geometry is Meshy 7's: choose Meshy latest, 7.1 or 7, or Standard detail")
    if detail == "4k" and not one_picture:
        raise ValueError("4K geometry is made from one picture: choose 2K or Standard detail")
    if detail == "4k" and ai_model == "meshy-7":
        raise ValueError("4K geometry needs Meshy 7.1: choose it, or 2K detail")
    return detail


def geometry_args(ai_model: str, topology, polycount) -> dict:
    """Topology and face count as Meshy's create tools take them. Smart topology (meshy-t2, meshy-t2.5) builds the
    mesh at the face count and makes triangles only. On the other models both act only through a remesh, which is off
    by default (but on meshy-6-lite), so asking for quads or a face count turns it on."""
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
        return {"should_remesh": True, "topology": topology, "target_polycount": count}
    return {}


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


def _assets_dir() -> Path:
    path = meshy_store.state_dir() / "assets"
    path.mkdir(parents=True, exist_ok=True)
    return path


def remember(glb: Path, task_id: str) -> None:
    """Remember which Meshy task made a file, so Auto-Rig can name that task (rig_model takes a task id)."""
    (_assets_dir() / fingerprint(glb)).write_text(task_id, encoding="utf-8")


def task_for(mesh: Path) -> str | None:
    record = _assets_dir() / fingerprint(mesh)
    return record.read_text(encoding="utf-8").strip() if record.is_file() else None


def _retakes_record(key: str) -> Path:
    path = meshy_store.state_dir() / "retakes"
    path.mkdir(parents=True, exist_ok=True)
    return path / hashlib.sha256(key.encode()).hexdigest()


def retakes(key: str) -> int:
    """How many takes of a repeatable operation ended failed or canceled."""
    try:
        return int(_retakes_record(key).read_text(encoding="utf-8").strip())
    except (OSError, ValueError):
        return 0


def note_failed_take(key: str, take: int) -> None:
    """Take ``take`` of a repeatable operation failed: the next run asks for the take after it. Never moves back, so a
    late report of an old failure does not skip a later take that succeeded."""
    if retakes(key) <= take:
        _retakes_record(key).write_text(str(take + 1), encoding="utf-8")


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
    def __init__(self, job, client: Client | None = None, *, sleep=time.sleep, opener=urlopen):
        self.job = job
        self.client = client or Client(self.tick)
        self.sleep = sleep
        self.opener = opener
        self.repeatable: dict[str, tuple[str, int]] = {}  # task id -> the key and take its request_id came from

    def tick(self, message: str, frac: float = 0.0) -> None:
        # Canvas 0.21 forwards only worker stages that carry a fraction, so every stage carries one.
        self.job.progress(frac, message)

    # --- Meshy calls ---

    def create(self, tool: str, arguments: dict, *, repeatable: bool = False) -> str:
        """Start one Meshy task. A generation gets a new request_id, so running a card again makes a new take.
        A ``repeatable`` operation (a remesh or a rig: the same model and settings give the same result) gets a
        request_id derived from them, so running it again answers from the first task for 30 days, uncharged.
        Meshy answers a request_id with its task even when that task failed, so a take that failed or was canceled
        moves the derivation on, and the next run starts a new take."""
        arguments = {k: v for k, v in arguments.items() if v is not None and v != ""}
        key, take = None, 0
        if repeatable:
            key = json.dumps({"tool": tool, **arguments}, sort_keys=True)
            take = retakes(key)
            arguments["request_id"] = str(uuid.uuid5(uuid.NAMESPACE_URL, "meshy-unreal-canvas:" + key +
                                                      (f"#{take}" if take else "")))
        else:
            arguments["request_id"] = str(uuid.uuid4())
        for attempt in range(3):
            try:
                result = self.client.call(tool, arguments)
                break
            except (NetworkError, URLError, OSError, TimeoutError):
                # The same request_id makes a retry answer from the first call: never a second charge.
                if attempt == 2:
                    raise RuntimeError(f"Could not reach Meshy to start {tool}") from None
                self.sleep(2 ** attempt)
        task_id = result.get("task_id")
        if not task_id:
            raise RuntimeError(f"Meshy did not start {tool}")
        if key:
            self.repeatable[task_id] = (key, take)
        return task_id

    def patient(self, tool: str, arguments: dict, frac: float = 0.0) -> dict:
        """A read call about a task that already exists (and is paid for): a network outage is waited out for up to
        NETWORK_PATIENCE seconds, instead of failing the run and losing the result."""
        deadline = time.monotonic() + NETWORK_PATIENCE
        delay = 2
        while True:
            try:
                return self.client.call(tool, arguments)
            except NetworkError:
                if time.monotonic() + delay > deadline:
                    task = arguments.get("task_id", "")
                    raise NetworkError(f"Lost the connection to Meshy; task {task} keeps going on Meshy") from None
                self.tick("Reconnecting to Meshy", frac)
                self.sleep(delay)
                delay = min(delay * 2, 20)

    def wait(self, task_id: str, label: str, start: float, end: float) -> dict:
        deadline = time.monotonic() + TASK_TIMEOUT
        while time.monotonic() < deadline:
            self.job.raise_if_cancelled()
            task = self.patient("get_task", {"task_id": task_id}, start)
            status = task.get("status", "")
            progress = max(0, min(100, int(task.get("progress") or 0)))
            if status == DONE:
                self.tick(f"{label}: done", end)
                return task
            if status in FAILED:
                if task_id in self.repeatable:
                    note_failed_take(*self.repeatable[task_id])
                reason = _text(task.get("error"))
                raise RuntimeError(f"Meshy {label.lower()} {status.lower()}" + (f": {reason}" if reason else ""))
            self.tick(f"{label}: {progress}%", start + (end - start) * progress / 100)
            self.sleep(POLL_SECONDS)
        raise RuntimeError(f"Meshy {label.lower()} took longer than {TASK_TIMEOUT // 60} minutes")

    def upload_image(self, path: Path) -> str:
        return self.upload(path, "image")

    def upload(self, path: Path, purpose: str) -> str:
        noun = "an image" if purpose == "image" else "a mesh"
        if not path.is_file():
            raise ValueError(f"Connect {noun}")
        fmt = (IMAGE_FORMATS if purpose == "image" else MODEL_FORMATS).get(path.suffix.lower())
        if not fmt:
            raise ValueError("Meshy takes PNG, JPEG or WebP images" if purpose == "image" else
                             "Meshy takes GLB, glTF, OBJ, FBX or STL models")
        size = path.stat().st_size
        if size > MAX_BYTES[purpose]:
            raise ValueError(f"The file is larger than Meshy's {MAX_BYTES[purpose] // 1_000_000} MB limit")
        slot = self.client.call("create_upload", {"purpose": purpose, "format": fmt, "size_bytes": size})
        if slot.get("upload_method", "PUT") != "PUT" or urlsplit(slot.get("upload_url", "")).scheme != "https":
            raise RuntimeError("Meshy returned an unexpected upload")
        headers = {str(k): str(v) for k, v in (slot.get("upload_headers") or {}).items()}
        headers.setdefault("Content-Length", str(size))
        with path.open("rb") as body:
            request = Request(slot["upload_url"], data=body, headers=headers, method="PUT")
            with self.opener(request, timeout=120) as response:
                if not 200 <= response.status < 300:
                    raise RuntimeError(f"Uploading {noun} to Meshy failed")
        return slot["upload_id"]

    def download(self, task: dict, name: str, animation: str | None = None) -> Path:
        """Download a succeeded task (as get_task answered it) as GLB. get_task lists no ``formats`` when the user's
        plan cannot download the model, and a refused download then says so."""
        arguments = {"task_id": task["task_id"], "format": "glb"}
        if animation:
            arguments["animation"] = animation
        try:
            link = self.patient("download_model", arguments, 0.96)
        except ToolError as error:
            if not task.get("formats"):
                raise RuntimeError(f"{error} (your Meshy plan cannot download this model)") from None
            raise
        return self.fetch(link.get("url", ""), name, _check_glb)

    def fetch(self, url: str, name: str, check) -> Path:
        """Download a Meshy link into the job's out_dir; ``check`` vets the file and may return a better suffix."""
        url = _trusted_download(url)
        out = Path(self.job["out_dir"])
        out.mkdir(parents=True, exist_ok=True)
        dest = out / name
        part = dest.with_suffix(".part")
        try:
            for attempt in range(4):
                try:
                    with self.opener(Request(url, headers={"User-Agent": meshy_auth.USER_AGENT}), timeout=120) \
                            as response, part.open("wb") as file:
                        while block := response.read(1 << 20):
                            self.job.raise_if_cancelled()
                            file.write(block)
                    break
                except (URLError, OSError, TimeoutError):
                    if attempt == 3:
                        raise NetworkError("Could not download the result from Meshy") from None
                    self.tick("Reconnecting to Meshy", 0.96)
                    self.sleep(2 ** (attempt + 1))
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
        if len(images) > 1:
            if geometry_detail(ai_model, job.get("geometry_resolution"), one_picture=True):
                raise ValueError("Several views make Standard detail only: choose it")
            if ai_model not in ("latest", "meshy-7", "meshy-6", "meshy-6-lite"):
                raise ValueError(f"{ai_model} does not take several views; choose Meshy latest, 7, 6 or 6 Lite")
            tool, upload_key = "multi_image_to_3d", "image_upload_ids"
            arguments = {**common, **geometry_args(ai_model, job.get("topology"), job.get("target_polycount")),
                         "ai_model": ai_model}
        else:
            texture_model = _text(job.get("texture_model")) if textured else ""
            geometry = geometry_args(ai_model, job.get("topology"), job.get("target_polycount"))
            if texture_model == "meshy-n1":
                # Meshy N1 makes a 2K base color texture from the picture alone (the API answers 400 otherwise).
                if pbr:
                    raise ValueError("Meshy N1 makes a base color texture only: turn PBR maps off")
                if texture_prompt:
                    raise ValueError("Meshy N1 textures from the picture alone: clear the texture prompt")
                if geometry.get("topology") == "quad":
                    raise ValueError("Meshy N1 takes no quad remesh: choose triangles, or use Meshy Remesh afterwards")
            tool, upload_key = "image_to_3d", "image_upload_id"
            arguments = {**common, **geometry, "ai_model": ai_model, "texture_model": texture_model or None,
                         "geometry_resolution": geometry_detail(ai_model, job.get("geometry_resolution"),
                                                                one_picture=True)}
        self.tick("Uploading to Meshy")
        uploads = [self.upload_image(path) for path in images]
        arguments[upload_key] = uploads if upload_key == "image_upload_ids" else uploads[0]
        self.tick("Starting Meshy image to 3D", 0.02)
        task_id = self.create(tool, arguments)
        task = self.wait(task_id, "Image to 3D", 0.05, 0.95)
        self.tick("Downloading the model", 0.96)
        glb = self.download(task, "meshy.glb")
        remember(glb, task_id)
        return {"glb_path": str(glb), "task_id": task_id}

    def text(self) -> dict:
        job = self.job
        prompt = _prompt(job.get("prompt"), required=True)
        textured = _flag(job.get("should_texture"), True)
        texture_prompt = _prompt(job.get("texture_prompt"), "texture prompt") if textured else None
        ai_model = _text(job.get("ai_model")) or "latest"
        preview_args = {"prompt": prompt, "ai_model": ai_model, "pose_mode": _pose(job.get("pose_mode")),
                        "geometry_resolution": geometry_detail(ai_model, job.get("geometry_resolution"),
                                                               one_picture=False),
                        **geometry_args(ai_model, job.get("topology"), job.get("target_polycount"))}
        self.tick("Starting Meshy text to 3D", 0.02)
        preview = self.create("text_to_3d_preview", preview_args)
        task = self.wait(preview, "Preview", 0.03, 0.5 if textured else 0.95)
        task_id = preview
        if textured:
            self.tick("Texturing the preview", 0.5)
            task_id = self.create("text_to_3d_refine", {
                "preview_task_id": preview,
                "enable_pbr": _flag(job.get("enable_pbr"), False),
                "texture_prompt": texture_prompt,
            })
            task = self.wait(task_id, "Texture", 0.52, 0.95)
        self.tick("Downloading the model", 0.96)
        glb = self.download(task, "meshy.glb")
        remember(glb, task_id)
        return {"glb_path": str(glb), "task_id": task_id}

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
        self.tick("Starting Meshy auto-rig", 0.02)
        rig = self.create("rig_model", {"task_id": task_id, "height_meters": height if height and height > 0 else None},
                          repeatable=True)
        task = self.wait(rig, "Rigging", 0.05, 0.95)
        animation = _text(job.get("animation"))
        self.tick("Downloading the rigged character", 0.96)
        glb = self.download(task, "meshy-rig.glb", animation if animation in ("walking", "running") else None)
        remember(glb, rig)  # Meshy Animate names the rig, whichever of its files it is given
        return {"glb_path": str(glb), "task_id": rig}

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
        if motion:
            # Two charges: check the balance covers both, so a motion is never paid for without its clip.
            need = MOTION_CREDITS[mode] + ACTION_CREDITS
            balance = self.client.call("get_balance", {}).get("balance")
            if isinstance(balance, int) and balance < need:
                raise ValueError(f"A {mode} motion played on the character costs {need} credits "
                                 f"({MOTION_CREDITS[mode]} + {ACTION_CREDITS}); the Meshy balance is {balance}")
            self.tick("Starting Meshy text to motion", 0.02)
            made = self.create("text_to_motion", {"prompt": prompt, "duration": duration, "mode": mode})
            self.wait(made, "Motion", 0.03, 0.5)
            arguments, start = {"task_id": rig, "motion_task_id": made}, 0.5
        else:
            arguments, start = {"task_id": rig, "action_ids": self._action_ids(actions)}, 0.02
        self.tick("Starting Meshy animation", start)
        clip = self.create("animate_model", arguments, repeatable=not motion)
        task = self.wait(clip, "Animation", start + 0.02, 0.95)
        self.tick("Downloading the animation", 0.96)
        glb = self.download(task, "meshy-animation.glb")
        return {"glb_path": str(glb), "task_id": clip}

    def imagegen(self) -> dict:
        """Text to image, or image to image when the Image card has a reference picture connected."""
        job = self.job
        prompt = _text(job.get("prompt"))
        if not prompt:
            raise ValueError("Write a prompt for Meshy")
        ratio = _text(job.get("aspect_ratio"))
        arguments = {"prompt": prompt, "aspect_ratio": ratio if ratio in ASPECT_RATIOS else None}
        references = _paths(job.get("image"))
        if references:
            self.tick("Uploading the picture to Meshy")
            arguments["image_upload_id"] = self.upload(references[0], "image")
            tool, label = "image_to_image", "Image to image"
        else:
            tool, label = "text_to_image", "Text to image"
        self.tick(f"Starting Meshy {label.lower()}", 0.02)
        task_id = self.create(tool, arguments)
        task = self.wait(task_id, label, 0.05, 0.9)
        links = [url for url in task.get("image_urls") or [] if isinstance(url, str) and url]
        if not links:
            raise RuntimeError("Meshy returned no picture")
        self.tick("Downloading the picture", 0.92)
        paths = [str(self.fetch(url, f"meshy-image-{i + 1}.png", _image_suffix)) for i, url in enumerate(links)]
        return {"image_paths": paths, "task_id": task_id}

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
        self.tick("Starting Meshy remesh", 0.02)
        remeshed = self.create("remesh_model", {"task_id": task_id,
                                                "topology": topology if topology in ("triangle", "quad") else None,
                                                "target_polycount": count}, repeatable=True)
        task = self.wait(remeshed, "Remesh", 0.05, 0.95)
        self.tick("Downloading the model", 0.96)
        glb = self.download(task, "meshy-remesh.glb")
        remember(glb, remeshed)
        return {"glb_path": str(glb), "task_id": remeshed}

    def retexture(self) -> dict:
        """Texture a mesh from a prompt or a reference picture. A Meshy model that is still untextured is named by its
        task; anything else (a textured model, a file from elsewhere) is uploaded."""
        job = self.job
        meshes = _paths(job.get("mesh"))
        if not meshes or not meshes[0].is_file():
            raise ValueError("Connect a mesh")
        prompt = _prompt(job.get("texture_prompt"), "texture prompt")
        references = _paths(job.get("image"))
        ai_model = _text(job.get("ai_model")) or "meshy-7"
        if not prompt and not references:
            raise ValueError("Give Meshy a texture prompt or connect a reference picture")
        if ai_model == "meshy-n1" and not references:
            raise ValueError("Meshy N1 textures from a reference picture: connect one")
        arguments = {"ai_model": ai_model, "texture_prompt": None if ai_model == "meshy-n1" else prompt}
        if ai_model == "meshy-n1":
            arguments["enable_pbr"] = False
        else:
            arguments["enable_pbr"] = _flag(job.get("enable_pbr"), True)
            resolution = _text(job.get("texture_resolution"))
            allowed = TEXTURE_RESOLUTIONS.get(ai_model, ("2k", "4k", "8k"))
            if resolution and resolution not in allowed:
                raise ValueError(f"{ai_model} makes {', '.join(r.upper() for r in allowed)} textures only")
            arguments["texture_resolution"] = resolution or None
        known = task_for(meshes[0])
        if known and self.client.call("get_task", {"task_id": known}).get("texturable"):
            arguments["task_id"] = known
        else:
            self.tick("Uploading the mesh to Meshy")
            arguments["model_upload_id"] = self.upload(meshes[0], "model")
        if references:
            arguments["texture_image_upload_id"] = self.upload(references[0], "image")
        self.tick("Starting Meshy texturing", 0.04)
        task_id = self.create("texture_model", arguments)
        task = self.wait(task_id, "Texture", 0.06, 0.95)
        self.tick("Downloading the model", 0.96)
        glb = self.download(task, "meshy-texture.glb")
        remember(glb, task_id)
        return {"glb_path": str(glb), "task_id": task_id}

    def login(self) -> dict:
        meshy_auth.access_token(self.tick, interactive=True)
        self.tick("Signed in to Meshy", 1.0)
        return {"text": "Signed in to Meshy"}

    def status(self) -> dict:
        if not meshy_auth.signed_in():
            return {"text": "Sign-in required: run the Meshy Sign In card"}
        client = Client(self.tick, interactive=False)
        try:
            balance = client.call("get_balance", {}).get("balance")
        except meshy_auth.SignInRequired:
            return {"text": "Sign-in required: run the Meshy Sign In card"}
        parts = ["Signed in to Meshy"] + ([f"{balance} credits"] if balance is not None else [])
        # The answer's note says how many downloads the plan has left; the rest of a note is meant for agents.
        parts += [line for line in client.note.splitlines() if line.startswith("Downloads")]
        return {"text": " · ".join(parts)}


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
