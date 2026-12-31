/**
 * Comprehensive offline simulation for standalone manual recovery via Meshy Recover Task:
 * - Verifies all 5 custom generation cards have NO in-card recovery dropdown or next-step approval UI/schema.
 * - Verifies all 8 card types recover end-to-end via Meshy Recover Task and deliver their artifacts with 0 creates.
 * - Verifies built-in 3 cards retain direct recovery_id compatibility with 0 creates.
 * - Verifies standalone Meshy Recover Task fails closed (0 creates) on empty, invalid, isolated-Map, key-mismatch,
 *   unmount-before-Run, and close/reopen scenarios.
 * - Verifies legacy persisted recovery_record_id / start_new / allow_next_paid_step never trigger paid creates or
 *   act as authorization, and verifies copy, reopen, param edit, and account switch without Refresh.
 */
import assert from "node:assert/strict";
import { execFileSync } from "node:child_process";
import fs from "node:fs";
import { registerHooks } from "node:module";
import os from "node:os";
import path from "node:path";
import { fileURLToPath } from "node:url";

const ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..");
const TMP = fs.mkdtempSync(path.join(os.tmpdir(), "meshy-standalone-rec-"));
const STATE_DIR = path.join(TMP, "state");
const SERVER_STATE = path.join(TMP, "srv.json");
fs.mkdirSync(STATE_DIR, { recursive: true });

const IMG1 = path.join(TMP, "v1.png");
const IMG2 = path.join(TMP, "v2.png");
fs.writeFileSync(IMG1, Buffer.from("\x89PNG\r\n\x1a\nv1img"));
fs.writeFileSync(IMG2, Buffer.from("\x89PNG\r\n\x1a\nv2img"));

const workerSpec = JSON.parse(fs.readFileSync(path.join(ROOT, "worker-specs", "meshy-canvas-worker.json"), "utf8"));
let activeAccount = "acct-a";
let activeSite = "https://mcp.meshy.ai/mcp";
let stopOnTool = "";
let forceCreateOutcome = "";
let runCounter = 0;
let recoveryFault = "";
let receiptCalls = 0;

function renderTemplate(template, params, inputs) {
  if (typeof template !== "string") return template;
  const match = /^\{\{(params|inputs)\.([A-Za-z0-9_]+)\}\}$/.exec(template);
  if (!match) return template;
  const source = match[1] === "params" ? params : inputs;
  return source && match[2] in source ? source[match[2]] : "";
}

