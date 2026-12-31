import { createElement as h, useEffect, useState } from "react";
import {
  registerNodeKind, baseNode, pin, runWorkerJob, loadSignal, useCanvasStore,
  ParamRow, CustomSelect, CheckboxParamInput, NumericParamInput, inputStyle, useParamHelpers,
} from "@merlin/plugin-api";

// --- Sign-in notice -------------------------------------------------------------------------------------------------
// Sign-in happens in the browser the worker opens. Canvas shows a worker's stage on the card, where a long link is
// cut short, so the sign-in stages also get a notice at the top of the window whose text can be selected and copied.
const SIGN_IN = /^(Approve Unreal Canvas on the Meshy page in your browser|Waiting for you to approve Unreal Canvas on the Meshy page|Open this link to sign in to Meshy: (https:\/\/\S+))$/;
let banner;
let bannerRun;
let bannerTimer;

function hideBanner() {
  clearTimeout(bannerTimer);
  banner?.remove();
  banner = undefined;
  bannerRun = undefined;
}

function onServiceProgress(event) {
  const detail = event?.detail;
  const run = detail?.execution_id;
  if (!run || typeof detail.status !== "string") return;
  const match = SIGN_IN.exec(detail.status);
  if (!match) {
    if (bannerRun === run) hideBanner();
    return;
  }
  if (!banner) {
    banner = document.createElement("aside");
    banner.setAttribute("role", "status");
    banner.style.cssText = "position:fixed;top:16px;left:50%;transform:translateX(-50%);z-index:2147483647;" +
      "max-width:min(720px,90vw);overflow-wrap:anywhere;background:#1d1f24;color:#f4f4f5;padding:12px 18px;" +
      "border:1px solid #c6f432;border-radius:8px;font:14px/1.4 sans-serif;user-select:text";
    document.body.append(banner);
  }
  bannerRun = run;
  const text = match[2]
    ? `Meshy sign-in: open this link in your browser and approve Unreal Canvas. ${match[2]}`
    : "Meshy sign-in: approve Unreal Canvas on the Meshy page that opened in your browser.";
  if (banner.textContent !== text) banner.textContent = text;
  clearTimeout(bannerTimer);
  bannerTimer = setTimeout(hideBanner, 10 * 60 * 1000);
}

window.addEventListener("services-progress", onServiceProgress, { signal: loadSignal });
loadSignal.addEventListener("abort", hideBanner, { once: true });

const COLOR = "#c6f432";

// A wired file reaches an adapter as a path or a Blob; runWorkerJob takes paths and blob: URLs (it stages those).
function workerInput(value, made) {
  if (Array.isArray(value)) value = value[0];
  if (value instanceof Blob) {
    const url = URL.createObjectURL(value);
    made.push(url);
    return url;
  }
  return typeof value === "string" ? value : "";
}

// Run one worker job for a card that makes a mesh, and hand Canvas the GLB.
async function runMeshJob(schema, body, { node, signal, onProgress, canvasId, requireReviewedModels }, made = []) {
  try {
    const result = await runWorkerJob(schema, body,
      { signal, onProgress, canvasId, nodeId: node.id, requireReviewedModels });
    if (!result.mesh) throw new Error("Meshy returned no model.");
    return { outputFilePaths: { "output.glb": result.mesh } };
  } finally {
    made.forEach((url) => URL.revokeObjectURL(url));
  }
}
const note = (text) => h("p", {
  style: { margin: "0 6px", fontSize: 12, lineHeight: 1.5, color: "var(--color-text-secondary)" },
}, text);

const buttonStyle = {
  ...inputStyle,
  cursor: "pointer",
  padding: "4px 10px",
  fontSize: 12,
};

// Match the worker’s one-shot confirmation lifetime. Expiry only revokes approval.
const APPROVAL_TTL_MS = 15 * 60 * 1000;
const EMPTY_INTENT = {
  recoveryId: "",
  startNewToken: "",
  allowNextStep: false,
  nextStepRecordId: "",
  nextStepToken: "",
  armedParamsSig: "",
};
// A selection belongs to a live card. Run can unmount the Inspector without closing the canvas.
// Never serialize intent or infer a new user action from a host execution marker.
const pendingIntents = new Map();
const intentListeners = new Map();

function notifyIntent(key) {
  intentListeners.get(key)?.forEach((redraw) => redraw());
}

// An outstanding helper or the adapter may finish after a replacement editor mounts.
function useCardIntent(canvasId, nodeId) {
  const [, bump] = useState(0);
  useEffect(() => {
    const key = intentKey(canvasId, nodeId);
    const listeners = intentListeners.get(key) ?? new Set();
    const redraw = () => bump((n) => n + 1);
    listeners.add(redraw);
    intentListeners.set(key, listeners);
    return () => {
      listeners.delete(redraw);
      if (!listeners.size) {
        intentListeners.delete(key);
        releaseEditor(canvasId, nodeId);
      }
    };
  }, [canvasId, nodeId]);
  return getIntent(canvasId, nodeId);
}

function liveCard(state, canvasId, nodeId) {
  return state?.canvases?.[canvasId]?.nodes?.find((node) => node.id === nodeId);
}

const unsubscribe = useCanvasStore?.subscribe?.((state) => {
  for (const [key, entry] of pendingIntents) {
    const node = liveCard(state, entry.canvasId, entry.nodeId);
    if (!node || node.kind !== entry.kind || state.activeCanvasId !== entry.activeCanvasId
        || (entry.armedParamsSig && entry.armedParamsSig !== paramsSignature(entry.defaults, node.params))) {
      pendingIntents.delete(key);
      notifyIntent(key);
    }
  }
});
loadSignal.addEventListener("abort", () => {
  unsubscribe?.();
  pendingIntents.clear();
  intentListeners.clear();
}, { once: true });

function hostId(value) {
  return typeof value === "string" && value.trim() ? value.trim() : "";
}

function intentKey(canvasId, nodeId) {
  return `${hostId(canvasId)}\0${hostId(nodeId)}`;
}

function cardIdentity(canvasId, nodeId) {
  return { _meshy_canvas_id: hostId(canvasId), _meshy_node_id: hostId(nodeId) };
}

function oneShotNonce() {
  if (globalThis.crypto?.randomUUID) return `once-${globalThis.crypto.randomUUID()}`;
  return `once-${Date.now().toString(36)}-${Math.random().toString(36).slice(2, 12)}`;
}

