"""Offline tests for the worker, the MCP client and the sign-in helpers. Run from the repository root:

    python -m unittest discover -s tests
"""
import io
import json
import struct
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock
from urllib.parse import parse_qs, urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

import meshy_auth  # noqa: E402
import meshy_mcp  # noqa: E402
import meshy_store  # noqa: E402
import meshy_worker  # noqa: E402


def glb_bytes(payload=b"\0" * 8):
    body = b"JSON" + payload
    return struct.pack("<4sII", b"glTF", 2, 12 + len(body)) + body


class FakeJob(dict):
    def __init__(self, fields):
        super().__init__(fields)
        self.ticks = []

    def progress(self, frac=None, stage=None):
        self.ticks.append((frac, stage))

    def raise_if_cancelled(self):
        pass


class FakeClient:
    """Answers tool calls from a script: create tools return a task id, get_task walks through states."""

    def __init__(self, states=None, balance=1000):
        self.calls = []
        self.states = states or {}
        self.balance = balance

    def call(self, name, arguments):
        self.calls.append((name, dict(arguments)))
        if name == "create_upload":
            return {"upload_id": f"up-{len(self.calls)}", "purpose": "image", "upload_url": "https://uploads.example/x",
                    "upload_method": "PUT", "upload_headers": {"Content-Type": "image/png"},
                    "upload_expires_at": 0, "expires_at": 0}
        if name == "get_task":
            queue = self.states.setdefault(arguments["task_id"], [("IN_PROGRESS", 40), ("SUCCEEDED", 100)])
            status, progress = queue.pop(0) if len(queue) > 1 else queue[0]
            return {"task_id": arguments["task_id"], "status": status, "progress": progress, "error": "too dark",
                    "task_type": {"task-rig_model": "rigging"}.get(arguments["task_id"], "image-to-3d")}
        if name == "get_balance":
            return {"balance": self.balance, "prices": {}}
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


class WorkerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        patcher = mock.patch.object(meshy_store, "state_dir", return_value=self.root / "state")
        patcher.start()
        self.addCleanup(patcher.stop)
        (self.root / "state").mkdir()
        self.image = self.root / "ref.png"
        self.image.write_bytes(b"\x89PNG fake")
        self.opened = []
        self.image_bytes = b"\x89PNG fake"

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
        return job, client, result

    def test_image_uploads_creates_polls_and_downloads(self):
        job, client, result = self.run_job("image", {
            "image": str(self.image), "images": "", "ai_model": "meshy-t2.5", "topology": "triangle",
            "should_texture": True, "enable_pbr": False, "target_polycount": 0, "pose_mode": "none",
            "texture_model": "", "texture_prompt": ""})
        self.assertEqual(client.names(), ["create_upload", "image_to_3d", "get_task", "get_task", "download_model"])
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

    def test_geometry_detail_is_meshy_7s(self):
        _, client, _ = self.run_job("image", {"image": str(self.image), "ai_model": "meshy-7.1",
                                              "geometry_resolution": "4k"})
        self.assertEqual(client.args("image_to_3d")["geometry_resolution"], "4k")
        _, client, _ = self.run_job("text", {"prompt": "chair", "ai_model": "latest", "geometry_resolution": "2k",
                                             "should_texture": False})
        self.assertEqual(client.args("text_to_3d_preview")["geometry_resolution"], "2k")
        _, client, _ = self.run_job("image", {"image": str(self.image), "geometry_resolution": "standard"})
        self.assertNotIn("geometry_resolution", client.args("image_to_3d"))
        for fields, message in (({"ai_model": "meshy-6", "geometry_resolution": "2k"}, "Meshy 7's"),
                                ({"ai_model": "meshy-7", "geometry_resolution": "4k"}, "needs Meshy 7.1")):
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

    def test_a_refused_download_names_the_plan_only_when_get_task_lists_no_formats(self):
        def refusing(formats):
            client = FakeClient()
            original = client.call

            def call(name, arguments):
                if name == "download_model":
                    raise meshy_worker.ToolError("download_model: refused")
                result = original(name, arguments)
                return {**result, "formats": formats} if name == "get_task" and formats else result
            client.call = call
            return client

        with self.assertRaisesRegex(RuntimeError, "refused \\(your Meshy plan cannot download this model\\)"):
            self.run_job("image", {"image": str(self.image)}, refusing(None))
        with self.assertRaisesRegex(RuntimeError, "refused$"):
            self.run_job("image", {"image": str(self.image)}, refusing(["glb", "fbx"]))

    def test_a_network_outage_after_creating_does_not_lose_the_task(self):
        client = FakeClient()
        original = client.call
        failures = {"create": 1, "get_task": 3, "download_model": 1}

        def flaky(name, arguments):
            key = "create" if name == "text_to_3d_preview" else name
            if failures.get(key):
                failures[key] -= 1
                client.calls.append((name, dict(arguments)))
                raise meshy_mcp.NetworkError("Could not reach Meshy")
            return original(name, arguments)

        client.call = flaky
        job, _, result = self.run_job("text", {"prompt": "chair", "should_texture": False}, client)
        creates = [a["request_id"] for n, a in client.calls if n == "text_to_3d_preview"]
        self.assertEqual(len(creates), 2)
        self.assertEqual(len(set(creates)), 1)  # the retry repeats the request: Meshy answers it, no second charge
        self.assertTrue(Path(result["glb_path"]).is_file())
        self.assertIn("Reconnecting to Meshy", [stage for _, stage in job.ticks])

    def test_retexture_respects_each_texture_models_resolutions(self):
        with self.assertRaisesRegex(ValueError, "makes 2K textures only"):
            self.run_job("retexture", {"mesh": str(self.image), "texture_prompt": "moss", "ai_model": "meshy-6-lite",
                                       "texture_resolution": "4k"})
        with self.assertRaisesRegex(ValueError, "2K, 4K textures only"):
            self.run_job("retexture", {"mesh": str(self.image), "texture_prompt": "moss", "ai_model": "meshy-6",
                                       "texture_resolution": "8k"})

    def test_multiview_card_sends_its_views_front_first(self):
        back = self.root / "back.webp"
        back.write_bytes(b"webp")
        _, client, result = self.run_job("multiview", {
            "view1": str(self.image), "view2": "", "view3": str(back), "view4": "{{inputs.view4}}",
            "ai_model": "meshy-6", "should_texture": "true", "topology": "quad", "pose_mode": "t-pose"})
        self.assertEqual([a["format"] for n, a in client.calls if n == "create_upload"], ["png", "webp"])
        args = client.args("multi_image_to_3d")
        self.assertEqual(args["image_upload_ids"], ["up-1", "up-2"])
        self.assertEqual((args["ai_model"], args["topology"], args["pose_mode"]), ("meshy-6", "quad", "t-pose"))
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

    def test_retexture_n1_needs_a_reference_picture(self):
        with self.assertRaisesRegex(ValueError, "reference picture"):
            self.run_job("retexture", {"mesh": str(self.image), "ai_model": "meshy-n1", "texture_prompt": "x"})

    def test_text_previews_then_textures(self):
        _, client, result = self.run_job("text", {"prompt": "a wooden chest", "should_texture": "true",
                                                  "enable_pbr": "true", "ai_model": "latest"})
        self.assertEqual([n for n in client.names() if n != "get_task"],
                         ["text_to_3d_preview", "text_to_3d_refine", "download_model"])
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

    def rigged(self):
        _, _, made = self.run_job("image", {"image": str(self.image), "pose_mode": "t-pose"})
        _, _, rig = self.run_job("rig", {"mesh": made["glb_path"], "animation": "walking"})
        return rig["glb_path"]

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
        self.assertNotIn("get_balance", client.names())  # one charge: Meshy refuses it before spending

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


class McpClientTests(unittest.TestCase):
    def test_note_is_the_text_before_the_answer(self):
        text = 'Downloads left on the free plan as of now: 3 of 10 this period.\n{"balance":5,"prices":{}}'
        self.assertEqual(meshy_mcp._note([text]), "Downloads left on the free plan as of now: 3 of 10 this period.")
        self.assertEqual(meshy_mcp._note(['{"balance":5}']), "")

    def test_status_shows_credits_and_downloads_left(self):
        class Balance:
            note = "Downloads: unlimited on this plan.\nSomething for the agent."

            def __init__(self, *args, **kwargs):
                pass

            def call(self, name, arguments):
                return {"balance": 120, "prices": {}}

        job = FakeJob({})
        with mock.patch.object(meshy_auth, "signed_in", return_value=True), \
                mock.patch.object(meshy_worker, "Client", Balance):
            result = meshy_worker.Jobs(job, FakeClient()).status()
        self.assertEqual(result["text"], "Signed in to Meshy · 120 credits · Downloads: unlimited on this plan.")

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
