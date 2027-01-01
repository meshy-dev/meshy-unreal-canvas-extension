"""Check that every call the worker makes still fits Meshy's hosted MCP tools.

The hosted MCP's tools are not versioned, so this is the plugin's contract test. It runs each job the plugin ships
over every option its cards offer, against a recording stand-in for the MCP client, then checks each recorded call
against the server's tools/list (live, or a saved copy):

- the tool is still offered;
- the arguments fit its input schema (types, enums, required, ranges, no unknown fields);
- the answer fields the worker reads are still in its output schema;
- the option lists of the cards (dist/index.js) and of the service schemas agree.

Tools, parameters and values the server offers that the plugin never sends are listed as notices: a new model or a
new tool to add, say.

    python publishing/check_mcp_contract.py --live            # needs a Meshy sign-in, or MESHY_API_KEY
    python publishing/check_mcp_contract.py --tools FILE      # a saved tools/list (a JSON array)
    python publishing/check_mcp_contract.py --live --save tests/fixtures/hosted-tools.json

Exits 1 when a call no longer fits. Stdlib only.
"""
from __future__ import annotations

import argparse
import json
import re
import struct
import sys
import tempfile
from collections import defaultdict
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import meshy_store  # noqa: E402
import meshy_worker  # noqa: E402

# The answer fields the worker reads from each tool.
READS = {
    "create_upload": ["upload_id", "upload_url", "upload_method", "upload_headers"],
    "get_task": ["status", "progress", "error", "image_urls", "texturable", "formats"],
    "download_model": ["url"],
    "get_balance": ["balance", "prices", "downloads", "other_prices"],
    "list_animations": ["animations"],
}
# Tools the worker calls outside the cards' option matrix: the Account Status card's balance.
CALLED_ELSEWHERE = {"get_balance"}
CREATES = ("image_to_3d", "multi_image_to_3d", "text_to_3d_preview", "text_to_3d_refine", "text_to_image",
           "image_to_image", "texture_model", "remesh_model", "rig_model", "animate_model", "text_to_motion")
for _tool in CREATES:
    READS[_tool] = ["task_id"]

# Cards whose options live in dist/index.js: (JS constant, service schema, param key).
CARD_OPTIONS = [
    ("MODELS", "meshy-canvas-text", "ai_model"),
    ("TOPOLOGY", "meshy-canvas-text", "topology"),
    ("POSES", "meshy-canvas-text", "pose_mode"),
    ("TEXT_DETAILS", "meshy-canvas-text", "geometry_resolution"),
    ("ANIMATE_SOURCES", "meshy-canvas-animate", "source"),
    ("ANIMATE_MODES", "meshy-canvas-animate", "mode"),
    ("MULTI_MODELS", "meshy-canvas-multiview", "ai_model"),
    ("TEXTURE_MODELS", "meshy-canvas-retexture", "ai_model"),
    ("RESOLUTIONS", "meshy-canvas-retexture", "texture_resolution"),
]


# Values a card takes in a free text field, tried besides its defaults: library actions as ids, names and "Name (id)".
EXTRA_VALUES = {("meshy-canvas-animate", "actions"): ["Dance (1), 2", "Dance", "1, 1", "Not In The Library"]}
# Option sets that change two settings at once, which the one-setting-at-a-time matrix never reaches.
COMBOS = {"meshy-canvas-animate": [{"source": "motion", "motion_prompt": "a person waves", "mode": "swift",
                                    "duration": 2.5}, {"source": "motion", "motion_prompt": "a person waves"}]}

# --- a minimal JSON Schema check, for the subset tools/list uses ------------------------------------------------------

def _is(value, kind: str) -> bool:
    return {
        "string": isinstance(value, str),
        "integer": isinstance(value, int) and not isinstance(value, bool),
        "number": isinstance(value, (int, float)) and not isinstance(value, bool),
        "boolean": isinstance(value, bool),
        "array": isinstance(value, list),
        "object": isinstance(value, dict),
        "null": value is None,
    }.get(kind, True)