function getIntent(canvasId, nodeId) {
  const entry = pendingIntents.get(intentKey(canvasId, nodeId));
  return entry ? { ...EMPTY_INTENT, ...entry } : { ...EMPTY_INTENT };
}

function setIntent(canvasId, nodeId, patch) {
  const key = intentKey(canvasId, nodeId);
  const state = useCanvasStore?.getState?.();
  const card = liveCard(state, canvasId, nodeId);
  const next = { ...getIntent(canvasId, nodeId), ...patch, canvasId, nodeId,
    activeCanvasId: state?.activeCanvasId, kind: card?.kind };
  if (!hostId(canvasId) || !hostId(nodeId) || loadSignal.aborted || (state && !card)
      || (!next.recoveryId && !next.startNewToken && !next.arming)) {
    pendingIntents.delete(key);
  } else {
    pendingIntents.set(key, next);
  }
  notifyIntent(key);
}

function clearIntent(canvasId, nodeId) {
  const key = intentKey(canvasId, nodeId);
  if (pendingIntents.delete(key)) notifyIntent(key);
}

function releaseEditor(canvasId, nodeId) {
  // Without a live store we cannot distinguish a remount from closing and reopening.
  if (!unsubscribe || !liveCard(useCanvasStore.getState(), canvasId, nodeId)) clearIntent(canvasId, nodeId);
}

// Only settings exposed by this card affect its override or go to the worker.
// Canvas can update bookkeeping such as _pendingExecutions during any request.
function cardParams(defaults, params) {
  const result = { ...defaults };
  for (const key of Object.keys(defaults)) {
    if (Object.hasOwn(params ?? {}, key)) result[key] = params[key];
  }
  return result;
}

function paramsSignature(defaults, params) {
  return JSON.stringify(cardParams(defaults, params));
}

// Synchronously read and disarm one-shot overrides before invoking the worker so double-clicks, stops,
// unknown outcomes, or retries can never reuse a prior confirmation.
function consumeIntent(canvasId, nodeId, currentParamsSig) {
  const cur = getIntent(canvasId, nodeId);
  if (cur.arming) {
    clearIntent(canvasId, nodeId);
    throw new Error("Start new once was still being prepared. Check it again and wait before running.");
  }
  if (cur.allowNextStep) {
    const age = Date.now() - cur.approvedAt;
    if (!Number.isFinite(age) || age < 0 || age > APPROVAL_TTL_MS) {
      clearIntent(canvasId, nodeId);
      throw new Error("Approval expired. Refresh, select the saved task and approve the next paid step again.");
    }
  }
  const paramsMatch = currentParamsSig === undefined || !cur.armedParamsSig || cur.armedParamsSig === currentParamsSig;
  const hasApproval = paramsMatch && cur.allowNextStep && cur.recoveryId
    && cur.nextStepRecordId === cur.recoveryId && cur.nextStepToken;
  setIntent(canvasId, nodeId, {
    startNewToken: "",
    allowNextStep: false,
    nextStepRecordId: "",
    nextStepToken: "",
    armedParamsSig: "",
  });
  return {
    recoveryId: cur.recoveryId,
    startNewToken: (!cur.recoveryId && paramsMatch) ? cur.startNewToken : "",
    allowNextStep: !!hasApproval,
    nextStepRecordId: hasApproval ? cur.nextStepRecordId : "",
    nextStepToken: hasApproval ? cur.nextStepToken : "",
  };
}

function clearRecoveredIntent(canvasId, nodeId, recoveryId) {
  if (!recoveryId) return;
  const cur = getIntent(canvasId, nodeId);
  if (cur.recoveryId === recoveryId) {
    setIntent(canvasId, nodeId, { ...EMPTY_INTENT });
  }
}

function assertNoLegacyRecoveryParams(params) {
  if (hostId(params?.recovery_record_id) || hostId(params?.recovery_id)) {
    throw new Error(
      "Manual task recovery now runs in Meshy Recover Task. Nothing new was started or charged: " +
      "open Meshy Recover Task to finish a saved task, or clear the legacy recovery setting before starting a new run."
    );
  }
}

function ephemeralWorkerFields(intent) {
  return {
    _meshy_recovery_id: intent.recoveryId,
    _meshy_start_new_token: intent.startNewToken,
    _meshy_allow_next_step: intent.allowNextStep,
    _meshy_next_step_record_id: intent.nextStepRecordId,
    _meshy_next_step_token: intent.nextStepToken,
  };
}

// List, token issue and delivery receipts are local helpers. A nodeId would put
// them in the card's generation queue, where an attach could consume the wrong result.
async function runTaskListJob(params, signal) {
  const { payload } = await runWorkerJob("meshy-canvas-runs", { params }, { signal: signal ?? loadSignal });
  try {
    return JSON.parse(payload);
  } catch {
    throw new Error("Could not read the Meshy task response. Try refreshing.");
  }
}

