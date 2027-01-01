/**
 * End-to-end offline host simulation: loads dist/index.js with a minimal React and @merlin/plugin-api stub,
 * renders the recovery UI editors, invokes real schemas/services/*.json templates against scripts/meshy_worker.py
 * with an offline mock MCP server, and verifies create-request counts, anti-spoofing, and zero leakage.
 */
import assert from "node:assert/strict";
import { execFileSync } from "node:child_process";
import fs from "node:fs";
import { registerHooks } from "node:module";
import os from "node:os";
import path from "node:path";
import { fileURLToPath } from "node:url";

const ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..");
const TMP = fs.mkdtempSync(path.join(os.tmpdir(), "meshy-uc-e2e-"));
const STATE_DIR = path.join(TMP, "state");
const SERVER_STATE = path.join(TMP, "mock-server.json");
fs.mkdirSync(STATE_DIR, { recursive: true });
const IMG_PATH = path.join(TMP, "front.png");
fs.writeFileSync(IMG_PATH, Buffer.from([0x89, 0x50, 0x4e, 0x47, 0x0d, 0x0a, 0x1a, 0x0a, 0x01, 0x02]));

// Minimal React + @merlin/plugin-api host stub.
const registeredKinds = new Map();
const renderedState = new Map();
const nodeStore = new Map();

function makeStateHook() {
  let cursor = 0;
  let effectCursor = 0;
  const effects = new Map();
  return {
    reset() {
      cursor = 0;
      effectCursor = 0;
    },
    unmount() {
      for (const entry of effects.values()) {
        if (typeof entry.cleanup === "function") entry.cleanup();
      }
      effects.clear();
      renderedState.clear();
      cursor = 0;
      effectCursor = 0;
    },
    useState(initial) {
      const idx = cursor++;
      if (!renderedState.has(idx)) {
        renderedState.set(idx, typeof initial === "function" ? initial() : initial);
      }
      const set = (next) => {
        const cur = renderedState.get(idx);
        renderedState.set(idx, typeof next === "function" ? next(cur) : next);
      };
      return [renderedState.get(idx), set];
    },
    useEffect(fn, deps) {
      const idx = effectCursor++;
      const prev = effects.get(idx);
      const changed = !prev || !Array.isArray(deps) || !Array.isArray(prev.deps)
        || deps.length !== prev.deps.length || deps.some((d, i) => !Object.is(d, prev.deps[i]));
      if (changed) {
        if (prev && typeof prev.cleanup === "function") prev.cleanup();
        const cleanup = fn();
        effects.set(idx, { deps: Array.isArray(deps) ? [...deps] : null, cleanup });
      }
    },
  };
}

const hooks = makeStateHook();
const loadController = new AbortController();

globalThis.window = {
  addEventListener() {},
  removeEventListener() {},
};
globalThis.document = {
  createElement() {
    return { setAttribute() {}, style: {}, remove() {}, textContent: "" };
  },
  body: { append() {} },
};

const workerSpec = JSON.parse(fs.readFileSync(path.join(ROOT, "worker-specs", "meshy-canvas-worker.json"), "utf8"));

function renderTemplate(template, params, inputs) {
  if (typeof template !== "string") return template;
  const match = /^\{\{(params|inputs)\.([A-Za-z0-9_]+)\}\}$/.exec(template);
  if (!match) return template;
  const source = match[1] === "params" ? params : inputs;
  return source && match[2] in source ? source[match[2]] : "";
}

let activeAccount = "acct-e2e-a";
let activeSite = "https://mcp.meshy.ai/mcp";
let stopOnTool = "";
let forceCreateOutcome = "";
let runCounter = 0;