def validate(value, schema: dict, path: str) -> list[str]:
    kinds = schema.get("type")
    if kinds and not any(_is(value, kind) for kind in (kinds if isinstance(kinds, list) else [kinds])):
        return [f"{path}: {value!r} is not {kinds}"]
    errors = []
    if "enum" in schema and value not in schema["enum"]:
        errors.append(f"{path}: {value!r} is not one of {schema['enum']}")
    if _is(value, "number"):
        if "minimum" in schema and value < schema["minimum"]:
            errors.append(f"{path}: {value} is below {schema['minimum']}")
        if "maximum" in schema and value > schema["maximum"]:
            errors.append(f"{path}: {value} is above {schema['maximum']}")
        if "exclusiveMinimum" in schema and value <= schema["exclusiveMinimum"]:
            errors.append(f"{path}: {value} is not above {schema['exclusiveMinimum']}")
    if isinstance(value, str) and "maxLength" in schema and len(value) > schema["maxLength"]:
        errors.append(f"{path}: longer than {schema['maxLength']}")
    if isinstance(value, list):
        if "minItems" in schema and len(value) < schema["minItems"]:
            errors.append(f"{path}: fewer than {schema['minItems']} items")
        if "maxItems" in schema and len(value) > schema["maxItems"]:
            errors.append(f"{path}: more than {schema['maxItems']} items")
        for i, item in enumerate(value):
            errors += validate(item, schema.get("items", {}), f"{path}[{i}]")
    if isinstance(value, dict):
        properties = schema.get("properties", {})
        errors += [f"{path}: missing required {key!r}" for key in schema.get("required", []) if key not in value]
        for key, item in value.items():
            if key in properties:
                errors += validate(item, properties[key], f"{path}.{key}")
            elif schema.get("additionalProperties") is False:
                errors.append(f"{path}: {key!r} is not a parameter the server takes")
    return errors


# --- running the jobs against a recorder --------------------------------------------------------------------------------

def _glb(tag: bytes) -> bytes:
    body = b"JSON" + tag.ljust(8, b"\0")
    return struct.pack("<4sII", b"glTF", 2, 12 + len(body)) + body


class Recorder:
    """Stands in for the MCP client: records each call and answers like the hosted server."""

    def __init__(self, texturable: bool = False):
        self.calls: list[tuple[str, dict]] = []
        self.texturable = texturable

    def call(self, name: str, arguments: dict) -> dict:
        self.calls.append((name, dict(arguments)))
        if name == "create_upload":
            return {"upload_id": "up", "upload_url": "https://uploads.example/x", "upload_method": "PUT",
                    "upload_headers": {}}
        if name == "list_animations":
            return {"animations": [{"action_id": 1, "name": "Dance", "category": "Dancing", "rig_type": "biped"},
                                   {"action_id": 2, "name": "Wave", "category": "Greeting", "rig_type": "biped"},
                                   {"action_id": 3, "name": "Trot", "category": "Walking", "rig_type": "quadruped"}],
                    "total": 3}
        if name == "get_task":
            return {"task_id": arguments["task_id"], "status": "SUCCEEDED", "progress": 100, "formats": ["glb"],
                    "task_type": "rigging" if arguments["task_id"] == "task-rigged" else "image-to-3d",
                    "texturable": self.texturable, "image_urls": ["https://assets.meshy.ai/x.png"]}
        if name == "download_model":
            return {"url": f"https://assets.meshy.ai/{arguments['task_id']}/model.glb"}
        if name == "get_balance":
            return {"balance": 1000, "prices": {
                "text_to_3d_refine": 10, "geometry_resolution": {"2k": 5, "4k": 5},
                "geometry": {m: 20 for m in meshy_worker.GEOMETRY_MODELS},
                "texture": {m: {"2k": 10, "4k": 10, "8k": 15} for m in meshy_worker.TEXTURE_MODELS}}}
        return {"task_id": f"task-{name}-{len(self.calls)}", "task_type": name, "status": "CREATED"}


class _Response:
    status = 200

    def __init__(self, body: bytes):
        self.body = body

    def read(self, size=-1):
        body, self.body = self.body, b""
        return body

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def _opener(request, timeout=None):
    if request.get_method() == "PUT":
        return _Response(b"")
    if request.full_url.endswith("model.glb"):
        return _Response(_glb(request.full_url.encode()[-8:]))
    return _Response(b"\x89PNG\r\n\x1a\n" + b"\0" * 8)


class _Job(dict):
    def progress(self, frac=None, stage=None):
        pass

    def raise_if_cancelled(self):
        pass


def _render(template, params: dict, inputs: dict):
    """Fill a transport.inputs value as the Canvas server does: a whole-string {{params.x}} / {{inputs.x}}."""
    if isinstance(template, str):
        match = re.fullmatch(r"\{\{(params|inputs)\.([A-Za-z0-9_]+)\}\}", template)
        if match:
            source = params if match.group(1) == "params" else inputs
            return source.get(match.group(2), "")
    return template