// One-shot new-run override controls for custom generation cards. Manual task selection and next-step
// approval live exclusively in the standalone Meshy Recover Task card so a lost selection can never fall
// back to a paid new generation.
function NewRunSection({ kind, node, canvasId, defaults, autoResume = false, setParam }) {
  const paramsSig = paramsSignature(defaults, node.params);
  const [message, setMessage] = useState("");
  const rawIntent = useCardIntent(canvasId, node.id);

  useEffect(() => {
    const cur = getIntent(canvasId, node.id);
    if (cur.armedParamsSig && cur.armedParamsSig !== paramsSig) {
      clearIntent(canvasId, node.id);
    }
  }, [canvasId, node.id, paramsSig]);

  const paramsValid = !rawIntent.armedParamsSig || !paramsSig || rawIntent.armedParamsSig === paramsSig;
  const startNewArmed = paramsValid && !!rawIntent.startNewToken;
  const legacyRecId = hostId(node.params?.recovery_record_id) || hostId(node.params?.recovery_id);
  const row = (label, key, control) => h(ParamRow, { label, paramKey: key }, control);

  async function toggleStartNew(v) {
    setMessage("");
    clearIntent(canvasId, node.id);
    if (!v) return;
    const request = {};
    setIntent(canvasId, node.id, { arming: request, defaults, armedParamsSig: paramsSig });
    if (getIntent(canvasId, node.id).arming !== request) {
      setMessage("Cannot identify this card. Reopen the card before starting a new run.");
      return;
    }
    try {
      const result = await runTaskListJob({ ...cardIdentity(canvasId, node.id), card_kind: kind, issue_start_new: true });
      const token = hostId(result?.start_new_token);
      if (!token) throw new Error("Could not issue a one-time new-run authorization.");
      if (getIntent(canvasId, node.id).arming !== request) return;
      setIntent(canvasId, node.id, { startNewToken: token, arming: null });
    } catch (error) {
      if (getIntent(canvasId, node.id).arming !== request) return;
      clearIntent(canvasId, node.id);
      setMessage(`Could not arm Start new once: ${error?.message ?? error}`);
    }
  }

  return h("div", { style: { display: "grid", gap: 6, marginTop: 4, paddingTop: 6, borderTop: "1px solid var(--color-border, #333)" } },
    note(autoResume
      ? "Interrupted runs on this card resume automatically when rerun with the same settings. " +
        "After Stop, refresh Meshy Recover Task. If the task is missing, check recent results and your workspace before paying again."
      : "To recover an unfinished task without paying again, open Meshy Recover Task."),
    legacyRecId && note(
      `This card still contains a legacy saved recovery task ID (${legacyRecId}). ` +
      "Manual recovery now runs in Meshy Recover Task; clear this legacy field before starting a new generation."),
    legacyRecId && setParam && row("Legacy recovery", "clear_legacy_recovery", h("button", {
      type: "button",
      style: buttonStyle,
      onClick: () => {
        if (hostId(node.params?.recovery_record_id)) setParam("recovery_record_id", "");
        if (hostId(node.params?.recovery_id)) setParam("recovery_id", "");
      },
    }, "Clear legacy recovery field")),
    row("Start new once", "start_new", h(CheckboxParamInput, {
      checked: startNewArmed,
      disabled: !!rawIntent.arming,
      ariaLabel: "Start new once (this run only)",
      onChange: toggleStartNew,
    })),
    message && note(message));
}

// --- Text to 3D ------------------------------------------------------------------------------------------------------
// Canvas 0.21's Mesh card hands a plugin worker one source image and nothing else, so text to 3D is a card of its own.
// On a canvas a card has no pins and runs from its settings; in a graph, a wired prompt replaces the typed one.
const TEXT_DEFAULTS = {
  prompt: "", ai_model: "latest", should_texture: true, enable_pbr: false, texture_prompt: "",
  topology: "triangle", target_polycount: 0, pose_mode: "none", geometry_resolution: "standard",
};
const MODELS = [
  { value: "latest", label: "Meshy latest" },
  { value: "meshy-7.5", label: "Meshy 7.5" },
  { value: "meshy-7.1", label: "Meshy 7.1" },
  { value: "meshy-t2.5", label: "Meshy T2.5 (low poly)" },
  { value: "meshy-t2", label: "Meshy T2 (low poly, fast)" },
];
const TOPOLOGY = [{ value: "triangle", label: "Triangles" }, { value: "quad", label: "Quads" }];
const TEXT_DETAILS = [
  { value: "standard", label: "Standard" },
  { value: "2k", label: "2K, finer (Meshy 7.5 or 7.1, paid plans, more credits)" },
];
const FINE_DETAIL = ["latest", "meshy-7.5", "meshy-7.1"];
// Credits, as Meshy lists them: an untextured model, a 2K or 4K geometry pass on top, and a texture (8K costs more).
const MODEL_CREDITS = { latest: 20, "meshy-7.5": 20, "meshy-7.1": 20, "meshy-t2.5": 5, "meshy-t2": 5 };
const DETAIL_CREDITS = 5;
const textureCredits = (resolution) => (resolution === "8k" ? 15 : 10);
const POSES = [
  { value: "none", label: "As described" }, { value: "t-pose", label: "T-pose (to rig)" },
  { value: "a-pose", label: "A-pose" },
];

// A saved card can name a model Meshy has since stopped offering: the worker refuses it, and the settings say so.
const unavailable = (value, options) => !options.some((o) => o.value === value) &&
  note("The model this card was saved with is no longer available here. Choose another one.");

// The settings the Text to 3D card shows for its model: Geometry detail is for Meshy 7.5 and 7.1, and a low-poly model
// makes triangles alone. A card saved with a hidden setting runs as the card shows it.
function textParamsFor(params) {
  const out = { ...params };
  if (!FINE_DETAIL.includes(out.ai_model)) out.geometry_resolution = "standard";
  if (String(out.ai_model).startsWith("meshy-t")) out.topology = "triangle";
  return out;
}

function TextEditor({ node, canvasId }) {
  const { setParam, readOnly } = useParamHelpers(canvasId, node.id, node.pins);
  const p = { ...TEXT_DEFAULTS, ...node.params };
  const lowPoly = String(p.ai_model).startsWith("meshy-t");
  const fine = FINE_DETAIL.includes(p.ai_model) && p.geometry_resolution !== "standard";
  const preview = MODEL_CREDITS[p.ai_model] + (fine ? DETAIL_CREDITS : 0);
  const row = (label, key, control) => h(ParamRow, { label, paramKey: key }, control);
  return h("fieldset", { disabled: readOnly, style: { border: 0, padding: 0, margin: 0, display: "grid", gap: 6 } },
    row("Prompt", "prompt", h("textarea", {
      value: p.prompt, rows: 3, maxLength: 800, placeholder: "What to model, up to 800 characters",
      style: { ...inputStyle, width: "100%", resize: "vertical" },
      onChange: (e) => setParam("prompt", e.target.value),
    })),
    row("Model", "ai_model", h(CustomSelect, {
      value: p.ai_model, options: MODELS, onChange: (v) => {
        setParam("ai_model", v);
        // Settings the new model hides go back to what it makes, so a hidden choice never blocks a run.
        const hidden = textParamsFor({ ...p, ai_model: v });
        ["geometry_resolution", "topology"].forEach((key) => hidden[key] !== p[key] && setParam(key, hidden[key]));
      },
    })),
    unavailable(p.ai_model, MODELS),
    row("Texture", "should_texture", h(CheckboxParamInput, {
      checked: !!p.should_texture, ariaLabel: "Texture", onChange: (v) => setParam("should_texture", v),
    })),
    p.should_texture && row("PBR maps", "enable_pbr", h(CheckboxParamInput, {
      checked: !!p.enable_pbr, ariaLabel: "PBR maps", onChange: (v) => setParam("enable_pbr", v),
    })),
    p.should_texture && row("Texture prompt", "texture_prompt", h("input", {
      value: p.texture_prompt, maxLength: 800, placeholder: "Optional: how the texture should look",
      style: { ...inputStyle, width: "100%" }, onChange: (e) => setParam("texture_prompt", e.target.value),
    })),
    FINE_DETAIL.includes(p.ai_model) && row("Geometry detail", "geometry_resolution", h(CustomSelect, {
      value: p.geometry_resolution, options: TEXT_DETAILS, onChange: (v) => setParam("geometry_resolution", v),
    })),
    !lowPoly && row("Topology", "topology", h(CustomSelect, {
      value: p.topology, options: TOPOLOGY, onChange: (v) => setParam("topology", v),
    })),
    row("Face count", "target_polycount", h(NumericParamInput, {
      value: p.target_polycount || undefined, placeholder: "Model default", min: 100,
      max: lowPoly ? 30000 : 300000, step: 1000, integer: true, ariaLabel: "Face count",
      onCommit: (v) => setParam("target_polycount", v), onClear: () => setParam("target_polycount", 0),
    })),
    row("Pose", "pose_mode", h(CustomSelect, { value: p.pose_mode, options: POSES, onChange: (v) => setParam("pose_mode", v) })),
    fine && (p.topology === "quad" || p.target_polycount > 0) &&
      note("Quads or a face count would remesh the finer detail away: choose Standard detail, or triangles and no face count."),
    preview > 0 && note(p.should_texture
      ? `Meshy makes an untextured preview (${preview} credits), then textures it (${textureCredits()} credits).`
      : `Makes Meshy's untextured preview for ${preview} credits.`),
    h(NewRunSection, { kind: "text", node, canvasId, defaults: TEXT_DEFAULTS, autoResume: true, setParam }));
}