function callPythonWorker(schemaId, body = {}) {
  const schemaPath = path.join(ROOT, "schemas", "services", `${schemaId}.json`);
  const schema = JSON.parse(fs.readFileSync(schemaPath, "utf8"));
  const kind = workerSpec.jobs[schemaId];
  assert.ok(kind, `Missing worker job mapping for ${schemaId}`);
  const params = body.params || {};
  const inputs = body.inputs || {};
  const fields = {};
  for (const [k, v] of Object.entries(schema.transport.inputs || {})) {
    fields[k] = renderTemplate(v, params, inputs);
  }
  runCounter += 1;
  const outDir = path.join(TMP, `out-${runCounter}`);
  fs.mkdirSync(outDir, { recursive: true });
  const payload = {
    kind,
    fields: { job_id: `e2e-job-${runCounter}`, out_dir: outDir, ...fields },
    state_dir: STATE_DIR,
    server_state: SERVER_STATE,
    account: activeAccount,
    site: activeSite,
    stop_on_tool: stopOnTool,
    force_create_outcome: forceCreateOutcome,
  };
  const py = `
import base64, io, json, struct, sys
from pathlib import Path
from unittest import mock
sys.path.insert(0, ${JSON.stringify(path.join(ROOT, "scripts"))})
import meshy_auth, meshy_store, meshy_worker

cfg = json.loads(sys.stdin.read())
state_file = Path(cfg["server_state"])
srv = json.loads(state_file.read_text("utf-8")) if state_file.is_file() else {"made": 0, "calls": [], "requests": {}}
session = {}

def fake_jwt(sub):
    enc = lambda o: base64.urlsafe_b64encode(json.dumps(o).encode()).rstrip(b"=").decode()
    return f"{enc({'alg':'RS256'})}.{enc({'sub':sub})}.sig"

def glb(tag):
    body = b"JSON" + tag.ljust(8, b"\\0")
    return struct.pack("<4sII", b"glTF", 2, 12 + len(body)) + body

class Stopped(Exception):
    pass

class Job(dict):
    def __init__(self, f):
        super().__init__(f)
        self.stopped = False
        self.ticks = []
    def progress(self, frac=None, stage=None):
        self.ticks.append([frac, stage])
    def raise_if_cancelled(self):
        if self.stopped:
            raise Stopped("Cancelled")

class Resp(io.BytesIO):
    status = 200
    def __enter__(self): return self
    def __exit__(self, *a): return False

class MockClient:
    def __init__(self, job):
        self.job = job
        self.resource = cfg["site"]
    def call(self, name, arguments):
        srv["calls"].append([name, dict(arguments)])
        if cfg["force_create_outcome"] == "RESULT_UNKNOWN" and name in ("image_to_3d", "multi_image_to_3d", "text_to_3d_preview", "text_to_3d_refine", "text_to_image", "image_to_image", "texture_model", "remesh_model", "rig_model", "animate_model", "text_to_motion"):
            return {"task_id": "", "status": "RESULT_UNKNOWN"}
        if cfg["stop_on_tool"] and name == cfg["stop_on_tool"]:
            self.job.stopped = True
        if name == "create_upload":
            return {"upload_id": "up-1", "upload_url": "https://uploads.example/x", "upload_method": "PUT", "upload_headers": {}}
        if name == "get_balance":
            return {
                "balance": 1000,
                "prices": {
                    "text_to_3d_preview": 20, "text_to_3d_refine": 10, "text_to_image": 9, "image_to_image": 12,
                    "geometry": {"latest": 20, "meshy-7.5": 20, "meshy-7.1": 20, "meshy-t2.5": 5, "meshy-t2": 5},
                    "geometry_resolution": {"2k": 5, "4k": 5},
                    "texture": {"meshy-7": {"2k": 10, "4k": 10, "8k": 15}, "meshy-n1": {"2k": 10}},
                },
                "other_prices": {"remesh_model": 5, "rig_model": 5, "animate_model": 3, "text_to_motion": {"prime": 10, "swift": 3}},
            }
        if name == "get_task":
            return {"task_id": arguments["task_id"], "status": "SUCCEEDED", "progress": 100, "formats": ["glb"],
                    "image_urls": ["https://assets.meshy.ai/e2e.png"], "task_type": "image-to-3d"}
        if name == "download_model":
            return {"url": f"https://assets.meshy.ai/tasks/{arguments['task_id']}/model.glb"}
        req = arguments.get("request_id", f"r-{len(srv['calls'])}")
        if req not in srv["requests"]:
            srv["made"] += 1
            srv["requests"][req] = {"task_id": f"{name}-{srv['made']}", "status": "CREATED"}
        return srv["requests"][req]

def opener(req, timeout=None):
    if req.get_method() == "PUT":
        return Resp(b"")
    if "/model.glb" in req.full_url:
        return Resp(glb(req.full_url.encode()[-8:]))
    return Resp(b"\\x89PNG\\r\\n\\x1a\\n" + b"\\0" * 8)

job = Job(cfg["fields"])
client = MockClient(job)
with mock.patch.object(meshy_store, "state_dir", return_value=Path(cfg["state_dir"])), \\
     mock.patch.object(meshy_store, "load", lambda: dict(session)), \\
     mock.patch.object(meshy_store, "save", lambda s: (session.clear(), session.update(s))):
    meshy_auth._save({"resource": cfg["site"], "issuer": "https://api.meshy.ai",
                      "token_endpoint": "https://api.meshy.ai/oauth/token"},
                     meshy_auth.CLIENT,
                     {"access_token": fake_jwt(cfg["account"]), "refresh_token": "rt-1",
                      "expires_in": 900, "user_id": cfg["account"]})
    try:
        res = getattr(meshy_worker.Jobs(job, client, sleep=lambda s: None, opener=opener), cfg["kind"])()
        out = {"ok": True, "result": res, "ticks": job.ticks}
    except Exception as exc:
        out = {"ok": False, "error": str(exc), "error_type": type(exc).__name__, "ticks": job.ticks}
    state_file.write_text(json.dumps(srv), encoding="utf-8")
    print(json.dumps(out))
`;
  const raw = execFileSync(process.env.PYTHON || "python3", ["-c", py], {
    input: JSON.stringify(payload),
    encoding: "utf8",
  });
  const parsed = JSON.parse(raw.trim());
  if (!parsed.ok) {
    const err = new Error(parsed.error);
    err.errorType = parsed.error_type;
    throw err;
  }
  const mapped = {};
  for (const [outKey, workerKey] of Object.entries(schema.transport.outputs || {})) {
    if (workerKey in parsed.result) mapped[outKey] = parsed.result[workerKey];
  }
  return mapped;
}