def _variants(params: list[dict], extra: dict[str, list]) -> list[dict]:
    """The defaults, then each param's every value with the rest at their defaults."""
    defaults = {p["key"]: p.get("default", "") for p in params}
    values: dict[str, list] = defaultdict(list)
    for p in params:
        if p["type"] in ("select", "resolution"):
            values[p["key"]] += [o["value"] for o in p["options"]]
        elif p["type"] == "aspectRatio":
            values[p["key"]] += list(p["options"])
        elif p["type"] == "toggle":
            values[p["key"]] += [True, False]
        elif p["type"] == "number":
            values[p["key"]] += [v for v in (p.get("default"), p.get("min"), p.get("max"), 8000) if v is not None]
        elif p["type"] in ("text", "textArea"):
            values[p["key"]] += ["", "glossy red metal"]
    for key, more in extra.items():
        values[key] += more
    out = [dict(defaults)]
    for key, options in values.items():
        for option in dict.fromkeys(json.dumps(o) for o in options):
            out.append({**defaults, key: json.loads(option)})
    return out


def card_options() -> dict[tuple[str, str], list]:
    """The option values each card's editor offers, read from dist/index.js."""
    source = (ROOT / "dist" / "index.js").read_text(encoding="utf-8")
    found = {}
    for const, service, key in CARD_OPTIONS:
        block = re.search(rf"const {const} = \[(.*?)\];", source, re.S)
        found[(service, key)] = re.findall(r'value: "([^"]*)"', block.group(1)) if block else []
    return found


def record_calls(texturable_variants=(False, True)) -> tuple[list[tuple[str, str, dict]], int, list[str]]:
    """Run every job over its option matrix. Returns (service, tool, arguments) calls, how many option sets the
    worker refused before calling Meshy (its own guards), and unexpected failures."""
    spec = json.loads((ROOT / "worker-specs" / "meshy-canvas-worker.json").read_text(encoding="utf-8"))
    cards = card_options()
    calls, refused, failures = [], 0, []
    with tempfile.TemporaryDirectory() as tmp, \
            mock.patch.object(meshy_store, "load", return_value={
                "user_id": "offline", "access_token": "offline", "resource": "https://offline.invalid/mcp",
            }), \
            mock.patch.object(meshy_store, "state_dir", return_value=Path(tmp) / "state"):
        root = Path(tmp)
        (root / "state").mkdir()
        png, png2 = root / "front.png", root / "back.png"
        png.write_bytes(b"\x89PNG front")
        png2.write_bytes(b"\x89PNG back")
        known, foreign, rigged = root / "known.glb", root / "foreign.glb", root / "rigged.glb"
        known.write_bytes(_glb(b"known"))
        foreign.write_bytes(_glb(b"foreign"))
        rigged.write_bytes(_glb(b"rigged"))
        meshy_worker.remember(known, "task-known")
        meshy_worker.remember(rigged, "task-rigged")
        inputs_for = {
            "image": [{"image": str(png)}],
            "multiview": [{"view1": str(png), "view2": str(png2)}],
            "text": [{}],
            "imagegen": [{}, {"image": [str(png)]}],
            "remesh": [{"mesh": str(known)}],
            "retexture": [{"mesh": str(known), "image": ""}, {"mesh": str(foreign), "image": str(png)}],
            "rig": [{"mesh": str(known)}],
            "animate": [{"mesh": str(rigged)}, {"mesh": str(known)}],
            "animations": [{}],
        }
        prompts = {"prompt": "a small wooden chair"}
        run = 0
        for service_id, kind in spec["jobs"].items():
            if kind not in inputs_for:
                continue  # login and status make no create calls the cards choose
            schema = json.loads((ROOT / "schemas" / "services" / f"{service_id}.json").read_text(encoding="utf-8"))
            extra = {key: values for (service, key), values in cards.items() if service == service_id}
            extra.update({key: values for (service, key), values in EXTRA_VALUES.items() if service == service_id})
            variants = _variants(schema.get("params", []), extra)
            variants += [{**variants[0], **combo} for combo in COMBOS.get(service_id, [])]
            for params in variants:
                params = {**prompts, **params}
                for inputs in inputs_for[kind]:
                    for texturable in texturable_variants if kind == "retexture" else (False,):
                        run += 1
                        fields = {k: _render(v, params, inputs) for k, v in schema["transport"]["inputs"].items()}
                        job = _Job({"out_dir": str(root / f"out-{run}"), **fields})
                        recorder = Recorder(texturable)
                        try:
                            jobs = meshy_worker.Jobs(job, recorder, sleep=lambda s: None, opener=_opener)
                            result = getattr(jobs, kind)()
                            if kind == "text":
                                receipt = _Job({"delivered_id": result["record_id"], "delivery_receipt": result["receipt"]})
                                meshy_worker.Jobs(receipt, recorder).runs()
                        except ValueError:
                            refused += 1
                            continue
                        except Exception as error:  # noqa: BLE001 - every other failure is reported
                            failures.append(f"{service_id} {params}: {type(error).__name__}: {error}")
                            continue
                        calls += [(service_id, tool, arguments) for tool, arguments in recorder.calls]
    return calls, refused, failures