function callPythonWorker(schemaId, body = {}) {
  const schema = JSON.parse(fs.readFileSync(path.join(ROOT, "schemas", "services", `${schemaId}.json`), "utf8"));
  const kind = workerSpec.jobs[schemaId];
  if (kind === "runs" && body.params?.delivery_receipt) receiptCalls++;
  assert.ok(kind, `Missing worker job mapping for ${schemaId}`);
  const fields = {};
  for (const [k, v] of Object.entries(schema.transport.inputs || {})) {
    fields[k] = renderTemplate(v, body.params || {}, body.inputs || {});
  }
  // Simulate a host that includes its dispatch name in the job.
  if (kind === "runs") fields.kind = kind;
  runCounter += 1;
  const outDir = path.join(TMP, `out-${runCounter}`);
  fs.mkdirSync(outDir, { recursive: true });
  const payload = {
    kind,
    fields: { job_id: `srec-${runCounter}`, out_dir: outDir, ...fields },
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
import meshy_auth, meshy_mcp, meshy_store, meshy_worker

cfg = json.loads(sys.stdin.read())
state_file = Path(cfg["server_state"])
srv = json.loads(state_file.read_text("utf-8")) if state_file.is_file() else {"made": 0, "calls": [], "requests": {}, "types": {}}
session = {}
def fake_jwt(sub):
    enc = lambda o: base64.urlsafe_b64encode(json.dumps(o).encode()).rstrip(b"=").decode()
    return f"{enc({'alg':'RS256'})}.{enc({'sub':sub})}.sig"
def glb(tag):
    body = b"JSON" + tag.ljust(16, b"\\0")
    return struct.pack("<4sII", b"glTF", 2, 12 + len(body)) + body
class Stopped(Exception): pass
class Job(dict):
    def __init__(self, f): super().__init__(f); self.stopped = False; self.ticks = []
    def progress(self, frac=None, stage=None): self.ticks.append([frac, stage])
    def raise_if_cancelled(self):
        if self.stopped: raise Stopped("Cancelled")
class Resp(io.BytesIO):
    status = 200
    def __enter__(self): return self
    def __exit__(self, *a): return False
class MockClient:
    def __init__(self, job): self.job = job; self.resource = cfg["site"]; self.created = False
    def call(self, name, arguments):
        srv["calls"].append([name, dict(arguments)])
        if cfg["force_create_outcome"] == "RESULT_UNKNOWN" and name in meshy_mcp.CREATE_TOOLS:
            return {"task_id": "", "status": "RESULT_UNKNOWN"}
        if name in meshy_mcp.CREATE_TOOLS:
            self.created = True
        if cfg["stop_on_tool"] and name == cfg["stop_on_tool"] and (name != "get_task" or self.created):
            self.job.stopped = True
        if name == "create_upload":
            return {"upload_id": f"up-{len(srv['calls'])}", "purpose": "image", "upload_url": "https://uploads.example/x",
                    "upload_method": "PUT", "upload_headers": {}}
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
            tid = arguments["task_id"]
            if cfg["force_create_outcome"] == "unknown-preview-status":
                meshy_worker.UNKNOWN_PATIENCE = -1
                return {"task_id": tid, "status": "RESULT_UNKNOWN"}
            ttype = srv["types"].get(tid, "rigging" if tid.startswith("rig_model-") else "text-to-3d-preview")
            return {
                "task_id": tid, "status": "SUCCEEDED", "progress": 100, "formats": ["glb"],
                "image_urls": (["https://assets.meshy.ai/one.png", "https://assets.meshy.ai/two.png"]
                               if cfg["account"] == "acct-pictures" else ["https://assets.meshy.ai/e2e.png"]),
                "task_type": ttype,
                "texturable": ttype == "text-to-3d-preview",
            }
        if name == "download_model":
            return {"url": f"https://assets.meshy.ai/tasks/{arguments['task_id']}/model.glb"}
        req = arguments.get("request_id", f"r-{len(srv['calls'])}")
        if req not in srv["requests"]:
            srv["made"] += 1
            tid = f"{name}-{srv['made']}"
            srv["requests"][req] = {"task_id": tid, "status": "CREATED"}
            srv["types"][tid] = "rigging" if name == "rig_model" else ("text-to-3d-preview" if name == "text_to_3d_preview" else name)
        return srv["requests"][req]
def opener(req, timeout=None):
    if req.get_method() == "PUT": return Resp(b"")
    if "/model.glb" in req.full_url: return Resp(glb(req.full_url.encode()[-16:]))
    marker = 2 if req.full_url.endswith("/two.png") else 1
    return Resp(b"\\x89PNG\\r\\n\\x1a\\n" + b"\\0" * 16 + bytes([marker]))
job = Job(cfg["fields"])
client = MockClient(job)
with mock.patch.object(meshy_store, "state_dir", return_value=Path(cfg["state_dir"])), \\
     mock.patch.object(meshy_store, "load", lambda: dict(session)), \\
     mock.patch.object(meshy_store, "save", lambda s: (session.clear(), session.update(s))):
    meshy_auth._save({"resource": cfg["site"], "issuer": "https://api.meshy.ai", "token_endpoint": "https://api.meshy.ai/oauth/token"},
                     meshy_auth.CLIENT,
                     {"access_token": fake_jwt(cfg["account"]), "refresh_token": "rt-1", "expires_in": 900, "user_id": cfg["account"]})
    try:
        res = getattr(meshy_worker.Jobs(job, client, sleep=lambda s: None, opener=opener), cfg["kind"])()
        out = {"ok": True, "result": res}
    except Exception as exc:
        out = {"ok": False, "error": str(exc), "error_type": type(exc).__name__}
    state_file.write_text(json.dumps(srv), encoding="utf-8")
    print(json.dumps(out))
`;
  const raw = execFileSync("python3", ["-c", py], { input: JSON.stringify(payload), encoding: "utf8" });
  const parsed = JSON.parse(raw.trim());
  if (!parsed.ok) throw new Error(parsed.error);
  if (kind === "recover" && recoveryFault === "reject") throw new Error("Bridge rejected the result");
  const mapped = {};
  for (const [outKey, workerKey] of Object.entries(schema.transport.outputs || {})) {
    if (kind === "runs" || kind === "recover") {
      const value = parsed.result[workerKey];
      if (value == null || value === "" || (Array.isArray(value) && !value.length)) {
        throw new Error(`no value for output ${outKey} (path ${workerKey})`);
      }
    }
    if (workerKey in parsed.result) mapped[outKey] = parsed.result[workerKey];
  }
  if (kind === "recover" && recoveryFault === "empty") return {};
  if (kind === "recover" && recoveryFault === "text") return { text: "Recovered" };
  if (kind === "recover" && recoveryFault === "wrongType") return { ...mapped, asset: "wrong.png" };
  if (kind === "recover" && recoveryFault === "array") return { ...mapped, asset: [mapped.asset] };
  if (kind === "recover" && activeAccount === "acct-pictures" && recoveryFault) {
    const { count, paths } = JSON.parse(mapped.assets ?? '{"paths":[]}');
    if (recoveryFault === "missing") return { ...mapped, assets: undefined };
    if (recoveryFault === "truncated") paths.pop();
    if (recoveryFault === "reversed") paths.reverse();
    if (recoveryFault === "duplicate") paths[1] = paths[0];
    if (recoveryFault === "wrongExtension") paths[1] += ".glb";
    if (recoveryFault === "shortCount") return { ...mapped, assets: JSON.stringify({ count: 1, paths: [paths[0]] }) };
    return { ...mapped, assets: JSON.stringify({ count, paths }) };
  }
  return mapped;
}

const CREATE_TOOLS = new Set([
  "text_to_3d_preview", "text_to_3d_refine", "image_to_3d", "multi_image_to_3d",
  "remesh_model", "texture_model", "rig_model", "animate_model", "text_to_motion",
  "text_to_image", "image_to_image",
]);

function getCreates() {
  if (!fs.existsSync(SERVER_STATE)) return 0;
  const s = JSON.parse(fs.readFileSync(SERVER_STATE, "utf8"));
  return s.calls.filter(([n]) => CREATE_TOOLS.has(n)).length;
}

let activeMount = null;
const nodeStore = new Map();
const realms = new Map();

function createMount(Component) {
  const states = [];
  const effects = new Map();
  return {
    states,
    effects,
    cursor: 0,
    effectCursor: 0,
    render(props) {
      this.cursor = 0;
      this.effectCursor = 0;
      activeMount = this;
      try {
        return Component(props);
      } finally {
        activeMount = null;
      }
    },
    unmount() {
      for (const entry of this.effects.values()) {
        if (typeof entry.cleanup === "function") entry.cleanup();
      }
      this.effects.clear();
      this.states.length = 0;
    },
  };
}

globalThis.__OPT_A_REACT__ = {
  createElement(type, props, ...children) {
    const flat = children.flat(Infinity).filter((c) => c !== false && c !== null && c !== undefined);
    if (typeof type === "function") return type({ ...(props || {}), children: flat });
    return { type, props: props || {}, children: flat };
  },
  useState(initial) {
    const m = activeMount;
    const idx = m.cursor++;
    if (!(idx in m.states)) m.states[idx] = typeof initial === "function" ? initial() : initial;
    return [m.states[idx], (next) => {
      m.states[idx] = typeof next === "function" ? next(m.states[idx]) : next;
    }];
  },
  useEffect(fn, deps) {
    const m = activeMount;
    const idx = m.effectCursor++;
    const prev = m.effects.get(idx);
    const changed = !prev || !Array.isArray(deps) || !Array.isArray(prev.deps)
      || deps.length !== prev.deps.length || deps.some((d, i) => !Object.is(d, prev.deps[i]));
    if (changed) {
      if (prev && typeof prev.cleanup === "function") prev.cleanup();
      const cleanup = fn();
      m.effects.set(idx, { deps: Array.isArray(deps) ? [...deps] : null, cleanup });
    }
  },
};

const mockHosts = new Map();
globalThis.__OPT_A_MERLIN__ = (realmId) => {
  const mock = mockHosts.get(realmId);
  const loadController = new AbortController();
  const registeredKinds = new Map();
  realms.set(realmId, { registeredKinds, loadController });
  return {
    registerNodeKind(def) { registeredKinds.set(def.kind, def); },
    baseNode(kind, label, position, pins, params) { return { id: `node-${Math.random()}`, kind, label, position, pins, params }; },
    pin(name, type, dir, opts = {}) { return { name, type, dir, ...opts }; },
    useCanvasStore: mock?.store,
    runWorkerJob: mock?.worker ?? (async (schema, body) => callPythonWorker(schema, body)),
    loadSignal: loadController.signal,
    ParamRow({ label, paramKey, children }) { return { type: "ParamRow", props: { label, paramKey }, children }; },
    CustomSelect(props) { return { type: "CustomSelect", props, children: [] }; },
    CheckboxParamInput(props) { return { type: "CheckboxParamInput", props, children: [] }; },
    NumericParamInput(props) { return { type: "NumericParamInput", props, children: [] }; },
    inputStyle: {},
    useParamHelpers(_canvasId, nodeId) {
      return {
        readOnly: false,
        setParam(k, v) {
          const n = nodeStore.get(nodeId);
          if (n) n.params = { ...n.params, [k]: v };
        },
      };
    },
  };
};

globalThis.window = { addEventListener() {}, removeEventListener() {} };
globalThis.document = { createElement() { return { setAttribute() {}, style: {}, remove() {}, textContent: "" }; }, body: { append() {} } };

registerHooks({
  resolve(specifier, ctx, next) {
    if (specifier === "react") return { shortCircuit: true, url: "stub:///opt-a-react" };
    if (specifier === "@merlin/plugin-api") {
      const m = /\?realm=([A-Za-z0-9_-]+)/.exec(ctx.parentURL || "");
      const realm = m ? m[1] : "ui";
      return { shortCircuit: true, url: `stub:///opt-a-merlin?realm=${realm}` };
    }
    return next(specifier, ctx);
  },
  load(url, ctx, next) {
    if (url === "stub:///opt-a-react") {
      return {
        shortCircuit: true,
        format: "module",
        source: `
          export const createElement = (...a) => globalThis.__OPT_A_REACT__.createElement(...a);
          export const useState = (i) => globalThis.__OPT_A_REACT__.useState(i);
          export const useEffect = (f, d) => globalThis.__OPT_A_REACT__.useEffect(f, d);
        `,
      };
    }
    if (url.startsWith("stub:///opt-a-merlin")) {
      const realm = new URL(url).searchParams.get("realm") || "ui";
      return {
        shortCircuit: true,
        format: "module",
        source: `
          const api = globalThis.__OPT_A_MERLIN__(${JSON.stringify(realm)});
          export const registerNodeKind = api.registerNodeKind;
          export const baseNode = api.baseNode;
          export const pin = api.pin;
          export const runWorkerJob = api.runWorkerJob;
          export const loadSignal = api.loadSignal;
          export const useCanvasStore = api.useCanvasStore;
          export const ParamRow = api.ParamRow;
          export const CustomSelect = api.CustomSelect;
          export const CheckboxParamInput = api.CheckboxParamInput;
          export const NumericParamInput = api.NumericParamInput;
          export const inputStyle = api.inputStyle;
          export const useParamHelpers = api.useParamHelpers;
        `,
      };
    }
    return next(url, ctx);
  },
});