registerHooks({
  resolve(specifier, context, nextResolve) {
    if (specifier === "react" || specifier === "@merlin/plugin-api") {
      return { shortCircuit: true, url: `stub:///${specifier}` };
    }
    return nextResolve(specifier, context);
  },
  load(url, context, nextLoad) {
    if (url === "stub:///react") {
      return {
        shortCircuit: true,
        format: "module",
        source: `
          export const createElement = (type, props, ...children) => ({ type, props: props || {}, children: children.flat(Infinity).filter((c) => c !== false && c !== null && c !== undefined) });
          export const useState = (init) => globalThis.__MESHY_TEST_HOOKS__.useState(init);
          export const useEffect = (fn, deps) => globalThis.__MESHY_TEST_HOOKS__.useEffect(fn, deps);
        `,
      };
    }
    if (url === "stub:///@merlin/plugin-api") {
      return {
        shortCircuit: true,
        format: "module",
        source: `
          export const loadSignal = globalThis.__MESHY_TEST_API__.loadSignal;
          export const useCanvasStore = undefined;
          export const registerNodeKind = (def) => globalThis.__MESHY_TEST_API__.registerNodeKind(def);
          export const baseNode = (kind, label, position, pins, params) => ({ id: "node-1", kind, label, position, pins, params });
          export const pin = (name, type, dir, extra = {}) => ({ name, type, dir, ...extra });
          export const runWorkerJob = (schema, body, opts) => globalThis.__MESHY_TEST_API__.runWorkerJob(schema, body, opts);
          export const ParamRow = (props) => ({ type: "ParamRow", props });
          export const CustomSelect = (props) => ({ type: "CustomSelect", props });
          export const CheckboxParamInput = (props) => ({ type: "CheckboxParamInput", props });
          export const NumericParamInput = (props) => ({ type: "NumericParamInput", props });
          export const inputStyle = {};
          export const useParamHelpers = (canvasId, nodeId) => globalThis.__MESHY_TEST_API__.useParamHelpers(canvasId, nodeId);
        `,
      };
    }
    return nextLoad(url, context);
  },
});

globalThis.__MESHY_TEST_HOOKS__ = hooks;
globalThis.__MESHY_TEST_API__ = {
  loadSignal: loadController.signal,
  registerNodeKind(def) {
    registeredKinds.set(def.kind, def);
  },
  async runWorkerJob(schema, body) {
    return callPythonWorker(schema, body);
  },
  useParamHelpers(_canvasId, nodeId) {
    return {
      readOnly: false,
      setParam(key, value) {
        const node = nodeStore.get(nodeId);
        node.params = { ...node.params, [key]: value };
      },
    };
  },
};

function findNodes(tree, predicate, out = []) {
  if (!tree || typeof tree !== "object") return out;
  if (predicate(tree)) out.push(tree);
  if (typeof tree.type === "function" && (tree.type.name === "RecoverySection" || tree.type.name === "NewRunSection")) {
    findNodes(tree.type(tree.props || {}), predicate, out);
  }
  if (Array.isArray(tree.children)) {
    for (const child of tree.children) findNodes(child, predicate, out);
  }
  if (tree.props && Array.isArray(tree.props.children)) {
    for (const child of tree.props.children) findNodes(child, predicate, out);
  }
  return out;
}

function getCreateCount() {
  if (!fs.existsSync(SERVER_STATE)) return 0;
  const srv = JSON.parse(fs.readFileSync(SERVER_STATE, "utf8"));
  const creates = new Set([
    "image_to_3d", "multi_image_to_3d", "text_to_3d_preview", "text_to_3d_refine",
    "text_to_image", "image_to_image", "texture_model", "remesh_model",
    "rig_model", "animate_model", "text_to_motion",
  ]);
  return srv.calls.filter(([name]) => creates.has(name)).length;
}