# --- the check ------------------------------------------------------------------------------------------------------

def check(tools: list[dict]) -> tuple[list[str], list[str], dict]:
    by_name = {t["name"]: t for t in tools}
    errors, notices = [], []
    calls, refused, failures = record_calls()
    errors += [f"worker failed: {f}" for f in failures]
    sent: dict[str, dict[str, set]] = defaultdict(lambda: defaultdict(set))
    seen = set()
    for service_id, tool, arguments in calls:
        if tool not in by_name:
            errors.append(f"{tool}: no longer offered by the hosted MCP ({service_id} calls it)")
            continue
        key = (tool, json.dumps(arguments, sort_keys=True))
        if key in seen:
            continue
        seen.add(key)
        for problem in validate(arguments, by_name[tool].get("inputSchema", {}), tool):
            errors.append(f"{problem}  [{service_id}]")
        for name, value in arguments.items():
            sent[tool][name].add(json.dumps(value) if not isinstance(value, str) else value)
    called = {tool for _, tool, _ in calls} | CALLED_ELSEWHERE
    for tool in sorted(set(by_name) - called):
        notices.append(f"{tool}: a tool the server offers that the plugin never calls")
    for tool in sorted({tool for _, tool, _ in calls} & set(by_name)):
        output = by_name[tool].get("outputSchema")
        if output:
            missing = [f for f in READS.get(tool, []) if f not in output.get("properties", {})]
            if missing:
                errors.append(f"{tool}: the answer no longer has {missing}, which the worker reads")
        for name, prop in by_name[tool].get("inputSchema", {}).get("properties", {}).items():
            if name in ("request_id",):
                continue
            if name not in sent[tool]:
                notices.append(f"{tool}.{name}: offered by the server, never sent by the plugin")
            elif "enum" in prop:
                unused = [v for v in prop["enum"] if v not in sent[tool][name]]
                if unused:
                    notices.append(f"{tool}.{name}: the server also takes {unused}")
    schemas = {p.stem: json.loads(p.read_text(encoding="utf-8")) for p in (ROOT / "schemas" / "services").glob("*.json")}
    for (service, key), values in card_options().items():
        options = next((p for p in schemas[service].get("params", []) if p["key"] == key), None)
        listed = [o["value"] for o in options["options"]] if options else []
        if not values or set(values) != set(listed):
            errors.append(f"card and schema disagree on {service}.{key}: card {values}, schema {listed}")
    stats = {"calls": len(calls), "distinct": len(seen), "refused_locally": refused,
             "tools": sorted({tool for _, tool, _ in calls})}
    return errors, notices, stats


def load_tools(args) -> list[dict]:
    if args.live:
        from meshy_mcp import Client
        return Client(print, interactive=False).list_tools()
    raw = Path(args.tools).read_text(encoding="utf-8")
    return json.loads(raw[raw.index("["):])


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--live", action="store_true", help="read tools/list from the hosted MCP")
    source.add_argument("--tools", help="a saved tools/list (JSON array)")
    parser.add_argument("--save", help="also write the tools/list read to this file")
    args = parser.parse_args(argv)
    tools = load_tools(args)
    if args.save:
        # The parts the check reads: the descriptions change more often than the contract does.
        saved = sorted(({k: t[k] for k in ("name", "inputSchema", "outputSchema") if k in t} for t in tools),
                       key=lambda t: t["name"])
        Path(args.save).write_text(json.dumps(saved, indent=1, ensure_ascii=False) + "\n", encoding="utf-8")
    errors, notices, stats = check(tools)
    print(f"Checked {stats['distinct']} distinct calls to {len(stats['tools'])} tools "
          f"({stats['refused_locally']} option sets refused by the worker's own checks).")
    for notice in notices:
        print("notice:", notice)
    for error in errors:
        print("ERROR:", error)
    print("OK: every call fits the hosted MCP." if not errors else f"{len(errors)} problem(s).")
    return 1 if errors else 0


if __name__ == "__main__":
    sys.exit(main())
