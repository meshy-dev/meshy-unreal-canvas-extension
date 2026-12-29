import { createElement as h, useState } from "react";
import {
  registerNodeKind, baseNode, pin, runWorkerJob, loadSignal,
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
  style: { margin: 0, fontSize: 12, lineHeight: 1.5, color: "var(--color-text-secondary)" },
}, text);

const buttonStyle = {
  ...inputStyle,
  cursor: "pointer",
  padding: "4px 10px",
  fontSize: 12,
};

const RECOVERY_DEFAULTS = { recovery_record_id: "", start_new: false, allow_next_paid_step: false };

function hostId(value) {
  return typeof value === "string" && value.trim() ? value.trim() : "";
}

// Reusable manual-recovery controls for custom cards: lists only unfinished tasks saved for the current
// signed-in account and site, lets the user pick one explicitly, and separates recovery from starting anew.
function RecoverySection({ kind, node, canvasId, p, setParam, autoResume = false, multiStep = false }) {
  const [runs, setRuns] = useState({ busy: false, loaded: false, message: "", items: [] });
  const selectedId = String(p.recovery_record_id || "").trim();
  const selected = runs.items.find((item) => item.id === selectedId);
  const row = (label, key, control) => h(ParamRow, { label, paramKey: key }, control);

  async function refresh() {
    setRuns((prev) => ({ ...prev, busy: true, message: "Checking unfinished tasks for this account…" }));
    try {
      const result = await runWorkerJob("meshy-canvas-runs", { params: { kind } }, { canvasId, nodeId: node.id });
      const items = Array.isArray(result.runs) ? result.runs : [];
      setRuns({
        busy: false,
        loaded: true,
        message: items.length ? "" : (result.text || "No unfinished tasks for this account."),
        items,
      });
    } catch (error) {
      setRuns({
        busy: false,
        loaded: true,
        message: `Could not list unfinished tasks: ${error?.message ?? error}`,
        items: [],
      });
    }
  }

  const options = [
    { value: "", label: autoResume ? "Automatic (resume this card, else new)" : "Start a new generation" },
    ...runs.items.map((item) => ({ value: item.id, label: item.label || `${item.type_label} · ${item.id}` })),
  ];
  if (selectedId && !runs.items.some((item) => item.id === selectedId)) {
    options.push({ value: selectedId, label: `Saved task (${selectedId})` });
  }

  return h("div", { style: { display: "grid", gap: 6, marginTop: 4, paddingTop: 6, borderTop: "1px solid var(--color-border, #333)" } },
    row("Unfinished tasks", "recovery_refresh", h("button", {
      type: "button",
      style: buttonStyle,
      disabled: runs.busy,
      onClick: refresh,
    }, runs.busy ? "Checking…" : "Refresh unfinished tasks")),
    row("Recovery", "recovery_record_id", h(CustomSelect, {
      value: selectedId,
      options,
      onChange: (v) => {
        setParam("recovery_record_id", v);
        if (v) setParam("start_new", false);
        else setParam("allow_next_paid_step", false);
      },
    })),
    runs.message && note(runs.message),
    selected?.result_unknown && note(
      "Meshy has not confirmed whether this request started. Check https://www.meshy.ai/workspace first; " +
      "running recovery will not resend a billable create request."),
    selectedId && multiStep && (!selected || selected.awaiting_next_step) && row(
      "Approve next paid step", "allow_next_paid_step", h(CheckboxParamInput, {
        checked: !!p.allow_next_paid_step,
        ariaLabel: "Approve next paid step",
        onChange: (v) => setParam("allow_next_paid_step", v),
      })),
    !selectedId && row("Start new if unfinished exists", "start_new", h(CheckboxParamInput, {
      checked: !!p.start_new,
      ariaLabel: "Start new if unfinished exists",
      onChange: (v) => setParam("start_new", v),
    })),
    selectedId && note("Manual recovery fetches only the selected saved task and never creates a new first step."));
}