try {
  await import(path.join(ROOT, "dist", "index.js"));
  assert.ok(registeredKinds.has("meshyCanvas.text"), "meshyCanvas.text must be registered");
  assert.ok(registeredKinds.has("meshyCanvas.recover"), "meshyCanvas.recover must be registered");

  let activeCreates = 0;
  let resumedCreates = 0;
  let failedSelectionCreates = 0;

  // 1) Anti-spoofing on Text adapter: forged node.params._meshy_canvas_id / _meshy_node_id must be overwritten by host.
  const textDef = registeredKinds.get("meshyCanvas.text");
  const textNode1 = {
    id: "REAL_NODE_1",
    pins: [],
    params: {
      prompt: "e2e lantern",
      should_texture: false,
      _meshy_canvas_id: "SPOOFED_CANVAS",
      _meshy_node_id: "SPOOFED_NODE",
    },
  };
  stopOnTool = "get_task";
  let before = getCreateCount();
  await assert.rejects(() => textDef.adapter.run({ node: textNode1, inputs: {}, canvasId: "REAL_CANVAS_1" }));
  activeCreates += getCreateCount() - before;
  stopOnTool = "";

  // Another card with the spoofed params cannot claim REAL_NODE_1's task.
  const textNode2 = {
    id: "REAL_NODE_2",
    pins: [],
    params: {
      prompt: "e2e lantern",
      should_texture: false,
      _meshy_canvas_id: "REAL_CANVAS_1",
      _meshy_node_id: "REAL_NODE_1",
    },
  };
  before = getCreateCount();
  const resNode2 = await textDef.adapter.run({ node: textNode2, inputs: {}, canvasId: "REAL_CANVAS_1" });
  activeCreates += getCreateCount() - before;
  assert.ok(fs.existsSync(resNode2.outputFilePaths["output.glb"]));

  // Original card (REAL_CANVAS_1, REAL_NODE_1) auto-resumes with 0 creates.
  before = getCreateCount();
  const resNode1 = await textDef.adapter.run({ node: textNode1, inputs: {}, canvasId: "REAL_CANVAS_1" });
  resumedCreates += getCreateCount() - before;
  assert.ok(fs.existsSync(resNode1.outputFilePaths["output.glb"]));

  // 2) Built-in imagegen interrupted -> plain rerun stops (0 creates) -> RecoverEditor UI lists & selects -> delivers.
  stopOnTool = "get_task";
  before = getCreateCount();
  assert.throws(() => callPythonWorker("meshy-canvas-imagegen", { params: { prompt: "e2e skyline", aspectRatio: "16:9" } }));
  activeCreates += getCreateCount() - before;
  stopOnTool = "";

  before = getCreateCount();
  assert.throws(() => callPythonWorker("meshy-canvas-imagegen", { params: { prompt: "e2e skyline", aspectRatio: "16:9" } }));
  failedSelectionCreates += getCreateCount() - before;

  // Render RecoverEditor, click Refresh button, inspect dropdown options, pick the imagegen record, and execute.
  const recoverDef = registeredKinds.get("meshyCanvas.recover");
  const recoverNode = recoverDef.factory();
  nodeStore.set(recoverNode.id, recoverNode);
  renderedState.clear();
  hooks.reset();
  let tree = recoverDef.editor({ node: recoverNode, canvasId: "REAL_CANVAS_1" });
  const refreshBtns = findNodes(tree, (n) => n.type === "button" && typeof n.props?.onClick === "function");
  assert.ok(refreshBtns.length >= 1, "RecoverEditor must render a Refresh button");
  await refreshBtns[0].props.onClick();

  hooks.reset();
  tree = recoverDef.editor({ node: recoverNode, canvasId: "REAL_CANVAS_1" });
  const selects = findNodes(tree, (n) => n.type === "CustomSelect" || n.type?.name === "CustomSelect");
  assert.ok(selects.length >= 1, "RecoverEditor must render a CustomSelect dropdown");
  const recordOpt = selects[0].props.options.find((o) => o.value && o.label.includes("Image"));
  assert.ok(recordOpt, `Expected Image record in dropdown, got: ${JSON.stringify(selects[0].props.options)}`);
  selects[0].props.onChange(recordOpt.value);
  // Selection must stay ephemeral (never serialized into persistent node.params).
  assert.equal(recoverNode.params.recovery_record_id, undefined);

  // Recover via built-in imagegen card using the selected recovery_id -> 0 creates, delivers real PNG file.
  before = getCreateCount();
  const recoveredImg = callPythonWorker("meshy-canvas-imagegen", {
    params: { prompt: "changed prompt", aspectRatio: "1:1", recovery_id: recordOpt.value },
  });
  resumedCreates += getCreateCount() - before;
  assert.ok(Array.isArray(recoveredImg.image) && recoveredImg.image.length === 1);
  assert.ok(fs.existsSync(recoveredImg.image[0]));

  // 3) Built-in image (mesh) interrupted -> RecoverEditor UI selects -> meshyCanvas.recover delivers GLB directly.
  stopOnTool = "get_task";
  before = getCreateCount();
  assert.throws(() => callPythonWorker("meshy-canvas-image", {
    inputs: { image: IMG_PATH },
    params: { ai_model: "latest", should_texture: true, topology: "triangle", target_polycount: 0, pose_mode: "none", geometry_resolution: "standard" },
  }));
  activeCreates += getCreateCount() - before;
  stopOnTool = "";

  hooks.reset();
  tree = recoverDef.editor({ node: recoverNode, canvasId: "REAL_CANVAS_1" });
  await findNodes(tree, (n) => n.type === "button" && typeof n.props?.onClick === "function")[0].props.onClick();
  hooks.reset();
  tree = recoverDef.editor({ node: recoverNode, canvasId: "REAL_CANVAS_1" });
  const meshSelect = findNodes(tree, (n) => n.type === "CustomSelect" || n.type?.name === "CustomSelect")[0];
  const meshOpt = meshSelect.props.options.find((o) => o.value && o.label.includes("Image to 3D"));
  assert.ok(meshOpt, "Expected Image to 3D record in RecoverEditor dropdown");
  meshSelect.props.onChange(meshOpt.value);
  assert.equal(recoverNode.params.recovery_record_id, undefined);
  before = getCreateCount();
  const recoveredMesh = await recoverDef.adapter.run({ node: recoverNode, inputs: {}, canvasId: "REAL_CANVAS_1" });
  resumedCreates += getCreateCount() - before;
  assert.ok(fs.existsSync(recoveredMesh.outputFilePaths["output.glb"]));
  // After recovery succeeds, ephemeral selection is cleared so re-running does not reuse a finished ID.
  await assert.rejects(() => recoverDef.adapter.run({ node: recoverNode, inputs: {}, canvasId: "REAL_CANVAS_1" }));

  // 4) Custom card (MultiViewEditor) has NO in-card recovery picker; recovery goes through standalone Meshy Recover Task,
  //    plus account switch isolation in UI.
  const mvDef = registeredKinds.get("meshyCanvas.multiview");
  const mvNode = mvDef.factory();
  nodeStore.set(mvNode.id, mvNode);
  stopOnTool = "get_task";
  before = getCreateCount();
  await assert.rejects(() => mvDef.adapter.run({
    node: mvNode,
    inputs: { front: IMG_PATH, view2: IMG_PATH },
    canvasId: "REAL_CANVAS_1",
  }));
  activeCreates += getCreateCount() - before;
  stopOnTool = "";

  // Switch to Account B: RecoverEditor sees 0 items (no cross-account leakage).
  activeAccount = "acct-e2e-b";
  hooks.reset();
  tree = recoverDef.editor({ node: recoverNode, canvasId: "REAL_CANVAS_1" });
  await findNodes(tree, (n) => n.type === "button" && typeof n.props?.onClick === "function")[0].props.onClick();
  hooks.reset();
  tree = recoverDef.editor({ node: recoverNode, canvasId: "REAL_CANVAS_1" });
  const bOpts = findNodes(tree, (n) => n.type === "CustomSelect" || n.type?.name === "CustomSelect")[0].props.options;
  assert.equal(bOpts.filter((o) => o.value && !o.label.startsWith("Saved task")).length, 0, "Account B must see no Account A tasks");

  // Switch back to Account A: MultiViewEditor has NO Refresh/recovery dropdown; recover Multi-View via standalone Meshy Recover Task (0 creates).
  activeAccount = "acct-e2e-a";
  hooks.unmount();
  const mvTree = mvDef.editor({ node: mvNode, canvasId: "REAL_CANVAS_1" });
  assert.equal(findNodes(mvTree, (n) => n.type === "button" && String(n.children || "").includes("Refresh")).length, 0);
  assert.equal(findNodes(mvTree, (n) => n.props?.paramKey === "recovery_record_id").length, 0);
  hooks.unmount();
  tree = recoverDef.editor({ node: recoverNode, canvasId: "REAL_CANVAS_1" });
  await findNodes(tree, (n) => n.type === "button" && typeof n.props?.onClick === "function")[0].props.onClick();
  hooks.reset();
  tree = recoverDef.editor({ node: recoverNode, canvasId: "REAL_CANVAS_1" });
  const mvRecSelect = findNodes(tree, (n) => n.type === "CustomSelect" || n.type?.name === "CustomSelect")[0];
  const mvOpt = mvRecSelect.props.options.find((o) => o.value && o.label.includes("Multi-View"));
  assert.ok(mvOpt, "Standalone Meshy Recover Task must list unfinished Multi-View task");
  mvRecSelect.props.onChange(mvOpt.value);
  assert.equal(recoverNode.params.recovery_record_id, undefined);
  // Copying recoverNode while mvOpt is selected in runtime state MUST NOT let the copy inherit the selection.
  const recCopy = { ...recoverNode, id: "REC_COPY_NODE", params: JSON.parse(JSON.stringify(recoverNode.params)) };
  before = getCreateCount();
  await assert.rejects(() => recoverDef.adapter.run({ node: recCopy, inputs: {}, canvasId: "REAL_CANVAS_1" }), /select an unfinished/);
  failedSelectionCreates += getCreateCount() - before;

  before = getCreateCount();
  const recoveredMv = await recoverDef.adapter.run({ node: recoverNode, inputs: {}, canvasId: "REAL_CANVAS_1" });
  resumedCreates += getCreateCount() - before;
  assert.ok(fs.existsSync(recoveredMv.outputFilePaths["output.glb"]));

  // 5) One-shot consent checks in serialized UI -> worker flow:
  // 5a) Text card: arm Start new once -> RESULT_UNKNOWN -> retry MUST NOT reuse Start new once (0 creates).
  const onceNode = textDef.factory();
  onceNode.id = "ONCE_TEXT_NODE";
  onceNode.params = { ...onceNode.params, prompt: "once-unknown-prompt", should_texture: false };
  nodeStore.set(onceNode.id, onceNode);
  hooks.unmount();
  let onceTree = textDef.editor({ node: onceNode, canvasId: "REAL_CANVAS_1" });
  const startNewBox = findNodes(onceTree, (n) => (n.type === "CheckboxParamInput" || n.type?.name === "CheckboxParamInput") && String(n.props?.ariaLabel || "").includes("Start new once"))[0];
  assert.ok(startNewBox, "TextEditor must render one-shot Start new once checkbox");
  await startNewBox.props.onChange(true);
  assert.equal(onceNode.params.start_new, undefined, "start_new must never persist in node.params");
  forceCreateOutcome = "RESULT_UNKNOWN";
  before = getCreateCount();
  await assert.rejects(() => textDef.adapter.run({ node: onceNode, inputs: {}, canvasId: "REAL_CANVAS_1" }), /not confirmed|workspace/);
  activeCreates += getCreateCount() - before;
  forceCreateOutcome = "";
  before = getCreateCount();
  await assert.rejects(() => textDef.adapter.run({ node: onceNode, inputs: {}, canvasId: "REAL_CANVAS_1" }), /not confirmed|workspace/);
  failedSelectionCreates += getCreateCount() - before;

  // 5b) Two-step standalone RecoverEditor: approve Step 2 on rec_1, then switch to rec_2 -> Step 2 NOT created on rec_2!
  const twoNode = textDef.factory();
  twoNode.id = "TWO_STEP_NODE";
  nodeStore.set(twoNode.id, twoNode);
  stopOnTool = "get_task";
  before = getCreateCount();
  await assert.rejects(() => textDef.adapter.run({ node: { ...twoNode, params: { ...twoNode.params, prompt: "two-a", should_texture: true } }, inputs: {}, canvasId: "REAL_CANVAS_1" }));
  await assert.rejects(() => textDef.adapter.run({ node: { ...twoNode, params: { ...twoNode.params, prompt: "two-b", should_texture: true } }, inputs: {}, canvasId: "REAL_CANVAS_1" }));
  activeCreates += getCreateCount() - before;
  stopOnTool = "";

  hooks.unmount();
  let twoTree = recoverDef.editor({ node: recoverNode, canvasId: "REAL_CANVAS_1" });
  await findNodes(twoTree, (n) => n.type === "button" && typeof n.props?.onClick === "function")[0].props.onClick();
  hooks.reset();
  twoTree = recoverDef.editor({ node: recoverNode, canvasId: "REAL_CANVAS_1" });
  const twoSel = findNodes(twoTree, (n) => n.type === "CustomSelect" || n.type?.name === "CustomSelect")[0];
  const twoOpts = twoSel.props.options.filter((o) => o.value && (o.label.includes("two-a") || o.label.includes("two-b")));
  assert.equal(twoOpts.length, 2);
  twoSel.props.onChange(twoOpts[0].value);
  hooks.reset();
  twoTree = recoverDef.editor({ node: recoverNode, canvasId: "REAL_CANVAS_1" });
  const approveBox = findNodes(twoTree, (n) => (n.type === "CheckboxParamInput" || n.type?.name === "CheckboxParamInput") && String(n.props?.ariaLabel || "").includes("Approve next paid step"))[0];
  assert.ok(approveBox, "RecoverEditor must render one-shot Approve next paid step checkbox");
  approveBox.props.onChange(true);
  assert.equal(recoverNode.params.allow_next_paid_step, undefined, "allow_next_paid_step must never persist in node.params");
  // Switch dropdown directly to the other two-step record: approval MUST be cleared!
  twoSel.props.onChange(twoOpts[1].value);
  before = getCreateCount();
  const previewOnly = await recoverDef.adapter.run({ node: recoverNode, inputs: {}, canvasId: "REAL_CANVAS_1" });
  resumedCreates += getCreateCount() - before; // 0 Step-2 creates!
  assert.ok(fs.existsSync(previewOnly.outputFilePaths["output.glb"]));

  // 5c) Legacy saved node.params: legacy recovery_record_id refuses with 0 creates; legacy start_new/allow_next_paid_step are ignored.
  const legacyRecNode = {
    id: "LEGACY_REC_NODE",
    pins: [],
    params: {
      prompt: "legacy-rec-should-stop",
      should_texture: false,
      recovery_record_id: "rec_bogus",
    },
  };
  before = getCreateCount();
  await assert.rejects(() => textDef.adapter.run({ node: legacyRecNode, inputs: {}, canvasId: "REAL_CANVAS_1" }), /Meshy Recover Task/);
  failedSelectionCreates += getCreateCount() - before;

  const legacySavedNode = {
    id: "LEGACY_SAVED_NODE",
    pins: [],
    params: {
      prompt: "legacy-saved-params",
      should_texture: false,
      start_new: true,
      allow_next_paid_step: true,
      _meshy_start_new_token: "once-forged",
    },
  };
  stopOnTool = "get_task";
  before = getCreateCount();
  await assert.rejects(() => textDef.adapter.run({ node: legacySavedNode, inputs: {}, canvasId: "REAL_CANVAS_1" }));
  activeCreates += getCreateCount() - before;
  stopOnTool = "";
  // Retry auto-resumes with 0 creates (proving persisted start_new: true and forged token were stripped/ignored).
  before = getCreateCount();
  const resumedLegacy = await textDef.adapter.run({ node: legacySavedNode, inputs: {}, canvasId: "REAL_CANVAS_1" });
  resumedCreates += getCreateCount() - before;
  assert.ok(fs.existsSync(resumedLegacy.outputFilePaths["output.glb"]));

  // 5d) Lifecycle & scope checks (same module without unloading extension):
  // - Close & reopen SAME canvas (unmount + remount with same canvasId + node.id) clears unconsumed Start new once.
  const reopenNode = textDef.factory();
  reopenNode.id = "REOPEN_TEXT_NODE";
  reopenNode.params = { ...reopenNode.params, prompt: "reopen-same-canvas", should_texture: false };
  nodeStore.set(reopenNode.id, reopenNode);
  stopOnTool = "get_task";
  before = getCreateCount();
  await assert.rejects(() => textDef.adapter.run({ node: reopenNode, inputs: {}, canvasId: "REAL_CANVAS_1" }));
  activeCreates += getCreateCount() - before;
  stopOnTool = "";

  hooks.unmount();
  let reopenTree = textDef.editor({ node: reopenNode, canvasId: "REAL_CANVAS_1" });
  const reopenStartBox = findNodes(reopenTree, (n) => (n.type === "CheckboxParamInput" || n.type?.name === "CheckboxParamInput") && String(n.props?.ariaLabel || "").includes("Start new once"))[0];
  await reopenStartBox.props.onChange(true);
  // Close canvas (unmount component, extension stays loaded), then reopen SAME canvasId + node.id!
  hooks.unmount();
  reopenTree = textDef.editor({ node: reopenNode, canvasId: "REAL_CANVAS_1" });
  const reopenStartBox2 = findNodes(reopenTree, (n) => (n.type === "CheckboxParamInput" || n.type?.name === "CheckboxParamInput") && String(n.props?.ariaLabel || "").includes("Start new once"))[0];
  assert.equal(reopenStartBox2.props.checked, false, "Closing and reopening the same canvas must clear unconsumed Start new once");
  before = getCreateCount();
  const resumedReopen = await textDef.adapter.run({ node: reopenNode, inputs: {}, canvasId: "REAL_CANVAS_1" });
  resumedCreates += getCreateCount() - before;
  assert.ok(fs.existsSync(resumedReopen.outputFilePaths["output.glb"]));

  // - Edit params after arming Start new once disarms it so another prompt with RESULT_UNKNOWN cannot be overwritten.
  const editNode = textDef.factory();
  editNode.id = "EDIT_PARAM_NODE";
  editNode.params = { ...editNode.params, prompt: "edit-prompt-b", should_texture: false };
  nodeStore.set(editNode.id, editNode);
  forceCreateOutcome = "RESULT_UNKNOWN";
  before = getCreateCount();
  await assert.rejects(() => textDef.adapter.run({ node: editNode, inputs: {}, canvasId: "REAL_CANVAS_1" }), /not confirmed|workspace/);
  activeCreates += getCreateCount() - before;
  forceCreateOutcome = "";
  editNode.params = { ...editNode.params, prompt: "edit-prompt-a" };
  hooks.unmount();
  let editTree = textDef.editor({ node: editNode, canvasId: "REAL_CANVAS_1" });
  await findNodes(editTree, (n) => (n.type === "CheckboxParamInput" || n.type?.name === "CheckboxParamInput") && String(n.props?.ariaLabel || "").includes("Start new once"))[0].props.onChange(true);
  // Edit prompt to prompt-b without running first!
  editNode.params = { ...editNode.params, prompt: "edit-prompt-b" };
  hooks.reset();
  editTree = textDef.editor({ node: editNode, canvasId: "REAL_CANVAS_1" });
  const editStartAfter = findNodes(editTree, (n) => (n.type === "CheckboxParamInput" || n.type?.name === "CheckboxParamInput") && String(n.props?.ariaLabel || "").includes("Start new once"))[0];
  assert.equal(editStartAfter.props.checked, false, "Editing params must disarm unconsumed Start new once");
  before = getCreateCount();
  await assert.rejects(() => textDef.adapter.run({ node: editNode, inputs: {}, canvasId: "REAL_CANVAS_1" }), /not confirmed|workspace/);
  failedSelectionCreates += getCreateCount() - before;

  // - Switch account WITHOUT clicking Refresh after arming Start new once -> Account B rejects Account A's token (0 creates).
  activeAccount = "acct-e2e-b";
  const acctNode = textDef.factory();
  acctNode.id = "ACCT_SWITCH_NODE";
  acctNode.params = { ...acctNode.params, prompt: "acct-switch-prompt", should_texture: false };
  nodeStore.set(acctNode.id, acctNode);
  forceCreateOutcome = "RESULT_UNKNOWN";
  before = getCreateCount();
  await assert.rejects(() => textDef.adapter.run({ node: acctNode, inputs: {}, canvasId: "REAL_CANVAS_1" }), /not confirmed|workspace/);
  activeCreates += getCreateCount() - before;
  forceCreateOutcome = "";
  // Account A arms Start new once, does NOT run.
  activeAccount = "acct-e2e-a";
  hooks.unmount();
  let acctTree = textDef.editor({ node: acctNode, canvasId: "REAL_CANVAS_1" });
  await findNodes(acctTree, (n) => (n.type === "CheckboxParamInput" || n.type?.name === "CheckboxParamInput") && String(n.props?.ariaLabel || "").includes("Start new once"))[0].props.onChange(true);
  // Switch to Account B WITHOUT clicking Refresh and Run -> MUST fail closed with 0 creates!
  activeAccount = "acct-e2e-b";
  before = getCreateCount();
  await assert.rejects(() => textDef.adapter.run({ node: acctNode, inputs: {}, canvasId: "REAL_CANVAS_1" }), /not valid|account|confirm/);
  failedSelectionCreates += getCreateCount() - before;
  activeAccount = "acct-e2e-a";

  // 6) Zero leak check on recorded MCP calls.
  const srvDump = fs.readFileSync(SERVER_STATE, "utf8");
  for (const forbidden of [
    "REAL_CANVAS_1", "REAL_NODE_1", "REAL_NODE_2", "SPOOFED_CANVAS", "SPOOFED_NODE",
    "_meshy_canvas_id", "_meshy_node_id", "recovery_id", "confirm_new", "start_new", "start_new_token", "next_step_token",
  ]) {
    assert.ok(!srvDump.includes(forbidden), `MCP request leaked ${forbidden}`);
  }

  assert.equal(resumedCreates, 0, "Resumed creates must be 0");
  assert.equal(failedSelectionCreates, 0, "Failed selection creates must be 0");
  assert.equal(activeCreates, 12, "Active new creates must equal exact expected count");
  console.log(JSON.stringify({
    ok: true,
    active_new_creates: activeCreates,
    resumed_creates: resumedCreates,
    failed_selection_creates: failedSelectionCreates,
  }));
} finally {
  loadController.abort();
  fs.rmSync(TMP, { recursive: true, force: true });
}