function findAll(tree, pred, acc = []) {
  if (!tree || typeof tree !== "object") return acc;
  if (pred(tree)) acc.push(tree);
  if (Array.isArray(tree.children)) {
    for (const c of tree.children) findAll(c, pred, acc);
  }
  return acc;
}
function findRowControl(tree, paramKey) {
  const row = findAll(tree, (n) => n.type === "ParamRow" && n.props?.paramKey === paramKey)[0];
  return row ? row.children[0] : null;
}

const distUrl = `file://${path.join(ROOT, "dist", "index.js")}`;
await import(`${distUrl}?realm=ui`);
await import(`${distUrl}?realm=runner`);

const uiKinds = realms.get("ui").registeredKinds;
const runnerKinds = realms.get("runner").registeredKinds;

// Model the store separately from an Inspector mount. A Run can replace the Inspector
// while the same card is live. Closing the tab, deleting the node or unloading the
// plugin ends that lifetime, even if the host reuses both IDs.
async function exerciseCanvasRecovery() {
  let state;
  const listeners = new Set();
  const store = {
    getState: () => state,
    subscribe(fn) { listeners.add(fn); return () => listeners.delete(fn); },
  };
  const publish = (canvasId, nodes) => {
    const previous = state;
    state = { activeCanvasId: canvasId, canvases: canvasId ? { [canvasId]: { nodes } } : {} };
    for (const fn of listeners) fn(state, previous);
  };
  let attached, loseModel = false, loseAck = false;
  const dispatch = [];
  // For a marked card the host consumes pending results in order, even if the first
  // result belongs to a different service. No match/exhaustion never falls through.
  async function worker(schema, body, opts = {}) {
    const event = { schema, canvas: opts.canvasId, node: opts.nodeId };
    dispatch.push(event);
    if (attached?.node === opts.nodeId && opts.nodeId) {
      event.attach = true;
      const result = attached.queue.shift();
      if (!result) throw new Error("GenerationRecoveryUnavailableError");
      return result;
    }
    if (loseAck === "request" && body.params?.delivery_receipt) throw new Error("Receipt lost");
    const result = callPythonWorker(schema, body);
    if (loseAck === "reply" && body.params?.delivery_receipt) throw new Error("Receipt reply lost");
    if (schema === "meshy-canvas-text" && loseModel) {
      event.lost = result;
      throw new Error("Canvas lost the worker reply");
    }
    return result;
  }
  let session = 0;
  const load = async () => {
    const name = "canvas" + ++session;
    mockHosts.set(name, { store, worker });
    await import(distUrl + "?realm=" + name);
    return realms.get(name).registeredKinds;
  };
  let kinds = await load();
  const card = (name, id) => {
    const node = kinds.get("meshyCanvas." + name).factory();
    node.id = id;
    if (name === "text") Object.assign(node.params, { prompt: id, should_texture: false });
    return node;
  };
  const text = card("text", "replay");
  const recover = card("recover", "retrieve");
  const copy = card("recover", "copy");
  const canvasId = "top";
  const props = (node) => ({ node, canvasId, inputs: {}, forceRerun: true });
  const run = (node) => kinds.get(node.kind).adapter.run(props(node));
  const mount = (node) => {
    const view = createMount(kinds.get(node.kind).editor);
    const field = (key) => findRowControl(view.render(props(node)), key);
    return { field, close: () => view.unmount() };
  };
  const refresh = async (view) => {
    await view.field("refresh").props.onClick();
    return view.field("recovery_record_id").props;
  };
  const signedIn = activeAccount;
  const site = activeSite;
  activeAccount = "acct-replay";
  const nodes = [text, recover, copy];
  publish(canvasId, nodes);
  let before = getCreates();
  for (const name of ["top", "graph"]) {
    const node = card("text", name);
    nodes.push(node);
    publish(canvasId, nodes);
    const editor = mount(node);
    const arming = editor.field("start_new").props.onChange(true);
    node.params = { ...node.params, _pendingExecutions: [{ executionId: "old" }] };
    publish(canvasId, nodes);
    await arming;
    assert.equal(editor.field("start_new").props.checked, true, "host metadata disarmed the card");
    editor.close();
    const again = mount(node);
    assert.equal(again.field("start_new").props.checked, true);
    if (name === "top") activeAccount = "acct-b";
    else activeSite = "https://other.invalid/mcp";
    await assert.rejects(run(node), /not valid|account|site/);
    activeSite = site;
    activeAccount = "acct-replay";
    assert.equal(again.field("start_new").props.checked, false);
    again.close();
  }
  assert.equal(getCreates(), before);
  const editor = mount(text);
  const pending = editor.field("start_new").props.onChange(true);
  await assert.rejects(run(text), /still being prepared/);
  await pending;
  assert.equal(editor.field("start_new").props.checked, false);
  await editor.field("start_new").props.onChange(true);
  editor.close();
  publish(null, []);
  publish(canvasId, nodes);
  const reopened = mount(text);
  assert.equal(reopened.field("start_new").props.checked, false);
  reopened.close();
  let view = mount(recover);
  assert.equal((await refresh(view)).options.length, 1);
  assert.equal(getCreates(), before);
  stopOnTool = "get_task";
  await assert.rejects(run(text), /Cancelled/);
  stopOnTool = "";
  assert.equal(getCreates(), ++before);
  const choices = await refresh(view);
  choices.onChange(choices.options[1].value);
  view.close();
  view = mount(recover);
  assert.equal(view.field("recovery_record_id").props.value, choices.options[1].value);
  await assert.rejects(run(copy), /select an unfinished/);
  await assert.rejects(kinds.get(recover.kind).adapter.run({ ...props(recover), canvasId: "other" }), /select an unfinished/);
  view.close();
  assert.ok((await run(recover)).outputValues.text);
  await assert.rejects(run(recover), /select an unfinished/);
  assert.equal(getCreates(), before);
  view = mount(recover);
  await view.field("recent_results").props.onClick();
  const recent = view.field("recovery_record_id").props;
  recent.onChange(recent.options[1].value);
  view.close();
  publish(canvasId, [text]);
  publish(canvasId, nodes);
  await assert.rejects(run(recover), /select an unfinished/);
  const helpers = dispatch.filter(d => d.schema === "meshy-canvas-runs");
  assert.ok(helpers.length && helpers.every(d => !d.node), "helpers registered as generations");
  assert.ok(dispatch.filter(d => d.schema !== "meshy-canvas-runs").every(d => d.node && d.canvas === canvasId));

  // Lost output, cold plugin with the same disk state, old helper ahead of the paid
  // result, and then a user retry. Only the original job should have made a task.
  loseModel = true;
  await assert.rejects(run(text), /lost the worker reply/);
  loseModel = false;
  const saved = dispatch.at(-1).lost;
  assert.equal(getCreates(), ++before);
  kinds = await load();
  text.params._pendingExecutions = [{ executionId: "helper" }, { executionId: "model" }];
  attached = { node: text.id, queue: [{ payload: "{}" }, saved] };
  await assert.rejects(run(text), /no model|Recover Task/);
  assert.equal(attached.queue.length, 1);
  attached.queue.length = 0; // host drops the unclaimed result
  await assert.rejects(run(text), /GenerationRecoveryUnavailable/);
  assert.equal(getCreates(), before);
  attached = undefined;
  delete text.params._pendingExecutions;
  loseAck = "request";
  await assert.rejects(run(text), /Receipt lost|confirm.*delivery/);
  loseAck = false;
  assert.equal(getCreates(), before);
  assert.ok((await run(text)).outputFilePaths["output.glb"]);
  assert.equal(getCreates(), before);
  assert.ok((await run(text)).outputFilePaths["output.glb"]);
  assert.equal(getCreates(), ++before, "a delivered card can run again");

  // Canvas can fail to import an acknowledged file, or the acknowledgement's
  // response can be lost. In either case retrieve it through Recent results.
  async function redownloadLatest() {
    const recentView = mount(recover);
    await recentView.field("recent_results").props.onClick();
    const options = recentView.field("recovery_record_id").props;
    options.onChange(options.options[1].value);
    recentView.close();
    const out = await run(recover);
    assert.ok(fs.existsSync(out.outputFilePaths["output.glb"]));
    assert.equal(getCreates(), before);
  }
  await redownloadLatest();
  loseAck = "reply";
  await assert.rejects(run(text), /recent results/);
  loseAck = false;
  assert.equal(getCreates(), ++before);
  await redownloadLatest();
  loseModel = true;
  await assert.rejects(run(text), /lost the worker reply/);
  loseModel = false;
  attached = { node: text.id, queue: [dispatch.at(-1).lost] };
  assert.equal(getCreates(), ++before);
  assert.ok((await run(text)).outputFilePaths["output.glb"]);
  assert.equal(getCreates(), before);
  attached = undefined;
  assert.ok(dispatch.filter(d => d.schema === "meshy-canvas-runs").every(d => !d.node));
  activeAccount = signedIn;
  console.log("Canvas recovery: helper isolation, remount, owner, FIFO, cold retry and receipt checks passed");
}