registerNodeKind({
  kind: "meshyCanvas.text",
  editor: TextEditor,
  meta: {
    label: "Meshy Text to 3D", color: COLOR, category: "Generate",
    description: "Make a 3D model (GLB) from a text prompt of up to 800 characters with your Meshy account. " +
      "Textured by default (a preview, then a texture). For a character you will rig, set pose_mode to t-pose " +
      "instead of describing the pose in the prompt. Quads or a face count need standard geometry detail.",
  },
  factory: (position = { x: 0, y: 0 }) => baseNode("meshyCanvas.text", "Meshy Text to 3D", position,
    [pin("prompt", "text", "input"), pin("mesh", "mesh", "output")], { ...TEXT_DEFAULTS }),
  traits: { isGeneration: true, canvasPlacement: true },
  adapter: {
    handles: ["meshyCanvas.text"],
    async run({ node, inputs, signal, onProgress, canvasId, requireReviewedModels, live }) {
      if (live) throw new Error("Run Meshy Text to 3D once, outside the live loop.");
      assertNoLegacyRecoveryParams(node.params);
      const intent = consumeIntent(canvasId, node?.id, paramsSignature(TEXT_DEFAULTS, node.params));
      const wired = typeof inputs?.prompt === "string" ? inputs.prompt.trim() : "";
      const prompt = wired || String(node.params?.prompt ?? "").trim();
      if (!prompt) throw new Error("Write a prompt for Meshy in the card's settings.");
      const baseParams = textParamsFor({ ...cardParams(TEXT_DEFAULTS, node.params), prompt });
      const result = await runWorkerJob("meshy-canvas-text",
        {
          params: {
            ...baseParams,
            _meshy_start_new_token: intent.startNewToken,
            ...cardIdentity(canvasId, node?.id),
          },
        },
        { signal, onProgress, canvasId, nodeId: node.id, requireReviewedModels });
      const { mesh, record, receipt } = result ?? {};
      if (typeof mesh !== "string" || !/\.glb$/i.test(mesh) || !hostId(record)
          || typeof receipt !== "string" || !/^mesh:[a-f0-9]{64}$/.test(receipt)) {
        throw new Error("No confirmed Meshy model. Check Meshy Recover Task and your workspace before starting another paid run.");
      }
      if (signal?.aborted) throw new Error("Meshy stopped before delivery.");
      const ack = await runTaskListJob({ delivered_id: record, delivery_receipt: receipt }, signal)
        .catch((error) => {
          if (signal?.aborted) throw error;
          return null;
        });
      if (ack?.delivered !== true) {
        throw new Error("Could not confirm model delivery. Check unfinished tasks and recent results in Meshy Recover Task. " +
          "Running the generation card again may cost credits.");
      }
      return { outputFilePaths: { "output.glb": mesh } };
    },
  },
});

// --- Multi-view to 3D ----------------------------------------------------------------------------------------------
// Canvas 0.21's Mesh card hands a plugin's model its front picture alone, so several views of one object come in
// through a card of their own, one pin per view. A card on a canvas has no pins: wire this one in a Graph.
const VIEW_PINS = [["front", "Front"], ["view2", "View 2"], ["view3", "View 3"], ["view4", "View 4"]];
const MULTI_DEFAULTS = {
  ai_model: "latest", should_texture: true, enable_pbr: false, texture_prompt: "",
  topology: "triangle", target_polycount: 0, pose_mode: "none",
};
const MULTI_MODELS = [
  { value: "latest", label: "Meshy latest" },
  { value: "meshy-7.5", label: "Meshy 7.5" },
];

