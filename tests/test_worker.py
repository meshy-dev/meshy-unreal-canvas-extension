"""Offline tests for the worker, the MCP client and the sign-in helpers. Run from the repository root:

    python -m unittest discover -s tests
"""
import base64
import io
import json
import struct
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock
from urllib.error import URLError
from urllib.parse import parse_qs, urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

import meshy_auth  # noqa: E402
import meshy_mcp  # noqa: E402
import meshy_runs  # noqa: E402
import meshy_store  # noqa: E402
import meshy_worker  # noqa: E402


def glb_bytes(payload=b"\0" * 8):
    body = b"JSON" + payload
    return struct.pack("<4sII", b"glTF", 2, 12 + len(body)) + body


def fake_jwt(sub: str, token_id: str = "1") -> str:
    enc = lambda obj: base64.urlsafe_b64encode(json.dumps(obj).encode()).rstrip(b"=").decode()
    return f"{enc({'alg': 'RS256', 'typ': 'at+jwt'})}.{enc({'sub': sub, 'jti': token_id})}.sig"


class FakeJob(dict):
    def __init__(self, fields):
        super().__init__(fields)
        self.ticks = []
        self.stopped = False

    def progress(self, frac=None, stage=None):
        self.ticks.append((frac, stage))

    def raise_if_cancelled(self):
        if self.stopped:
            raise Stopped("Cancelled")


class Stopped(Exception):
    """What the host raises in a job the user stopped."""


PRICES = {"text_to_3d_preview": 20, "text_to_3d_refine": 10, "image_to_3d": 30, "image_to_3d_untextured": 20,
          "text_to_image": 9, "image_to_image": 12,
          "texture": {"meshy-7": {"2k": 10, "4k": 10, "8k": 15}, "meshy-n1": {"2k": 10}},
          "geometry": {"latest": 20, "meshy-7.5": 20, "meshy-7.1": 20, "meshy-t2.5": 5, "meshy-t2": 5},
          "geometry_resolution": {"2k": 5, "4k": 5}}
OTHER_PRICES = {"remesh_model": 5, "rig_model": 5, "animate_model": 3, "text_to_motion": {"prime": 10, "swift": 3}}
FREE = {"plan": "free", "unlimited": False, "period_left": 7, "period_limit": 7, "extra_left": 0}
UNAVAILABLE = "the Meshy service is temporarily unavailable; try again shortly"
SPENT = " No model was created; trying again needs a new request_id."
FREED = " No model was created, and this request_id may be sent again."


class FakeClient:
    """Answers tool calls from a script: create tools return a task id, get_task walks through states."""

    def __init__(self, states=None, balance=1000, downloads=None):
        self.calls = []
        self.downloads = downloads
        self.states = states or {}
        self.balance = balance

    def call(self, name, arguments):
        self.calls.append((name, dict(arguments)))
        if name == "create_upload":
            return {"upload_id": f"up-{self.names().count('create_upload')}", "purpose": "image", "upload_url": "https://uploads.example/x",
                    "upload_method": "PUT", "upload_headers": {"Content-Type": "image/png"},
                    "upload_expires_at": 0, "expires_at": 0}
        if name == "get_task":
            queue = self.states.setdefault(arguments["task_id"], [("IN_PROGRESS", 40), ("SUCCEEDED", 100)])
            status, progress = queue.pop(0) if len(queue) > 1 else queue[0]
            return {"task_id": arguments["task_id"], "status": status, "progress": progress, "error": "too dark",
                    "task_type": {"task-rig_model": "rigging"}.get(arguments["task_id"], "image-to-3d")}
        if name == "get_balance":
            return {"balance": self.balance, "prices": PRICES, "other_prices": OTHER_PRICES,
                    **({"downloads": self.downloads} if self.downloads else {})}
        if name == "list_animations":
            return {"animations": [{"action_id": 1, "name": "Dance", "category": "Dancing", "rig_type": "biped"},
                                   {"action_id": 2, "name": "Wave", "category": "Greeting", "rig_type": "biped"},
                                   {"action_id": 3, "name": "Trot", "category": "Walking", "rig_type": "quadruped"}],
                    "total": 3}
        if name == "download_model":
            return {"url": "https://assets.meshy.ai/tasks/" + arguments["task_id"] + "/model.glb"}
        return {"task_id": f"task-{name}", "task_type": name, "status": "CREATED"}

    def names(self):
        return [name for name, _ in self.calls]

    def args(self, name):
        return next(arguments for called, arguments in self.calls if called == name)


class FakeResponse(io.BytesIO):
    status = 200

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class WorkerCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self._saved_session: dict = {}
        for patcher in (
            mock.patch.object(meshy_store, "state_dir", return_value=self.root / "state"),
            mock.patch.object(meshy_store, "load", lambda: dict(self._saved_session)),
            mock.patch.object(meshy_store, "save", lambda s: (self._saved_session.clear(), self._saved_session.update(s))),
            mock.patch.object(meshy_store, "clear", lambda: self._saved_session.clear()),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)
        (self.root / "state").mkdir()
        self._sign_in_default()
        self.image = self.root / "ref.png"
        self.image.write_bytes(b"\x89PNG fake")
        self.opened = []
        self.image_bytes = b"\x89PNG fake"

    def _sign_in_default(self, user_id: str = "acct-default"):
        server = {"resource": meshy_auth.RESOURCE, "issuer": "https://api.meshy.ai",
                  "token_endpoint": "https://api.meshy.ai/oauth/token", "revocation_endpoint": None,
                  "authorization_endpoint": "https://api.meshy.ai/oauth/authorize"}
        meshy_auth._save(server, meshy_auth.CLIENT,
                         {"access_token": fake_jwt(user_id, "1"), "refresh_token": f"rt-{user_id}",
                          "expires_in": 900, "user_id": user_id})

    def tearDown(self):
        self.tmp.cleanup()

    def opener(self, request, timeout=None):
        self.opened.append(request)
        if request.get_method() == "PUT":
            return FakeResponse(b"")
        if "/model.glb" not in request.full_url:
            return FakeResponse(self.image_bytes)
        return FakeResponse(glb_bytes(request.full_url.encode()))  # each task's model is a different file

    def run_job(self, kind, fields, client=None):
        # Canvas gives every job an out_dir of its own.
        self.runs = getattr(self, "runs", 0) + 1
        job = FakeJob({"out_dir": str(self.root / f"out-{self.runs}"), **fields})
        client = client or FakeClient()
        result = getattr(meshy_worker.Jobs(job, client, sleep=lambda s: None, opener=self.opener), kind)()
        if kind == "text":
            self.ack_text(result, client)
        return job, client, result

    def ack_text(self, result, client):
        self.assertTrue(Path(result["glb_path"]).is_file())
        ack = FakeJob({"delivered_id": result["record_id"], "delivery_receipt": result["receipt"]})
        self.assertTrue(json.loads(meshy_worker.Jobs(ack, client).runs()["payload"])["delivered"])

    def rigged(self):
        _, _, made = self.run_job("image", {"image": str(self.image), "pose_mode": "t-pose"})
        _, _, rig = self.run_job("rig", {"mesh": made["glb_path"], "animation": "walking"})
        return rig["glb_path"]


