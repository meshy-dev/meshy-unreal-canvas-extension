"""Targeted regression tests ensuring explicit new-run and next-step approvals are strictly one-shot and
never reused across retries, unknown outcomes, double-clicks, record switches, refreshes, account switches,
card copies, or save/reopen cycles.
"""
from __future__ import annotations

import base64
import io
import json
import re
import struct
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import meshy_auth  # noqa: E402
import meshy_mcp  # noqa: E402
import meshy_runs  # noqa: E402
import meshy_store  # noqa: E402
import meshy_worker  # noqa: E402

CREATE_TOOLS = meshy_mcp.CREATE_TOOLS
PRICES = {
    "text_to_3d_preview": 20,
    "text_to_3d_refine": 10,
    "image_to_3d": 30,
    "image_to_3d_untextured": 20,
    "text_to_image": 9,
    "image_to_image": 12,
    "texture": {"meshy-7": {"2k": 10, "4k": 10, "8k": 15}, "meshy-n1": {"2k": 10}},
    "geometry": {"latest": 20, "meshy-7.5": 20, "meshy-7.1": 20, "meshy-t2.5": 5, "meshy-t2": 5},
    "geometry_resolution": {"2k": 5, "4k": 5},
}
OTHER_PRICES = {"remesh_model": 5, "rig_model": 5, "animate_model": 3, "text_to_motion": {"prime": 10, "swift": 3}}


def glb_bytes(payload: bytes = b"\0" * 8) -> bytes:
    body = b"JSON" + payload
    return struct.pack("<4sII", b"glTF", 2, 12 + len(body)) + body


def fake_jwt(sub: str, token_id: str = "1") -> str:
    enc = lambda o: base64.urlsafe_b64encode(json.dumps(o).encode()).rstrip(b"=").decode()
    return f"{enc({'alg': 'RS256', 'typ': 'at+jwt'})}.{enc({'sub': sub, 'jti': token_id})}.sig"


class Stopped(Exception):
    pass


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


