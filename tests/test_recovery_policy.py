"""Offline regression tests for card-scoped auto-resume and manual task recovery.

Covers:
- Verified text-only auto-resume using host-supplied canvas and node identifiers.
- Six-step replay sequences for text (stable IDs) and imagegen (no IDs), plus the other six unverified card kinds.
- Anti-spoofing (missing, empty, literal templates, per-run values, unverified kinds, unconfirmed accounts).
- Manual selection across all eight card kinds, account and site isolation, legacy record migration without
  fabricating card identifiers, duplicate/ambiguous records, changed parameters, expired/failed/missing/unauthorized
  tasks, unknown creation acceptance, no silent next paid step, stop/restart/concurrency, and zero-leak checks.
"""
from __future__ import annotations

import base64
import hashlib
import io
import json
import os
import re
import shutil
import struct
import subprocess
import sys
import tempfile
import threading
import time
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

CREATE_TOOLS = frozenset({
    "image_to_3d",
    "multi_image_to_3d",
    "text_to_3d_preview",
    "text_to_3d_refine",
    "text_to_image",
    "image_to_image",
    "texture_model",
    "remesh_model",
    "rig_model",
    "animate_model",
    "text_to_motion",
})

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
    def enc(obj):
        return base64.urlsafe_b64encode(json.dumps(obj).encode()).rstrip(b"=").decode()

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


class CountingServer:
    """Offline mock hosted MCP backend that tracks every create call and checks task ownership."""

    def __init__(self, *, script=None, states=None, balance=1000, downloads=None, resource="https://mcp.meshy.ai/mcp"):
        self.script = script or {}
        self.states = states or {}
        self.balance = balance
        self.downloads = downloads
        self.resource = resource
        self.calls: list[tuple[str, dict]] = []
        self.requests: dict[str, dict] = {}
        self.deleted: set[str] = set()
        self.forbidden: set[str] = set()
        self.task_types: dict[str, str] = {}
        self.made = 0

    def create_count(self) -> int:
        return sum(1 for name, _ in self.calls if name in CREATE_TOOLS)

    def call(self, name: str, arguments: dict) -> dict:
        self.calls.append((name, dict(arguments)))
        queue = self.script.get(name)
        if queue:
            answer = queue.pop(0)
            if isinstance(answer, Exception):
                raise answer
            return answer
        if name == "create_upload":
            n = sum(1 for called, _ in self.calls if called == "create_upload")
            return {
                "upload_id": f"up-{n}",
                "purpose": arguments.get("purpose", "image"),
                "upload_url": "https://uploads.example/x",
                "upload_method": "PUT",
                "upload_headers": {"Content-Type": "application/octet-stream"},
            }
        if name == "get_balance":
            return {
                "balance": self.balance,
                "prices": PRICES,
                "other_prices": OTHER_PRICES,
                **({"downloads": self.downloads} if self.downloads else {}),
            }
        if name == "list_animations":
            return {
                "animations": [
                    {"action_id": 1, "name": "Dance", "category": "Dancing", "rig_type": "biped"},
                    {"action_id": 2, "name": "Wave", "category": "Greeting", "rig_type": "biped"},
                ],
                "total": 2,
            }
        if name == "get_task":
            tid = arguments["task_id"]
            if tid in self.deleted:
                raise meshy_mcp.ToolError("get_task: Task not found.")
            if tid in self.forbidden:
                raise meshy_mcp.ToolError("get_task: Access denied for this task.")
            queue_state = self.states.setdefault(tid, [("IN_PROGRESS", 40), ("SUCCEEDED", 100)])
            status, progress = queue_state.pop(0) if len(queue_state) > 1 else queue_state[0]
            task_type = self.task_types.get(tid, "rigging" if tid.startswith("rig_model") else "image-to-3d")
            return {
                "task_id": tid,
                "status": status,
                "progress": progress,
                "error": "geometry failed",
                "task_type": task_type,
                "image_urls": ["https://assets.meshy.ai/img/out.png"],
                "formats": ["glb"],
            }
        if name == "download_model":
            tid = arguments["task_id"]
            if tid in self.deleted:
                raise meshy_mcp.ToolError("download_model: Task not found.")
            if tid in self.forbidden:
                raise meshy_mcp.ToolError("download_model: Please upgrade plan to download models.")
            return {"url": f"https://assets.meshy.ai/tasks/{tid}/model.glb"}
        if name in CREATE_TOOLS:
            req_id = arguments.get("request_id", f"no-req-{len(self.calls)}")
            if req_id not in self.requests:
                self.made += 1
                tid = f"{name}-{self.made}"
                self.requests[req_id] = {"task_id": tid, "status": "CREATED", "task_type": name}
                if name == "rig_model":
                    self.task_types[tid] = "rigging"
            return self.requests[req_id]
        raise AssertionError(f"Unexpected tool call: {name}")


class RecoveryPolicyCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.saved_session: dict = {}
        self.patches = [
            mock.patch.object(meshy_store, "state_dir", return_value=self.root / "state"),
            mock.patch.object(meshy_store, "load", lambda: dict(self.saved_session)),
            mock.patch.object(meshy_store, "save", lambda s: (self.saved_session.clear(), self.saved_session.update(s))),
            mock.patch.object(meshy_store, "clear", lambda: self.saved_session.clear()),
        ]
        for p in self.patches:
            p.start()
            self.addCleanup(p.stop)
        self.addCleanup(self.tmp.cleanup)
        (self.root / "state").mkdir()
        self.image = self.root / "front.png"
        self.image.write_bytes(b"\x89PNG\r\n\x1a\nfront")
        self.image2 = self.root / "back.png"
        self.image2.write_bytes(b"\x89PNG\r\n\x1a\nback")
        self.mesh = self.root / "mesh.glb"
        self.mesh.write_bytes(glb_bytes(b"mesh1234"))
        self.rig_mesh = self.root / "rigged.glb"
        self.rig_mesh.write_bytes(glb_bytes(b"rigged12"))
        self.runs = 0
        self.last_job: FakeJob | None = None
        self.sign_in("acct-a")
        meshy_worker.remember(self.mesh, "source-model-1")
        meshy_worker.remember(self.rig_mesh, "rig_model-source-1")

    def sign_in(self, user_id: str, *, site: str = "https://mcp.meshy.ai/mcp", token_id: str = "1",
                opaque: bool = False):
        server = {
            "resource": site,
            "issuer": "https://api.meshy.ai" if ".ai" in site else "https://api.meshy.cn",
            "token_endpoint": ("https://api.meshy.ai/oauth/token" if ".ai" in site
                               else "https://api.meshy.cn/oauth/token"),
            "revocation_endpoint": None,
            "authorization_endpoint": "https://api.meshy.ai/oauth/authorize",
        }
        tokens = {
            "access_token": f"opaque-{user_id}-{token_id}" if opaque else fake_jwt(user_id, token_id),
            "refresh_token": f"rt-{user_id}-{token_id}",
            "expires_in": 900,
        }
        if not opaque:
            tokens["user_id"] = user_id
        meshy_auth._save(server, meshy_auth.CLIENT, tokens)

    def opener(self, request, timeout=None):
        if request.get_method() == "PUT":
            return FakeResponse(b"")
        if "/model.glb" in request.full_url:
            return FakeResponse(glb_bytes(request.full_url.encode()))
        return FakeResponse(b"\x89PNG\r\n\x1a\nrecovered-image")

    def run_job(self, kind: str, fields: dict, server: CountingServer | None = None, *,
                clock: Clock | None = None, acknowledge=True):
        self.runs += 1
        job = FakeJob({"job_id": f"job-{self.runs}", "out_dir": str(self.root / f"out-{self.runs}"), **fields})
        self.last_job = job
        server = server or CountingServer()
        clock = clock or Clock()
        jobs = meshy_worker.Jobs(job, server, sleep=clock.sleep, opener=self.opener, clock=clock)
        result = getattr(jobs, kind)()
        if kind in ("recover", "text") and acknowledge:
            self.assertTrue(Path(result["glb_path" if kind == "text" else "asset_path"]).is_file())
            record = result["record_id"] if kind == "text" else fields["recovery_id"]
            ack, _, _ = self.run_job("runs", {"delivered_id": record,
                                              "delivery_receipt": result["receipt"]}, server)
            self.assertTrue(json.loads(ack["payload"])["delivered"])
        return result, job, server

    def stop_on(self, server: CountingServer, tool: str, kind: str, fields: dict):
        original = server.call
        creates_before = server.create_count()

        def wrapped(name, arguments):
            if name == tool and (tool != "get_task" or server.create_count() > creates_before):
                self.last_job.stopped = True
            return original(name, arguments)

        server.call = wrapped
        try:
            with self.assertRaises(Stopped):
                self.run_job(kind, fields, server)
        finally:
            server.call = original

    def list_runs(self, kind: str = "all", server: CountingServer | None = None) -> list[dict]:
        res, _, _ = self.run_job("runs", {"card_kind": kind}, server or CountingServer())
        return json.loads(res["payload"])["runs"]