class WorkerTests(WorkerCase):
    def test_image_uploads_creates_polls_and_downloads(self):
        job, client, result = self.run_job("image", {
            "image": str(self.image), "images": "", "ai_model": "meshy-t2.5", "topology": "triangle",
            "should_texture": True, "enable_pbr": False, "target_polycount": 0, "pose_mode": "none",
            "texture_model": "", "texture_prompt": ""})
        self.assertEqual(client.names(), ["get_balance", "create_upload", "image_to_3d", "get_task", "get_task",
                                          "download_model"])
        args = client.args("image_to_3d")
        self.assertEqual(args["image_upload_id"], "up-1")
        self.assertEqual(args["ai_model"], "meshy-t2.5")
        self.assertNotIn("topology", args)  # smart topology makes triangles alone
        self.assertNotIn("should_remesh", args)
        self.assertNotIn("target_polycount", args)
        self.assertNotIn("pose_mode", args)
        self.assertNotIn("texture_model", args)
        self.assertRegex(args["request_id"], r"^[0-9a-f-]{36}$")
        put = self.opened[0]
        self.assertEqual(put.get_method(), "PUT")
        self.assertIsNone(put.get_header("Authorization"))
        self.assertTrue(Path(result["glb_path"]).is_file())
        self.assertEqual(meshy_worker.task_for(Path(result["glb_path"])), "task-image_to_3d")
        self.assertTrue(all(frac is not None for frac, _ in job.ticks))

    def test_several_views_go_to_multi_image(self):
        second = self.root / "back.jpg"
        second.write_bytes(b"jpeg")
        _, client, _ = self.run_job("image", {"images": [str(self.image), str(second)], "ai_model": "latest"})
        args = client.args("multi_image_to_3d")
        self.assertEqual(args["image_upload_ids"], ["up-1", "up-2"])
        self.assertEqual(client.args("create_upload")["format"], "png")

    def test_smart_topology_refuses_several_views_before_uploading(self):
        second = self.root / "back.jpg"
        second.write_bytes(b"jpeg")
        client = FakeClient()
        with self.assertRaisesRegex(ValueError, "does not take several views"):
            self.run_job("image", {"images": [str(self.image), str(second)], "ai_model": "meshy-t2"}, client)
        self.assertEqual(client.calls, [])

    def test_quads_or_face_count_turn_on_the_remesh(self):
        _, client, _ = self.run_job("image", {"image": str(self.image), "ai_model": "latest", "topology": "quad"})
        args = client.args("image_to_3d")
        self.assertEqual((args["should_remesh"], args["topology"]), (True, "quad"))
        self.assertNotIn("target_polycount", args)
        _, client, _ = self.run_job("text", {"prompt": "chair", "should_texture": False, "ai_model": "meshy-7.1",
                                             "topology": "triangle", "target_polycount": "8000"})
        args = client.args("text_to_3d_preview")
        self.assertEqual((args["should_remesh"], args["target_polycount"]), (True, 8000))
        _, client, _ = self.run_job("text", {"prompt": "chair", "should_texture": False, "topology": "triangle",
                                             "target_polycount": 0})
        self.assertNotIn("should_remesh", client.args("text_to_3d_preview"))

    def test_geometry_limits_are_checked_before_spending(self):
        for fields, message in (
                ({"ai_model": "latest", "target_polycount": 50}, "at least 100"),
                ({"ai_model": "meshy-t2", "target_polycount": 20000}, "100 to 15,000"),
                ({"ai_model": "meshy-t2.5", "topology": "quad"}, "triangles only"),
                ({"ai_model": "latest", "texture_model": "meshy-n1", "enable_pbr": True}, "PBR maps off"),
                ({"ai_model": "latest", "texture_model": "meshy-n1", "texture_prompt": "red"}, "picture alone"),
                ({"ai_model": "latest", "texture_model": "meshy-n1", "topology": "quad"}, "no quad remesh")):
            client = FakeClient()
            with self.assertRaisesRegex(ValueError, message):
                self.run_job("image", {"image": str(self.image), **fields}, client)
            self.assertEqual(client.calls, [], fields)

    def test_long_prompt_is_refused_not_cut(self):
        with self.assertRaisesRegex(ValueError, "up to 800 characters; this one has 801"):
            self.run_job("text", {"prompt": "x" * 801})

    def test_remesh_and_rig_repeat_the_same_request_but_generations_do_not(self):
        _, _, made = self.run_job("image", {"image": str(self.image)})
        ids = {}
        for run in range(2):
            _, client, _ = self.run_job("remesh", {"mesh": made["glb_path"], "topology": "quad",
                                                   "target_polycount": 8000})
            ids.setdefault("remesh", set()).add(client.args("remesh_model")["request_id"])
            _, client, _ = self.run_job("rig", {"mesh": made["glb_path"], "height_meters": "1.7"})
            ids.setdefault("rig", set()).add(client.args("rig_model")["request_id"])
            _, client, _ = self.run_job("text", {"prompt": "chair", "should_texture": False})
            ids.setdefault("text", set()).add(client.args("text_to_3d_preview")["request_id"])
        self.assertEqual((len(ids["remesh"]), len(ids["rig"]), len(ids["text"])), (1, 1, 2))

    def test_geometry_detail_needs_a_model_that_makes_it(self):
        _, client, _ = self.run_job("image", {"image": str(self.image), "ai_model": "meshy-7.1",
                                              "geometry_resolution": "4k"})
        self.assertEqual(client.args("image_to_3d")["geometry_resolution"], "4k")
        _, client, _ = self.run_job("text", {"prompt": "chair", "ai_model": "latest", "geometry_resolution": "2k",
                                             "should_texture": False})
        self.assertEqual(client.args("text_to_3d_preview")["geometry_resolution"], "2k")
        _, client, _ = self.run_job("image", {"image": str(self.image), "geometry_resolution": "standard"})
        self.assertNotIn("geometry_resolution", client.args("image_to_3d"))
        for model in ("latest", "meshy-7.5"):
            _, client, _ = self.run_job("image", {"image": str(self.image), "ai_model": model,
                                                  "geometry_resolution": "4k"})
            self.assertEqual(client.args("image_to_3d")["geometry_resolution"], "4k")
            self.assertNotIn("should_remesh", client.args("image_to_3d"))
        for fields, message in (({"ai_model": "meshy-t2", "geometry_resolution": "2k"}, "needs Meshy latest, 7.5 or 7.1"),
                                ({"geometry_resolution": "2k", "topology": "quad"}, "remesh away the 2K detail"),
                                ({"geometry_resolution": "4k", "target_polycount": 8000}, "remesh away the 4K detail")):
            client = FakeClient()
            with self.assertRaisesRegex(ValueError, message):
                self.run_job("image", {"image": str(self.image), **fields}, client)
            self.assertEqual(client.calls, [])  # refused before anything is uploaded or charged
        with self.assertRaisesRegex(ValueError, "made from one picture"):
            self.run_job("text", {"prompt": "chair", "ai_model": "meshy-7.1", "geometry_resolution": "4k"})

    def test_a_failed_take_is_not_answered_again(self):
        # Meshy answers a request_id with its task even when that task failed, so the next run asks anew.
        _, _, made = self.run_job("image", {"image": str(self.image)})
        rig = {"mesh": made["glb_path"], "height_meters": "1.7"}
        client = FakeClient({"task-rig_model": [("FAILED", 0)]})
        with self.assertRaisesRegex(RuntimeError, "failed: too dark"):
            self.run_job("rig", rig, client)
        failed = client.args("rig_model")["request_id"]
        _, client, _ = self.run_job("rig", rig)
        retake = client.args("rig_model")["request_id"]
        _, client, _ = self.run_job("rig", rig)
        self.assertNotEqual(retake, failed)
        self.assertEqual(client.args("rig_model")["request_id"], retake)  # a take that succeeded is answered again

    def test_a_late_failure_report_does_not_skip_a_take_that_succeeded(self):
        # Two cards with the same mesh and settings share take 0, which fails. One reports it and its rerun makes
        # take 1, which succeeds; the other reports take 0's failure afterwards. The next run still answers from take 1.
        _, _, made = self.run_job("image", {"image": str(self.image)})
        rig = {"mesh": made["glb_path"], "height_meters": "1.7"}
        late = FakeJob({"out_dir": str(self.root / "late"), **rig})
        late_jobs = meshy_worker.Jobs(late, FakeClient({"task-rig_model": [("FAILED", 0)]}), sleep=lambda s: None,
                                      opener=self.opener)
        late_jobs.create("rig_model", {"task_id": "task-image_to_3d", "height_meters": 1.7}, repeatable=True)
        with self.assertRaisesRegex(RuntimeError, "failed"):
            self.run_job("rig", rig, FakeClient({"task-rig_model": [("FAILED", 0)]}))
        _, client, _ = self.run_job("rig", rig)
        take1 = client.args("rig_model")["request_id"]
        with self.assertRaisesRegex(RuntimeError, "failed"):
            late_jobs.wait("task-rig_model", "Rigging", 0, 1)  # the late report of take 0
        _, client, _ = self.run_job("rig", rig)
        self.assertEqual(client.args("rig_model")["request_id"], take1)

    def test_a_refused_download_says_where_the_model_is(self):
        client = FakeClient()
        original = client.call

        def call(name, arguments):
            if name == "download_model":
                raise meshy_worker.ToolError("download_model: Please upgrade plan to download models")
            return original(name, arguments)
        client.call = call
        with self.assertRaises(RuntimeError) as caught:
            self.run_job("image", {"image": str(self.image)}, client)
        for part in ("Please upgrade plan to download models. It is kept in your Meshy account",
                     "https://www.meshy.ai/workspace?select_task=task-image_to_3d ", "https://www.meshy.ai/pricing "):
            self.assertIn(part, str(caught.exception))
        # After an upgrade the user recovers the model they already paid for explicitly (no auto-claim by params).
        _, _, listed = self.run_job("runs", {"card_kind": "image"})
        rec_id = json.loads(listed["payload"])["runs"][0]["id"]
        _, client, result = self.run_job("image", {"image": str(self.image), "recovery_id": rec_id})
        self.assertEqual(client.names(), ["get_task", "get_task", "download_model"])
        self.assertEqual(result["task_id"], "task-image_to_3d")

    def test_a_network_outage_after_creating_does_not_lose_the_task(self):
        client = FakeClient()
        original = client.call
        failures = {"get_task": 3, "download_model": 1}

        def flaky(name, arguments):
            if failures.get(name):
                failures[name] -= 1
                client.calls.append((name, dict(arguments)))
                raise meshy_mcp.NetworkError("Could not reach Meshy")
            return original(name, arguments)

        client.call = flaky
        job, _, result = self.run_job("text", {"prompt": "chair", "should_texture": False}, client)
        creates = [a["request_id"] for n, a in client.calls if n == "text_to_3d_preview"]
        self.assertEqual(len(creates), 1)
        self.assertTrue(Path(result["glb_path"]).is_file())
        self.assertIn("Reconnecting to Meshy", [stage for _, stage in job.ticks])

    def test_a_saved_model_meshy_no_longer_offers_is_refused_before_uploading(self):
        back = self.root / "back.png"
        back.write_bytes(b"\x89PNG back")
        image, views = {"image": str(self.image)}, {"view1": str(self.image), "view2": str(back)}
        for kind, fields, message in (
                ("image", {**image, "ai_model": "meshy-7"}, "model is set to Meshy 7, .* Meshy latest, Meshy 7.5"),
                ("image", {**image, "ai_model": "meshy-6"}, "model is set to Meshy 6, .* Meshy latest"),
                ("image", {**image, "texture_model": "meshy-6-lite"}, "texture model is set to Meshy 6 Lite, .* Meshy 7 "),
                ("text", {"prompt": "chair", "ai_model": "meshy-6-lite"}, "set to Meshy 6 Lite, .* Meshy 7.5"),
                ("multiview", {**views, "ai_model": "meshy-7"}, "set to Meshy 7, .* Meshy latest or Meshy 7.5"),
                ("retexture", {"mesh": str(self.image), "texture_prompt": "moss", "ai_model": "meshy-6"},
                 "set to Meshy 6, .* Meshy 7 texture or Meshy N1 texture")):
            client = FakeClient()
            with self.assertRaisesRegex(ValueError, message):
                self.run_job(kind, fields, client)
            self.assertEqual(client.calls, [], fields)

    def test_the_cards_offer_only_models_the_worker_takes(self):
        services = Path(__file__).resolve().parents[1] / "schemas" / "services"
        for service, key, models in (("image", "ai_model", meshy_worker.GEOMETRY_MODELS),
                                     ("text", "ai_model", meshy_worker.GEOMETRY_MODELS),
                                     ("multiview", "ai_model", meshy_worker.MULTIVIEW_MODELS),
                                     ("retexture", "ai_model", meshy_worker.TEXTURE_MODELS),
                                     ("image", "texture_model", {"": "", **meshy_worker.TEXTURE_MODELS}),
                                     ("rig", "skeleton_template", dict.fromkeys(("", *meshy_worker.SKELETONS)))):
            schema = json.loads((services / f"meshy-canvas-{service}.json").read_text(encoding="utf-8"))
            options = next(p for p in schema["params"] if p["key"] == key)["options"]
            self.assertLessEqual({o["value"] for o in options}, set(models), (service, key))

    def test_retexture_takes_words_or_a_picture(self):
        stray = self.root / "prop.glb"
        stray.write_bytes(glb_bytes(b"foreign2"))
        both = {"mesh": str(stray), "image": str(self.image), "texture_prompt": "moss"}
        client = FakeClient()
        with self.assertRaisesRegex(ValueError, "from words or from a picture, not both"):
            self.run_job("retexture", both, client)
        self.assertEqual(client.calls, [])
        _, client, _ = self.run_job("retexture", {**both, "texture_prompt": ""})
        self.assertEqual(client.args("texture_model")["texture_image_upload_id"], "up-2")
        self.assertNotIn("texture_prompt", client.args("texture_model"))

    def test_multiview_card_sends_its_views_front_first(self):
        back = self.root / "back.webp"
        back.write_bytes(b"webp")
        _, client, result = self.run_job("multiview", {
            "view1": str(self.image), "view2": "", "view3": str(back), "view4": "{{inputs.view4}}",
            "ai_model": "meshy-7.5", "should_texture": "true", "topology": "quad", "pose_mode": "t-pose"})
        self.assertEqual([a["format"] for n, a in client.calls if n == "create_upload"], ["png", "webp"])
        args = client.args("multi_image_to_3d")
        self.assertEqual(args["image_upload_ids"], ["up-1", "up-2"])
        self.assertEqual((args["ai_model"], args["topology"], args["pose_mode"]), ("meshy-7.5", "quad", "t-pose"))
        self.assertNotIn("image_upload_id", args)
        self.assertEqual(meshy_worker.task_for(Path(result["glb_path"])), "task-multi_image_to_3d")

    def test_multiview_needs_two_views(self):
        with self.assertRaisesRegex(ValueError, "two to four views"):
            self.run_job("multiview", {"view1": str(self.image), "view2": "", "view3": "", "view4": ""})

    def test_text_to_image_downloads_each_picture(self):
        client = FakeClient()
        original = client.call

        def call(name, arguments):
            result = original(name, arguments)
            if name == "get_task" and result["status"] == "SUCCEEDED":
                result["image_urls"] = ["https://assets.meshy.ai/a/1.png", "https://assets.meshy.ai/a/2.png"]
            return result

        client.call = call
        self.image_bytes = b"\x89PNG\r\n\x1a\n...."
        _, _, result = self.run_job("imagegen", {"prompt": "a robot", "aspect_ratio": "16:9", "image": ""}, client)
        self.assertEqual(client.args("text_to_image"), {**client.args("text_to_image"), "prompt": "a robot",
                                                        "aspect_ratio": "16:9"})
        self.assertEqual([Path(x).name for x in result["image_paths"]], ["meshy-image-1.png", "meshy-image-2.png"])

    def test_reference_picture_makes_image_to_image(self):
        client = FakeClient()
        original = client.call
        client.call = lambda n, a: {**original(n, a), "image_urls": ["https://assets.meshy.ai/x.jpg"]} \
            if n == "get_task" else original(n, a)
        self.image_bytes = b"\xff\xd8\xff\xe0 jpeg"
        _, _, result = self.run_job("imagegen", {"prompt": "back view", "aspect_ratio": "weird",
                                                 "image": [str(self.image)]}, client)
        args = client.args("image_to_image")
        self.assertEqual(args["image_upload_id"], "up-1")
        self.assertNotIn("aspect_ratio", args)
        self.assertTrue(result["image_paths"][0].endswith("meshy-image-1.jpg"))

    def test_remesh_uses_the_remembered_task(self):
        _, _, made = self.run_job("image", {"image": str(self.image)})
        _, client, result = self.run_job("remesh", {"mesh": made["glb_path"], "topology": "quad",
                                                    "target_polycount": "8000"})
        args = client.args("remesh_model")
        self.assertEqual((args["task_id"], args["topology"], args["target_polycount"]),
                         ("task-image_to_3d", "quad", 8000))
        self.assertEqual(meshy_worker.task_for(Path(result["glb_path"])), "task-remesh_model")

    def test_retexture_uploads_a_textured_or_foreign_mesh(self):
        stray = self.root / "prop.glb"
        stray.write_bytes(glb_bytes(b"foreign1"))
        _, client, _ = self.run_job("retexture", {"mesh": str(stray), "texture_prompt": "mossy stone",
                                                  "ai_model": "meshy-7", "enable_pbr": "true",
                                                  "texture_resolution": "4k", "image": ""})
        self.assertEqual(client.args("create_upload")["purpose"], "model")
        args = client.args("texture_model")
        self.assertEqual((args["model_upload_id"], args["texture_prompt"], args["texture_resolution"]),
                         ("up-1", "mossy stone", "4k"))
        self.assertNotIn("task_id", args)

    def test_retexture_skips_upload_size_limit_for_a_texturable_meshy_model(self):
        big = self.root / "big-untextured.glb"
        with big.open("wb") as stream:
            stream.truncate(meshy_worker.MAX_BYTES["model"] + 1)
        meshy_worker.remember(big, "task-big-1")
        client = FakeClient()
        original = client.call

        def call(name, arguments):
            answer = original(name, arguments)
            if name == "get_task" and arguments.get("task_id") == "task-big-1":
                answer["texturable"] = True
            return answer

        client.call = call
        _, _, result = self.run_job("retexture", {"mesh": str(big), "texture_prompt": "gold"}, client=client)
        self.assertEqual(result["task_id"], "task-texture_model")
        self.assertEqual(client.args("texture_model")["task_id"], "task-big-1")
        self.assertNotIn("create_upload", client.names())

    def test_retexture_enforces_upload_size_limit_when_uploading_a_model(self):
        foreign = self.root / "foreign-big.glb"
        with foreign.open("wb") as stream:
            stream.truncate(meshy_worker.MAX_BYTES["model"] + 1)
        client = FakeClient()
        with self.assertRaisesRegex(ValueError, "104 MB limit"):
            self.run_job("retexture", {"mesh": str(foreign), "texture_prompt": "wood"}, client=client)
        self.assertEqual(client.names(), [])

        known = self.root / "known-textured-big.glb"
        with known.open("wb") as stream:
            stream.truncate(meshy_worker.MAX_BYTES["model"] + 1)
        meshy_worker.remember(known, "task-known-big")
        client = FakeClient()
        with self.assertRaisesRegex(ValueError, "104 MB limit"):
            self.run_job("retexture", {"mesh": str(known), "texture_prompt": "wood"}, client=client)
        self.assertNotIn("create_upload", client.names())
        self.assertNotIn("texture_model", client.names())

    def test_retexture_n1_needs_a_reference_picture(self):
        with self.assertRaisesRegex(ValueError, "reference picture"):
            self.run_job("retexture", {"mesh": str(self.image), "ai_model": "meshy-n1", "texture_prompt": "x"})

    def test_text_previews_then_textures(self):
        _, client, result = self.run_job("text", {"prompt": "a wooden chest", "should_texture": "true",
                                                  "enable_pbr": "true", "ai_model": "latest"})
        self.assertEqual([n for n in client.names() if n != "get_task"],
                         ["get_balance", "text_to_3d_preview", "text_to_3d_refine", "download_model"])
        refine = client.args("text_to_3d_refine")
        self.assertEqual(refine["preview_task_id"], "task-text_to_3d_preview")
        self.assertTrue(refine["enable_pbr"])
        self.assertNotEqual(refine["request_id"], client.args("text_to_3d_preview")["request_id"])
        self.assertEqual(result["task_id"], "task-text_to_3d_refine")

    def test_text_without_texture_stops_at_preview(self):
        _, client, result = self.run_job("text", {"prompt": "rock", "should_texture": False})
        self.assertNotIn("text_to_3d_refine", client.names())
        self.assertEqual(result["task_id"], "task-text_to_3d_preview")

    def test_failed_task_reports_reason(self):
        client = FakeClient({"task-image_to_3d": [("FAILED", 0)]})
        with self.assertRaisesRegex(RuntimeError, "failed: too dark"):
            self.run_job("image", {"image": str(self.image)}, client)

    def test_rig_needs_a_mesh_this_extension_made(self):
        stray = self.root / "stray.glb"
        stray.write_bytes(glb_bytes(b"other123"))
        with self.assertRaisesRegex(ValueError, "this Meshy extension made"):
            self.run_job("rig", {"mesh": str(stray)})

    def test_rig_uses_remembered_task_and_animation(self):
        _, _, made = self.run_job("image", {"image": str(self.image)})
        _, client, result = self.run_job("rig", {"mesh": made["glb_path"], "height_meters": "1.8",
                                                 "animation": "walking"})
        self.assertEqual(client.args("rig_model")["task_id"], "task-image_to_3d")
        self.assertEqual(client.args("rig_model")["height_meters"], 1.8)
        self.assertEqual(client.args("download_model")["animation"], "walking")
        self.assertTrue(result["glb_path"].endswith("meshy-rig.glb"))

    def test_rig_skeleton(self):
        _, _, made = self.run_job("image", {"image": str(self.image)})
        rig = {"mesh": made["glb_path"], "height_meters": "1.7"}
        ids = []
        for skeleton in (None, "", "{{params.skeleton_template}}", "ue5_mannequin"):
            _, client, _ = self.run_job("rig", rig if skeleton is None else {**rig, "skeleton_template": skeleton})
            args = client.args("rig_model")
            self.assertEqual(args.get("skeleton_template"), "ue5_mannequin" if skeleton == "ue5_mannequin" else None)
            ids.append(args["request_id"])
        self.assertEqual((len(set(ids[:3])), len(set(ids))), (1, 2))  # the default repeats what a card made before
        with self.assertRaisesRegex(ValueError, "no ue4 skeleton"):
            self.run_job("rig", {**rig, "skeleton_template": "ue4"})

    def test_animate_plays_library_actions_in_order(self):
        character = self.rigged()
        ids = set()
        for run in range(2):
            _, client, result = self.run_job("animate", {"mesh": character, "source": "library",
                                                         "actions": "Dance (1), wave"})
            args = client.args("animate_model")
            ids.add(args["request_id"])
        self.assertEqual(client.args("get_task")["task_id"], "task-rig_model")
        self.assertEqual(client.args("list_animations")["search"], "wave")  # a name is looked up; "Name (id)" is not
        self.assertEqual((args["task_id"], args["action_ids"]), ("task-rig_model", [1, 2]))
        self.assertNotIn("motion_task_id", args)
        self.assertEqual(len(ids), 1)  # the same actions on the same rig answer from the first clip
        self.assertNotIn("text_to_motion", client.names())
        self.assertNotIn("animation", client.args("download_model"))
        self.assertTrue(result["glb_path"].endswith("meshy-animation.glb"))

    def test_animate_makes_a_motion_from_words(self):
        character = self.rigged()
        _, client, _ = self.run_job("animate", {"mesh": character, "source": "motion",
                                                "motion_prompt": "a person jumps twice", "duration": "2.5",
                                                "mode": "swift"})
        motion = client.args("text_to_motion")
        self.assertEqual((motion["prompt"], motion["duration"], motion["mode"]), ("a person jumps twice", 2.5, "swift"))
        self.assertEqual(client.args("animate_model")["motion_task_id"], "task-text_to_motion")
        self.assertNotIn("action_ids", client.args("animate_model"))
        self.assertLess(client.names().index("text_to_motion"), client.names().index("animate_model"))

    def test_animate_refuses_before_spending(self):
        character = self.rigged()
        _, _, model = self.run_job("image", {"image": str(self.image)})
        for fields, message in (
                ({"actions": ", ".join(str(i) for i in range(1, 12))}, "at most 10 actions"),
                ({"actions": ""}, "Add at least one action"),
                ({"source": "motion", "motion_prompt": ""}, "Describe the motion"),
                ({"source": "motion", "motion_prompt": "x" * 401}, "up to 400 characters"),
                ({"source": "motion", "motion_prompt": "wave", "duration": "3.3"}, "steps of half a second"),
                ({"actions": "1, 1"}, "listed twice"),
                ({"actions": "Moonwalk"}, "no action called 'Moonwalk'"),
                ({"actions": "1", "mesh": model["glb_path"]}, "wire Auto-Rig's result")):
            client = FakeClient()
            with self.assertRaisesRegex(ValueError, message):
                self.run_job("animate", {"mesh": character, **fields}, client)
            spent = [name for name in client.names() if name in ("animate_model", "text_to_motion", "create_upload")]
            self.assertEqual(spent, [], fields)

    def test_a_motion_is_not_paid_for_without_its_clip(self):
        character = self.rigged()
        motion = {"mesh": character, "source": "motion", "motion_prompt": "a person waves"}
        client = FakeClient(balance=12)  # Prime is 10 + 3
        with self.assertRaisesRegex(ValueError, "costs 13 credits .* balance is 12"):
            self.run_job("animate", motion, client)
        self.assertFalse({"text_to_motion", "animate_model"} & set(client.names()))
        _, client, _ = self.run_job("animate", {**motion, "mode": "swift"}, FakeClient(balance=6))  # 3 + 3
        self.assertEqual(client.args("text_to_motion")["mode"], "swift")
        _, client, _ = self.run_job("animate", {"mesh": character, "actions": "1"}, FakeClient(balance=0))
        self.assertIn("animate_model", client.names())  # it may be a free repeat, so Meshy judges its credits

    def test_animations_lists_actions_a_humanoid_can_play(self):
        _, client, result = self.run_job("animations", {"search": "a"})
        self.assertEqual([a["id"] for a in result["actions"]], [1, 2])  # the quadruped action is left out
        self.assertEqual(client.args("list_animations"), {"search": "a", "limit": 200})

    def test_untrusted_download_host_is_refused(self):
        with self.assertRaisesRegex(ValueError, "unexpected host"):
            meshy_worker._trusted_download("https://evil.example/model.glb")
        with self.assertRaisesRegex(ValueError, "unexpected host"):
            meshy_worker._trusted_download("http://assets.meshy.ai/model.glb")
        self.assertTrue(meshy_worker._trusted_download("https://assets.meshy.ai/a.glb"))

    def test_non_glb_download_is_refused(self):
        bad = self.root / "bad.glb"
        bad.write_bytes(b"<html>expired</html>")
        with self.assertRaisesRegex(ValueError, "not a GLB"):
            meshy_worker._check_glb(bad)

    def test_unsupported_image_format(self):
        tiff = self.root / "ref.tiff"
        tiff.write_bytes(b"II*")
        with self.assertRaisesRegex(ValueError, "PNG, JPEG or WebP"):
            self.run_job("image", {"image": str(tiff)})