// --- Text to 3D ------------------------------------------------------------------------------------------------------
// Canvas 0.21's Mesh card hands a plugin worker one source image and nothing else, so text to 3D is a card of its own.
// On a canvas a card has no pins and runs from its settings; in a graph, a wired prompt replaces the typed one.
const TEXT_DEFAULTS = {
  prompt: "", ai_model: "latest", should_texture: true, enable_pbr: false, texture_prompt: "",
  topology: "triangle", target_polycount: 0, pose_mode: "none", geometry_resolution: "standard",
  ...RECOVERY_DEFAULTS,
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
    h(RecoverySection, { kind: "text", node, canvasId, p, setParam, autoResume: true, multiStep: true }));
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
      const recoveryId = String(node.params?.recovery_record_id ?? "").trim();
      const wired = typeof inputs?.prompt === "string" ? inputs.prompt.trim() : "";
      const prompt = wired || String(node.params.prompt ?? "").trim();
      if (!recoveryId && !prompt) throw new Error("Write a prompt for Meshy in the card's settings.");
      const baseParams = textParamsFor({ ...TEXT_DEFAULTS, ...node.params, prompt });
      delete baseParams._meshy_canvas_id;
      delete baseParams._meshy_node_id;
      const result = await runWorkerJob("meshy-canvas-text",
        {
          params: {
            ...baseParams,
            _meshy_canvas_id: hostId(canvasId),
            _meshy_node_id: hostId(node?.id),
          },
        },
        { signal, onProgress, canvasId, nodeId: node.id, requireReviewedModels });
      if (!result.mesh) throw new Error("Meshy returned no model.");
      return { outputFilePaths: { "output.glb": result.mesh } };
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
  ...RECOVERY_DEFAULTS,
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
    h(RecoverySection, { kind: "multiview", node, canvasId, p, setParam }));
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
      const recoveryId = String(node.params?.recovery_record_id ?? "").trim();
      const made = [];
      const views = {};
      VIEW_PINS.forEach(([name], i) => {
        const value = workerInput(inputs?.[name], made);
        if (value) views[`view${i + 1}`] = value;  // an unwired view is left out, not sent empty
      });
      if (!recoveryId && Object.values(views).filter(Boolean).length < 2) {
        throw new Error("Wire two to four views of the same object into Meshy Multi-View to 3D, front first.");
      }
      return runMeshJob("meshy-canvas-multiview", { inputs: views, params: { ...MULTI_DEFAULTS, ...node.params } },
        { node, signal, onProgress, canvasId, requireReviewedModels }, made);
    },
  },
});

// --- Remesh and Retexture ------------------------------------------------------------------------------------------
// Post-processing cards for a Graph: each takes a mesh on its pin. Remesh needs a model this plugin made (Meshy remeshes
// its own tasks); Retexture takes any mesh, uploading it unless it is an untextured Meshy model.
const REMESH_DEFAULTS = { topology: "quad", target_polycount: 30000, ...RECOVERY_DEFAULTS };
const RETEXTURE_DEFAULTS = { texture_prompt: "", ai_model: "meshy-7", enable_pbr: true, texture_resolution: "2k", ...RECOVERY_DEFAULTS };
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
    h(RecoverySection, { kind: "remesh", node, canvasId, p, setParam }));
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
    h(RecoverySection, { kind: "retexture", node, canvasId, p, setParam }));
}

// --- Animate -----------------------------------------------------------------------------------------------------------
// Plays actions of Meshy's animation library, in order, or a motion made from words, on a character Meshy Auto-Rig
// made. The library is Meshy's and can differ between plans, so the settings search it through the worker: type a
// search and press Enter, then pick a match to add it. Actions stays editable: ids, names, or "Name (id)" as added.
const ANIMATE_DEFAULTS = { source: "library", actions: "", motion_prompt: "", duration: 4, mode: "prime", ...RECOVERY_DEFAULTS };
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
        { canvasId, nodeId: node.id });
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
    h(RecoverySection, { kind: "animate", node, canvasId, p, setParam, multiStep: true }));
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
        const recoveryId = String(run.node.params?.recovery_record_id ?? "").trim();
        const made = [];
        const mesh = workerInput(run.inputs?.mesh, made);
        if (!recoveryId && !mesh) throw new Error(`Wire a mesh into ${card.label}.`);
        const image = workerInput(run.inputs?.image, made);
        const inputs = mesh ? (image ? { mesh, image } : { mesh }) : {};
        return runMeshJob(card.schema,
          { inputs, params: { ...card.defaults, ...run.node.params } }, run, made);
      },
    },
  });
}

// --- Manual Task Recovery ------------------------------------------------------------------------------------------
const RECOVER_DEFAULTS = { recovery_record_id: "", allow_next_paid_step: false };