class TextAutoResumeReplayTests(RecoveryPolicyCase):
    """Replay the six-step text sequence with verified canvas and node IDs."""

    def test_text_waits_for_delivery_and_a_cold_retry_only_downloads(self):
        server = CountingServer()
        for textured in (False, True):
            fields = {"prompt": "lantern", "should_texture": textured,
                      "_meshy_canvas_id": "board", "_meshy_node_id": "node"}
            before = server.create_count()
            original, _, _ = self.run_job("text", fields, server, acknowledge=False)
            paid = before + (2 if textured else 1)
            self.assertEqual(server.create_count(), paid)
            record = original["record_id"]
            self.assertEqual(self.list_runs("text")[0]["id"], record)
            with self.assertRaisesRegex(ValueError, "changed"):
                self.run_job("runs", {"delivered_id": record, "delivery_receipt": "invalid"}, server)
            self.sign_in("acct-b")
            with self.assertRaisesRegex(ValueError, "account|found"):
                self.run_job("runs", {"delivered_id": record, "delivery_receipt": original["receipt"]}, server)
            self.sign_in("acct-a")
            retry, _, _ = self.run_job("text", fields, server)
            self.assertEqual(retry["task_id"], original["task_id"])
            self.assertEqual(server.create_count(), paid)
            self.assertEqual(self.list_runs("text"), [])
            later, _, _ = self.run_job("text", fields, server)
            self.assertNotEqual(later["task_id"], original["task_id"])
            self.assertEqual(server.create_count(), paid + (2 if textured else 1))

    def test_text_six_step_replay_and_zero_leak(self):
        server = CountingServer()
        resumed_creates = 0
        active_new_creates = 0

        canvas1, node1 = "CANVAS_SENTINEL_V3", "NODE_SENTINEL_V4"
        node_new, node_copy = "NODE_SENTINEL_V17", "NODE_SENTINEL_V20"
        canvas2, node_c2 = "CANVAS_SENTINEL_V27", "NODE_SENTINEL_V28"
        base = {"prompt": "a brass lantern", "should_texture": False}

        # 1. Original card first run (interrupted during get_task) -> 1 active create.
        before = server.create_count()
        self.stop_on(server, "get_task", "text", {**base, "_meshy_canvas_id": canvas1, "_meshy_node_id": node1})
        active_new_creates += server.create_count() - before
        self.assertEqual(active_new_creates, 1)

        # 3. Same-params new card on same canvas (v3, v17) -> MUST NOT claim Card 1's task; creates its own.
        before = server.create_count()
        res_new, _, _ = self.run_job("text", {**base, "_meshy_canvas_id": canvas1, "_meshy_node_id": node_new}, server)
        active_new_creates += server.create_count() - before
        self.assertEqual(res_new["task_id"], "text_to_3d_preview-2")

        # 4. Copied card on same canvas (v3, v20) -> MUST NOT claim Card 1's task; creates its own.
        before = server.create_count()
        res_copy, _, _ = self.run_job("text", {**base, "_meshy_canvas_id": canvas1, "_meshy_node_id": node_copy}, server)
        active_new_creates += server.create_count() - before
        self.assertEqual(res_copy["task_id"], "text_to_3d_preview-3")

        # 5. Second canvas new card (v27, v28), interrupted -> creates its own (#4).
        before = server.create_count()
        self.stop_on(server, "get_task", "text", {**base, "_meshy_canvas_id": canvas2, "_meshy_node_id": node_c2})
        active_new_creates += server.create_count() - before
        self.assertEqual(active_new_creates, 4)

        # 2. Same-card rerun on original Card 1 (v3, v4) -> auto-resumes #1 with 0 creates.
        before = server.create_count()
        res_c1, job_c1, _ = self.run_job("text", {**base, "_meshy_canvas_id": canvas1, "_meshy_node_id": node1}, server)
        resumed_creates += server.create_count() - before
        self.assertEqual(res_c1["task_id"], "text_to_3d_preview-1")

        # 6. Save/close/reopen second canvas (fresh worker instance, same v27/v28) -> auto-resumes #4 with 0 creates.
        before = server.create_count()
        res_c2, job_c2, _ = self.run_job("text", {**base, "_meshy_canvas_id": canvas2, "_meshy_node_id": node_c2}, server)
        resumed_creates += server.create_count() - before
        self.assertEqual(res_c2["task_id"], "text_to_3d_preview-4")

        self.assertEqual(resumed_creates, 0)
        self.assertEqual(active_new_creates, 4)
        self.assertEqual(self.list_runs("text"), [])  # both records cleanly finished and removed

        # Verify zero leakage of raw canvas/node sentinels into MCP requests, ticks, or state files.
        sentinels = (canvas1, node1, node_new, node_copy, canvas2, node_c2)
        all_mcp = json.dumps(server.calls)
        all_ticks = json.dumps(job_c1.ticks + job_c2.ticks)
        for token in sentinels:
            self.assertNotIn(token, all_mcp)
            self.assertNotIn(token, all_ticks)
            for path in (self.root / "state").rglob("*"):
                if path.is_file():
                    self.assertNotIn(token.encode(), path.read_bytes())

    def test_text_changed_inputs_do_not_auto_resume_and_keep_old_record(self):
        server = CountingServer()
        ids = {"_meshy_canvas_id": "c-1", "_meshy_node_id": "n-1"}
        self.stop_on(server, "get_task", "text", {"prompt": "lantern", "should_texture": False, **ids})
        # Edit prompt on the same card -> does not auto-resume "lantern", creates "shield", keeps "lantern" recoverable.
        res_new, _, _ = self.run_job("text", {"prompt": "shield", "should_texture": False, **ids}, server)
        self.assertEqual(res_new["task_id"], "text_to_3d_preview-2")
        pending = self.list_runs("text")
        self.assertEqual(len(pending), 1)
        # Re-running with original prompt still auto-resumes the kept record with 0 creates.
        before = server.create_count()
        res_old, _, _ = self.run_job("text", {"prompt": "lantern", "should_texture": False, **ids}, server)
        self.assertEqual(res_old["task_id"], "text_to_3d_preview-1")
        self.assertEqual(server.create_count(), before)

    def test_invalid_or_spoofed_text_ids_never_auto_resume(self):
        bad_id_cases = [
            {},
            {"_meshy_canvas_id": "", "_meshy_node_id": "n1"},
            {"_meshy_canvas_id": "c1", "_meshy_node_id": "   "},
            {"_meshy_canvas_id": "{{params._meshy_canvas_id}}", "_meshy_node_id": "n1"},
            {"_meshy_canvas_id": "c1", "_meshy_node_id": "{{nodeId}}"},
        ]
        for idx, bad in enumerate(bad_id_cases):
            server = CountingServer()
            fields = {"prompt": f"lamp-{idx}", "should_texture": False, **bad}
            self.stop_on(server, "get_task", "text", fields)
            before = server.create_count()
            with self.assertRaisesRegex(RuntimeError, "Meshy Recover|unfinished|manually|select"):
                self.run_job("text", fields, server)
            self.assertEqual(server.create_count(), before, bad)

        # Per-run changing values equal to job_id or out_dir are rejected as card IDs.
        server = CountingServer()
        job1 = FakeJob({
            "job_id": "same-as-node",
            "out_dir": str(self.root / "out-perrun-1"),
            "prompt": "per-run-id-test",
            "should_texture": False,
            "_meshy_canvas_id": str(self.root / "out-perrun-1"),
            "_meshy_node_id": "same-as-node",
        })
        orig = server.call

        def stop_first(n, a):
            if n == "get_task":
                job1.stopped = True
            return orig(n, a)

        server.call = stop_first
        with self.assertRaises(Stopped):
            meshy_worker.Jobs(job1, server, sleep=lambda s: None, opener=self.opener).text()
        server.call = orig
        before = server.create_count()
        with self.assertRaisesRegex(RuntimeError, "Meshy Recover|unfinished|manually|select"):
            self.run_job("text", {
                "prompt": "per-run-id-test",
                "should_texture": False,
                "_meshy_canvas_id": str(self.root / "out-perrun-1"),
                "_meshy_node_id": "same-as-node",
            }, server)
        self.assertEqual(server.create_count(), before)