class FakeServer(FakeClient):
    """A FakeClient that keeps request_ids as Meshy does: each names one task, or one failure, for good. ``script``
    maps a tool to answers given before the usual one: an exception to raise, or a dict to return."""

    def __init__(self, script=None, **kwargs):
        super().__init__(**kwargs)
        self.script = script or {}
        self.requests: dict[str, dict | Exception] = {}  # request_id -> its answer
        self.deleted: set[str] = set()
        self.made = 0

    def call(self, name, arguments):
        queue = self.script.get(name)
        if queue:
            self.calls.append((name, dict(arguments)))
            answer = queue.pop(0)
            if isinstance(answer, Exception):
                if SPENT in str(answer):
                    self.requests[arguments["request_id"]] = answer
                raise answer
            return answer
        if name == "get_task" and arguments["task_id"] in self.deleted:
            self.calls.append((name, dict(arguments)))
            raise meshy_mcp.ToolError("get_task: Task not found.")
        if "request_id" not in arguments:
            return super().call(name, arguments)
        self.calls.append((name, dict(arguments)))
        request = arguments["request_id"]
        if request not in self.requests:
            self.made += 1
            self.requests[request] = {"task_id": f"{name}-{self.made}", "status": "CREATED"}
        answer = self.requests[request]
        if isinstance(answer, Exception):
            raise answer
        return answer

    def ids(self, name):
        return [arguments["request_id"] for called, arguments in self.calls if called == name]