function MultiViewEditor({ node, canvasId }) {
  const { setParam, readOnly } = useParamHelpers(canvasId, node.id, node.pins);
  const p = { ...MULTI_DEFAULTS, ...node.params };
  const row = (label, key, control) => h(ParamRow, { label, paramKey: key }, control);
  return h("fieldset", { disabled: readOnly, style: { border: 0, padding: 0, margin: 0, display: "grid", gap: 6 } },
    note("Wire two to four pictures of the same object from different sides, the front first."),
    row("Model", "ai_model", h(CustomSelect, { value: p.ai_model, options: MULTI_MODELS, onChange: (v) => setParam("ai_model", v) })),
    unavailable(p.ai_model, MULTI_MODELS),
    row("Texture", "should_texture", h(CheckboxParamInput, {
      checked: !!p.should_texture, ariaLabel: "Texture", onChange: (v) => setParam("should_texture", v),
    })),
    p.should_texture && row("PBR maps", "enable_pbr", h(CheckboxParamInput, {
      checked: !!p.enable_pbr, ariaLabel: "PBR maps", onChange: (v) => setParam("enable_pbr", v),
    })),
    p.should_texture && row("Texture prompt", "texture_prompt", h("input", {
      value: p.texture_prompt, maxLength: 800, placeholder: "Optional: how the texture should look",
      style: { ...inputStyle, width: "100%" }, onChange: (e) => setParam("texture_prompt", e.target.value),
    })),
    row("Topology", "topology", h(CustomSelect, { value: p.topology, options: TOPOLOGY, onChange: (v) => setParam("topology", v) })),
    row("Face count", "target_polycount", h(NumericParamInput, {
      value: p.target_polycount || undefined, placeholder: "Model default", min: 100, max: 300000, step: 1000,
      integer: true, ariaLabel: "Face count",
      onCommit: (v) => setParam("target_polycount", v), onClear: () => setParam("target_polycount", 0),
    })),
    row("Pose", "pose_mode", h(CustomSelect, { value: p.pose_mode, options: POSES, onChange: (v) => setParam("pose_mode", v) })),
    MODEL_CREDITS[p.ai_model] && note(
      `Costs ${MODEL_CREDITS[p.ai_model] + (p.should_texture ? textureCredits() : 0)} credits.`),
    h(NewRunSection, { kind: "multiview", node, canvasId, defaults: MULTI_DEFAULTS, setParam }));
}

registerNodeKind({
  kind: "meshyCanvas.multiview",
  editor: MultiViewEditor,
  meta: {
    label: "Meshy Multi-View to 3D", color: COLOR, category: "Generate",
    description: "Make one textured 3D model (GLB) from two to four pictures of the same object, front first, " +
      "with your Meshy account. For a character you will rig, set pose_mode to t-pose.",
  },
  factory: (position = { x: 0, y: 0 }) => baseNode("meshyCanvas.multiview", "Meshy Multi-View to 3D", position, [
    ...VIEW_PINS.map(([name, label]) => pin(name, "image", "input", { label })),
    pin("mesh", "mesh", "output"),
  ], { ...MULTI_DEFAULTS }),
  traits: { isGeneration: true },
  adapter: {
    handles: ["meshyCanvas.multiview"],
    async run({ node, inputs, signal, onProgress, canvasId, requireReviewedModels, live }) {
      if (live) throw new Error("Run Meshy Multi-View to 3D once, outside the live loop.");
      assertNoLegacyRecoveryParams(node.params);
      const intent = consumeIntent(canvasId, node?.id, paramsSignature(MULTI_DEFAULTS, node.params));
      const made = [];
      const views = {};
      VIEW_PINS.forEach(([name], i) => {
        const value = workerInput(inputs?.[name], made);
        if (value) views[`view${i + 1}`] = value;  // an unwired view is left out, not sent empty
      });
      if (Object.values(views).filter(Boolean).length < 2) {
        throw new Error("Wire two to four views of the same object into Meshy Multi-View to 3D, front first.");
      }
      const params = {
        ...cardParams(MULTI_DEFAULTS, node.params),
        ...cardIdentity(canvasId, node?.id),
        _meshy_start_new_token: intent.startNewToken,
      };
      return runMeshJob("meshy-canvas-multiview", { inputs: views, params },
        { node, signal, onProgress, canvasId, requireReviewedModels }, made);
    },
  },
});

// --- Remesh and Retexture ------------------------------------------------------------------------------------------
// Post-processing cards for a Graph: each takes a mesh on its pin. Remesh needs a model this plugin made (Meshy remeshes
// its own tasks); Retexture takes any mesh, uploading it unless it is an untextured Meshy model.
const REMESH_DEFAULTS = { topology: "quad", target_polycount: 30000 };
const RETEXTURE_DEFAULTS = { texture_prompt: "", ai_model: "meshy-7", enable_pbr: true, texture_resolution: "2k" };
const TEXTURE_MODELS = [
  { value: "meshy-7", label: "Meshy 7 texture (PBR, up to 8K)" },
  { value: "meshy-n1", label: "Meshy N1 texture (from the reference picture alone)" },
];
const RESOLUTIONS = [{ value: "2k", label: "2K" }, { value: "4k", label: "4K" }, { value: "8k", label: "8K" }];

function RemeshEditor({ node, canvasId }) {
  const { setParam, readOnly } = useParamHelpers(canvasId, node.id, node.pins);
  const p = { ...REMESH_DEFAULTS, ...node.params };
  return h("fieldset", { disabled: readOnly, style: { border: 0, padding: 0, margin: 0, display: "grid", gap: 6 } },
    note("Wire a model this Meshy plugin made. Its texture is kept. Costs 5 credits."),
    h(ParamRow, { label: "Topology", paramKey: "topology" },
      h(CustomSelect, { value: p.topology, options: TOPOLOGY, onChange: (v) => setParam("topology", v) })),
    h(ParamRow, { label: "Face count", paramKey: "target_polycount" }, h(NumericParamInput, {
      value: p.target_polycount, min: 100, max: 300000, step: 1000, integer: true, ariaLabel: "Face count",
      onCommit: (v) => setParam("target_polycount", v),
    })),
    h(NewRunSection, { kind: "remesh", node, canvasId, defaults: REMESH_DEFAULTS, setParam }));
}

function RetextureEditor({ node, canvasId }) {
  const { setParam, readOnly } = useParamHelpers(canvasId, node.id, node.pins);
  const p = { ...RETEXTURE_DEFAULTS, ...node.params };
  const n1 = p.ai_model === "meshy-n1";
  return h("fieldset", { disabled: readOnly, style: { border: 0, padding: 0, margin: 0, display: "grid", gap: 6 } },
    note("Wire a mesh into Mesh. Then write a texture prompt or wire a picture into Reference picture, not both. " +
      "Meshy N1 textures from the picture alone."),
    !n1 && h(ParamRow, { label: "Texture prompt", paramKey: "texture_prompt" }, h("textarea", {
      value: p.texture_prompt, rows: 2, maxLength: 800, placeholder: "How the texture should look",
      style: { ...inputStyle, width: "100%", resize: "vertical" }, onChange: (e) => setParam("texture_prompt", e.target.value),
    })),
    h(ParamRow, { label: "Texture model", paramKey: "ai_model" },
      h(CustomSelect, { value: p.ai_model, options: TEXTURE_MODELS, onChange: (v) => setParam("ai_model", v) })),
    unavailable(p.ai_model, TEXTURE_MODELS),
    !n1 && h(ParamRow, { label: "PBR maps", paramKey: "enable_pbr" }, h(CheckboxParamInput, {
      checked: !!p.enable_pbr, ariaLabel: "PBR maps", onChange: (v) => setParam("enable_pbr", v),
    })),
    !n1 && h(ParamRow, { label: "Resolution", paramKey: "texture_resolution" },
      h(CustomSelect, { value: p.texture_resolution, options: RESOLUTIONS, onChange: (v) => setParam("texture_resolution", v) })),
    note(`Costs ${textureCredits(n1 ? "2k" : p.texture_resolution)} credits.`),
    h(NewRunSection, { kind: "retexture", node, canvasId, defaults: RETEXTURE_DEFAULTS, setParam }));
}