class NonTextAndManualRecoveryTests(RecoveryPolicyCase):
    """Test imagegen six-step sequence, other six unverified kinds, and strict manual recovery."""

    def test_imagegen_and_other_six_kinds_never_auto_resume_even_with_ids(self):
        cases = [
            ("imagegen", {"prompt": "a blue fox", "aspect_ratio": "1:1"}),
            ("image", {"image": str(self.image), "ai_model": "latest"}),
            ("multiview", {"view1": str(self.image), "view2": str(self.image2), "ai_model": "latest"}),
            ("remesh", {"mesh": str(self.mesh), "topology": "quad", "target_polycount": 8000}),
            ("retexture", {"mesh": str(self.mesh), "texture_prompt": "bronze", "ai_model": "meshy-7"}),
            ("rig", {"mesh": str(self.mesh), "height_meters": "1.7"}),
            ("animate", {"mesh": str(self.rig_mesh), "source": "library", "actions": "1"}),
        ]
        resumed_creates = 0
        failed_selection_creates = 0
        active_new_creates = 0

        for kind, base_fields in cases:
            server = CountingServer()
            # Even if canvas/node IDs are supplied, unverified kinds MUST NOT auto-resume.
            fields = {**base_fields, "_meshy_canvas_id": "c-unverified", "_meshy_node_id": "n-unverified"}

            # 1. Normal first run (interrupted during get_task) -> 1 active create.
            before = server.create_count()
            self.stop_on(server, "get_task", kind, fields)
            active_new_creates += server.create_count() - before
            self.assertEqual(server.create_count(), 1, kind)

            # 2. Plain rerun -> MUST NOT auto-resume by params AND MUST NOT silently double-charge (0 creates).
            before = server.create_count()
            with self.assertRaisesRegex(RuntimeError, "Meshy Recover|unfinished|manually|start new"):
                self.run_job(kind, fields, server)
            failed_selection_creates += server.create_count() - before
            self.assertEqual(server.create_count(), before, kind)

            # 3. List unfinished tasks for this kind -> visible with type, time, status, id.
            pending = self.list_runs(kind)
            self.assertEqual(len(pending), 1, kind)
            entry = pending[0]
            self.assertEqual(entry["kind"], kind)
            self.assertTrue(entry["id"])
            self.assertTrue(entry["type_label"])
            self.assertTrue(entry["created_at"])
            self.assertTrue(entry["status_label"])

            # 4. Manual recovery: built-in 3 cards retain direct recovery_id compatibility; custom cards reject
            #    in-card recovery_id (0 creates) and recover exclusively via standalone Meshy Recover Task (0 creates).
            before = server.create_count()
            if kind in ("imagegen", "image", "rig"):
                recovered, _, _ = self.run_job(kind, {**fields, "recovery_id": entry["id"]}, server)
            else:
                with self.assertRaisesRegex(ValueError, "Meshy Recover Task"):
                    self.run_job(kind, {**fields, "recovery_id": entry["id"]}, server)
                failed_selection_creates += server.create_count() - before
                recovered, _, _ = self.run_job("recover", {"recovery_id": entry["id"]}, server)
            resumed_creates += server.create_count() - before
            self.assertTrue(recovered.get("task_id"), kind)
            self.assertEqual(self.list_runs(kind), [], kind)

            # 5. After completion, normal fresh generation is unblocked again -> 1 active create.
            before = server.create_count()
            fresh, _, _ = self.run_job(kind, base_fields, server)
            active_new_creates += server.create_count() - before
            self.assertTrue(fresh.get("task_id"), kind)

        self.assertEqual(resumed_creates, 0)
        self.assertEqual(failed_selection_creates, 0)
        self.assertEqual(active_new_creates, len(cases) * 2)

    def test_explicit_start_new_allows_new_card_while_keeping_unfinished_record(self):
        server = CountingServer()
        fields = {"prompt": "sunset mountain", "aspect_ratio": "16:9"}
        self.stop_on(server, "get_task", "imagegen", fields)
        # Same-params new/copied card without confirmation stops safely (0 creates) and provides a one-time code.
        with self.assertRaises(RuntimeError) as caught:
            self.run_job("imagegen", fields, server)
        self.assertEqual(server.create_count(), 1)
        code = re.search(r"\b(new-[0-9a-f]{8})\b", str(caught.exception)).group(1)
        # With the one-time code, creates a second independent generation while keeping #1 intact.
        res2, _, _ = self.run_job("imagegen", {**fields, "confirm_new": code}, server)
        self.assertEqual(res2["task_id"], "text_to_image-2")
        self.assertEqual(server.create_count(), 2)
        pending = self.list_runs("imagegen")
        self.assertEqual(len(pending), 1)  # #1 still saved, #2 finished and cleared
        # Recover #1 via dedicated recover handler -> 0 creates.
        res1, _, _ = self.run_job("recover", {"recovery_id": pending[0]["id"]}, server)
        self.assertEqual(res1["task_id"], "text_to_image-1")
        self.assertEqual(server.create_count(), 2)
        self.assertEqual(self.list_runs("imagegen"), [])

    def test_manual_recovery_failures_never_create_new_tasks(self):
        server = CountingServer()
        self.stop_on(server, "get_task", "image", {"image": str(self.image), "ai_model": "latest"})
        entry = self.list_runs("image")[0]
        rec_id = entry["id"]
        failed_creates = 0

        # Empty selection -> ValueError, 0 creates.
        before = server.create_count()
        with self.assertRaises(ValueError):
            self.run_job("recover", {"recovery_id": ""}, server)
        failed_creates += server.create_count() - before

        # Unknown id -> ValueError, 0 creates.
        before = server.create_count()
        with self.assertRaises(ValueError):
            self.run_job("recover", {"recovery_id": "rec_does_not_exist"}, server)
        failed_creates += server.create_count() - before

        # Wrong card kind -> ValueError, 0 creates, record kept.
        before = server.create_count()
        with self.assertRaises(ValueError):
            self.run_job("imagegen", {"prompt": "anything", "recovery_id": rec_id}, server)
        failed_creates += server.create_count() - before
        self.assertEqual(len(self.list_runs("image")), 1)

        # Download refused / unauthorized -> RuntimeError, 0 creates, record kept.
        server.forbidden.add("image_to_3d-1")
        before = server.create_count()
        with self.assertRaises(RuntimeError):
            self.run_job("recover", {"recovery_id": rec_id}, server)
        failed_creates += server.create_count() - before
        self.assertEqual(len(self.list_runs("image")), 1)
        server.forbidden.clear()

        # Task not found on Meshy -> RuntimeError, 0 creates, does NOT auto-create.
        server.deleted.add("image_to_3d-1")
        before = server.create_count()
        with self.assertRaises(RuntimeError):
            self.run_job("recover", {"recovery_id": rec_id}, server)
        failed_creates += server.create_count() - before
        server.deleted.clear()

        # Task failed on Meshy -> RuntimeError, 0 creates, does NOT auto-create.
        server.states["image_to_3d-1"] = [("FAILED", 0)]
        before = server.create_count()
        with self.assertRaises(RuntimeError):
            self.run_job("recover", {"recovery_id": rec_id}, server)
        failed_creates += server.create_count() - before

        # Changed parameters on card when manually recovering -> still recovers original task, 0 creates.
        server.states["image_to_3d-1"] = [("SUCCEEDED", 100)]
        self.stop_on(server, "download_model", "image", {"image": str(self.image), "ai_model": "meshy-7.5"})
        rec_id_2 = self.list_runs("image")[0]["id"]
        before = server.create_count()
        res, _, _ = self.run_job("image", {"image": str(self.image2), "ai_model": "meshy-t2", "recovery_id": rec_id_2}, server)
        self.assertEqual(server.create_count(), before)
        self.assertEqual(res["task_id"], "image_to_3d-2")

        # Expired record (>30 days) -> ValueError, 0 creates.
        self.stop_on(server, "get_task", "image", {"image": str(self.image), "ai_model": "meshy-7.1"})
        expired_id = self.list_runs("image")[0]["id"]
        future = time.time() + meshy_runs.KEEP_SECONDS + 60
        before = server.create_count()
        with mock.patch.object(meshy_runs.time, "time", return_value=future):
            with self.assertRaises(ValueError):
                self.run_job("recover", {"recovery_id": expired_id}, server)
        failed_creates += server.create_count() - before
        self.assertEqual(failed_creates, 0)

    def test_unreadable_run_blocks_refresh_replay_and_recovery_until_readable(self):
        server = CountingServer()
        fields = {"_meshy_canvas_id": "canvas", "_meshy_node_id": "node", "prompt": "tower", "should_texture": False}
        self.stop_on(server, "get_task", "text", fields)
        rec_id = self.list_runs()[0]["id"]
        record = next((self.root / "state" / "runs" / "accounts").glob(f"*/{rec_id}.json"))
        original = record.read_bytes()
        read = Path.read_text
        server.calls.clear()
        for fault in ("denied", "vanished", "invalid", "bad_step", "reload"):
            reads = 0

            def fail(path, *args, **kwargs):
                nonlocal reads
                if path == record:
                    reads += 1
                    if fault == "invalid":
                        return "{"
                    if fault == "bad_step":
                        return '{"steps": {"text_to_3d_preview": {"at": "invalid"}}}'
                    if fault == "vanished":
                        raise FileNotFoundError("private")
                    if fault == "denied" or reads == 2:
                        raise PermissionError("private")
                return read(path, *args, **kwargs)

            for job, args in (("runs", {}), ("text", fields), ("recover", {"recovery_id": rec_id})):
                if job == "runs" and fault == "reload":
                    continue
                reads = 0
                with self.subTest(fault=fault, job=job), mock.patch.object(Path, "read_text", fail):
                    with self.assertRaisesRegex(RuntimeError, "read.*saved") as error:
                        self.run_job(job, args, server)
                    self.assertNotIn("private", str(error.exception))
                    self.assertEqual(record.read_bytes(), original)
                    self.assertEqual(server.calls, [])

        # A different card cannot overwrite a saved file even if its generated record ID collides.
        with mock.patch.object(meshy_runs, "_new_record_id", return_value=rec_id):
            with self.assertRaisesRegex(RuntimeError, "local ID"):
                self.run_job("text", {**fields, "_meshy_node_id": "other"}, server)
        self.assertEqual(record.read_bytes(), original)
        self.assertEqual(server.calls, [])
        result, _, _ = self.run_job("text", fields, server)
        self.assertEqual(result["task_id"], "text_to_3d_preview-1")
        self.assertEqual(server.create_count(), 0)
        self.assertFalse(record.exists())

    def test_failed_directory_scan_never_counts_as_an_empty_account(self):
        server = CountingServer()
        fields = {"_meshy_canvas_id": "canvas", "_meshy_node_id": "node", "prompt": "tower", "should_texture": False}
        self.assertEqual(self.list_runs(), [])
        self.stop_on(server, "get_task", "text", fields)
        rec_id = self.list_runs()[0]["id"]
        bucket = next((self.root / "state" / "runs" / "accounts").iterdir())
        scan = meshy_runs.os.scandir

        def refuse(folder):
            if folder == bucket:
                raise PermissionError("private")
            return scan(folder)

        server.calls.clear()
        with mock.patch.object(meshy_runs.os, "scandir", refuse):
            for job, args in (("runs", {}), ("text", fields)):
                with self.subTest(job=job), self.assertRaisesRegex(RuntimeError, "read.*saved"):
                    self.run_job(job, args, server)
            self.assertEqual(server.calls, [])
            # Explicit selection reads only the known file and still checks its owner.
            result, _, _ = self.run_job("recover", {"recovery_id": rec_id}, server)
            self.assertEqual(result["task_id"], "text_to_3d_preview-1")
            self.assertEqual(server.create_count(), 0)

    def test_list_distinguishes_dispatch_kind_invalid_filters_and_sign_in_state(self):
        server = CountingServer()
        self.stop_on(server, "get_task", "text", {"prompt": "tower", "should_texture": False})
        server.calls.clear()

        def refresh(**fields):
            result, _, _ = self.run_job("runs", {"kind": "runs", **fields}, server)
            return json.loads(result["payload"])

        self.assertEqual([item["kind"] for item in refresh()["runs"]], ["text"])
        self.assertEqual(refresh(card_kind="  "), refresh(card_kind="all"))
        self.assertEqual(refresh(card_kind="rig")["runs"], [])
        with self.assertRaisesRegex(ValueError, "filter"):
            refresh(card_kind="{{params.card_kind}}")
        with self.assertRaisesRegex(ValueError, "card type"):
            refresh(issue_start_new=True)
        self.sign_in("opaque", opaque=True)
        self.assertIn("could not be confirmed", refresh()["text"])
        self.saved_session.clear()
        self.assertIn("Sign in", refresh()["text"])
        self.assertEqual(server.calls, [])

    def test_account_and_site_isolation_for_list_auto_resume_and_manual_recover(self):
        server_a = CountingServer(resource="https://mcp.meshy.ai/mcp")
        ids = {"_meshy_canvas_id": "c-shared", "_meshy_node_id": "n-shared"}
        self.stop_on(server_a, "get_task", "text", {"prompt": "dragon", "should_texture": False, **ids})
        rec_a = self.list_runs("all")[0]["id"]

        # Switch to Account B on same site: B sees empty list, cannot recover A's id, creates B's own cleanly.
        self.sign_in("acct-b", site="https://mcp.meshy.ai/mcp")
        self.assertEqual(self.list_runs("all"), [])
        server_b = CountingServer(resource="https://mcp.meshy.ai/mcp")
        with self.assertRaises(ValueError):
            self.run_job("recover", {"recovery_id": rec_a}, server_b)
        self.assertEqual(server_b.create_count(), 0)
        res_b, _, _ = self.run_job("text", {"prompt": "dragon", "should_texture": False, **ids}, server_b)
        self.assertEqual((res_b["task_id"], server_b.create_count()), ("text_to_3d_preview-1", 1))

        # Switch to Account A on China site (.cn): different site -> sees empty list, cannot recover .ai's id.
        self.sign_in("acct-a", site="https://mcp.meshy.cn/mcp")
        self.assertEqual(self.list_runs("all"), [])
        server_cn = CountingServer(resource="https://mcp.meshy.cn/mcp")
        with self.assertRaises(ValueError):
            self.run_job("recover", {"recovery_id": rec_a}, server_cn)
        self.assertEqual(server_cn.create_count(), 0)

        # Switch back to Account A on .ai (refreshed token): A's record is still intact and recoverable with 0 creates.
        self.sign_in("acct-a", site="https://mcp.meshy.ai/mcp", token_id="2")
        self.assertEqual([r["id"] for r in self.list_runs("all")], [rec_a])
        res_a, _, _ = self.run_job("text", {"prompt": "dragon", "should_texture": False, **ids}, server_a)
        self.assertEqual((res_a["task_id"], server_a.create_count()), ("text_to_3d_preview-1", 1))

    def test_multiple_same_prompt_records_refuse_auto_resume_and_recover_individually(self):
        server = CountingServer()
        ids = {"_meshy_canvas_id": "c-dup", "_meshy_node_id": "n-dup"}
        fields = {"prompt": "marble statue", "should_texture": False, **ids}
        self.stop_on(server, "get_task", "text", fields)
        # Create a second unfinished record for the same card via worker-issued one-shot start_new_token.
        issued, _, _ = self.run_job("runs", {"card_kind": "text", "issue_start_new": True, **ids}, server)
        token = json.loads(issued["payload"])["start_new_token"]
        self.stop_on(server, "get_task", "text", {**fields, "start_new_token": token})
        pending = self.list_runs("text")
        self.assertEqual(len(pending), 2)
        self.assertNotEqual(pending[0]["id"], pending[1]["id"])

        # Plain rerun on that card hits >1 matching records -> MUST NOT auto-resume or create (0 creates).
        before = server.create_count()
        with self.assertRaisesRegex(RuntimeError, "multiple|select|Meshy Recover"):
            self.run_job("text", fields, server)
        self.assertEqual(server.create_count(), before)

        # Manually recover the first record -> 0 creates; second record stays intact.
        res1, _, _ = self.run_job("recover", {"recovery_id": pending[0]["id"]}, server)
        self.assertEqual(server.create_count(), before)
        self.assertEqual(len(self.list_runs("text")), 1)
        self.assertEqual(self.list_runs("text")[0]["id"], pending[1]["id"])
        self.assertIn(res1["task_id"], ("text_to_3d_preview-1", "text_to_3d_preview-2"))

    def test_legacy_record_preserved_never_fabricated_and_recoverable_only_by_owner(self):
        # Create a pre-v2 legacy record file matching 71afff7's exact on-disk format and filename hash.
        acct_a = meshy_auth.account_id()
        preview_args = {"prompt": "ancient vase", "ai_model": "latest", "pose_mode": None, "geometry_resolution": None}
        legacy_key = json.dumps([acct_a, ["text", preview_args, None], []], sort_keys=True)
        legacy_stem = f"{hashlib.sha256(legacy_key.encode()).hexdigest()}-0"
        runs_dir = self.root / "state" / "runs"
        runs_dir.mkdir(parents=True, exist_ok=True)
        legacy_path = runs_dir / f"{legacy_stem}.json"
        legacy_payload = {"warned_at": 0.0, "steps": {"text_to_3d_preview": {"task_id": "legacy-task-77", "at": time.time()}}}
        legacy_path.write_text(json.dumps(legacy_payload), encoding="utf-8")

        # Account B must never see Account A's legacy record.
        self.sign_in("acct-b")
        self.assertEqual(self.list_runs("all"), [])

        # Account A runs text card with valid card IDs: legacy record has NO card_key -> must NOT auto-resume,
        # must NOT fabricate card_key inside the legacy file, and must guide manual selection with 0 creates.
        self.sign_in("acct-a")
        server = CountingServer()
        ids = {"_meshy_canvas_id": "c-legacy", "_meshy_node_id": "n-legacy"}
        with self.assertRaisesRegex(RuntimeError, "earlier|legacy|Meshy Recover|select"):
            self.run_job("text", {"prompt": "ancient vase", "should_texture": False, **ids}, server)
        self.assertEqual(server.create_count(), 0)
        raw_legacy = json.loads(legacy_path.read_text(encoding="utf-8"))
        self.assertNotIn("card_key", raw_legacy)

        # Now Account A lists runs -> legacy record is linked and selectable; Account B still cannot see it.
        listed_a = self.list_runs("text")
        self.assertEqual(len(listed_a), 1)
        self.assertTrue(listed_a[0]["legacy"])
        legacy_id = listed_a[0]["id"]

        self.sign_in("acct-b")
        self.assertEqual(self.list_runs("all"), [])
        with self.assertRaises(ValueError):
            self.run_job("recover", {"recovery_id": legacy_id}, server)
        self.assertTrue(legacy_path.is_file())  # not dropped by B

        # Account A manually recovers the legacy record -> 0 creates, succeeds, and cleans up legacy file.
        self.sign_in("acct-a")
        res, _, _ = self.run_job("recover", {"recovery_id": legacy_id}, server)
        self.assertEqual((res["task_id"], server.create_count()), ("legacy-task-77", 0))
        self.assertFalse(legacy_path.is_file())

    def test_result_unknown_keeps_record_and_never_resends_billable_create(self):
        for idx, outcome in enumerate(({"task_id": "", "status": "RESULT_UNKNOWN"}, meshy_mcp.NetworkError("connection dropped"))):
            server = CountingServer(script={"text_to_3d_preview": [outcome]})
            ids = {"_meshy_canvas_id": "c-unk", "_meshy_node_id": f"n-unk-{idx}"}
            prompt = f"unknown-{idx}"
            fields = {"prompt": prompt, "should_texture": False, **ids}
            with self.assertRaisesRegex(RuntimeError, "not confirmed|workspace|unknown"):
                self.run_job("text", fields, server)
            # Only the single initial attempt was sent; never resent in a loop.
            self.assertEqual(server.create_count(), 1)
            pending = [r for r in self.list_runs("text") if r["state"] == "result_unknown" and r["detail"] == prompt]
            self.assertEqual(len(pending), 1)

            # Auto-resume retry on same card -> 0 creates, record kept!
            with self.assertRaisesRegex(RuntimeError, "not confirmed|workspace|unknown"):
                self.run_job("text", fields, server)
            self.assertEqual(server.create_count(), 1)

            # Manual recover on unknown record -> 0 creates, record kept!
            with self.assertRaisesRegex(RuntimeError, "not confirmed|workspace|unknown"):
                self.run_job("recover", {"recovery_id": pending[0]["id"]}, server)
            self.assertEqual(server.create_count(), 1)
            still = [r for r in self.list_runs("text") if r["state"] == "result_unknown" and r["detail"] == prompt]
            self.assertEqual(len(still), 1)

    def test_get_task_unknown_past_patience_keeps_record_and_does_not_recharge(self):
        server = CountingServer(script={"get_task": [{"status": "RESULT_UNKNOWN", "progress": 0}] * 200})
        clock = Clock()
        ids = {"_meshy_canvas_id": "c-gtu", "_meshy_node_id": "n-gtu"}
        fields = {"prompt": "crystal orb", "should_texture": False, **ids}
        with self.assertRaisesRegex(RuntimeError, "workspace|cannot say|unknown"):
            self.run_job("text", fields, server, clock=clock)
        self.assertEqual(server.create_count(), 1)
        record, = self.list_runs("text")
        self.assertEqual(record["state"], "status_unknown")
        before = len(server.calls)
        with self.assertRaisesRegex(RuntimeError, "cannot say"):
            self.run_job("text", fields, server)
        self.assertEqual({name for name, _ in server.calls[before:]}, {"get_task"})
        server.script = {"get_task": [{"task_id": "different", "status": "SUCCEEDED"}]}
        with self.assertRaisesRegex(ValueError, "task ID changed"):
            self.run_job("text", fields, server)
        self.assertEqual(self.list_runs("text")[0]["id"], record["id"])
        result, _, _ = self.run_job("text", fields, server)
        self.assertEqual(result["task_id"], record["task_id"])
        self.assertEqual({name for name, _ in server.calls[before:]}, {"get_task", "download_model"})
        self.assertTrue(all(args["task_id"] == record["task_id"] for _, args in server.calls[before:]))
        self.assertEqual(server.create_count(), 1)
        self.assertEqual(self.list_runs("text"), [])

    def archived_preview(self):
        server = CountingServer()
        self.stop_on(server, "get_task", "text", {"prompt": "hidden detail", "should_texture": True})
        rid = self.list_runs()[0]["id"]
        result, _, _ = self.run_job("recover", {"recovery_id": rid}, server, acknowledge=False)
        self.assertEqual(self.list_runs("recent"), [])
        self.run_job("runs", {"delivered_id": rid, "delivery_receipt": result["receipt"]}, server)
        path = next((self.root / "state" / "runs" / "accounts").glob(f"*/{rid}.delivered"))
        server.calls.clear()
        return server, path, self.list_runs("recent")[0]["id"]

    def test_recent_results_are_scoped_read_only_and_never_approve_another_step(self):
        server, archive, choice = self.archived_preview()
        original = archive.read_bytes(), archive.stat().st_mtime_ns
        for extra in ({"allow_next_paid_step": True}, {"next_step_token": "unused"},
                      {"next_step_record_id": choice}, {"start_new_token": "unused"}):
            with self.assertRaises(ValueError):
                self.run_job("recover", {"recovery_id": choice, **extra}, server)
        with self.assertRaises(ValueError):
            self.run_job("image", {"recovery_id": choice}, server)
        for account, site in (("acct-b", server.resource), ("acct-a", "https://mcp.meshy.cn/mcp")):
            self.sign_in(account, site=site)
            other = CountingServer(resource=site)
            self.assertEqual(self.list_runs("recent", other), [])
            with self.assertRaises(ValueError):
                self.run_job("recover", {"recovery_id": choice}, other)
            self.assertEqual(other.calls, [])
        self.saved_session.clear()
        with self.assertRaises(ValueError):
            self.list_runs("recent")
        self.sign_in("acct-a")
        self.assertEqual(server.calls, [])
        result, _, _ = self.run_job("recover", {"recovery_id": choice}, server)
        self.assertTrue(Path(result["asset_path"]).is_file())
        self.assertEqual([method for method, _ in server.calls], ["get_task", "download_model"])
        self.assertTrue(all(args["task_id"] == "text_to_3d_preview-1" for _, args in server.calls))
        self.assertNotIn(choice, json.dumps(server.calls))
        self.assertEqual((archive.read_bytes(), archive.stat().st_mtime_ns), original)
        self.assertEqual(self.list_runs(), [])
        with mock.patch.object(meshy_runs, "KEEP_SECONDS", 0):
            self.assertEqual(self.list_runs("recent"), [])
            with self.assertRaises(ValueError):
                self.run_job("recover", {"recovery_id": choice}, server)
        self.assertEqual(server.create_count(), 0)

    def test_recent_results_revalidate_under_lock_and_ack_never_moves_a_same_name_run(self):
        server, archive, choice = self.archived_preview()
        saved = archive.read_bytes()
        other = json.loads(saved)
        other["steps"]["text_to_3d_preview"]["task_id"] = "a-different-task"
        acquire = meshy_runs._acquire_with_wait

        def replace_before_lock(*args, **kwargs):
            archive.write_text(json.dumps(other))
            return acquire(*args, **kwargs)

        with mock.patch.object(meshy_runs, "_acquire_with_wait", replace_before_lock), self.assertRaises(ValueError):
            self.run_job("recover", {"recovery_id": choice}, server)
        archive.write_text("{")
        with self.assertRaisesRegex(RuntimeError, "read saved"):
            self.list_runs("recent")
        with self.assertRaisesRegex(RuntimeError, "read saved"):
            self.run_job("recover", {"recovery_id": choice}, server)
        archive.write_bytes(saved)
        with mock.patch.object(meshy_runs, "_acquire_with_wait", return_value=None), self.assertRaises(RuntimeError):
            self.run_job("recover", {"recovery_id": choice}, server)
        self.assertEqual(server.calls, [])
        output, _, _ = self.run_job("recover", {"recovery_id": choice}, server, acknowledge=False)
        twin = archive.with_suffix(".json")
        twin.write_bytes(saved)
        self.assertEqual(self.list_runs("recent"), [])
        with self.assertRaises(ValueError):
            self.run_job("recover", {"recovery_id": choice}, server)
        with self.assertRaises(ValueError):
            self.run_job("runs", {"delivered_id": choice, "delivery_receipt": output["receipt"]}, server)
        self.assertEqual(twin.read_bytes(), saved)
        self.assertEqual(archive.read_bytes(), saved)
        archive.unlink()
        with self.assertRaises(ValueError):
            self.run_job("recover", {"recovery_id": choice}, server)
        self.assertEqual(len(server.calls), 2)
        self.assertEqual(server.create_count(), 0)

    def test_recent_never_substitutes_a_preview_or_another_task_for_an_expired_final_step(self):
        server, archive, _ = self.archived_preview()
        raw = json.loads(archive.read_bytes())
        raw["steps"]["text_to_3d_refine"] = {"task_id": "finished", "at": 1}
        archive.write_text(json.dumps(raw))
        self.assertEqual(self.list_runs("recent"), [])
        raw["steps"]["text_to_3d_refine"]["at"] = time.time()
        archive.write_text(json.dumps(raw))
        choice = self.list_runs("recent")[0]["id"]
        server.script["get_task"] = [{"task_id": "wrong", "status": "SUCCEEDED"}]
        with self.assertRaisesRegex(ValueError, "changed"):
            self.run_job("recover", {"recovery_id": choice}, server)
        self.assertEqual([name for name, _ in server.calls], ["get_task"])
        self.assertEqual(server.calls[0][1]["task_id"], "finished")

    def test_recent_list_is_complete_minimal_and_sorted_by_step_time_including_legacy(self):
        server, archive, _ = self.archived_preview()
        record = json.loads(archive.read_bytes())
        archive.unlink()
        now = time.time()
        for i in range(31):
            record["id"] = f"private_name_{i}"
            record["updated_at"] = now - i * 60
            record["steps"]["text_to_3d_preview"]["at"] = now - (32 - i) * 60
            (archive.parent / (record["id"] + ".delivered")).write_text(json.dumps(record))
        legacy = archive.parent / "legacy_preview.legacy-delivered"
        legacy.write_text(json.dumps({"steps": {"text_to_3d_preview": {"at": now, "task_id": "legacy-result"}}}))
        data = self.list_runs("recent")
        self.assertEqual(len(data), 32)
        self.assertEqual(len({item["label"] for item in data}), 32)
        self.assertTrue(all(set(item) == {"id", "label"} for item in data))
        self.assertIn(meshy_runs._format_time(now), data[0]["label"])
        self.assertIn(meshy_runs._format_time(now - 32 * 60), data[-1]["label"])
        for private in ("hidden detail", "private_name", "legacy-result", "text_to_3d_preview", str(self.root)):
            self.assertNotIn(private, json.dumps(data))
        self.run_job("recover", {"recovery_id": data[0]["id"]}, server)
        self.assertEqual(server.calls[0][1]["task_id"], "legacy-result")
        self.assertEqual(server.create_count(), 0)

    def test_recovery_ack_and_explicit_retry_are_scoped_and_never_start_a_paid_step(self):
        server = CountingServer()
        self.stop_on(server, "get_task", "text", {"prompt": "vase", "should_texture": True})
        rid = self.list_runs()[0]["id"]
        server.calls.clear()
        output, _, _ = self.run_job("recover", {"recovery_id": rid}, server, acknowledge=False)
        self.assertEqual([r["id"] for r in self.list_runs()], [rid])
        ack = {"delivered_id": rid, "delivery_receipt": output["receipt"]}
        server.calls.clear()
        with self.assertRaisesRegex(ValueError, "changed"):
            self.run_job("runs", {**ack, "delivery_receipt": "wrong"}, server)
        self.sign_in("acct-b")
        with self.assertRaises(ValueError):
            self.run_job("runs", ack, server)
        self.sign_in("acct-a")
        self.assertEqual([r["id"] for r in self.list_runs()], [rid])
        self.run_job("runs", ack, server)
        self.assertEqual(self.list_runs(), [])
        with mock.patch.object(meshy_runs, "_new_record_id", return_value=rid):
            with self.assertRaisesRegex(RuntimeError, "local ID"):
                self.run_job("text", {"prompt": "new", "should_texture": False}, server)
        with self.assertRaisesRegex(ValueError, "already downloaded"):
            self.run_job("recover", {"recovery_id": rid, "allow_next_paid_step": True,
                                     "next_step_record_id": rid, "next_step_token": "unused"}, server)
        self.assertEqual(server.calls, [])
        for account, site in (("acct-b", "https://mcp.meshy.ai/mcp"), ("acct-a", "https://mcp.meshy.cn/mcp")):
            self.sign_in(account, site=site)
            other = CountingServer(resource=site)
            with self.assertRaises(ValueError):
                self.run_job("recover", {"recovery_id": rid}, other)
            self.assertEqual(other.calls, [])
        self.sign_in("acct-a")
        retry, _, _ = self.run_job("recover", {"recovery_id": rid}, server)
        self.assertEqual(retry["task_id"], output["task_id"])
        self.assertEqual([name for name, _ in server.calls], ["get_task", "download_model"])
        with mock.patch.object(meshy_runs, "KEEP_SECONDS", 0), self.assertRaisesRegex(ValueError, "expired"):
            self.run_job("recover", {"recovery_id": rid}, server)
        self.assertEqual(server.create_count(), 0)

    def test_late_preview_receipt_cannot_hide_a_newly_accepted_refine(self):
        server = CountingServer()
        self.stop_on(server, "get_task", "text", {"prompt": "lantern", "should_texture": True})
        rid = self.list_runs()[0]["id"]
        preview, _, _ = self.run_job("recover", {"recovery_id": rid}, server, acknowledge=False)
        refined, _, _ = self.run_job("recover", {
            "recovery_id": rid, "allow_next_paid_step": True,
            "next_step_record_id": rid, "next_step_token": "approve-refine-once",
        }, server, acknowledge=False)
        self.assertEqual(server.create_count(), 2)
        with self.assertRaisesRegex(ValueError, "changed"):
            self.run_job("runs", {"delivered_id": rid, "delivery_receipt": preview["receipt"]}, server)
        self.assertEqual([r["id"] for r in self.list_runs()], [rid])
        retry, _, _ = self.run_job("recover", {"recovery_id": rid}, server)
        self.assertEqual(retry["task_id"], refined["task_id"])
        self.assertEqual(server.create_count(), 2)
        self.assertEqual(self.list_runs(), [])

    def test_multi_step_recovery_never_silently_enters_next_paid_step(self):
        # 1) Text to 3D with texture: stopped during step 1 (preview).
        server = CountingServer()
        ids = {"_meshy_canvas_id": "c-2step", "_meshy_node_id": "n-2step"}
        fields = {"prompt": "wooden chest", "should_texture": True, "enable_pbr": True, **ids}
        self.stop_on(server, "get_task", "text", fields)
        self.assertEqual(server.create_count(), 1)

        # Auto-resume finishes checking step 1, does NOT silently call text_to_3d_refine (0 creates!), keeps record.
        with self.assertRaisesRegex(RuntimeError, "next paid step|Texture|Meshy Recover"):
            self.run_job("text", fields, server)
        self.assertEqual(server.create_count(), 1)
        pending = self.list_runs("text")
        self.assertEqual(len(pending), 1)
        self.assertEqual(pending[0]["state"], "awaiting_next_step")

        # Default manual recover (allow_next_paid_step=False) downloads the finished preview with 0 creates!
        rec_id = pending[0]["id"]
        res_preview, _, _ = self.run_job("recover", {"recovery_id": rec_id}, server)
        self.assertEqual((res_preview["task_id"], server.create_count()), ("text_to_3d_preview-1", 1))
        self.assertEqual(self.list_runs("text"), [])

        # 2) Same interrupted 2-step run, this time user EXPLICITLY approves next paid step.
        server2 = CountingServer()
        self.stop_on(server2, "get_task", "text", fields)
        self.assertEqual(server2.create_count(), 1)
        rec_id2 = self.list_runs("text")[0]["id"]
        res_refined, _, _ = self.run_job(
            "recover", {
                "recovery_id": rec_id2,
                "allow_next_paid_step": True,
                "next_step_record_id": rec_id2,
                "next_step_token": "once-next-text-2",
            }, server2
        )
        # Step 1 was NOT re-created; only the explicitly approved step 2 (refine) was created.
        self.assertEqual([n for n, _ in server2.calls if n in CREATE_TOOLS],
                         ["text_to_3d_preview", "text_to_3d_refine"])
        self.assertEqual(res_refined["task_id"], "text_to_3d_refine-2")
        self.assertEqual(self.list_runs("text"), [])

        # 3) Animate motion stopped during step 1: default recover does NOT silently call animate_model (0 creates).
        server3 = CountingServer()
        motion = {"mesh": str(self.rig_mesh), "source": "motion", "motion_prompt": "jump and wave", "mode": "swift"}
        self.stop_on(server3, "get_task", "animate", motion)
        self.assertEqual(server3.create_count(), 1)
        rec_id3 = self.list_runs("animate")[0]["id"]
        with self.assertRaisesRegex(RuntimeError, "next paid step|Approve"):
            self.run_job("recover", {"recovery_id": rec_id3}, server3)
        self.assertEqual(server3.create_count(), 1)
        # Explicit opt-in runs step 2 using saved motion_task_id.
        res_anim, _, _ = self.run_job(
            "recover", {
                "recovery_id": rec_id3,
                "allow_next_paid_step": True,
                "next_step_record_id": rec_id3,
                "next_step_token": "once-next-anim-3",
            }, server3
        )
        self.assertEqual([n for n, _ in server3.calls if n in CREATE_TOOLS], ["text_to_motion", "animate_model"])
        self.assertEqual(res_anim["task_id"], "animate_model-2")
        self.assertEqual(self.list_runs("animate"), [])

    def test_uncertain_account_never_auto_resumes_or_silently_recharges(self):
        self.sign_in("acct-opaque", opaque=True)
        server = CountingServer()
        ids = {"_meshy_canvas_id": "c-opq", "_meshy_node_id": "n-opq"}
        fields = {"prompt": "stone arch", "should_texture": False, **ids}
        for _ in range(2):
            with self.assertRaisesRegex(RuntimeError, "account|sign in|confirmed"):
                self.run_job("text", fields, server)
        self.assertEqual(server.create_count(), 0)

    def test_double_click_same_text_card_and_concurrent_reads_do_not_duplicate_or_corrupt(self):
        server = CountingServer()
        waiting, release = threading.Event(), threading.Event()
        original = server.call

        def held(name, arguments):
            if name == "get_task" and not waiting.is_set():
                waiting.set()
                release.wait(10)
            return original(name, arguments)

        server.call = held
        ids = {"_meshy_canvas_id": "c-busy", "_meshy_node_id": "n-busy"}
        fields = {"prompt": "clock tower", "should_texture": False, **ids}
        first_result = []

        def run_first():
            res, _, _ = self.run_job("text", fields, server)
            first_result.append(res)

        t = threading.Thread(target=run_first)
        t.start()
        self.assertTrue(waiting.wait(10))

        # Concurrent list reads while active run holds the lock never fail or see partial JSON.
        listed = self.list_runs("text")
        self.assertEqual(len(listed), 1)
        self.assertTrue(listed[0]["active"])

        # Second click on the SAME card while first run stays busy -> waits up to ENDING_SECONDS then stops with 0 creates.
        clock = Clock()
        with self.assertRaisesRegex(RuntimeError, "already in progress|wait"):
            self.run_job("text", fields, server, clock=clock)
        self.assertEqual(server.create_count(), 1)

        release.set()
        t.join(10)
        self.assertEqual(first_result[0]["task_id"], "text_to_3d_preview-1")

    def test_node_host_ui_to_python_worker_end_to_end_simulation(self):
        node = shutil.which("node")
        if not node:
            self.skipTest("node is not on PATH")
        for name in ("test_host_e2e.mjs", "test_standalone_recovery_e2e.mjs"):
            script = ROOT / "tests" / name
            self.assertTrue(script.is_file(), f"Missing Node host simulation test {name}")
            proc = subprocess.run([node, str(script)], cwd=str(ROOT), capture_output=True, text=True, timeout=60)
            self.assertEqual(proc.returncode, 0, f"{name} stdout:\n{proc.stdout}\nstderr:\n{proc.stderr}")


if __name__ == "__main__":
    unittest.main()