async function exercisePreviewRecheck() {
  activeAccount = "acct-preview";
  const text = uiKinds.get("meshyCanvas.text");
  const source = text.factory();
  source.id = "source";
  source.params = { ...source.params, prompt: "a glazed vase", should_texture: true };
  const before = getCreates();
  forceCreateOutcome = "unknown-preview-status";
  await assert.rejects(text.adapter.run({ node: source, canvasId: "preview", inputs: {} }), /cannot say/);
  forceCreateOutcome = "";
  assert.equal(getCreates(), before + 1);

  const def = uiKinds.get("meshyCanvas.recover");
  const node = def.factory();
  node.id = "preview-recovery";
  nodeStore.set(node.id, node);
  const props = { node, canvasId: "preview", inputs: {} };
  const view = createMount(def.editor);
  const field = key => findRowControl(view.render(props), key)?.props;
  await field("refresh").onClick();
  const id = field("recovery_record_id").options[1].value;
  field("recovery_record_id").onChange(id);
  assert.equal(field("allow_next_paid_step"), undefined);
  const sent = receiptCalls;
  const preview = await def.adapter.run(props);
  assert.ok(fs.existsSync(preview.outputFilePaths["output.glb"]));
  assert.equal(receiptCalls, sent + 1);
  assert.equal(getCreates(), before + 1);
  await field("refresh").onClick();
  assert.ok(field("recovery_record_id").options.some(o => o.value === id), "Preview lost its texture option");
  field("recovery_record_id").onChange(id);
  assert.equal(field("allow_next_paid_step").checked, false);
  field("allow_next_paid_step").onChange(true);
  const textured = await def.adapter.run(props);
  assert.ok(fs.existsSync(textured.outputFilePaths["output.glb"]));
  assert.equal(receiptCalls, sent + 2);
  assert.equal(getCreates(), before + 2);
  await field("refresh").onClick();
  assert.equal(field("recovery_record_id").options.length, 1);
  view.unmount();
  activeAccount = "acct-a";
}

async function exerciseImageVersions() {
  const def = uiKinds.get("meshyCanvas.recover");
  const node = def.factory();
  node.id = "saved-recover";
  // A saved recovery card still has a single image pin and no new parameters.
  node.params = { _pendingExecutions: [] };
  nodeStore.set(node.id, node);
  const props = { node, canvasId: "pictures", inputs: {} };
  const view = createMount(def.editor);
  const field = (key) => findRowControl(view.render(props), key).props;
  const run = async () => {
    const select = field("recovery_record_id");
    select.onChange(select.options[1].value);
    return def.adapter.run(props);
  };
  const check = (result) => {
    const versions = [result, ...(result.additionalArtifacts ?? [])];
    assert.equal(versions.length, 2, "Both pictures must have their own history version");
    for (const [i, version] of versions.entries()) {
      const filename = version.outputFilePaths["image.png"];
      assert.equal(version.outputValues.image, filename);
      assert.match(version.outputValues.text, /Recovered|Retrieved/);
      assert.equal(path.basename(filename), "meshy-image-" + (i + 1) + ".png");
      assert.equal(fs.readFileSync(filename).at(-1), i + 1);
      if (i) assert.equal(version.additionalArtifacts, undefined);
    }
  };
  activeAccount = "acct-pictures";
  stopOnTool = "get_task";
  assert.throws(() => callPythonWorker("meshy-canvas-imagegen", { params: { prompt: "two birds" } }), /Cancelled/);
  stopOnTool = "";
  const before = getCreates();
  await field("refresh").onClick();
  for (const recent of [false, true]) {
    if (recent) await field("recent_results").onClick();
    const id = field("recovery_record_id").options[1].value;
    assert.equal(id.startsWith("recent:"), recent);
    for (recoveryFault of ["missing", "truncated", "shortCount", "reversed", "duplicate", "wrongExtension"]) {
      const sent = receiptCalls;
      await assert.rejects(run, /invalid recovered output/);
      assert.equal(receiptCalls, sent);
      await field("refresh").onClick();
      assert.equal(field("recovery_record_id").options[1].value, id);
    }
    recoveryFault = "";
    const sent = receiptCalls;
    check(await run());
    assert.equal(receiptCalls, sent + 1);
    assert.equal(getCreates(), before);
  }
  assert.deepEqual(node.params, { _pendingExecutions: [] });
  view.unmount();
  activeAccount = "acct-a";
  console.log("All image versions available for unfinished and recent results, no partial acknowledgment");
}