// --- Animate -----------------------------------------------------------------------------------------------------------
// Plays actions of Meshy's animation library, in order, or a motion made from words, on a character Meshy Auto-Rig
// made. The library is Meshy's and can differ between plans, so the settings search it through the worker: type a
// search and press Enter, then pick a match to add it. Actions stays editable: ids, names, or "Name (id)" as added.
const ANIMATE_DEFAULTS = { source: "library", actions: "", motion_prompt: "", duration: 4, mode: "prime" };
const ANIMATE_SOURCES = [{ value: "library", label: "Library actions" }, { value: "motion", label: "Describe a motion" }];
const ANIMATE_MODES = [{ value: "prime", label: "Prime (10 credits)" }, { value: "swift", label: "Swift (3 credits)" }];
const MAX_ACTIONS = 10;
const actionList = (text) => String(text || "").split(",").map((s) => s.trim()).filter(Boolean);
// What an Actions entry names, as the worker reads it: an id ("1024" or "Name (1024)"), else a name.
const actionKey = (entry) => {
  const id = /^(\d+)$/.exec(entry) || /\((\d+)\)\s*$/.exec(entry);
  return id ? `#${id[1]}` : entry.toLowerCase();
};

function AnimateEditor({ node, canvasId }) {
  const { setParam, readOnly } = useParamHelpers(canvasId, node.id, node.pins);
  const p = { ...ANIMATE_DEFAULTS, ...node.params };
  const [search, setSearch] = useState("");
  const [library, setLibrary] = useState({ busy: false, message: "", actions: [] });
  const chosen = actionList(p.actions);
  const picked = new Set(chosen.map(actionKey));
  const offered = library.actions.filter((a) => !picked.has(`#${a.id}`) && !picked.has(String(a.name).toLowerCase()));
  const motion = p.source === "motion";
  const row = (label, key, control) => h(ParamRow, { label, paramKey: key }, control);

  async function find() {
    setLibrary({ busy: true, message: "Searching Meshy's animation library…", actions: [] });
    try {
      const result = await runWorkerJob("meshy-canvas-animations", { params: { search: search.trim() } },
        { signal: loadSignal });
      const actions = Array.isArray(result.actions) ? result.actions : [];
      setLibrary({ busy: false, message: actions.length ? "" : "No action matches that search.", actions });
    } catch (error) {
      setLibrary({ busy: false, message: `Could not search the library: ${error?.message ?? error}`, actions: [] });
    }
  }

  function add(id) {
    const action = offered.find((a) => String(a.id) === id);  // an action already in Actions is not offered again
    if (!action || chosen.length >= MAX_ACTIONS) return;
    setParam("actions", [...chosen, `${action.name} (${action.id})`].join(", "));
  }

  const matches = [
    { value: "", label: `Add one of ${offered.length} matches` },
    ...offered.map((a) => ({ value: String(a.id), label: a.category ? `${a.name} · ${a.category}` : a.name })),
  ];
  return h("fieldset", { disabled: readOnly, style: { border: 0, padding: 0, margin: 0, display: "grid", gap: 6 } },
    note("Wire a character Meshy Auto-Rig made into Character."),
    row("Source", "source", h(CustomSelect, { value: p.source, options: ANIMATE_SOURCES, onChange: (v) => setParam("source", v) })),
    !motion && row("Search", "search", h("input", {
      value: search, placeholder: "dance, wave, jump… then press Enter", style: { ...inputStyle, width: "100%" },
      onChange: (e) => setSearch(e.target.value),
      onKeyDown: (e) => {
        if (e.key !== "Enter" || library.busy) return;
        e.preventDefault();
        find();
      },
    })),
    !motion && offered.length > 0 && row("Matches", "matches",
      h(CustomSelect, { value: "", options: matches, onChange: add })),
    !motion && library.message && note(library.message),
    !motion && row("Actions", "actions", h("input", {
      value: p.actions, placeholder: "Picked actions, played in order", style: { ...inputStyle, width: "100%" },
      onChange: (e) => setParam("actions", e.target.value),
    })),
    !motion && note(`${chosen.length} of ${MAX_ACTIONS} actions, 3 credits each. ` +
      "Running it again with the same actions is free for 30 days."),
    motion && row("Motion", "motion_prompt", h("textarea", {
      value: p.motion_prompt, rows: 2, maxLength: 400, placeholder: "a person jumps twice and waves",
      style: { ...inputStyle, width: "100%", resize: "vertical" }, onChange: (e) => setParam("motion_prompt", e.target.value),
    })),
    motion && row("Length (seconds)", "duration", h(NumericParamInput, {
      value: p.duration, min: 2, max: 10, step: 0.5, ariaLabel: "Length in seconds",
      onCommit: (v) => setParam("duration", v),
    })),
    motion && row("Mode", "mode", h(CustomSelect, { value: p.mode, options: ANIMATE_MODES, onChange: (v) => setParam("mode", v) })),
    motion && note(`Making the motion costs ${p.mode === "swift" ? 3 : 10} credits, and playing it on the character 3 more.`),
    h(NewRunSection, { kind: "animate", node, canvasId, defaults: ANIMATE_DEFAULTS, setParam }));
}