function RecoverEditor({ node, canvasId }) {
  const { setParam, readOnly } = useParamHelpers(canvasId, node.id, node.pins);
  const p = { ...RECOVER_DEFAULTS, ...node.params };
  const [runs, setRuns] = useState({ busy: false, loaded: false, message: "", items: [] });
  const selectedId = String(p.recovery_record_id || "").trim();
  const selected = runs.items.find((item) => item.id === selectedId);
  const row = (label, key, control) => h(ParamRow, { label, paramKey: key }, control);

  async function refresh() {
    setRuns((prev) => ({ ...prev, busy: true, message: "Loading unfinished tasks for this account…" }));
    try {
      const result = await runWorkerJob("meshy-canvas-runs", { params: { kind: "all" } }, { canvasId, nodeId: node.id });
      const items = Array.isArray(result.runs) ? result.runs : [];
      setRuns({
        busy: false,
        loaded: true,
        message: items.length ? "" : (result.text || "No unfinished tasks saved for this account."),
        items,
      });
    } catch (error) {
      setRuns({
        busy: false,
        loaded: true,
        message: `Could not list unfinished tasks: ${error?.message ?? error}`,
        items: [],
      });
    }
  }

  const options = [
    { value: "", label: "Select an unfinished Meshy task" },
    ...runs.items.map((item) => ({ value: item.id, label: item.label || `${item.type_label} · ${item.id}` })),
  ];
  if (selectedId && !runs.items.some((item) => item.id === selectedId)) {
    options.push({ value: selectedId, label: `Saved task (${selectedId})` });
  }

  return h("fieldset", { disabled: readOnly, style: { border: 0, padding: 0, margin: 0, display: "grid", gap: 6 } },
    note("Lists unfinished tasks saved locally for the currently signed-in Meshy account only. " +
      "Recovery fetches only the selected task and never starts a new paid first step."),
    row("Unfinished tasks", "refresh", h("button", {
      type: "button",
      style: buttonStyle,
      disabled: runs.busy,
      onClick: refresh,
    }, runs.busy ? "Loading…" : "Refresh unfinished tasks")),
    row("Saved task", "recovery_record_id", h(CustomSelect, {
      value: selectedId,
      options,
      onChange: (v) => {
        setParam("recovery_record_id", v);
        setParam("allow_next_paid_step", false);
      },
    })),
    runs.message && note(runs.message),
    selectedId && row("Selected ID", "selected_id", h("input", {
      value: selectedId,
      readOnly: true,
      style: { ...inputStyle, width: "100%" },
    })),
    selected && note(
      `${selected.type_label} · ${selected.created_at} · ${selected.status_label}` +
      (selected.detail ? ` · ${selected.detail}` : "")),
    selected?.output_kind === "image" && note(
      "To place a recovered image directly into a built-in Meshy Image card, paste Selected ID into its " +
      "Recover saved task ID field, or run this card to download the image."),
    selected?.result_unknown && note(
      "Meshy has not confirmed whether this request started. Check https://www.meshy.ai/workspace first; " +
      "nothing will be resent automatically."),
    selectedId && (!selected || selected.awaiting_next_step) && row(
      "Approve next paid step", "allow_next_paid_step", h(CheckboxParamInput, {
        checked: !!p.allow_next_paid_step,
        ariaLabel: "Approve next paid step",
        onChange: (v) => setParam("allow_next_paid_step", v),
      })));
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
    [pin("mesh", "mesh", "output"), pin("image", "image", "output"), pin("text", "text", "output")],
    { ...RECOVER_DEFAULTS }),
  traits: { isGeneration: true, canvasPlacement: true },
  adapter: {
    handles: ["meshyCanvas.recover"],
    async run({ node, signal, onProgress, canvasId, requireReviewedModels, live }) {
      if (live) throw new Error("Run Meshy Recover Task once, outside the live loop.");
      const recoveryId = String(node.params?.recovery_record_id ?? "").trim();
      if (!recoveryId) throw new Error("Refresh and select an unfinished Meshy task first.");
      const result = await runWorkerJob("meshy-canvas-recover", {
        params: {
          recovery_record_id: recoveryId,
          allow_next_paid_step: !!node.params?.allow_next_paid_step,
        },
      }, { signal, onProgress, canvasId, nodeId: node.id, requireReviewedModels });
      const out = {};
      if (result.mesh) out.outputFilePaths = { "output.glb": result.mesh };
      else if (result.image) {
        const name = String(result.image).split(/[\\/]/).pop() || "output.png";
        out.outputFilePaths = { [name]: result.image };
      }
      if (result.text) out.outputValues = { text: result.text };
      if (!out.outputFilePaths && !out.outputValues) throw new Error("Meshy returned no recovered output.");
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