const counters = {
  normal_new_creates: 0,
  explicit_start_new_creates: 0,
  explicit_approved_next_step_creates: 0,
  recovery_creates: 0,
  failed_selection_creates: 0,
};

try {
  // 1) Verify all 5 custom generation cards have NO in-card recovery picker, NO Refresh button, and NO next-step approval.
  const customKinds = [
    "meshyCanvas.text",
    "meshyCanvas.multiview",
    "meshyCanvas.remesh",
    "meshyCanvas.retexture",
    "meshyCanvas.animate",
  ];
  for (const kind of customKinds) {
    const def = uiKinds.get(kind);
    const node = def.factory();
    node.id = `inspect-${kind}`;
    nodeStore.set(node.id, node);
    const mount = createMount(def.editor);
    const tree = mount.render({ node, canvasId: "c-inspect" });
    assert.equal(findRowControl(tree, "recovery_record_id"), null, `${kind} must NOT render recovery_record_id dropdown`);
    assert.equal(findRowControl(tree, "recovery_refresh"), null, `${kind} must NOT render recovery_refresh button`);
    assert.equal(findRowControl(tree, "allow_next_paid_step"), null, `${kind} must NOT render allow_next_paid_step checkbox`);
    assert.ok(findRowControl(tree, "start_new"), `${kind} must retain one-shot Start new once checkbox`);
    const texts = findAll(tree, (n) => n.type === "p").map((n) => (n.children || []).join("")).join(" ");
    assert.ok(texts.includes("Meshy Recover Task"), `${kind} must guide users to Meshy Recover Task`);
    mount.unmount();
  }

  // Verify schemas: 5 custom service schemas do NOT map recovery_id or next-step fields; built-in 3 keep recovery_id & confirm_new.
  for (const s of ["text", "multiview", "remesh", "retexture", "animate"]) {
    const schema = JSON.parse(fs.readFileSync(path.join(ROOT, "schemas", "services", `meshy-canvas-${s}.json`), "utf8"));
    const ins = schema.transport.inputs || {};
    assert.equal("recovery_id" in ins, false, `meshy-canvas-${s}.json must not map recovery_id`);
    assert.equal("allow_next_paid_step" in ins, false, `meshy-canvas-${s}.json must not map allow_next_paid_step`);
    assert.equal("next_step_record_id" in ins, false, `meshy-canvas-${s}.json must not map next_step_record_id`);
    assert.equal("next_step_token" in ins, false, `meshy-canvas-${s}.json must not map next_step_token`);
    assert.ok("start_new_token" in ins, `meshy-canvas-${s}.json must keep start_new_token`);
  }
  for (const s of ["imagegen", "image", "rig"]) {
    const schema = JSON.parse(fs.readFileSync(path.join(ROOT, "schemas", "services", `meshy-canvas-${s}.json`), "utf8"));
    const ins = schema.transport.inputs || {};
    assert.ok("recovery_id" in ins, `meshy-canvas-${s}.json must keep recovery_id compatibility`);
    assert.ok("confirm_new" in ins, `meshy-canvas-${s}.json must keep confirm_new`);
  }

  // 2) Seed authentic base mesh + rigged mesh (completed) so remesh, retexture, rig, animate can run cleanly.
  const textDef = uiKinds.get("meshyCanvas.text");
  const mvDef = uiKinds.get("meshyCanvas.multiview");
  const remeshDef = uiKinds.get("meshyCanvas.remesh");
  const retextureDef = uiKinds.get("meshyCanvas.retexture");
  const animateDef = uiKinds.get("meshyCanvas.animate");
  const recoverDef = uiKinds.get("meshyCanvas.recover");
  const runnerRecoverDef = runnerKinds.get("meshyCanvas.recover");

  // Before any task exists, Refresh must show the empty state even with strict output mapping.
  const empty = createMount(recoverDef.editor);
  const props = { node: recoverDef.factory(), canvasId: "empty" };
  await findRowControl(empty.render(props), "refresh").props.onClick();
  const emptyTree = empty.render(props);
  const messages = findAll(emptyTree, (n) => n.type === "p").map((p) => p.children.join(" "));
  assert.ok(messages.some((msg) => msg.startsWith("No unfinished tasks")), messages.join(" "));
  assert.deepEqual(findRowControl(emptyTree, "recovery_record_id").props.options.map((o) => o.value), [""]);
  await assert.rejects(() => recoverDef.adapter.run(props), /select an unfinished/);
  assert.deepEqual(JSON.parse(fs.readFileSync(SERVER_STATE, "utf8")).calls, []);
  empty.unmount();

  let before = getCreates();
  const baseTextNode = { id: "base-mesh-node", params: { ...textDef.factory().params, prompt: "base warrior", should_texture: false } };
  const baseMeshOut = await textDef.adapter.run({ node: baseTextNode, inputs: {}, canvasId: "c-base" });
  counters.normal_new_creates += getCreates() - before;
  const baseGlb = baseMeshOut.outputFilePaths["output.glb"];
  assert.ok(fs.existsSync(baseGlb));

  before = getCreates();
  const baseRigOut = callPythonWorker("meshy-canvas-rig", { inputs: { mesh: baseGlb }, params: { skeleton_template: "mixamo", animation: "rig" } });
  counters.normal_new_creates += getCreates() - before;
  const rigGlb = baseRigOut.mesh;
  assert.ok(fs.existsSync(rigGlb));

  // 3) Seed ONE interrupted unfinished record for EACH of all 8 card types!
  stopOnTool = "get_task";

  // 3.1 text (2-step textured)
  before = getCreates();
  await assert.rejects(() => textDef.adapter.run({
    node: { id: "seed-text", params: { ...textDef.factory().params, prompt: "all8-text-dragon", should_texture: true } },
    inputs: {}, canvasId: "c-all8",
  }));
  counters.normal_new_creates += getCreates() - before;

  // 3.2 multiview
  before = getCreates();
  await assert.rejects(() => mvDef.adapter.run({
    node: { id: "seed-mv", params: { ...mvDef.factory().params, should_texture: false } },
    inputs: { front: IMG1, view2: IMG2 }, canvasId: "c-all8",
  }));
  counters.normal_new_creates += getCreates() - before;

  // 3.3 remesh
  before = getCreates();
  await assert.rejects(() => remeshDef.adapter.run({
    node: { id: "seed-remesh", params: { topology: "quad", target_polycount: 15000 } },
    inputs: { mesh: baseGlb }, canvasId: "c-all8",
  }));
  counters.normal_new_creates += getCreates() - before;

  // 3.4 retexture
  before = getCreates();
  await assert.rejects(() => retextureDef.adapter.run({
    node: { id: "seed-retexture", params: { texture_prompt: "gold armor", ai_model: "meshy-7", enable_pbr: true, texture_resolution: "2k" } },
    inputs: { mesh: baseGlb }, canvasId: "c-all8",
  }));
  counters.normal_new_creates += getCreates() - before;

  // 3.5 animate (2-step motion)
  before = getCreates();
  await assert.rejects(() => animateDef.adapter.run({
    node: { id: "seed-animate", params: { source: "motion", motion_prompt: "hero wave", duration: 4, mode: "swift" } },
    inputs: { mesh: rigGlb }, canvasId: "c-all8",
  }));
  counters.normal_new_creates += getCreates() - before;

  // 3.6 imagegen (built-in)
  before = getCreates();
  await assert.rejects(async () => callPythonWorker("meshy-canvas-imagegen", { params: { prompt: "all8-img", aspect_ratio: "1:1" } }));
  counters.normal_new_creates += getCreates() - before;

  // 3.7 image (built-in)
  before = getCreates();
  await assert.rejects(async () => callPythonWorker("meshy-canvas-image", { inputs: { image: IMG1 }, params: { should_texture: false, ai_model: "latest" } }));
  counters.normal_new_creates += getCreates() - before;

  // 3.8 rig (built-in)
  before = getCreates();
  await assert.rejects(async () => callPythonWorker("meshy-canvas-rig", { inputs: { mesh: baseGlb }, params: { skeleton_template: "ue5_mannequin", animation: "walking" } }));
  counters.normal_new_creates += getCreates() - before;

  stopOnTool = "";

  // 4) Recover ALL 8 card types end-to-end through standalone Meshy Recover Task (0 creates for recovery; explicit approval for Step 2)!
  const recNode = recoverDef.factory();
  recNode.id = "standalone-recover-1";
  nodeStore.set(recNode.id, recNode);
  let recMount = createMount(recoverDef.editor);
  let rTree = recMount.render({ node: recNode, canvasId: "c-recover" });
  await findRowControl(rTree, "refresh").props.onClick();
  rTree = recMount.render({ node: recNode, canvasId: "c-recover" });
  const listedOpts = findRowControl(rTree, "recovery_record_id").props.options.filter((o) => o.value);
  assert.equal(listedOpts.length, 8, `Expected all 8 unfinished tasks listed, got ${listedOpts.length}`);

  // The worker finished downloading but the bridge rejected or corrupted its reply.
  const preview = listedOpts.find((o) => o.label.startsWith("Text to 3D"));
  const selectPreview = () => findRowControl(recMount.render({ node: recNode, canvasId: "c-recover" }),
    "recovery_record_id").props.onChange(preview.value);
  const fetchPreview = () => recoverDef.adapter.run({ node: recNode, inputs: {}, canvasId: "c-recover" });
  before = getCreates();
  for (recoveryFault of ["reject", "empty", "text", "array", "wrongType"]) {
    selectPreview();
    await assert.rejects(fetchPreview, /Bridge rejected|invalid recovered output/);
    await findRowControl(rTree, "refresh").props.onClick();
    rTree = recMount.render({ node: recNode, canvasId: "c-recover" });
    assert.ok(findRowControl(rTree, "recovery_record_id").props.options.some(o => o.value === preview.value),
      "A rejected download must still be selectable after Refresh");
    assert.equal(getCreates(), before);
  }
  recoveryFault = "";
  const recoveredKinds = [];
  for (const opt of listedOpts) {
    rTree = recMount.render({ node: recNode, canvasId: "c-recover" });
    findRowControl(rTree, "recovery_record_id").props.onChange(opt.value);
    if (opt.label.startsWith("Animate")) {
      // First recover Animate motion WITHOUT approving Step 2 -> must stop at Step 1 with 0 creates!
      before = getCreates();
      await assert.rejects(() => recoverDef.adapter.run({ node: recNode, inputs: {}, canvasId: "c-recover" }), /Approve next paid step/);
      counters.recovery_creates += getCreates() - before;
      // Now explicitly approve Step 2 in standalone Recover card -> 1 explicitly approved next-step create & delivers GLB!
      rTree = recMount.render({ node: recNode, canvasId: "c-recover" });
      findRowControl(rTree, "allow_next_paid_step").props.onChange(true);
      before = getCreates();
      recoveryFault = "reject";
      await assert.rejects(() => recoverDef.adapter.run({ node: recNode, inputs: {}, canvasId: "c-recover" }),
        /Bridge rejected/);
      counters.explicit_approved_next_step_creates += getCreates() - before;
      recoveryFault = "";
      before = getCreates();
      const animOut = await recoverDef.adapter.run({ node: recNode, inputs: {}, canvasId: "c-recover" });
      assert.equal(getCreates(), before, "Retry must reuse the approved animation task");
      assert.ok(fs.existsSync(animOut.outputFilePaths["output.glb"]), "Animate recovered GLB must exist");
      recoveredKinds.push("animate");
    } else if (opt.label.startsWith("Text to 3D")) {
      // Recover 2-step Text to 3D WITHOUT Step 2 approval -> delivers Step 1 preview GLB with 0 creates!
      before = getCreates();
      const textOut = await recoverDef.adapter.run({ node: recNode, inputs: {}, canvasId: "c-recover" });
      counters.recovery_creates += getCreates() - before;
      assert.ok(fs.existsSync(textOut.outputFilePaths["output.glb"]), "Text recovered preview GLB must exist");
      assert.ok(textOut.outputValues.text);
      // Even if the consumer drops the adapter result, the still-mounted menu can fetch it again.
      assert.ok(!JSON.parse(callPythonWorker("meshy-canvas-runs").payload).runs.some(r => r.id === opt.value));
      selectPreview();
      const retry = await fetchPreview();
      assert.equal(retry.outputValues.text, textOut.outputValues.text);
      assert.ok(fs.existsSync(retry.outputFilePaths["output.glb"]));
      assert.equal(getCreates(), before);
      recoveredKinds.push("text");
    } else if (opt.label.startsWith("Image ·") || opt.label.includes("all8-img")) {
      before = getCreates();
      const imgOut = await recoverDef.adapter.run({ node: recNode, inputs: {}, canvasId: "c-recover" });
      counters.recovery_creates += getCreates() - before;
      const imgFile = Object.values(imgOut.outputFilePaths || {})[0];
      assert.ok(imgFile && fs.existsSync(imgFile), "Imagegen recovered PNG must exist");
      assert.equal(imgOut.additionalArtifacts, undefined);
      recoveredKinds.push("imagegen");
    } else {
      before = getCreates();
      const meshOut = await recoverDef.adapter.run({ node: recNode, inputs: {}, canvasId: "c-recover" });
      counters.recovery_creates += getCreates() - before;
      assert.ok(fs.existsSync(meshOut.outputFilePaths["output.glb"]), `Recovered GLB must exist for ${opt.label}`);
      recoveredKinds.push(opt.label.split(" · ")[0]);
    }
  }
  assert.equal(recoveredKinds.length, 8, "All 8 card types must recover cleanly");

  // Discard the adapter output, then try both a refresh and a full editor remount.
  const recoveryProps = { node: recNode, canvasId: "c-recover" };
  const openRecent = async (mount) => {
    const render = () => mount.render(recoveryProps);
    await findRowControl(render(), "refresh").props.onClick();
    assert.equal(findRowControl(render(), "recovery_record_id").props.options.filter(o => o.value).length, 0);
    const toggle = findRowControl(render(), "recent_results");
    assert.ok(toggle);
    assert.equal(toggle.props["aria-expanded"], false);
    await toggle.props.onClick();
    return findRowControl(render(), "recovery_record_id").props.options.filter(o => o.value);
  };
  before = getCreates();
  const afterRefresh = await openRecent(recMount);
  const pick = (mount, option) => findRowControl(mount.render(recoveryProps), "recovery_record_id").props.onChange(option.value);
  const recentRun = () => recoverDef.adapter.run({ ...recoveryProps, inputs: {} });
  pick(recMount, afterRefresh[0]);
  recMount.unmount();
  const reopened = createMount(recoverDef.editor);
  await assert.rejects(recentRun, /select an unfinished/);
  const afterReopen = await openRecent(reopened);
  assert.deepEqual([afterRefresh.length, afterReopen.length], [9, 9],
    "All eight recovered tasks plus the original Text model must be selectable after refresh and remount");
  assert.deepEqual(afterRefresh, afterReopen);
  const menu = (key) => findRowControl(reopened.render(recoveryProps), key);
  for (const opt of afterReopen) {
    assert.match(opt.label, /Task step .* UTC · #[0-9a-f]{10}$/);
    assert.doesNotMatch(opt.label, /all8|rec_|armor|wave|https:|[/\\]/);
    pick(reopened, opt);
    assert.equal(menu("selected_id"), null);
    assert.equal(menu("allow_next_paid_step"), null);
    assert.deepEqual(recNode.params, {});
    const first = recentRun();
    await assert.rejects(recentRun, /select an unfinished/);
    const result = await first;
    const file = Object.values(result.outputFilePaths)[0];
    assert.ok(file.endsWith(opt.label.startsWith("Image ·") ? ".png" : ".glb"));
    assert.ok(fs.existsSync(file) && result.outputValues.text.startsWith("Retrieved "));
  }
  pick(reopened, afterReopen[0]);
  const stale = menu("recovery_record_id");
  await menu("refresh").props.onClick();
  stale.props.onChange(afterReopen[0].value);
  await assert.rejects(recentRun, /select an unfinished/);
  pick(reopened, afterReopen[0]);
  await menu("recent_results").props.onClick();
  await assert.rejects(recentRun, /select an unfinished/);
  await menu("recent_results").props.onClick();
  pick(reopened, afterReopen[0]);
  activeAccount = "acct-b";
  await assert.rejects(recentRun, /account/);
  activeAccount = "acct-a";
  await assert.rejects(recentRun, /select an unfinished/);
  assert.equal(getCreates(), before);
  reopened.unmount();
  recMount = createMount(recoverDef.editor);

  // Also test explicit Step 2 approval for 2-step Text to 3D in standalone Meshy Recover Task!
  stopOnTool = "get_task";
  before = getCreates();
  await assert.rejects(() => textDef.adapter.run({
    node: { id: "seed-text-step2", params: { ...textDef.factory().params, prompt: "all8-text-step2", should_texture: true } },
    inputs: {}, canvasId: "c-all8",
  }));
  counters.normal_new_creates += getCreates() - before;
  stopOnTool = "";

  rTree = recMount.render({ node: recNode, canvasId: "c-recover" });
  await findRowControl(rTree, "refresh").props.onClick();
  rTree = recMount.render({ node: recNode, canvasId: "c-recover" });
  const textStep2Opt = findRowControl(rTree, "recovery_record_id").props.options.find((o) => o.value && o.label.includes("all8-text-step2"));
  assert.ok(textStep2Opt);
  findRowControl(rTree, "recovery_record_id").props.onChange(textStep2Opt.value);
  rTree = recMount.render({ node: recNode, canvasId: "c-recover" });
  findRowControl(rTree, "allow_next_paid_step").props.onChange(true);
  before = getCreates();
  const textRefined = await recoverDef.adapter.run({ node: recNode, inputs: {}, canvasId: "c-recover" });
  counters.explicit_approved_next_step_creates += getCreates() - before;
  assert.ok(fs.existsSync(textRefined.outputFilePaths["output.glb"]));

  // 5) Built-in 3 cards direct recovery_id compatibility (0 creates each).
  stopOnTool = "get_task";
  before = getCreates();
  await assert.rejects(async () => callPythonWorker("meshy-canvas-imagegen", { params: { prompt: "compat-img", aspect_ratio: "1:1" } }));
  await assert.rejects(async () => callPythonWorker("meshy-canvas-image", { inputs: { image: IMG1 }, params: { should_texture: false, ai_model: "latest" } }));
  await assert.rejects(async () => callPythonWorker("meshy-canvas-rig", { inputs: { mesh: baseGlb }, params: { skeleton_template: "mixamo", animation: "running" } }));
  counters.normal_new_creates += getCreates() - before;
  stopOnTool = "";

  const builtinPending = JSON.parse(callPythonWorker("meshy-canvas-runs").payload).runs;
  const byKind = Object.fromEntries(builtinPending.map((r) => [r.kind, r.id]));
  before = getCreates();
  const cImgGen = callPythonWorker("meshy-canvas-imagegen", { params: { prompt: "", recovery_id: byKind.imagegen } });
  const cImg3d = callPythonWorker("meshy-canvas-image", { inputs: {}, params: { recovery_id: byKind.image } });
  const cRig = callPythonWorker("meshy-canvas-rig", { inputs: {}, params: { recovery_id: byKind.rig } });
  counters.recovery_creates += getCreates() - before;
  assert.ok(Array.isArray(cImgGen.image) && fs.existsSync(cImgGen.image[0]));
  assert.ok(fs.existsSync(cImg3d.mesh));
  assert.ok(fs.existsSync(cRig.mesh));

  // 6) Retest Group 2 + standalone Recover failure modes (ALL MUST STOP WITH 0 CREATES!).
  stopOnTool = "get_task";
  before = getCreates();
  await assert.rejects(() => textDef.adapter.run({
    node: { id: "g2-seed-node", params: { ...textDef.factory().params, prompt: "g2-seed-castle", should_texture: true } },
    inputs: {}, canvasId: "c-g2",
  }));
  counters.normal_new_creates += getCreates() - before;
  stopOnTool = "";

  // 6a) Empty selection on standalone Recover -> 0 creates.
  before = getCreates();
  await assert.rejects(() => recoverDef.adapter.run({ node: recNode, inputs: {}, canvasId: "c-recover" }), /select an unfinished/);
  counters.failed_selection_creates += getCreates() - before;

  // Select g2-seed-castle + approve next step in UI realm.
  rTree = recMount.render({ node: recNode, canvasId: "c-recover" });
  await findRowControl(rTree, "refresh").props.onClick();
  rTree = recMount.render({ node: recNode, canvasId: "c-recover" });
  const g2RecId = findRowControl(rTree, "recovery_record_id").props.options.find((o) => o.value && o.label.includes("g2-seed-castle")).value;
  findRowControl(rTree, "recovery_record_id").props.onChange(g2RecId);
  rTree = recMount.render({ node: recNode, canvasId: "c-recover" });
  findRowControl(rTree, "allow_next_paid_step").props.onChange(true);

  // 6b) Isolated Map (different JS module realm) -> 0 creates!
  before = getCreates();
  await assert.rejects(() => runnerRecoverDef.adapter.run({ node: recNode, inputs: {}, canvasId: "c-recover" }), /select an unfinished/);
  counters.failed_selection_creates += getCreates() - before;

  // 6c) Key mismatch (different canvasId) -> 0 creates!
  before = getCreates();
  await assert.rejects(() => recoverDef.adapter.run({ node: recNode, inputs: {}, canvasId: "c-other-key" }), /select an unfinished/);
  counters.failed_selection_creates += getCreates() - before;

  // 6d) Account switch without Refresh -> 0 creates!
  activeAccount = "acct-b";
  before = getCreates();
  await assert.rejects(() => recoverDef.adapter.run({ node: recNode, inputs: {}, canvasId: "c-recover" }), /not found|account/);
  counters.failed_selection_creates += getCreates() - before;
  activeAccount = "acct-a";

  // An approval left in an open editor also expires. Expiry cannot authorize a later step.
  rTree = recMount.render({ node: recNode, canvasId: "c-recover" });
  findRowControl(rTree, "allow_next_paid_step").props.onChange(true);
  const now = Date.now;
  try {
    Date.now = () => now() + 16 * 60 * 1000;
    before = getCreates();
    await assert.rejects(() => recoverDef.adapter.run({ node: recNode, canvasId: "c-recover" }), /expired/);
    assert.equal(getCreates(), before);
  } finally {
    Date.now = now;
  }

  // 6e) Without a live store, an unmount cannot be distinguished from closing the canvas.
  rTree = recMount.render({ node: recNode, canvasId: "c-recover" });
  findRowControl(rTree, "recovery_record_id").props.onChange(g2RecId);
  rTree = recMount.render({ node: recNode, canvasId: "c-recover" });
  findRowControl(rTree, "allow_next_paid_step").props.onChange(true);
  recMount.unmount();
  before = getCreates();
  await assert.rejects(() => recoverDef.adapter.run({ node: recNode, inputs: {}, canvasId: "c-recover" }), /select an unfinished/);
  counters.failed_selection_creates += getCreates() - before;

  // 6f) Reopen same canvas (remount with same canvasId + node.id) -> selection & approval are cleared (0 creates)!
  const recMount2 = createMount(recoverDef.editor);
  const rTree2 = recMount2.render({ node: recNode, canvasId: "c-recover" });
  assert.equal(findRowControl(rTree2, "recovery_record_id").props.value, "");
  assert.equal(findRowControl(rTree2, "allow_next_paid_step"), null);
  recMount2.unmount();

  // 7) Legacy persisted fields MUST NEVER turn into normal paid creates or authorization!
  // 7a) Old saved custom generation card with legacy recovery_record_id on a brand-new prompt (no pending record) -> REFUSED (0 creates)!
  before = getCreates();
  await assert.rejects(() => textDef.adapter.run({
    node: { id: "legacy-rec-node", params: { ...textDef.factory().params, prompt: "brand-new-unmatched", recovery_record_id: g2RecId } },
    inputs: {}, canvasId: "c-legacy",
  }), /Meshy Recover Task/);
  counters.failed_selection_creates += getCreates() - before;

  // 7b) Old saved standalone Recover card with legacy node.params recovery_record_id & allow_next_paid_step -> IGNORED (0 creates)!
  before = getCreates();
  await assert.rejects(() => recoverDef.adapter.run({
    node: { id: "legacy-standalone", params: { recovery_record_id: g2RecId, allow_next_paid_step: true } },
    inputs: {}, canvasId: "c-legacy",
  }), /select an unfinished/);
  counters.failed_selection_creates += getCreates() - before;

  // 7c) Old saved custom card with legacy start_new=true & allow_next_paid_step=true (no recovery_record_id) -> NEVER authorizes duplicate create!
  const legacyAuthNode = {
    id: "legacy-auth-node",
    params: { ...textDef.factory().params, prompt: "legacy-auth-test", should_texture: false, start_new: true, allow_next_paid_step: true, _meshy_start_new_token: "once-forged" },
  };
  stopOnTool = "get_task";
  before = getCreates();
  await assert.rejects(() => textDef.adapter.run({ node: legacyAuthNode, inputs: {}, canvasId: "c-legacy" }));
  counters.normal_new_creates += getCreates() - before;
  stopOnTool = "";
  before = getCreates();
  const autoResumed = await textDef.adapter.run({ node: legacyAuthNode, inputs: {}, canvasId: "c-legacy" });
  counters.recovery_creates += getCreates() - before;
  assert.ok(fs.existsSync(autoResumed.outputFilePaths["output.glb"]));

  // 8) Copy, reopen, param edit, account switch without Refresh, and valid one-shot Start new once on custom card.
  const copyOrig = { id: "copy-orig", params: { ...textDef.factory().params, prompt: "copy-castle", should_texture: false } };
  nodeStore.set(copyOrig.id, copyOrig);
  stopOnTool = "get_task";
  before = getCreates();
  await assert.rejects(() => textDef.adapter.run({ node: copyOrig, inputs: {}, canvasId: "c-copy" }));
  counters.normal_new_creates += getCreates() - before;
  stopOnTool = "";

  // Copy creates its own without stealing copyOrig's pending record.
  const copyClone = { id: "copy-clone", params: JSON.parse(JSON.stringify(copyOrig.params)) };
  before = getCreates();
  const cloneOut = await textDef.adapter.run({ node: copyClone, inputs: {}, canvasId: "c-copy" });
  counters.normal_new_creates += getCreates() - before;
  assert.ok(fs.existsSync(cloneOut.outputFilePaths["output.glb"]));

  // Valid one-shot Start new once on copyOrig -> 1 explicit create, then retry auto-resumes or stops (0 creates).
  const mOrig = createMount(textDef.editor);
  const tOrig = mOrig.render({ node: copyOrig, canvasId: "c-copy" });
  await findRowControl(tOrig, "start_new").props.onChange(true);
  before = getCreates();
  const explicitOut = await textDef.adapter.run({ node: copyOrig, inputs: {}, canvasId: "c-copy" });
  counters.explicit_start_new_creates += getCreates() - before;
  assert.ok(fs.existsSync(explicitOut.outputFilePaths["output.glb"]));
  // Arm Start new once again, edit prompt -> disarmed; switch account without Refresh -> rejected (0 creates).
  const tOrig2 = mOrig.render({ node: copyOrig, canvasId: "c-copy" });
  await findRowControl(tOrig2, "start_new").props.onChange(true);
  activeAccount = "acct-b";
  before = getCreates();
  await assert.rejects(() => textDef.adapter.run({ node: copyOrig, inputs: {}, canvasId: "c-copy" }), /not valid|account|confirm/);
  counters.failed_selection_creates += getCreates() - before;
  activeAccount = "acct-a";
  mOrig.unmount();

  assert.equal(counters.recovery_creates, 0, "Recovery creates MUST be 0");
  assert.equal(counters.failed_selection_creates, 0, "Failed selection creates MUST be 0");
  assert.equal(counters.explicit_approved_next_step_creates, 2, "Expected 2 explicit next-step creates (animate + text)");
  assert.equal(counters.explicit_start_new_creates, 1, "Expected 1 explicit start-new create");
  await exerciseCanvasRecovery();
  await exerciseImageVersions();
  await exercisePreviewRecheck();
  console.log(JSON.stringify({ ok: true, counters, recovered_kinds: recoveredKinds }));
} finally {
  for (const r of realms.values()) r.loadController.abort();
  fs.rmSync(TMP, { recursive: true, force: true });
}