class FakeResponse(io.BytesIO):
    status = 200

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class Clock:
    def __init__(self):
        self.now = 0.0

    def __call__(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds


class Server:
    def __init__(self, *, script=None, resource="https://mcp.meshy.ai/mcp"):
        self.script = script or {}
        self.resource = resource
        self.calls: list[tuple[str, dict]] = []
        self.requests: dict[str, dict] = {}
        self.made = 0

    def create_count(self) -> int:
        return sum(1 for name, _ in self.calls if name in CREATE_TOOLS)

    def call(self, name: str, arguments: dict) -> dict:
        self.calls.append((name, dict(arguments)))
        queue = self.script.get(name)
        if queue:
            ans = queue.pop(0)
            if isinstance(ans, Exception):
                raise ans
            return ans
        if name == "create_upload":
            return {"upload_id": "up-1", "purpose": "image", "upload_url": "https://uploads.example/x",
                    "upload_method": "PUT", "upload_headers": {}}
        if name == "get_balance":
            return {"balance": 1000, "prices": PRICES, "other_prices": OTHER_PRICES}
        if name == "get_task":
            return {"task_id": arguments["task_id"], "status": "SUCCEEDED", "progress": 100,
                    "formats": ["glb"], "image_urls": ["https://assets.meshy.ai/x.png"], "task_type": "image-to-3d"}
        if name == "download_model":
            return {"url": f"https://assets.meshy.ai/tasks/{arguments['task_id']}/model.glb"}
        req = arguments.get("request_id", f"r-{len(self.calls)}")
        if req not in self.requests:
            self.made += 1
            self.requests[req] = {"task_id": f"{name}-{self.made}", "status": "CREATED"}
        return self.requests[req]


class StaleConsentRegressionTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.saved_session: dict = {}
        for p in (
            mock.patch.object(meshy_store, "state_dir", return_value=self.root / "state"),
            mock.patch.object(meshy_store, "load", lambda: dict(self.saved_session)),
            mock.patch.object(meshy_store, "save", lambda s: (self.saved_session.clear(), self.saved_session.update(s))),
            mock.patch.object(meshy_store, "clear", lambda: self.saved_session.clear()),
        ):
            p.start()
            self.addCleanup(p.stop)
        self.addCleanup(self.tmp.cleanup)
        (self.root / "state").mkdir()
        self.image = self.root / "front.png"
        self.image.write_bytes(b"\x89PNG\r\n\x1a\nfront")
        self.runs = 0
        self.last_job: FakeJob | None = None
        self.sign_in("acct-a")

    def sign_in(self, user_id: str, site: str = "https://mcp.meshy.ai/mcp"):
        meshy_auth._save(
            {"resource": site, "issuer": "https://api.meshy.ai", "token_endpoint": "https://api.meshy.ai/oauth/token"},
            meshy_auth.CLIENT,
            {"access_token": fake_jwt(user_id), "refresh_token": f"rt-{user_id}", "expires_in": 900, "user_id": user_id},
        )

    def opener(self, request, timeout=None):
        if request.get_method() == "PUT":
            return FakeResponse(b"")
        if "/model.glb" in request.full_url:
            return FakeResponse(glb_bytes(request.full_url.encode()[-8:]))
        return FakeResponse(b"\x89PNG\r\n\x1a\nimg")

    def run_job(self, kind: str, fields: dict, server: Server | None = None, clock: Clock | None = None):
        self.runs += 1
        job = FakeJob({"job_id": f"j-{self.runs}", "out_dir": str(self.root / f"out-{self.runs}"), **fields})
        self.last_job = job
        server = server or Server()
        clock = clock or Clock()
        return getattr(meshy_worker.Jobs(job, server, sleep=clock.sleep, opener=self.opener, clock=clock), kind)(), server

    def stop_on(self, server: Server, tool: str, kind: str, fields: dict):
        orig = server.call
        before = server.create_count()

        def wrapped(name, arguments):
            if name == tool and (tool != "get_task" or server.create_count() > before):
                self.last_job.stopped = True
            return orig(name, arguments)

        server.call = wrapped
        try:
            with self.assertRaises(Stopped):
                self.run_job(kind, fields, server)
        finally:
            server.call = orig

    def test_bare_boolean_start_new_is_never_accepted_without_one_shot_token(self):
        server = Server()
        self.stop_on(server, "get_task", "imagegen", {"prompt": "mountain", "aspect_ratio": "1:1"})
        self.assertEqual(server.create_count(), 1)
        # Persistent boolean start_new=True without a valid one-shot token MUST NOT create a second task.
        with self.assertRaises(RuntimeError):
            self.run_job("imagegen", {"prompt": "mountain", "aspect_ratio": "1:1", "start_new": True}, server)
        self.assertEqual(server.create_count(), 1)

    def test_builtin_one_time_confirm_new_code_cannot_be_reused_after_stop_or_unknown(self):
        server = Server()
        fields = {"prompt": "harbor", "aspect_ratio": "1:1"}
        # Run 1 interrupted -> saves rec_1.
        self.stop_on(server, "get_task", "imagegen", fields)
        self.assertEqual(server.create_count(), 1)

        # Plain Run 2 stops with 0 creates and issues a one-time code new-<hex>.
        with self.assertRaises(RuntimeError) as caught:
            self.run_job("imagegen", fields, server)
        self.assertEqual(server.create_count(), 1)
        match = re.search(r"\b(new-[0-9a-f]{8})\b", str(caught.exception))
        self.assertIsNotNone(match, f"Expected one-time new-run code in: {caught.exception}")
        code = match.group(1)

        # Using the one-time code starts Run 2 (stopped mid-flight) -> 1 active create.
        self.stop_on(server, "get_task", "imagegen", {**fields, "confirm_new": code})
        self.assertEqual(server.create_count(), 2)

        # Retrying with the SAME persistent confirm_new code MUST fail closed with 0 creates!
        with self.assertRaisesRegex(ValueError, "already been used|not valid"):
            self.run_job("imagegen", {**fields, "confirm_new": code}, server)
        self.assertEqual(server.create_count(), 2)

        # Also test RESULT_UNKNOWN consuming a fresh one-time code so retry cannot resend.
        with self.assertRaises(RuntimeError) as caught2:
            self.run_job("imagegen", fields, server)
        code2 = re.search(r"\b(new-[0-9a-f]{8})\b", str(caught2.exception)).group(1)
        server.script = {"text_to_image": [{"task_id": "", "status": "RESULT_UNKNOWN"}]}
        with self.assertRaisesRegex(RuntimeError, "not confirmed|workspace"):
            self.run_job("imagegen", {**fields, "confirm_new": code2}, server)
        self.assertEqual(server.create_count(), 3)
        server.script = {}
        with self.assertRaisesRegex(ValueError, "already been used|not valid"):
            self.run_job("imagegen", {**fields, "confirm_new": code2}, server)
        self.assertEqual(server.create_count(), 3)

    def test_builtin_confirm_new_code_is_bound_to_account_and_inputs_and_atomic_on_double_click(self):
        server = Server()
        fields = {"prompt": "lighthouse", "aspect_ratio": "1:1"}
        self.stop_on(server, "get_task", "imagegen", fields)
        with self.assertRaises(RuntimeError) as caught:
            self.run_job("imagegen", fields, server)
        code = re.search(r"\b(new-[0-9a-f]{8})\b", str(caught.exception)).group(1)

        # Wrong account cannot use Account A's code (0 creates).
        self.sign_in("acct-b")
        with self.assertRaises(ValueError):
            self.run_job("imagegen", {**fields, "confirm_new": code}, server)
        self.assertEqual(server.create_count(), 1)

        # Back to Account A: wrong prompt cannot use the code (0 creates).
        self.sign_in("acct-a")
        with self.assertRaises(ValueError):
            self.run_job("imagegen", {"prompt": "different", "aspect_ratio": "1:1", "confirm_new": code}, server)
        self.assertEqual(server.create_count(), 1)

        # Concurrent double-click with the SAME valid code: only ONE create is permitted.
        waiting, release = threading.Event(), threading.Event()
        orig = server.call

        def hold_once(name, arguments):
            if name == "get_task" and not waiting.is_set():
                waiting.set()
                release.wait(10)
            return orig(name, arguments)

        server.call = hold_once
        ok_results, errs = [], []

        def worker1():
            res, _ = self.run_job("imagegen", {**fields, "confirm_new": code}, server)
            ok_results.append(res)

        t = threading.Thread(target=worker1)
        t.start()
        self.assertTrue(waiting.wait(10))
        try:
            with self.assertRaisesRegex(ValueError, "already been used|not valid"):
                self.run_job("imagegen", {**fields, "confirm_new": code}, server)
        finally:
            release.set()
            t.join(10)
        self.assertEqual(len(ok_results), 1)
        self.assertEqual(server.create_count(), 2)

    def test_start_new_is_bound_to_this_canvas_and_card_and_expires(self):
        server = Server()
        ids = {"_meshy_canvas_id": "c-1", "_meshy_node_id": "n-1"}
        request = {"card_kind": "text", "issue_start_new": True}
        with self.assertRaisesRegex(ValueError, "card"):
            self.run_job("runs", request, server)
        issued, _ = self.run_job("runs", {**ids, **request}, server)
        fields = {"prompt": "castle", "should_texture": False, **ids,
                  "start_new_token": json.loads(issued["payload"])["start_new_token"]}
        for key in ids:
            for value in ("", "other"):
                with self.assertRaisesRegex(ValueError, "card"):
                    self.run_job("text", {**fields, key: value}, server)
        later = meshy_runs.time.time() + meshy_runs.CONFIRM_TTL_SECONDS + 1
        with mock.patch.object(meshy_runs.time, "time", return_value=later):
            with self.assertRaisesRegex(ValueError, "expired"):
                self.run_job("text", fields, server)
        self.assertEqual(server.create_count(), 0)

    def test_custom_start_new_token_is_single_use_and_blocks_replay_after_unknown_or_stop(self):
        server = Server()
        ids = {"_meshy_canvas_id": "c-1", "_meshy_node_id": "n-1"}
        fields = {"prompt": "castle", "should_texture": False, **ids}
        # Fabricated unissued token MUST be rejected with 0 creates.
        with self.assertRaisesRegex(ValueError, "not valid|account|confirm"):
            self.run_job("text", {**fields, "start_new_token": "once-fabricated-1"}, server)
        self.assertEqual(server.create_count(), 0)

        # Issue a card-bound one-shot token locally via runs().
        issued, _ = self.run_job("runs", {"card_kind": "text", "issue_start_new": True, **ids}, server)
        tok = json.loads(issued["payload"]).get("start_new_token", "")
        self.assertTrue(tok.startswith("once-"))

        # Account B cannot use Account A's unconsumed start_new_token (0 creates).
        self.sign_in("acct-b")
        with self.assertRaisesRegex(ValueError, "not valid|account|confirm"):
            self.run_job("text", {**fields, "start_new_token": tok}, server)
        self.assertEqual(server.create_count(), 0)

        # Account A cannot use a text token on a different card kind like multiview (0 creates).
        self.sign_in("acct-a")
        with self.assertRaisesRegex(ValueError, "not valid|match|card"):
            self.run_job(
                "multiview",
                {"view1": str(self.image), "view2": str(self.image), "should_texture": False, "start_new_token": tok},
                server,
            )
        self.assertEqual(server.create_count(), 0)

        # First run on Account A gets RESULT_UNKNOWN using the valid one-shot token.
        server.script = {"text_to_3d_preview": [{"task_id": "", "status": "RESULT_UNKNOWN"}]}
        with self.assertRaisesRegex(RuntimeError, "not confirmed|workspace"):
            self.run_job("text", {**fields, "start_new_token": tok}, server)
        self.assertEqual(server.create_count(), 1)
        server.script = {}
        # Replaying the SAME start_new_token fails closed with 0 creates!
        with self.assertRaisesRegex(ValueError, "already been used|not valid"):
            self.run_job("text", {**fields, "start_new_token": tok}, server)
        self.assertEqual(server.create_count(), 1)
        # Running without token sees result_unknown and stops with 0 creates!
        with self.assertRaisesRegex(RuntimeError, "not confirmed|workspace"):
            self.run_job("text", fields, server)
        self.assertEqual(server.create_count(), 1)

    def test_next_paid_step_approval_requires_matching_record_id_and_single_use_token(self):
        server = Server()
        ids = {"_meshy_canvas_id": "c-2", "_meshy_node_id": "n-2"}
        self.stop_on(server, "get_task", "text", {"prompt": "chest-1", "should_texture": True, **ids})
        self.stop_on(server, "get_task", "text", {"prompt": "chest-2", "should_texture": True, **ids})
        listed, _ = self.run_job("runs", {"card_kind": "text"}, server)
        rec1, rec2 = [r["id"] for r in json.loads(listed["payload"])["runs"]]
        self.assertEqual(server.create_count(), 2)

        # Bare boolean allow_next_paid_step=True without matching record_id + one-shot token -> REJECTED (0 creates).
        with self.assertRaisesRegex(ValueError, "confirm|approve|token"):
            self.run_job("recover", {"recovery_id": rec1, "allow_next_paid_step": True}, server)
        self.assertEqual(server.create_count(), 2)

        # Approval bound to rec1 CANNOT be applied to rec2 -> REJECTED (0 creates).
        with self.assertRaisesRegex(ValueError, "another task|confirm|match"):
            self.run_job("recover", {
                "recovery_id": rec2,
                "allow_next_paid_step": True,
                "next_step_record_id": rec1,
                "next_step_token": "step-tok-1",
            }, server)
        self.assertEqual(server.create_count(), 2)

        # Valid approval bound to rec1 with fresh token -> succeeds (1 explicitly approved Step 2 create).
        res1, _ = self.run_job("recover", {
            "recovery_id": rec1,
            "allow_next_paid_step": True,
            "next_step_record_id": rec1,
            "next_step_token": "step-tok-1",
        }, server)
        self.assertEqual(res1["task_id"], "text_to_3d_refine-3")
        self.assertEqual(server.create_count(), 3)

        # Replaying the SAME token on rec2 (even if next_step_record_id is changed to rec2) -> REJECTED (0 creates).
        with self.assertRaisesRegex(ValueError, "already been used|not valid"):
            self.run_job("recover", {
                "recovery_id": rec2,
                "allow_next_paid_step": True,
                "next_step_record_id": rec2,
                "next_step_token": "step-tok-1",
            }, server)
        self.assertEqual(server.create_count(), 3)

    def test_custom_generation_handlers_refuse_in_card_recovery_and_next_step_fields(self):
        server = Server()
        self.stop_on(server, "get_task", "text", {"prompt": "shield", "should_texture": True,
                                                   "_meshy_canvas_id": "c-1", "_meshy_node_id": "n-1"})
        listed, _ = self.run_job("runs", {"card_kind": "text"}, server)
        rec_id = json.loads(listed["payload"])["runs"][0]["id"]
        self.assertEqual(server.create_count(), 1)

        # Passing legacy recovery_id or allow_next_paid_step to any of the 5 custom generation handlers MUST fail closed (0 creates).
        for kind in ("text", "multiview", "remesh", "retexture", "animate"):
            with self.assertRaisesRegex(ValueError, "Meshy Recover Task"):
                self.run_job(kind, {"prompt": "new-prompt", "recovery_id": rec_id}, server)
            with self.assertRaisesRegex(ValueError, "Meshy Recover Task"):
                self.run_job(kind, {"prompt": "new-prompt", "allow_next_paid_step": True}, server)
        self.assertEqual(server.create_count(), 1)


if __name__ == "__main__":
    unittest.main()