class Clock:
    """Time that passes only while the worker sleeps, or waits in get_task."""

    def __init__(self):
        self.now = 0.0

    def __call__(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds


class RecoveryTests(WorkerCase):
    """What happens to a paid task when something fails between its create and its download."""

    CARDS = {"image": "image_to_3d", "text": "text_to_3d_preview", "imagegen": "text_to_image"}
    TEXT_IDS = {"_meshy_canvas_id": "canvas-1", "_meshy_node_id": "node-1"}

    def fields(self, kind):
        return {
            "image": {"image": str(self.image)},
            "text": {"prompt": "chair", "should_texture": False, **self.TEXT_IDS},
            "imagegen": {"prompt": "a robot"},
        }[kind]

    def recover_last(self, server, kind, fields=None, *, allow_next=False, clock=None):
        """Recover the newest saved unfinished record for ``kind`` (auto-resume for text, explicit selection for others)."""
        if kind == "text" and not allow_next:
            return self.run_on(server, kind, fields, clock)
        result = self.run_on(server, "runs", {"card_kind": kind})
        listed = json.loads(result["payload"])["runs"]
        self.assertTrue(listed, f"expected an unfinished {kind} record")
        rec_id = listed[0]["id"]
        extra = {
            "recovery_id": rec_id,
            **({
                "allow_next_paid_step": True,
                "next_step_record_id": rec_id,
                "next_step_token": f"once-step-{self.runs}-{rec_id}",
            } if allow_next else {}),
        }
        if kind in ("imagegen", "image", "rig") and not allow_next:
            return self.run_on(server, kind, {**(fields or self.fields(kind)), **extra}, clock)
        return self.run_on(server, "recover", extra, clock)

    def run_on(self, server, kind, fields=None, clock=None):
        self.runs = getattr(self, "runs", 0) + 1
        self.job = job = FakeJob({"out_dir": str(self.root / f"out-{self.runs}"), **(fields or self.fields(kind))})
        clock = clock or Clock()
        original = server.call
        if kind in ("imagegen", "recover"):
            server.call = lambda n, a: {**original(n, a), "image_urls": ["https://assets.meshy.ai/x.png"]} \
                if n == "get_task" else original(n, a)
            self.image_bytes = b"\x89PNG\r\n\x1a\n...."
        try:
            jobs = meshy_worker.Jobs(job, server, sleep=clock.sleep, opener=self.opener, clock=clock)
            result = getattr(jobs, kind)()
            if kind == "text":
                self.ack_text(result, server)
            return result
        finally:
            server.call = original

    def test_an_unavailable_answer_while_waiting_does_not_end_the_run(self):
        for kind, tool in self.CARDS.items():
            server = FakeServer({"get_task": [meshy_mcp.ToolError("get_task: " + UNAVAILABLE)] * 8 +
                                             [meshy_mcp.NetworkError("Meshy is not answering just now (HTTP 502)")] * 8,
                                 "download_model": [meshy_mcp.ToolError("download_model: " + UNAVAILABLE)]})
            self.run_on(server, kind)
            self.assertEqual(server.made, 1, kind)

    def test_a_refreshed_sign_in_that_fails_for_now_does_not_end_the_run(self):
        server = FakeServer({"get_task": [meshy_auth.TransientAuthError("try again")]})
        self.run_on(server, "image")
        self.assertEqual(server.made, 1)

    def test_an_outage_ends_the_run_at_its_time_limit(self):
        server, clock = FakeServer({"get_task": [meshy_mcp.NetworkError("down")] * 1000}), Clock()
        with self.assertRaisesRegex(RuntimeError, "Recover it later without paying again"):
            self.run_on(server, "image", clock=clock)
        self.assertLessEqual(clock.now, meshy_worker.TASK_TIMEOUT)
        self.assertGreater(clock.now, meshy_worker.TASK_TIMEOUT - 60)

    def test_the_next_run_picks_up_a_task_an_ended_run_left(self):
        for kind, tool in self.CARDS.items():
            server = FakeServer({"get_task": [RuntimeError("the run ends here")]})
            with self.assertRaisesRegex(RuntimeError, "ends here"):
                self.run_on(server, kind)
            paid = len(server.ids(tool))
            if kind != "text":
                # Non-text cards refuse silent param-based auto-resume and make 0 new creates.
                with self.assertRaisesRegex(RuntimeError, "Meshy Recover|unfinished"):
                    self.run_on(server, kind)
                self.assertEqual(len(server.ids(tool)), paid, kind)
            result = self.recover_last(server, kind)
            self.assertEqual((paid, len(server.ids(tool)), server.made), (1, 1, 1), kind)
            self.assertEqual(result["task_id"], f"{tool}-1")
            self.assertEqual(self.run_on(server, kind)["task_id"], f"{tool}-2")  # a finished run is a new take next time

    def test_other_settings_or_another_picture_do_not_pick_it_up(self):
        server = FakeServer({"get_task": [RuntimeError("the run ends here")]})
        with self.assertRaises(RuntimeError):
            self.run_on(server, "image")
        other = self.root / "other.png"
        other.write_bytes(b"\x89PNG other")
        self.assertEqual(self.run_on(server, "image", {"image": str(other)})["task_id"], "image_to_3d-2")
        self.assertEqual(self.run_on(server, "image", {"image": str(self.image), "ai_model": "meshy-7.5"})["task_id"],
                         "image_to_3d-3")

    def test_cards_running_at_once_with_the_same_settings_each_make_their_own(self):
        server, results = FakeServer(), []
        original = server.call
        card1 = {"prompt": "chair", "should_texture": False, "_meshy_canvas_id": "c1", "_meshy_node_id": "n1"}
        card2 = {"prompt": "chair", "should_texture": False, "_meshy_canvas_id": "c1", "_meshy_node_id": "n2"}

        def call(name, arguments):
            if name == "get_task" and not results:
                results.append(None)
                server.call = original
                results[0] = self.run_on(server, "text", card2)["task_id"]  # a second text card, while the first waits
                server.call = call
            return original(name, arguments)

        server.call = call
        self.assertEqual((self.run_on(server, "text", card1)["task_id"], results),
                         ("text_to_3d_preview-1", ["text_to_3d_preview-2"]))

    def test_a_texture_that_was_lost_does_not_pay_for_the_preview_again(self):
        server = FakeServer({"text_to_3d_refine": [meshy_mcp.ToolError(
            "text_to_3d_refine: Not enough Meshy credits for this generation." + FREED)]})
        text = {"prompt": "a chest", "should_texture": True, **self.TEXT_IDS}
        with self.assertRaisesRegex(RuntimeError, "Not enough Meshy credits for this generation.$"):
            self.run_on(server, "text", text)
        # Explicit recovery with allow_next_paid_step continues texture without paying for preview again.
        result = self.recover_last(server, "text", text, allow_next=True)
        self.assertEqual(len(server.ids("text_to_3d_preview")), 1)
        self.assertEqual(result["task_id"], "text_to_3d_refine-2")

    def test_a_step_meshy_refuses_keeps_preview_for_manual_recovery_without_silent_recreate(self):
        refusal = "text_to_3d_refine: this preview cannot be textured." + FREED
        server = FakeServer({"text_to_3d_refine": [meshy_mcp.ToolError(refusal)]})
        text = {"prompt": "a chest", "should_texture": True, **self.TEXT_IDS}
        with self.assertRaisesRegex(RuntimeError, "cannot be textured.$"):
            self.run_on(server, "text", text)
        # Auto-resume stops without silently starting step 2 or recreating step 1.
        with self.assertRaisesRegex(RuntimeError, "next paid step"):
            self.run_on(server, "text", text)
        self.assertEqual(len(server.ids("text_to_3d_preview")), 1)
        # User can recover the preview without paying more via manual recovery.
        result = self.run_on(server, "runs", {"card_kind": "text"})
        rec_id = json.loads(result["payload"])["runs"][0]["id"]
        preview = self.run_on(server, "recover", {"recovery_id": rec_id})
        self.assertEqual(preview["task_id"], "text_to_3d_preview-1")

    def test_an_unknown_outcome_keeps_record_and_never_resends_billable_create(self):
        unknown = {"task_id": "", "status": "RESULT_UNKNOWN"}
        for idx, lost in enumerate((unknown, meshy_mcp.NetworkError("lost"),
                                    meshy_mcp.ToolError("text_to_3d_preview: " + UNAVAILABLE))):
            server = FakeServer({"text_to_3d_preview": [lost]})
            fields = {"prompt": f"unk-{idx}", "should_texture": False,
                      "_meshy_canvas_id": "c-unk", "_meshy_node_id": f"n-unk-{idx}"}
            with self.assertRaises(RuntimeError) as caught:
                self.run_on(server, "text", fields)
            self.assertIn("has not confirmed", str(caught.exception))
            self.assertEqual(len(server.ids("text_to_3d_preview")), 1)
            # Retrying does NOT resend the potentially billable create request.
            with self.assertRaisesRegex(RuntimeError, "has not confirmed"):
                self.run_on(server, "text", fields)
            self.assertEqual(len(server.ids("text_to_3d_preview")), 1)

    def test_a_task_meshy_cannot_say_it_started_is_kept_and_not_waited_forever(self):
        server = FakeServer({"get_task": [{"status": "RESULT_UNKNOWN", "progress": 0}] * 1000})
        clock = Clock()
        with self.assertRaisesRegex(RuntimeError, "cannot say whether this task finished.*task ID is saved"):
            self.run_on(server, "text", clock=clock)
        self.assertLess(clock.now, 2 * meshy_worker.UNKNOWN_PATIENCE)
        server.script = {}
        self.assertGreater(clock.now, meshy_worker.UNKNOWN_PATIENCE)
        server.calls.clear()
        result = self.run_on(server, "text")
        self.assertEqual(result["task_id"], "text_to_3d_preview-1")
        self.assertEqual(set(server.names()), {"get_task", "download_model"})
        self.assertEqual(server.made, 1)

    def test_invalid_picture_lists_do_not_pin_the_count_before_a_download(self):
        link = "https://assets.meshy.ai/one.png"
        self.image_bytes = b"\x89PNG\r\n\x1a\n...."
        for i, invalid in enumerate(([link, " "], [link, link])):
            with self.subTest(invalid=invalid):
                self._sign_in_default(f"pictures-{i}")
                server = FakeServer()

                def pictures(links):
                    server.script = {"get_task": [{"task_id": "text_to_image-1", "status": "SUCCEEDED",
                                                   "image_urls": links}]}

                def recover(selection, links):
                    pictures(links)
                    return self.run_job("recover", {"recovery_id": selection}, server)[2]

                pictures(invalid)
                before = len(self.opened)
                with self.assertRaisesRegex(RuntimeError, "incomplete"):
                    self.run_job("imagegen", {"prompt": f"trees {i}"}, server)
                account = meshy_auth.account_site()
                rid = meshy_runs.list_records(*account, kind="imagegen")[0]["id"]
                with self.assertRaisesRegex(RuntimeError, "picture"):
                    recover(rid, invalid + [link])
                self.assertEqual(len(self.opened), before)
                result = recover(rid, [link])
                self.assertEqual(result["image_paths"], [result["asset_path"]])
                self.run_on(server, "runs", {"delivered_id": rid, "delivery_receipt": result["receipt"]})
                self.assertEqual(meshy_runs.list_records(*account), [])
                recent = meshy_runs.list_recent(*account)[0]["id"]
                with self.assertRaisesRegex(RuntimeError, "incomplete"):
                    recover(recent, invalid)
                self.assertEqual(len(recover(recent, [link])["image_paths"]), 1)
                self.assertEqual(len(server.ids("text_to_image")), 1)
                self.assertEqual(len(self.opened), before + 2)

    def test_image_recovery_validates_every_link_and_retries_the_whole_set(self):
        server = FakeServer()
        self.stopped_when(server, "get_task", "imagegen")
        account = meshy_auth.account_site()
        rid = meshy_runs.list_records(*account)[0]["id"]
        links = ["https://assets.meshy.ai/a.png", "https://assets.meshy.ai/b.png"]
        self.image_bytes = b"\x89PNG\r\n\x1a\n...."

        def recover(selection, urls):
            server.script = {"get_task": [{"task_id": "text_to_image-1", "status": "SUCCEEDED", "image_urls": urls}]}
            return self.run_job("recover", {"recovery_id": selection}, server)[2]

        bucket = meshy_runs.account_bucket(*account)
        stale = meshy_runs.Run(bucket / (rid + ".json")).delivery_receipt(bucket)
        with self.assertRaisesRegex(ValueError, "changed"):
            self.run_on(server, "runs", {"delivered_id": rid, "delivery_receipt": stale})
        for urls in ([], [links[0], None], ["", links[1]], [links[0], links[0]]):
            with self.assertRaises((RuntimeError, ValueError)):
                recover(rid, urls)
        with mock.patch.object(self, "opener", side_effect=[FakeResponse(self.image_bytes), FakeResponse(b"bad")]):
            with self.assertRaisesRegex(ValueError, "picture"):
                recover(rid, links)
        self.assertEqual(meshy_runs.list_recent(*account), [])
        self.assertEqual(meshy_runs.list_records(*account)[0]["id"], rid)
        with self.assertRaisesRegex(RuntimeError, "picture"):
            recover(rid, links[:1])
        result = recover(rid, links)
        self.assertEqual([Path(p).name for p in result["image_paths"]], ["meshy-image-1.png", "meshy-image-2.png"])
        self.assertEqual(result["asset_path"], result["image_paths"][0])
        self.assertEqual(meshy_runs.list_recent(*account), [])
        self.run_on(server, "runs", {"delivered_id": rid, "delivery_receipt": result["receipt"]})
        choice = meshy_runs.list_recent(*account)[0]["id"]
        with self.assertRaisesRegex(RuntimeError, "picture"):
            recover(choice, links[:1])
        recent = recover(choice, links)
        self.assertEqual(len(recent["image_paths"]), 2)
        self.assertEqual([req.full_url for req in self.opened[-2:]], links)
        self.assertEqual(len(server.ids("text_to_image")), 1)

        # Archives written by older versions have no picture count. Read all available pictures
        # without rewriting the archive or invalidating its recent-result selection.
        archive = bucket / (rid + ".delivered")
        raw = json.loads(archive.read_text())
        del raw["steps"]["text_to_image"]["image_count"]
        archive.write_text(json.dumps(raw))
        original = archive.read_bytes()
        choice = meshy_runs.list_recent(*account)[0]["id"]
        server.calls.clear()
        recent = recover(choice, links)
        self.assertEqual(len(recent["image_paths"]), 2)
        self.run_on(server, "runs", {"delivered_id": choice, "delivery_receipt": recent["receipt"]})
        self.assertEqual(archive.read_bytes(), original)
        self.assertEqual(server.names(), ["get_task"])

    def test_known_id_recovers_after_unknown_polls_including_older_records(self):
        for textured in (False, True):
            with self.subTest(textured=textured):
                server = FakeServer()
                fields = {**self.fields("text"), "should_texture": textured}
                task = ("text_to_3d_refine-2" if textured else "text_to_3d_preview-1")
                server.states[task] = [("RESULT_UNKNOWN", 0)]
                with self.assertRaisesRegex(RuntimeError, "cannot say"):
                    self.run_on(server, "text", fields)
                account = meshy_auth.account_site()
                rid = meshy_runs.list_records(*account)[0]["id"]
                path = meshy_runs.account_bucket(*account) / (rid + ".json")
                raw = json.loads(path.read_text())
                raw["state"] = "result_unknown"  # Existing records used this for both kinds of uncertainty.
                path.write_text(json.dumps(raw))
                server.calls.clear()
                server.states[task] = [("SUCCEEDED", 100)]
                result = self.run_on(server, "recover", {"recovery_id": rid})
                self.assertEqual(result["task_id"], task)
                self.assertEqual(server.names(), ["get_task", "download_model"])
                self.assertTrue(all(args["task_id"] == task for _, args in server.calls))
                self.run_on(server, "runs", {"delivered_id": rid, "delivery_receipt": result["receipt"]})
                self.assertEqual(meshy_runs.list_records(*account), [])

    def test_unknown_preview_never_authorizes_a_texture(self):
        server = FakeServer(states={"text_to_3d_preview-1": [("RESULT_UNKNOWN", 0)]})
        fields = {**self.fields("text"), "should_texture": True}
        with self.assertRaisesRegex(RuntimeError, "cannot say"):
            self.run_on(server, "text", fields)
        record = meshy_runs.list_records(*meshy_auth.account_site())[0]
        self.assertFalse(record["result_unknown"])
        self.assertFalse(record["awaiting_next_step"])
        rid = record["id"]
        server.calls.clear()
        server.states["text_to_3d_preview-1"] = [("SUCCEEDED", 100)]
        approval = {"recovery_id": rid, "allow_next_paid_step": True,
                    "next_step_record_id": rid, "next_step_token": "old-approval"}
        with self.assertRaisesRegex(ValueError, "status"):
            self.run_on(server, "recover", approval)
        with self.assertRaisesRegex(RuntimeError, "not started automatically"):
            self.run_on(server, "text", fields)
        with self.assertRaisesRegex(ValueError, "already been used"):
            self.run_on(server, "recover", approval)
        self.assertEqual(set(server.names()), {"get_task"})
        self.assertEqual(server.made, 1)

    def test_rechecked_first_step_keeps_the_original_task_for_fresh_approval(self):
        for kind, fields, first, second, _ in self.two_steps():
            with self.subTest(kind=kind):
                task = first + "-1"
                previous = meshy_runs.list_recent(*meshy_auth.account_site())
                server = FakeServer(states={task: [("RESULT_UNKNOWN", 0)]})
                with self.assertRaisesRegex(RuntimeError, "cannot say"):
                    self.run_on(server, kind, fields)
                account = meshy_auth.account_site()
                rid = meshy_runs.list_records(*account, kind=kind)[0]["id"]
                approval = {"recovery_id": rid, "allow_next_paid_step": True,
                            "next_step_record_id": rid, "next_step_token": "early-" + kind}
                with self.assertRaisesRegex(ValueError, "status"):
                    self.run_on(server, "recover", approval)
                server.calls.clear()
                server.states[task] = [("SUCCEEDED", 100)]
                if kind == "text":
                    preview = self.run_on(server, "recover", {"recovery_id": rid})
                    self.assertEqual(preview["task_id"], task)
                    for _ in range(2):
                        self.run_on(server, "runs", {"delivered_id": rid, "delivery_receipt": preview["receipt"]})
                else:
                    with self.assertRaisesRegex(RuntimeError, "Motion.*kept"):
                        self.run_on(server, "recover", {"recovery_id": rid})
                record, = meshy_runs.list_records(*account, kind=kind)
                self.assertEqual((record["id"], record["task_id"], record["awaiting_next_step"]), (rid, task, True))
                self.assertEqual(meshy_runs.list_recent(*account), previous)
                self._sign_in_default("other")
                with self.assertRaisesRegex(ValueError, "account"):
                    self.run_on(server, "recover", approval)
                self._sign_in_default()
                with self.assertRaisesRegex(ValueError, "already been used"):
                    self.run_on(server, "recover", approval)
                self.assertEqual(server.made, 1)
                self.assertTrue(set(server.names()) <= {"get_task", "download_model"})
                result = self.run_on(server, "recover", {**approval, "next_step_token": "fresh-" + kind})
                self.assertEqual(server.args(second)["preview_task_id" if kind == "text" else "motion_task_id"], task)
                self.assertEqual(server.made, 2)
                self.run_on(server, "runs", {"delivered_id": rid, "delivery_receipt": result["receipt"]})
                self.assertEqual(meshy_runs.list_records(*account, kind=kind), [])

    def test_unusable_task_ids_cannot_be_polled_or_approve_a_step(self):
        for index, bad in enumerate(("  ", 42, None)):
            server = FakeServer({"text_to_3d_preview": [{"task_id": bad, "status": "RESULT_UNKNOWN"}]})
            fields = {**self.fields("text"), "prompt": f"unknown-{index}", "should_texture": True}
            with self.assertRaisesRegex(RuntimeError, "not confirmed"):
                self.run_on(server, "text", fields)
            rid = next(r["id"] for r in meshy_runs.list_records(*meshy_auth.account_site())
                       if r["detail"] == fields["prompt"])
            server.calls.clear()
            with self.assertRaisesRegex(RuntimeError, "not confirmed"):
                self.run_on(server, "text", fields)
            with self.assertRaisesRegex(RuntimeError, "not confirmed"):
                self.run_on(server, "recover", {"recovery_id": rid, "allow_next_paid_step": True,
                                               "next_step_record_id": rid, "next_step_token": "unused"})
            self.assertEqual(server.calls, [])

    def run_rejected_create(self, server, kind, fields, rejected_tool, *, after="unavailable"):
        """Run a real transport against a fake token endpoint and a scripted tool server."""
        client = meshy_mcp.Client()
        client._initialized = True
        attempts = []

        def http(method, url, *, body=None, form=None, **kwargs):
            if form:
                if after == "unavailable":
                    return 503, {}, b"{}"
                if after == "timeout":
                    raise TimeoutError()
                if after == "stop":
                    self.job.stopped = True
                return 200, {}, json.dumps({"access_token": fake_jwt("acct-default", "2"),
                                             "expires_in": 900}).encode()
            name = body["params"]["name"]
            args = body["params"]["arguments"]
            if name == rejected_tool:
                attempts.append(args["request_id"])
                if len(attempts) == 1:
                    return 401, {"www-authenticate": "Bearer invalid_token"}, b""
                server.call(name, args)
                raise TimeoutError("reply lost")
            return 200, {}, json.dumps({"id": body["id"],
                                        "result": {"structuredContent": server.call(name, args)}}).encode()

        with (mock.patch.object(meshy_auth, "http", http),
              mock.patch.object(meshy_auth, "sign_in", side_effect=AssertionError)):
            with self.assertRaises(Stopped if after == "stop" else RuntimeError) as caught:
                self.run_on(client, kind, fields)
        self.assertEqual(len(attempts), 2 if after == "lost" else 1)
        self.assertEqual(len(set(attempts)), 1)
        return str(caught.exception)

    def test_rejected_first_create_and_failed_refresh_leave_no_pending_charge(self):
        for after in ("unavailable", "timeout", "stop"):
            with self.subTest(after=after):
                self._sign_in_default()
                server = FakeServer()
                fields = {**self.fields("text"), "prompt": after}
                self.run_rejected_create(server, "text", fields, "text_to_3d_preview", after=after)
                self.assertEqual(server.made, 0)
                pending = meshy_runs.list_records(*meshy_auth.account_site())
                self.assertNotIn(after, [r["detail"] for r in pending])
                self.run_on(server, "text", fields)
                self.assertEqual(server.made, 1)

    def test_refresh_failure_during_fresh_texture_keeps_the_preview(self):
        server = FakeServer()
        fields = {**self.fields("text"), "should_texture": True}
        self.run_rejected_create(server, "text", fields, "text_to_3d_refine")
        record, = meshy_runs.list_records(*meshy_auth.account_site())
        self.assertTrue(record["awaiting_next_step"])
        self.assertFalse(record["result_unknown"])
        with self.assertRaisesRegex(RuntimeError, "not started automatically"):
            self.run_on(server, "text", fields)
        self.assertEqual(server.made, 1)
        self.assertEqual(self.recover_last(server, "text", allow_next=True)["task_id"], "text_to_3d_refine-2")

    def test_rejected_continuation_keeps_first_step_and_requires_fresh_approval(self):
        for kind, fields, first, second, _ in self.two_steps():
            with self.subTest(kind=kind):
                server = FakeServer()
                self.stopped_when(server, first, kind, fields)
                rid = meshy_runs.list_records(*meshy_auth.account_site(), kind=kind)[0]["id"]
                approval = {"recovery_id": rid, "allow_next_paid_step": True,
                            "next_step_record_id": rid, "next_step_token": "rejected-" + kind}
                self.run_rejected_create(server, "recover", approval, second)
                self.assertEqual(server.made, 1)
                self._sign_in_default("another")
                with self.assertRaisesRegex(ValueError, "account"):
                    self.run_on(server, "recover", {"recovery_id": rid})
                self._sign_in_default()
                if kind == "text":
                    result = self.run_on(server, "recover", {"recovery_id": rid})
                    self.assertEqual(result["task_id"], first + "-1")
                    self.run_on(server, "runs", {"delivered_id": rid, "delivery_receipt": result["receipt"]})
                else:
                    with self.assertRaisesRegex(RuntimeError, "Motion.*kept"):
                        self.run_on(server, "recover", {"recovery_id": rid})
                with self.assertRaisesRegex(ValueError, "already been used"):
                    self.run_on(server, "recover", approval)
                self.assertEqual(server.made, 1)
                result = self.run_on(server, "recover", {**approval, "next_step_token": "fresh-" + kind})
                self.assertEqual((result["task_id"], len(server.ids(first))), (second + "-2", 1))

    def test_refresh_success_then_lost_create_reply_cannot_be_replayed(self):
        for textured in (False, True):
            self._sign_in_default()
            server = FakeServer()
            fields = {**self.fields("text"), "should_texture": textured}
            tool = "text_to_3d_refine" if textured else "text_to_3d_preview"
            message = self.run_rejected_create(server, "text", fields, tool, after="lost")
            self.assertIn("not confirmed", message)
            self.assertEqual(server.made, 2 if textured else 1)
            server.calls.clear()
            with self.assertRaisesRegex(RuntimeError, "not confirmed"):
                self.run_on(server, "text", fields)
            with self.assertRaisesRegex(RuntimeError, "not confirmed"):
                self.recover_last(server, "text", allow_next=True)
            self.assertEqual(server.calls, [])

    def test_a_generation_whose_create_failed_gets_a_new_request(self):
        server = FakeServer({"image_to_3d": [meshy_mcp.ToolError("image_to_3d: " + UNAVAILABLE + SPENT)]})
        self.run_on(server, "image")
        self.assertEqual((len(set(server.ids("image_to_3d"))), server.names().count("create_upload")), (2, 1))

    def test_a_generation_deleted_on_the_website_is_not_recreated_on_recovery(self):
        server = FakeServer({"get_task": [RuntimeError("the run ends here")]})
        with self.assertRaises(RuntimeError):
            self.run_on(server, "image")
        server.deleted.add("image_to_3d-1")
        with self.assertRaisesRegex(RuntimeError, "did not find this saved task"):
            self.recover_last(server, "image")
        self.assertEqual(server.made, 1)

    def repeatable(self):
        """Each repeatable step: its card, its settings and its tool."""
        character = self.rigged()
        _, _, made = self.run_job("image", {"image": str(self.image)})
        return (("remesh", {"mesh": made["glb_path"], "topology": "quad", "target_polycount": 8000}, "remesh_model"),
                ("rig", {"mesh": made["glb_path"], "height_meters": "1.6"}, "rig_model"),
                ("animate", {"mesh": character, "actions": "1"}, "animate_model"))

    def test_a_repeatable_step_whose_create_failed_gets_a_new_request(self):
        for kind, fields, tool in self.repeatable():
            broken = meshy_mcp.ToolError(f"{tool}: " + UNAVAILABLE + SPENT)
            server = FakeServer({tool: [broken, broken]})
            with self.assertRaisesRegex(RuntimeError, "Nothing was made: run this card again"):
                self.run_on(server, kind, fields)
            result = self.run_on(server, kind, fields)
            self.assertEqual(result["task_id"], f"{tool}-1")
            self.assertEqual(len(set(server.ids(tool))), 3, kind)
            self.run_on(server, kind, fields)
            self.assertEqual(len(set(server.ids(tool))), 3, kind)  # and then repeats the one that worked

    def test_a_repeatable_step_keeps_its_request_through_any_other_refusal(self):
        for kind, fields, tool in self.repeatable():
            server = FakeServer({tool: [meshy_mcp.ToolError(f"{tool}: Too many tasks are queued." + FREED)]})
            with self.assertRaisesRegex(RuntimeError, "^Too many tasks are queued.$"):
                self.run_on(server, kind, fields)
            self.run_on(server, kind, fields)
            self.assertEqual(len(set(server.ids(tool))), 1, kind)

    def test_a_repeatable_step_whose_result_was_deleted_is_made_anew(self):
        for kind, fields, tool in self.repeatable():
            server = FakeServer()
            first = self.run_on(server, kind, fields)
            self.assertEqual(self.run_on(server, kind, fields)["task_id"], first["task_id"])
            server.deleted.add(first["task_id"])
            again = self.run_on(server, kind, fields)
            self.assertNotEqual(again["task_id"], first["task_id"], kind)
            self.assertEqual(self.run_on(server, kind, fields)["task_id"], again["task_id"])

    def test_a_task_deleted_while_it_runs_is_not_paid_for_again_unasked(self):
        server = FakeServer({"get_task": [{"status": "IN_PROGRESS", "progress": 5},
                                          meshy_mcp.ToolError("get_task: Task not found.")]})
        with self.assertRaisesRegex(RuntimeError, "Run this card again to make a new one"):
            self.run_on(server, "image")
        self.assertEqual(server.made, 1)

    def test_get_task_waits_on_the_server(self):
        server, clock = FakeServer(), Clock()
        original = server.call

        def call(name, arguments):
            if name == "get_task":
                clock.now += arguments.get("wait_seconds", 0)
            return original(name, arguments)
        server.call = call
        self.run_on(server, "image", clock=clock)
        self.assertEqual(server.args("get_task")["wait_seconds"], meshy_worker.WAIT_SECONDS)
        self.assertEqual(clock.now, 2 * meshy_worker.WAIT_SECONDS)  # no sleep on top of the server's wait

    def test_get_task_is_polled_where_the_server_does_not_wait(self):
        refusal = 'get_task: validating "arguments": unexpected additional properties ["wait_seconds"]'
        server, clock = FakeServer({"get_task": [meshy_mcp.ToolError(refusal)]}), Clock()
        self.run_on(server, "image", clock=clock)
        self.assertEqual(clock.now, meshy_worker.POLL_SECONDS)
        self.assertNotIn("wait_seconds", server.calls[-2][1])

    def stopped_when(self, server, tool, kind="image", fields=None, clock=None):
        """Run a card that is stopped while ``tool`` is being called; the calls made from then on."""
        original, since = server.call, []

        def call(name, arguments):
            if name == tool:
                self.job.stopped = True
            if self.job.stopped:
                since.append(name)
            return original(name, arguments)

        server.call = call
        try:
            with self.assertRaises(Stopped):
                self.run_on(server, kind, fields, clock)
        finally:
            server.call = original
        return since

    def test_a_run_stopped_while_waiting_is_picked_up(self):
        for kind, tool in self.CARDS.items():
            server = FakeServer()
            self.assertEqual(self.stopped_when(server, "get_task", kind), ["get_task"], kind)
            self.assertEqual((self.recover_last(server, kind)["task_id"], server.made), (f"{tool}-1", 1), kind)

    def test_a_run_stopped_as_its_task_finishes_uses_no_download(self):
        for kind, tool in self.CARDS.items():
            server = FakeServer(states={f"{tool}-1": [("SUCCEEDED", 100)]})
            self.assertEqual(self.stopped_when(server, "get_task", kind), ["get_task"], kind)

    def test_a_run_stopped_during_an_outage_ends_within_a_second(self):
        server, clock = FakeServer({"get_task": [meshy_mcp.NetworkError("down")] * 1000}), Clock()
        sleep = clock.sleep

        def stop_later(seconds):
            sleep(seconds)
            self.job.stopped = clock.now >= 100  # in one of the long waits between two calls

        clock.sleep = stop_later
        with self.assertRaises(Stopped):
            self.run_on(server, "image", clock=clock)
        self.assertLess(clock.now, 101)
        server.script = {}
        self.assertEqual((self.recover_last(server, "image")["task_id"], server.made), ("image_to_3d-1", 1))

    def test_a_run_stopped_during_the_download_is_picked_up(self):
        server, opener = FakeServer(), self.opener

        def stopping(request, timeout=None):
            self.job.stopped = self.job.stopped or request.get_method() == "GET"
            return opener(request, timeout)

        self.opener = stopping
        with self.assertRaises(Stopped):
            self.run_on(server, "image")
        self.assertEqual(list(self.root.glob("out-1/*")), [])
        self.opener = opener
        self.assertEqual((self.recover_last(server, "image")["task_id"], server.made), ("image_to_3d-1", 1))

    def test_a_run_stopped_before_its_create_pays_for_nothing(self):
        server = FakeServer()
        self.assertEqual(self.stopped_when(server, "create_upload"), ["create_upload"])
        self.assertEqual(server.made, 0)

    def test_a_run_stopped_during_balance_check_skips_uploads(self):
        server = FakeServer()
        self.assertEqual(self.stopped_when(server, "get_balance"), ["get_balance"])
        self.assertEqual([r.get_method() for r in self.opened], [])
        self.assertEqual(server.made, 0)

    def test_a_run_stopped_before_download_makes_no_http_get(self):
        server = FakeServer(states={"text_to_image-1": [("SUCCEEDED", 100)]})
        self.assertEqual(self.stopped_when(server, "get_task", "imagegen"), ["get_task"])
        self.assertEqual([r for r in self.opened if r.get_method() == "GET"], [])
        self.assertEqual((self.recover_last(server, "imagegen")["task_id"], server.made), ("text_to_image-1", 1))

        self.opened.clear()
        server = FakeServer()
        self.assertEqual(self.stopped_when(server, "download_model", "image"), ["download_model"])
        self.assertEqual([r for r in self.opened if r.get_method() == "GET"], [])
        self.assertEqual((self.recover_last(server, "image")["task_id"], server.made), ("image_to_3d-1", 1))

    def test_a_run_stopped_during_an_empty_download_keeps_its_task(self):
        server, opener = FakeServer(), self.opener
        self.stopped_when(server, "get_task", "image")  # leaves a paid task for the resumed run

        def empty_on_stop(request, timeout=None):
            if request.get_method() == "GET":
                self.job.stopped = True
                return FakeResponse(b"")
            return opener(request, timeout)

        self.opener = empty_on_stop
        try:
            with self.assertRaises(Stopped):
                self.recover_last(server, "image")
        finally:
            self.opener = opener
        self.assertEqual((self.recover_last(server, "image")["task_id"], server.made), ("image_to_3d-1", 1))

    def test_a_run_stopped_during_download_retry_makes_no_further_get(self):
        server, opener, gets = FakeServer(), self.opener, []

        def fail_and_stop(request, timeout=None):
            if request.get_method() == "GET":
                gets.append(request.full_url)
                self.job.stopped = True
                raise URLError("reset")
            return opener(request, timeout)

        self.opener = fail_and_stop
        try:
            with self.assertRaises(Stopped):
                self.run_on(server, "image")
        finally:
            self.opener = opener
        self.assertEqual(len(gets), 1)
        self.assertEqual((self.recover_last(server, "image")["task_id"], server.made), ("image_to_3d-1", 1))

        # Stop on the last retry attempt also cancels instead of reporting a network error.
        server, gets = FakeServer(), []

        def stop_on_last_attempt(request, timeout=None):
            if request.get_method() == "GET":
                gets.append(request.full_url)
                if len(gets) == 4:
                    self.job.stopped = True
                raise URLError("reset")
            return opener(request, timeout)

        self.opener = stop_on_last_attempt
        try:
            with self.assertRaises(Stopped):
                self.run_on(server, "image")
        finally:
            self.opener = opener
        self.assertEqual(len(gets), 4)
        self.assertEqual((self.recover_last(server, "image")["task_id"], server.made), ("image_to_3d-1", 1))

    def test_a_run_stopped_during_its_create_keeps_unknown_record_without_resending(self):
        server = FakeServer({"text_to_3d_preview": [meshy_mcp.NetworkError("lost")]})
        with self.assertRaisesRegex(RuntimeError, "has not confirmed"):
            self.run_on(server, "text")
        server.script = {}
        calls_before = len(server.calls)
        with self.assertRaisesRegex(RuntimeError, "has not confirmed"):
            self.run_on(server, "text")
        self.assertEqual((len(server.calls), server.made), (calls_before, 0))

    def test_a_stopped_rerun_does_not_replay_an_unanswered_create(self):
        server = FakeServer({"text_to_3d_preview": [meshy_mcp.NetworkError("lost")]})
        with self.assertRaisesRegex(RuntimeError, "has not confirmed"):
            self.run_on(server, "text")
        server.script = {}
        calls_before = len(server.calls)
        job = FakeJob({"out_dir": str(self.root / "stopped-rerun"), **self.fields("text")})
        job.stopped = True
        with self.assertRaises((Stopped, RuntimeError)):
            meshy_worker.Jobs(job, server, sleep=lambda s: None, opener=self.opener).text()
        self.assertEqual((len(server.calls), server.made), (calls_before, 0))

    def overlap(self, ends_after):
        """Run a text card, stop it while Meshy holds its get_task call, and run the same card again; that call returns
        once the second run has slept ``ends_after`` seconds."""
        server, clock, waiting, answer = FakeServer(), Clock(), threading.Event(), threading.Event()
        original, ended = server.call, []

        def held(name, arguments):
            if name == "get_task" and not waiting.is_set():
                waiting.set()
                answer.wait(10)
            return original(name, arguments)

        first = FakeJob({"out_dir": str(self.root / "first"), **self.fields("text")})
        server.call = held

        def run_first():
            try:
                meshy_worker.Jobs(first, server, sleep=lambda s: None, opener=self.opener).text()
            except Stopped:
                ended.append(True)

        thread = threading.Thread(target=run_first)
        thread.start()
        self.assertTrue(waiting.wait(10))
        first.stopped = True
        sleep = clock.sleep

        def sleeping(seconds):
            sleep(seconds)
            if clock.now >= ends_after and not answer.is_set():
                answer.set()
                thread.join(10)

        clock.sleep = sleeping
        try:
            result = self.run_on(server, "text", clock=clock)
        finally:
            answer.set()
            thread.join(10)
        self.assertEqual(ended, [True])
        return result, server, clock

    def test_a_run_started_while_the_stopped_one_is_ending_picks_up_its_task(self):
        result, server, _ = self.overlap(ends_after=meshy_worker.WAIT_SECONDS + 2)
        self.assertEqual((result["task_id"], server.made), ("text_to_3d_preview-1", 1))
        self.assertIn("Waiting for another run on this card to end", [stage for _, stage in self.job.ticks])

    def test_a_run_that_does_not_end_stops_without_creating_a_duplicate(self):
        server, clock, waiting, answer = FakeServer(), Clock(), threading.Event(), threading.Event()
        original, ended = server.call, []

        def held(name, arguments):
            if name == "get_task" and not waiting.is_set():
                waiting.set()
                answer.wait(10)
            return original(name, arguments)

        first = FakeJob({"out_dir": str(self.root / "first"), **self.fields("text")})
        server.call = held

        def run_first():
            try:
                meshy_worker.Jobs(first, server, sleep=lambda s: None, opener=self.opener).text()
            except Stopped:
                ended.append(True)

        thread = threading.Thread(target=run_first)
        thread.start()
        self.assertTrue(waiting.wait(10))
        first.stopped = True
        try:
            with self.assertRaisesRegex(RuntimeError, "already in progress"):
                self.run_on(server, "text", clock=clock)
            self.assertEqual(server.made, 1)
            self.assertLess(clock.now, meshy_runs.ENDING_SECONDS + 10)
        finally:
            answer.set()
            thread.join(10)
        self.assertEqual(ended, [True])
        # Once the first run ended, the saved task is picked up cleanly.
        self.assertEqual((self.run_on(server, "text")["task_id"], server.made), ("text_to_3d_preview-1", 1))

    def test_stop_ends_the_wait_for_another_run(self):
        acct, site = meshy_auth.account_site()
        ck = meshy_runs.card_hash(acct, site, "text", "c-wait", "n-wait")
        with meshy_runs.prepare_run(
            account=acct, account_uncertain=False, site=site, kind="text", card_key=ck,
            settings=["text", {"prompt": "same"}], file_hashes=[], expected_steps=["text_to_3d_preview"],
            repeatable=False, makes_model=True, summary={"detail": "same"},
        ) as (held, _):
            held.save("text_to_3d_preview", task_id="T1")
            job, clock = FakeJob({}), Clock()
            jobs = meshy_worker.Jobs(job, FakeServer(), sleep=clock.sleep)
            job.stopped = True
            with self.assertRaises(Stopped), meshy_runs.prepare_run(
                account=acct, account_uncertain=False, site=site, kind="text", card_key=ck,
                settings=["text", {"prompt": "same"}], file_hashes=[], expected_steps=["text_to_3d_preview"],
                repeatable=False, makes_model=True, summary={"detail": "same"}, pause=jobs.pause,
            ):
                self.fail("claimed a record in use")
            self.assertEqual(clock.now, 0)

    def test_the_client_stops_retrying_when_the_run_is_stopped(self):
        job = FakeJob({})
        jobs = meshy_worker.Jobs(job, sleep=lambda s: None)
        jobs.client._token, jobs.client._initialized = "t", True
        posts = []

        def http(*args, **kwargs):
            posts.append(1)
            job.stopped = True
            return 502, {}, b""

        with mock.patch.object(meshy_auth, "http", http), self.assertRaises(Stopped):
            jobs.client.call("get_task", {"task_id": "T1"})
        self.assertEqual(len(posts), 1)

    def test_picking_a_task_up_does_not_keep_it_longer(self):
        day, now = 24 * 3600, [1_000_000_000.0]
        refused = meshy_mcp.ToolError("download_model: Please upgrade plan to download models")
        server = FakeServer({"download_model": [refused] * 3})
        with mock.patch.object(meshy_runs.time, "time", lambda: now[0]):
            for _ in range(3):
                with self.assertRaisesRegex(RuntimeError, "Recover it later without paying for it again"):
                    self.run_on(server, "text")
                now[0] += 14 * day
            self.assertEqual(server.made, 1)
            self.assertEqual(self.run_on(server, "text")["task_id"], "text_to_3d_preview-2")  # 42 days on

    def two_steps(self):
        """Each card of two paid steps: its settings, its tools and what the second one costs."""
        motion = {"mesh": self.rigged(), "source": "motion", "motion_prompt": "a person waves"}
        return (("text", {"prompt": "a chest", **self.TEXT_IDS}, "text_to_3d_preview", "text_to_3d_refine", 10),
                ("animate", motion, "text_to_motion", "animate_model", 3))

    def test_a_second_step_without_credits_says_the_first_is_kept(self):
        for kind, fields, first, second, price in self.two_steps():
            server = FakeServer({second: [meshy_mcp.ToolError(f"{second}: Not enough Meshy credits." + FREED)]})
            original = server.call

            def call(name, arguments):
                if name == second:
                    server.balance = 1
                return original(name, arguments)

            server.call = call
            with self.assertRaises(ValueError) as caught:
                self.run_on(server, kind, fields)
            self.assertRegex(str(caught.exception), f"^The next step costs {price} credits and the Meshy balance is "
                                                    "1. What is already made is kept")
            self.assertNotIn("Nothing was started", str(caught.exception))
            with self.assertRaises(ValueError) as caught2:
                self.recover_last(server, kind, fields, allow_next=True)
            self.assertRegex(str(caught2.exception), f"^The next step costs {price} credits and the Meshy balance is "
                                                     "1. What is already made is kept")
            server.call, server.balance = original, price
            self.recover_last(server, kind, fields, allow_next=True)
            self.assertEqual((len(server.ids(first)), len(server.ids(second))), (1, 2), kind)

    def test_a_finished_second_step_does_not_need_the_first_one_any_more(self):
        for kind, fields, first, second, _ in self.two_steps():
            server = FakeServer()
            self.assertEqual(self.stopped_when(server, "download_model", kind, fields), ["download_model"])
            server.deleted.add(f"{first}-1")
            self.assertEqual((self.recover_last(server, kind, fields)["task_id"], server.made), (f"{second}-2", 2), kind)

    def test_a_second_step_whose_answer_was_lost_keeps_unknown_record_without_resending(self):
        for kind, fields, first, second, _ in self.two_steps():
            server = FakeServer({second: [meshy_mcp.NetworkError("lost")]})
            with self.assertRaisesRegex(RuntimeError, "has not confirmed"):
                self.run_on(server, kind, fields)
            server.script = {}
            with self.assertRaisesRegex(RuntimeError, "has not confirmed"):
                self.recover_last(server, kind, fields)
            self.assertEqual(len(server.ids(second)), 1, kind)

    def test_deleted_second_step_does_not_silently_recreate_on_recovery(self):
        for kind, fields, first, second, _ in self.two_steps():
            server = FakeServer()
            self.stopped_when(server, "download_model", kind, fields)
            server.deleted.add(f"{second}-2")
            with self.assertRaisesRegex(RuntimeError, "did not find this saved task"):
                self.recover_last(server, kind, fields)
            self.assertEqual((len(server.ids(first)), len(server.ids(second))), (1, 1), kind)

    def test_a_short_balance_stops_before_anything_is_sent(self):
        back = self.root / "back.png"
        back.write_bytes(b"\x89PNG back")
        stray = self.root / "prop.glb"
        stray.write_bytes(glb_bytes(b"foreign3"))
        image = {"image": str(self.image)}
        for kind, fields, price in (
                ("image", image, 30), ("image", {**image, "should_texture": False}, 20),
                ("image", {**image, "geometry_resolution": "4k"}, 35), ("image", {**image, "ai_model": "meshy-t2"}, 15),
                ("multiview", {"view1": str(self.image), "view2": str(back)}, 30),
                ("text", {"prompt": "chair"}, 30), ("text", {"prompt": "chair", "should_texture": False}, 20),
                ("imagegen", {"prompt": "a robot"}, 9), ("imagegen", {"prompt": "a robot", "image": str(self.image)}, 12),
                ("retexture", {"mesh": str(stray), "texture_prompt": "moss", "texture_resolution": "8k"}, 15),
                ("retexture", {"mesh": str(stray), "image": str(self.image), "ai_model": "meshy-n1"}, 10)):
            server = FakeServer(balance=price - 1)
            with self.assertRaisesRegex(ValueError, f"costs {price} credits and the Meshy balance is {price - 1}"):
                self.run_on(server, kind, fields)
            self.assertEqual(server.names(), ["get_balance"], fields)
            self.run_on(FakeServer(balance=price), kind, fields)

    def test_a_balance_that_cannot_be_read_does_not_stop_a_run(self):
        server = FakeServer({"get_balance": [meshy_mcp.ToolError("get_balance: " + UNAVAILABLE)]})
        self.run_on(server, "image")
        self.assertEqual(server.made, 1)

    def test_fresh_multi_step_run_stops_when_balance_cannot_be_read(self):
        for kind, fields, first, _, _ in self.two_steps():
            for bad in (meshy_mcp.NetworkError("down"), {"balance": None, "prices": {}, "other_prices": {}}):
                server = FakeServer({"get_balance": [bad]})
                with self.assertRaisesRegex(RuntimeError, "Could not confirm.*balance|try again"):
                    self.run_on(server, kind, fields)
                self.assertEqual((len(server.ids(first)), server.made), (0, 0), (kind, bad))

    def test_resumed_multi_step_run_continues_when_balance_cannot_be_read(self):
        for kind, fields, first, second, _ in self.two_steps():
            server = FakeServer()
            self.stopped_when(server, first, kind, fields)
            self.assertEqual(len(server.ids(first)), 1, kind)
            server.script = {"get_balance": [meshy_mcp.NetworkError("down")]}
            # Explicit continuation of step 2 proceeds even when balance cannot be read (already paid step 1).
            result = self.recover_last(server, kind, fields, allow_next=True)
            self.assertEqual((result["task_id"], len(server.ids(first)), len(server.ids(second))),
                             (f"{second}-2", 1, 1), kind)

    def _session_store(self):
        saved = {}
        patches = [
            mock.patch.object(meshy_store, "load", lambda: dict(saved)),
            mock.patch.object(meshy_store, "save", lambda s: (saved.clear(), saved.update(s))),
            mock.patch.object(meshy_store, "clear", lambda: saved.clear()),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        return saved

    def _sign_in_fake(self, user_id: str, token_id: str = "1", *, include_user_id: bool = True,
                      raw_token: str | None = None):
        server = {"resource": meshy_auth.RESOURCE, "issuer": "https://api.meshy.ai",
                  "token_endpoint": "https://api.meshy.ai/oauth/token", "revocation_endpoint": None,
                  "authorization_endpoint": "https://api.meshy.ai/oauth/authorize"}
        tokens = {"access_token": raw_token if raw_token is not None else fake_jwt(user_id, token_id),
                  "refresh_token": f"rt-{user_id}-{token_id}", "expires_in": 900}
        if include_user_id:
            tokens["user_id"] = user_id
        meshy_auth._save(server, meshy_auth.CLIENT, tokens)

    def test_account_switch_isolates_paid_runs_and_preserves_original_record(self):
        self._session_store()
        self._sign_in_fake("acct-a", "1")
        server_a = FakeServer()
        server_a.made = 99  # account A creates text_to_3d_preview-100
        fields = {"prompt": "castle", "should_texture": False, **self.TEXT_IDS}
        self.stopped_when(server_a, "get_task", "text", fields)
        self.assertEqual(server_a.made, 100)

        # Switch to account B: account A's task id does not exist in B's account, and B must not load or discard it.
        meshy_auth.sign_out()
        self._sign_in_fake("acct-b", "1")
        server_b = FakeServer()
        server_b.deleted.add("text_to_3d_preview-100")
        res_b = self.run_on(server_b, "text", fields)
        self.assertEqual((res_b["task_id"], server_b.made), ("text_to_3d_preview-1", 1))
        self.assertNotIn("text_to_3d_preview-100", [a.get("task_id") for _, a in server_b.calls])

        # Switch back to account A (with a refreshed token): still resumes A's original task.
        meshy_auth.sign_out()
        self._sign_in_fake("acct-a", "2", include_user_id=False)
        res_a = self.run_on(server_a, "text", fields)
        self.assertEqual((res_a["task_id"], server_a.made), ("text_to_3d_preview-100", 100))

    def test_same_account_token_refresh_keeps_recovery_key(self):
        saved = self._session_store()
        self._sign_in_fake("acct-a", "1")
        server = FakeServer()
        self.stopped_when(server, "get_task", "image")
        # Simulate rotating refresh for the same account without repeating user_id in response.
        meshy_auth._save(saved, meshy_auth.CLIENT,
                         {"access_token": fake_jwt("acct-a", "2"), "refresh_token": "rt-a-2", "expires_in": 900},
                         previous=dict(saved))
        result = self.recover_last(server, "image")
        self.assertEqual((result["task_id"], server.made), ("image_to_3d-1", 1))

    def test_api_key_switch_isolates_runs_without_storing_plaintext_key(self):
        self._session_store()
        secret_a, secret_b = "msy_fake_secret_account_a_123456", "msy_fake_secret_account_b_654321"
        fields = {"prompt": "lantern", "should_texture": False, **self.TEXT_IDS}
        server_a, server_b = FakeServer(), FakeServer()
        with mock.patch.dict("os.environ", {"MESHY_API_KEY": secret_a}):
            self.stopped_when(server_a, "get_task", "text", fields)
        for path in (self.root / "state").rglob("*"):
            if path.is_file():
                self.assertNotIn(secret_a.encode(), path.read_bytes())
        with mock.patch.dict("os.environ", {"MESHY_API_KEY": secret_b}):
            res_b = self.run_on(server_b, "text", fields)
            self.assertEqual((res_b["task_id"], server_b.made), ("text_to_3d_preview-1", 1))
        with mock.patch.dict("os.environ", {"MESHY_API_KEY": secret_a}):
            res_a = self.run_on(server_a, "text", fields)
            self.assertEqual((res_a["task_id"], server_a.made), ("text_to_3d_preview-1", 1))

    def test_account_switch_isolates_assets_and_retakes(self):
        self._session_store()
        mesh = self.root / "shared.glb"
        mesh.write_bytes(glb_bytes(b"shared-mesh"))
        self._sign_in_fake("acct-a", "1")
        meshy_worker.remember(mesh, "task-a-1")
        meshy_worker.note_failed_take("remesh-k", 0)
        self.assertEqual((meshy_worker.task_for(mesh), meshy_worker.retakes("remesh-k")), ("task-a-1", 1))

        meshy_auth.sign_out()
        self._sign_in_fake("acct-b", "1")
        self.assertEqual((meshy_worker.task_for(mesh), meshy_worker.retakes("remesh-k")), (None, 0))

        meshy_auth.sign_out()
        self._sign_in_fake("acct-a", "2")
        self.assertEqual((meshy_worker.task_for(mesh), meshy_worker.retakes("remesh-k")), ("task-a-1", 1))

    def test_relogin_or_refresh_cannot_redirect_a_paid_call(self):
        for boundary in ("expired", "create", "refresh", "site", "unknown", "opaque", "stop", "same"):
            with self.subTest(boundary=boundary):
                self._sign_in_default("first")
                if boundary == "expired":
                    self._saved_session["expires_at"] = 0
                server, paid = FakeServer(), []
                client = meshy_mcp.Client()
                client._initialized = True
                rejected = False

                def login(*args, **kwargs):
                    self._sign_in_default("second")
                    return dict(self._saved_session)

                def http(method, url, *, form=None, body=None, headers=None, **kw):
                    nonlocal rejected
                    if form:
                        if boundary == "opaque":
                            return 200, {}, b'{"access_token":"opaque","expires_in":900}'
                        if boundary in ("refresh", "same", "stop"):
                            if boundary == "stop":
                                self.job.stopped = True
                            sub = "second" if boundary == "refresh" else "first"
                            return 200, {}, json.dumps({"access_token": fake_jwt(sub, "2"),
                                                        "expires_in": 900}).encode()
                        return 400, {}, b'{"error":"invalid_grant"}'
                    name = body["params"]["name"]
                    if name == "text_to_3d_preview":
                        if not rejected and boundary not in ("expired", "site", "unknown"):
                            rejected = True
                            return 401, {"www-authenticate": "Bearer invalid_token"}, b""
                        paid.append(headers["Authorization"] == "Bearer " + fake_jwt("first", "2"))
                    result = server.call(name, body["params"]["arguments"])
                    if name == "get_balance" and boundary == "site":
                        self._saved_session["resource"] = "https://other.invalid/mcp"
                    if name == "get_balance" and boundary == "unknown":
                        self._saved_session.pop("user_id")
                        self._saved_session["access_token"] = "opaque"
                    return 200, {"content-type": "application/json"}, json.dumps(
                        {"id": body["id"], "result": {"structuredContent": result}}).encode()

                with mock.patch.object(meshy_auth, "http", http), mock.patch.object(meshy_auth, "sign_in", login):
                    fields = {**self.fields("text"), "prompt": boundary}
                    if boundary == "stop":
                        with self.assertRaises(Stopped):
                            self.run_on(client, "text", fields)
                        self.assertEqual(paid, [])
                    elif boundary == "same":
                        self.run_on(client, "text", fields)
                        self.assertEqual(paid, [True])
                    else:
                        with self.assertRaisesRegex(RuntimeError, "account|sign-in|site"):
                            self.run_on(client, "text", fields)
                        self.assertEqual(paid, [])
                for who in ("first", "second"):
                    self._sign_in_default(who)
                    self.assertEqual(meshy_runs.list_records(*meshy_auth.account_site()), [])

    def test_missing_site_or_conflicting_subject_cannot_start_a_run(self):
        for change in ({"resource": ""}, {"user_id": "different"}):
            self._sign_in_default()
            self._saved_session.update(change)
            server = FakeServer()
            with self.assertRaisesRegex(RuntimeError, "account|site"):
                self.run_on(server, "text")
            self.assertEqual(server.calls, [])

    def test_auto_resume_rechecks_ownership_after_locking(self):
        server = FakeServer()
        self.stopped_when(server, "get_task", "text")
        acquire = meshy_runs._acquire_with_wait

        def replace(path, pause):
            handle = acquire(path, pause)
            record = json.loads(path.read_text(encoding="utf-8"))
            record["account_hash"] = "another"
            path.write_text(json.dumps(record), encoding="utf-8")
            return handle

        server.calls.clear()
        with mock.patch.object(meshy_runs, "_acquire_with_wait", replace), self.assertRaisesRegex(RuntimeError, "changed"):
            self.run_on(server, "text")
        self.assertEqual(server.calls, [])

    def test_switch_after_acceptance_keeps_only_the_original_task(self):
        server = FakeServer()
        original = server.call

        def switch(name, args):
            result = original(name, args)
            if name == "text_to_3d_preview":
                self._sign_in_default("other")
            return result

        with mock.patch.object(server, "call", switch), self.assertRaisesRegex(RuntimeError, "account"):
            self.run_on(server, "text")
        self.assertEqual(meshy_runs.list_records(*meshy_auth.account_site()), [])
        self.assertNotIn("get_task", server.names())
        self._sign_in_default()
        self.assertEqual(self.run_on(server, "text")["task_id"], "text_to_3d_preview-1")
        self.assertEqual(server.made, 1)

    def test_unscoped_assets_and_retakes_are_not_shared(self):
        self._saved_session.clear()
        meshy_worker.remember(self.image, "old")
        meshy_worker.note_failed_take("key", 0)
        self._sign_in_default()
        self.assertIsNone(meshy_worker.task_for(self.image))
        self.assertEqual(meshy_worker.retakes("key"), 0)
        legacy = self.root / "state" / "assets" / meshy_worker.fingerprint(self.image)
        legacy.write_text("unattributed", encoding="utf-8")
        self.assertIsNone(meshy_worker.task_for(self.image))

    def test_failed_second_step_keeps_first_and_requires_new_approval(self):
        for kind, fields, first, second, _ in self.two_steps():
            with self.subTest(kind=kind):
                server = FakeServer()
                self.stopped_when(server, first, kind, fields)
                rid = meshy_runs.list_records(*meshy_auth.account_site(), kind=kind)[0]["id"]
                approval = {"recovery_id": rid, "allow_next_paid_step": True,
                            "next_step_record_id": rid, "next_step_token": "once-" + kind}
                server.states[second + "-2"] = [("FAILED", 100)]
                with self.assertRaisesRegex(RuntimeError, "failed"):
                    self.run_on(server, "recover", approval)
                with self.assertRaisesRegex(ValueError, "already been used"):
                    self.run_on(server, "recover", approval)
                if kind == "text":
                    result = self.run_on(server, "recover", {"recovery_id": rid})
                    self.assertEqual(result["task_id"], first + "-1")
                    self.run_on(server, "runs", {"delivered_id": rid, "delivery_receipt": result["receipt"]})
                else:
                    with self.assertRaisesRegex(RuntimeError, "Motion.*kept"):
                        self.run_on(server, "recover", {"recovery_id": rid})
                self.assertEqual(server.made, 2)
                result = self.run_on(server, "recover", {**approval, "next_step_token": "again-" + kind})
                self.assertEqual((result["task_id"], len(server.ids(first))), (second + "-3", 1))

    def test_polling_a_failed_second_task_cannot_arm_a_future_retry(self):
        server = FakeServer()
        fields = {"prompt": "vase", "should_texture": True, **self.TEXT_IDS}
        self.stopped_when(server, "text_to_3d_refine", "text", fields)
        rid = meshy_runs.list_records(*meshy_auth.account_site())[0]["id"]
        server.states["text_to_3d_refine-2"] = [("CANCELED", 100)]
        approval = {"recovery_id": rid, "allow_next_paid_step": True,
                    "next_step_record_id": rid, "next_step_token": "poll"}
        with self.assertRaisesRegex(RuntimeError, "canceled"):
            self.run_on(server, "recover", approval)
        with self.assertRaisesRegex(ValueError, "already been used"):
            self.run_on(server, "recover", approval)
        self.assertEqual(server.made, 2)

    def test_account_switch_during_recovery_download_preserves_record_and_asset_owner(self):
        server = FakeServer()
        self.stopped_when(server, "get_task", "text")
        rid = meshy_runs.list_records(*meshy_auth.account_site())[0]["id"]
        original = server.call

        def switch(name, args):
            if name == "download_model":
                self._sign_in_default("other")
            return original(name, args)

        self.opened.clear()
        with mock.patch.object(server, "call", switch), self.assertRaisesRegex(RuntimeError, "account"):
            self.run_on(server, "recover", {"recovery_id": rid})
        self.assertEqual(self.opened, [])
        self.assertEqual(meshy_runs.list_records(*meshy_auth.account_site()), [])
        self._sign_in_default()
        self.assertEqual(self.run_on(server, "recover", {"recovery_id": rid})["task_id"], "text_to_3d_preview-1")
        self.assertEqual(server.made, 1)

    def test_corrupt_approval_history_stops_replay(self):
        bucket = meshy_runs.account_bucket(*meshy_auth.account_site())
        meshy_runs.consume_one_shot_nonce(bucket, "once", scope="next_step")
        path = bucket / "consumed-nonces.json"
        for damaged in ("{", "[]", '{"key":"invalid"}'):
            path.write_text(damaged, encoding="utf-8")
            with self.assertRaisesRegex(RuntimeError, "read"):
                meshy_runs.consume_one_shot_nonce(bucket, "once", scope="next_step")
            self.assertEqual(path.read_text(encoding="utf-8"), damaged)

    def test_second_click_before_first_save_stops_without_creating(self):
        server = FakeServer()
        original = server.call

        def overlap(name, args):
            if name == "get_balance":
                with mock.patch.object(server, "call", original), self.assertRaisesRegex(RuntimeError, "in progress"):
                    self.run_on(server, "text")
            return original(name, args)

        with mock.patch.object(server, "call", overlap):
            self.run_on(server, "text")
        self.assertEqual(server.made, 1)

    def test_stop_between_save_and_send_leaves_no_unknown_create(self):
        server = FakeServer()
        original = meshy_runs.Run.save

        def stop(record, *args, **kwargs):
            original(record, *args, **kwargs)
            self.job.stopped = True

        with mock.patch.object(meshy_runs.Run, "save", stop), self.assertRaises(Stopped):
            self.run_on(server, "text")
        self.assertEqual((server.made, meshy_runs.list_records(*meshy_auth.account_site())), (0, []))

    def test_uncertain_account_identity_does_not_drop_record_or_recharge(self):
        self._session_store()
        self._sign_in_fake("acct-opaque", "1", include_user_id=False, raw_token="opaque-token-no-sub")
        server = FakeServer()
        fields = {"prompt": "pillar", "should_texture": False, **self.TEXT_IDS}
        for _ in range(2):
            with self.assertRaisesRegex(RuntimeError, "account|sign in|confirmed"):
                self.run_on(server, "text", fields)
        self.assertEqual(server.calls, [])

    def test_a_repeatable_step_says_what_it_costs_when_credits_run_out(self):
        for kind, fields, tool in self.repeatable():
            short = meshy_mcp.ToolError(f"{tool}: Not enough Meshy credits for this generation." + FREED)
            price = OTHER_PRICES[tool]
            with self.assertRaisesRegex(ValueError, f"costs {price} credits and the Meshy balance is 1"):
                self.run_on(FakeServer({tool: [short]}, balance=1), kind, fields)

    def test_the_free_plan_is_warned_once_before_credits_are_spent(self):
        for kind, fields in (("image", None), ("text", {"prompt": "chair"})):
            server = FakeServer(downloads=FREE)
            with self.assertRaisesRegex(ValueError, "^No credits were spent. .* Run this card again to make the model"):
                self.run_on(server, kind, fields)
            self.assertEqual(server.names(), ["get_balance"])
            self.run_on(server, kind, fields)
            self.assertGreaterEqual(server.made, 1)
        for downloads in ({**FREE, "extra_left": 1}, {**FREE, "plan": "starter"}, None):
            self.run_on(FakeServer(downloads=downloads), "text", {"prompt": f"chair {downloads}"})
        self.run_on(FakeServer(downloads=FREE), "imagegen")  # pictures are not affected


class McpClientTests(unittest.TestCase):
    def test_status_shows_credits_and_downloads_left(self):
        def shown(downloads):
            client = mock.Mock()
            client.return_value.call.return_value = {"balance": 120, "prices": {}, "downloads": downloads}
            with mock.patch.object(meshy_auth, "signed_in", return_value=True), \
                    mock.patch.object(meshy_worker, "Client", client):
                return meshy_worker.Jobs(FakeJob({}), FakeClient()).status()["text"]

        starter = {"plan": "starter", "unlimited": False, "period_left": 7, "period_limit": 10, "extra_left": 0}
        head = "Signed in to Meshy · 120 credits"
        self.assertEqual(shown(None), head)
        self.assertEqual(shown(starter), head + " · 7 of 10 downloads left this period")
        self.assertEqual(shown({**starter, "extra_left": 1}),
                         head + " · 7 of 10 downloads left this period, 1 extra download left")
        self.assertEqual(shown({"plan": "pro", "unlimited": True, "period_left": 0, "period_limit": 0, "extra_left": 0}),
                         head + " · Unlimited downloads")
        # The Free plan's count for the period does not say whether a model made here can be saved.
        self.assertEqual(shown(FREE), head + " · Saving a model may need a paid plan or extra downloads")
        self.assertEqual(shown({**FREE, "extra_left": 2}), head + " · 2 extra downloads left")

    def test_status_stops_retrying_when_the_run_is_stopped(self):
        job, clock, posts = FakeJob({}), Clock(), []
        jobs = meshy_worker.Jobs(job, sleep=clock.sleep)

        def fake_http(method, url, **kwargs):
            sent = kwargs["body"]
            if sent.get("method") == "initialize":
                return 200, {"content-type": "application/json"}, json.dumps({
                    "jsonrpc": "2.0", "id": sent["id"], "result": {"protocolVersion": meshy_mcp.PROTOCOL_VERSION}}).encode()
            if sent.get("method") == "notifications/initialized":
                return 202, {}, b""
            posts.append(sent.get("method"))
            job.stopped = True
            return 429, {"retry-after": "30"}, b""

        with mock.patch.object(meshy_auth, "signed_in", return_value=True), \
                mock.patch.object(meshy_auth, "access_token", return_value="t"), \
                mock.patch.object(meshy_auth, "http", fake_http), \
                mock.patch.object(meshy_mcp.time, "sleep", side_effect=AssertionError("uninterruptible sleep")), \
                self.assertRaises(Stopped):
            jobs.status()
        self.assertEqual((posts, clock.now), (["tools/call"], 0.0))

    def test_a_server_that_keeps_failing_counts_as_an_outage(self):
        client = meshy_mcp.Client(pause=lambda s: None)
        client._initialized = True
        for status in (429, 500, 502, 503, 504):
            http = mock.Mock(return_value=(status, {}, b"<html>"))
            with mock.patch.object(meshy_auth, "access_token", return_value="t"), \
                    mock.patch.object(meshy_auth, "http", http):
                with self.assertRaisesRegex(meshy_mcp.NetworkError, f"HTTP {status}"):
                    client.call("get_task", {"task_id": "t"})
            self.assertEqual(http.call_count, meshy_mcp.MAX_RETRIES + 1)

    def test_reply_reads_event_stream(self):
        payload = b'event: message\ndata: {"jsonrpc":"2.0","id":7,"result":{"ok":true}}\n\n'
        self.assertEqual(meshy_mcp._reply("text/event-stream", payload, 7)["result"], {"ok": True})

    def test_refreshes_once_on_invalid_token(self):
        answers = [
            (401, {"www-authenticate": 'Bearer error="invalid_token"'}, b""),
            (200, {"content-type": "application/json"},
             json.dumps({"jsonrpc": "2.0", "id": 1, "result": {"structuredContent": {"balance": 3}}}).encode()),
        ]
        tokens = []

        def fake_token(tick, rejected=None, interactive=True):
            tokens.append(rejected)
            return "new" if rejected else "old"

        def fake_http(method, url, **kwargs):
            status, headers, body = answers.pop(0)
            if status == 200:
                sent = kwargs["body"]
                body = body.replace(b'"id": 1', f'"id": {sent["id"]}'.encode())
            return status, headers, body

        client = meshy_mcp.Client()
        client._initialized = True
        with mock.patch.object(meshy_auth, "access_token", fake_token), mock.patch.object(meshy_auth, "http", fake_http):
            self.assertEqual(client.call("get_balance", {}), {"balance": 3})
        self.assertEqual(tokens, [None, "old"])

    def test_a_tool_the_server_does_not_offer_says_so(self):
        client = meshy_mcp.Client()
        client._initialized = True
        refusal = meshy_mcp.RpcError('Meshy MCP refused tools/call: unknown tool "rig_model"', -32602)
        with mock.patch.object(client, "_rpc", side_effect=refusal):
            with self.assertRaisesRegex(meshy_mcp.ToolUnavailable, "not offering rig_model right now"):
                client.call("rig_model", {})
        other = meshy_mcp.RpcError("Meshy MCP refused tools/call: invalid params", -32602)
        with mock.patch.object(client, "_rpc", side_effect=other):
            with self.assertRaisesRegex(meshy_mcp.RpcError, "invalid params"):
                client.call("rig_model", {})

    def test_tool_error_carries_server_reason(self):
        client = meshy_mcp.Client()
        client._initialized = True
        with mock.patch.object(client, "_rpc", return_value={
                "isError": True, "content": [{"type": "text", "text": "Not enough credits"}]}):
            with self.assertRaisesRegex(meshy_mcp.ToolError, "Not enough credits"):
                client.call("image_to_3d", {})


class AuthTests(unittest.TestCase):
    def test_api_key_from_environment_skips_sign_in(self):
        with mock.patch.dict("os.environ", {"MESHY_API_KEY": "msy_test"}):
            self.assertEqual(meshy_auth.access_token(print, interactive=False), "msy_test")
            self.assertTrue(meshy_auth.signed_in({}))

    def test_fresh_rejects_the_refused_token(self):
        import time
        session = {"access_token": "a", "expires_at": time.time() + 600}
        self.assertTrue(meshy_auth._fresh(session, None))
        self.assertFalse(meshy_auth._fresh(session, "a"))
        self.assertFalse(meshy_auth._fresh({"access_token": "a", "expires_at": time.time() + 30}, None))

    def test_sign_in_timeout_says_what_to_do(self):
        server = {"issuer": "https://meshy.example", "authorization_endpoint": "https://meshy.example/authorize",
                  "resource": "https://mcp.example/mcp"}
        session = {"issuer": server["issuer"], "client_id": "c", "redirect_uri": "http://127.0.0.1/callback"}
        with mock.patch.object(meshy_auth, "discover", return_value=server), \
                mock.patch.object(meshy_store, "load", return_value=session), \
                mock.patch.object(meshy_auth, "SIGN_IN_TIMEOUT", 0):
            with self.assertRaisesRegex(meshy_auth.SignInTimedOut, "run this card again"):
                meshy_auth.sign_in(lambda message: None, open_browser=lambda url: True)

    def test_card_shows_the_sign_in_timeout(self):
        timed_out = meshy_auth.SignInTimedOut("Sign-in timed out: ... then run this card again")
        with mock.patch.object(meshy_auth, "access_token", side_effect=timed_out):
            with self.assertRaisesRegex(meshy_auth.SignInTimedOut, "run this card again"):
                meshy_worker.handle("login")(FakeJob({}))

    def test_sign_in_uses_the_registered_client(self):
        server = {"resource": "https://mcp.example/mcp", "issuer": "https://auth.example",
                  "authorization_endpoint": "https://auth.example/authorize",
                  "token_endpoint": "https://auth.example/token", "revocation_endpoint": None}
        opened = []

        class Stop(Exception):
            pass

        def tick(message):
            if opened:
                raise Stop  # the user would approve in the browser now; the test stops here

        with mock.patch.object(meshy_auth, "discover", return_value=server), \
                mock.patch.object(meshy_auth, "http", side_effect=AssertionError("no registration")):
            with self.assertRaises(Stop):
                meshy_auth.sign_in(tick, open_browser=lambda url: opened.append(url) or True)
        query = parse_qs(urlsplit(opened[0]).query)
        self.assertEqual(query["client_id"], ["meshy-unreal-canvas"])
        self.assertRegex(query["redirect_uri"][0], r"^http://127\.0\.0\.1:\d+/callback$")
        self.assertEqual(query["resource"], ["https://mcp.example/mcp"])

    @unittest.skipUnless(sys.platform == "win32", "DPAPI is Windows only")
    def test_dpapi_round_trip(self):
        sealed = meshy_store._dpapi(b"secret", protect=True)
        self.assertNotIn(b"secret", sealed)
        self.assertEqual(meshy_store._dpapi(sealed, protect=False), b"secret")


if __name__ == "__main__":
    unittest.main()