const POST = [
  {
    kind: "meshyCanvas.remesh", label: "Meshy Remesh", schema: "meshy-canvas-remesh", editor: RemeshEditor,
    defaults: REMESH_DEFAULTS, pins: [pin("mesh", "mesh", "input"), pin("output", "mesh", "output")],
    description: "Rebuild a Meshy model this plugin made at a face count (100 to 300,000) and topology (triangles or " +
      "quads), keeping its texture. Running it again on the same model and settings is free for 30 days.",
  },
  {
    kind: "meshyCanvas.retexture", label: "Meshy Retexture", schema: "meshy-canvas-retexture", editor: RetextureEditor,
    defaults: RETEXTURE_DEFAULTS,
    pins: [pin("mesh", "mesh", "input"), pin("image", "image", "input", { label: "Reference picture" }), pin("output", "mesh", "output")],
    description: "Give a mesh a new texture from a prompt or a reference picture, with your Meshy account.",
  },
  {
    kind: "meshyCanvas.animate", label: "Meshy Animate", schema: "meshy-canvas-animate", editor: AnimateEditor,
    defaults: ANIMATE_DEFAULTS,
    pins: [pin("mesh", "mesh", "input", { label: "Character" }), pin("output", "mesh", "output")],
    description: "Make a character Meshy Auto-Rig made move, as one animated GLB: up to 10 actions of Meshy's " +
      "animation library played in order (3 credits each), or a motion described in words, 2 to 10 seconds " +
      "(10 credits, or 3 with Swift, plus 3 to play it).",
  },
];

for (const card of POST) {
  registerNodeKind({
    kind: card.kind,
    editor: card.editor,
    meta: { label: card.label, color: COLOR, category: "Geometry", description: card.description },
    factory: (position = { x: 0, y: 0 }) => baseNode(card.kind, card.label, position,
      card.pins.map((p) => ({ ...p })), { ...card.defaults }),
    traits: { isGeneration: true },
    adapter: {
      handles: [card.kind],
      async run(run) {
        if (run.live) throw new Error(`Run ${card.label} once, outside the live loop.`);
        assertNoLegacyRecoveryParams(run.node?.params);
        const intent = consumeIntent(run.canvasId, run.node?.id, paramsSignature(card.defaults, run.node.params));
        const made = [];
        const mesh = workerInput(run.inputs?.mesh, made);
        if (!mesh) throw new Error(`Wire a mesh into ${card.label}.`);
        const image = workerInput(run.inputs?.image, made);
        const inputs = image ? { mesh, image } : { mesh };
        const params = {
          ...cardParams(card.defaults, run.node.params),
          ...cardIdentity(run.canvasId, run.node?.id),
          _meshy_start_new_token: intent.startNewToken,
        };
        return runMeshJob(card.schema, { inputs, params }, run, made);
      },
    },
  });
}

// --- Manual Task Recovery ------------------------------------------------------------------------------------------
function RecoverEditor({ node, canvasId }) {
  const { readOnly } = useParamHelpers(canvasId, node.id, node.pins);
  const intent = useCardIntent(canvasId, node.id);
  const key = intentKey(canvasId, node.id);
  const [view, setView] = useState(null);
  const runs = view?.key === key ? view : intent.view ?? { recent: false, busy: false, message: "", items: [] };
  const setRuns = (value) => setView({ ...value, key });
  const [requests] = useState(() => ({ current: 0 }));
  useEffect(() => () => { requests.current++; }, [canvasId, node.id]);
  const generation = requests.current;
  const selectedId = intent.recoveryId;
  const selected = runs.items.find((item) => item.id === selectedId);
  const row = (label, key, control) => h(ParamRow, { label, paramKey: key }, control);

  function updateIntent(patch) {
    if (runs.busy || requests.current !== generation) return;
    const id = patch.recoveryId ?? selectedId;
    const item = runs.items.find((row) => row.id === id);
    if (!item) {
      clearIntent(canvasId, node.id);
      return;
    }
    setIntent(canvasId, node.id, { ...patch, view: { ...runs, items: [item] } });
  }

  async function refresh(recent) {
    if (runs.busy || requests.current !== generation) return;
    const request = ++requests.current;
    clearIntent(canvasId, node.id);
    setRuns({ recent, busy: true, message: "", items: [] });
    try {
      const result = await runTaskListJob({ card_kind: recent ? "recent" : "all" });
      if (requests.current !== request) return;
      if (!Array.isArray(result?.runs) || recent !== (result.recent === true)
          || (recent && result.runs.some((item) => !/^recent:[a-f0-9]{64}:[a-f0-9]{64}$/.test(item?.id)))) {
        throw new Error("Missing Meshy task list. Try refreshing.");
      }
      const empty = recent ? "No recent results saved for this account."
        : result.text || "No unfinished tasks saved for this account.";
      setRuns({ recent, busy: false, message: result.runs.length ? "" : empty, items: result.runs });
    } catch (error) {
      if (requests.current !== request) return;
      setRuns({ recent, busy: false, items: [],
        message: recent ? "Could not list recent results. Check your sign-in and local file access."
          : `Could not list unfinished tasks: ${error?.message ?? error}` });
    }
  }

  const options = [
    { value: "", label: runs.recent ? "Select a recent result" : "Select an unfinished Meshy task" },
    ...runs.items.map((item) => ({ value: item.id, label: item.label })),
  ];

  return h("fieldset", { disabled: readOnly || runs.busy, style: { border: 0, padding: 0, margin: 0, display: "grid", gap: 6 } },
    note(runs.recent
      ? "Download a previous result for this account without starting a paid step. Times show when the result step started."
      : "Lists unfinished tasks saved locally for the currently signed-in Meshy account only. " +
        "Recovery fetches only the selected task and never starts a new paid first step."),
    row(runs.recent ? "Recent results" : "Unfinished tasks", "refresh", h("button", {
      type: "button", style: buttonStyle, disabled: runs.busy, onClick: () => refresh(runs.recent),
    }, runs.busy ? "Loading…" : runs.recent ? "Refresh recent results" : "Refresh unfinished tasks")),
    row("View", "recent_results", h("button", {
      type: "button", style: buttonStyle, disabled: runs.busy, "aria-expanded": runs.recent,
      onClick: () => refresh(!runs.recent),
    }, runs.recent ? "Back to unfinished tasks" : "Show recent results")),
    row(runs.recent ? "Result" : "Saved task", "recovery_record_id", h(CustomSelect, {
      value: selectedId,
      options,
      onChange: (v) => updateIntent({
        recoveryId: runs.items.some((item) => item.id === v) ? v : "",
        allowNextStep: false,
        nextStepRecordId: "",
        nextStepToken: "",
      }),
    })),
    runs.message && note(runs.message),
    !runs.recent && selectedId && row("Selected ID", "selected_id", h("input", {
      value: selectedId,
      readOnly: true,
      style: { ...inputStyle, width: "100%" },
    })),
    !runs.recent && selected && note(
      `${selected.type_label} · ${selected.created_at} · ${selected.status_label}` +
      (selected.detail ? ` · ${selected.detail}` : "")),
    selected?.output_kind === "image" && note(
      "To place a recovered image directly into a built-in Meshy Image card, paste Selected ID into its " +
      "Recover saved task ID field, or run this card to download the image."),
    selected?.result_unknown && note(
      "Meshy has not confirmed whether this request started. Check https://www.meshy.ai/workspace first; " +
      "nothing will be resent automatically."),
    !runs.recent && selected?.awaiting_next_step && note("The next step costs credits. Approval is for one run only."),
    !runs.recent && selected?.awaiting_next_step && row(
      "Approve next paid step", "allow_next_paid_step", h(CheckboxParamInput, {
        checked: !!(intent.allowNextStep && intent.nextStepRecordId === selectedId && intent.nextStepToken),
        ariaLabel: "Approve next paid step (this run only)",
        onChange: (v) => updateIntent(v
          ? { allowNextStep: true, approvedAt: Date.now(), nextStepRecordId: selectedId, nextStepToken: oneShotNonce() }
          : { allowNextStep: false, nextStepRecordId: "", nextStepToken: "" }),
      })));
}

// Canvas keeps the primary image active and stores sibling artifacts as separate history versions.
function recoveredOutput({ asset, assets, receipt, text } = {}) {
  const invalid = new Error("Meshy returned invalid recovered output. Refresh and retry the saved task.");
  if (typeof text !== "string" || !text.trim() || typeof receipt !== "string" || typeof asset !== "string") {
    throw invalid;
  }
  if (/^mesh:[a-f0-9]{64}$/.test(receipt) && /\.glb$/i.test(asset)) {
    return { outputFilePaths: { "output.glb": asset }, outputValues: { text } };
  }
  let files;
  try {
    files = JSON.parse(assets);
  } catch {
    throw invalid;
  }
  const { count, paths } = files ?? {};
  const image = /^image:(?:([1-9]\d*):)?[a-f0-9]{64}$/.exec(receipt);
  if (!image || !Array.isArray(paths) || !count || paths.length !== count || paths[0] !== asset ||
      (image[1] && Number(image[1]) !== count)) throw invalid;
  const directory = asset.slice(0, Math.max(asset.lastIndexOf("/"), asset.lastIndexOf("\\")) + 1);
  const versions = paths.map((file, index) => {
    if (typeof file !== "string" || !directory || !file.startsWith(directory)) throw invalid;
    const name = /^meshy-image-(\d+)(\.(?:png|jpe?g|webp))$/i.exec(file.slice(directory.length));
    if (!name || name[1] !== String(index + 1)) throw invalid;
    return { outputFilePaths: { ["image" + name[2]]: file }, outputValues: { image: file, text } };
  });
  const [primary, ...others] = versions;
  if (others.length) primary.additionalArtifacts = others;
  return primary;
}

registerNodeKind({
  kind: "meshyCanvas.recover",
  editor: RecoverEditor,
  meta: {
    label: "Meshy Recover Task", color: COLOR, category: "Custom",
    description: "Select and finish an interrupted Meshy task saved for your current account without paying for " +
      "a new first step. Works for all eight Meshy card types.",
  },
  factory: (position = { x: 0, y: 0 }) => baseNode("meshyCanvas.recover", "Meshy Recover Task", position,
    [pin("mesh", "mesh", "output"), pin("image", "image", "output"), pin("text", "text", "output")], {}),
  traits: { isGeneration: true, canvasPlacement: true },
  adapter: {
    handles: ["meshyCanvas.recover"],
    async run({ node, signal, onProgress, canvasId, requireReviewedModels, live }) {
      if (live) throw new Error("Run Meshy Recover Task once, outside the live loop.");
      const intent = consumeIntent(canvasId, node?.id);
      if (!intent.recoveryId) throw new Error("Refresh and select an unfinished Meshy task or a recent result first.");
      const recent = intent.recoveryId.startsWith("recent:");
      // A recent selection is single-use, even on double-click, cancellation or account change.
      if (recent) clearIntent(canvasId, node.id);
      const result = await runWorkerJob("meshy-canvas-recover", {
        params: ephemeralWorkerFields(intent),
      }, { signal, onProgress, canvasId, nodeId: node.id, requireReviewedModels });
      const out = recoveredOutput(result ?? {});
      if (signal?.aborted) throw new Error("Meshy recovery stopped before delivery.");
      const ack = await runTaskListJob({
        delivered_id: intent.recoveryId, delivery_receipt: result.receipt,
      }, signal);
      if (ack?.delivered !== true) throw new Error("Could not confirm Meshy recovery. Retry the selected task.");
      if (!recent) clearRecoveredIntent(canvasId, node?.id, intent.recoveryId);
      return out;
    },
  },
});

// --- Sign In and Account Status ------------------------------------------------------------------------------------
const CARDS = {
  login: {
    label: "Meshy Sign In",
    description: "Sign in to your Meshy account in the browser, so Meshy cards can generate with your credits.",
  },
  status: {
    label: "Meshy Account Status",
    description: "Shows whether this computer is signed in to Meshy, your Meshy credit balance and the downloads " +
      "you have left.",
  },
};

for (const [op, card] of Object.entries(CARDS)) {
  const kind = `meshyCanvas.${op}`;
  registerNodeKind({
    kind,
    // A card runs on a canvas only when its kind has an editor too. These cards have no settings, so it explains them.
    editor: () => note(card.description),
    meta: { label: card.label, color: COLOR, category: "Custom", description: card.description },
    factory: (position = { x: 0, y: 0 }) => baseNode(kind, card.label, position, [pin("text", "text", "output")], {}),
    traits: { isGeneration: true, canvasPlacement: true },
    adapter: {
      handles: [kind],
      async run({ node, signal, onProgress, canvasId, requireReviewedModels, live }) {
        if (live) throw new Error(`Run ${card.label} once, outside the live loop.`);
        const result = await runWorkerJob(`meshy-canvas-${op}`, { inputs: {}, params: {} },
          { signal, onProgress, canvasId, nodeId: node.id, requireReviewedModels });
        return { outputValues: { text: result.text } };
      },
    },
  });
}
