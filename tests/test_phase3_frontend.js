// Portable regression tests for Phase 3 frontend safety, recovery, and persistence.
const assert = require("assert");
const fs = require("fs");
const path = require("path");
const vm = require("vm");

const appPath = path.resolve(__dirname, "../ui/web/app.js");
const src = fs.readFileSync(appPath, "utf8");

function makeElement(tag = "div") {
  const classes = new Set();
  const attrs = new Map();
  const el = {
    tagName: String(tag).toUpperCase(),
    id: "",
    textContent: "",
    innerHTML: "",
    value: "",
    checked: false,
    disabled: false,
    hidden: false,
    open: false,
    dataset: {},
    style: { setProperty() {} },
    children: [],
    parentNode: null,
    classList: {
      add: (...cs) => cs.forEach(c => classes.add(c)),
      remove: (...cs) => cs.forEach(c => classes.delete(c)),
      toggle: (c, force) => {
        const next = force === undefined ? !classes.has(c) : !!force;
        if (next) classes.add(c); else classes.delete(c);
        return next;
      },
      contains: c => classes.has(c)
    },
    setAttribute(k, v) { attrs.set(k, String(v)); },
    getAttribute(k) { return attrs.get(k); },
    append(...nodes) {
      for (const n of nodes) {
        if (!n) continue;
        if (typeof n === "string") this.children.push({ textContent: n, remove() {} });
        else { n.parentNode = this; this.children.push(n); }
      }
    },
    insertBefore(node, ref) {
      if (node.parentNode) node.remove();
      node.parentNode = this;
      const idx = ref ? this.children.indexOf(ref) : -1;
      if (idx >= 0) this.children.splice(idx, 0, node);
      else this.children.push(node);
    },
    remove() {
      if (this.parentNode) {
        const i = this.parentNode.children.indexOf(this);
        if (i >= 0) this.parentNode.children.splice(i, 1);
        this.parentNode = null;
      }
    },
    replaceChildren(...nodes) {
      for (const c of this.children) c.parentNode = null;
      this.children = [];
      this.append(...nodes);
    },
    querySelector(sel) {
      const m = sel.match(/option\[value="([^"]+)"\]/);
      if (m) return this._options?.[m[1]] || null;
      return null;
    },
    addEventListener() {},
    removeEventListener() {},
    scrollTo() {},
    closest: () => null,
    showModal() { this.open = true; },
    close() { this.open = false; },
    click() { this._clicked = true; if (typeof this.onclick === "function") this.onclick(); }
  };
  Object.defineProperty(el, "firstChild", { get: () => el.children[0] || null });
  Object.defineProperty(el, "lastChild", { get: () => el.children[el.children.length - 1] || null });
  Object.defineProperty(el, "className", {
    get: () => Array.from(classes).join(" "),
    set: v => { classes.clear(); String(v || "").split(/\s+/).filter(Boolean).forEach(c => classes.add(c)); }
  });
  return el;
}

function makeHarness({ showDirectoryPicker, showSaveFilePicker, fetchImpl, kernelOverrides } = {}) {
  const els = new Map();
  const getEl = id => {
    if (!els.has(id)) {
      const e = makeElement(id === "fileMode" || id === "trMode" ? "select" : "div");
      e.id = id;
      if (id === "fileMode" || id === "trMode") {
        e._options = { quality: makeElement("option"), live: makeElement("option") };
        e.value = "quality";
      }
      if (id === "fileAsrMode") e.value = "quality";
      if (id === "fileEncoding") e.value = "utf-8";
      if (id === "fileUseGlossary") e.checked = false;
      els.set(id, e);
    }
    return els.get(id);
  };
  const createdDownloads = [];
  const doc = {
    hidden: false,
    body: makeElement("body"),
    getElementById: getEl,
    querySelector: () => makeElement("div"),
    querySelectorAll: () => [],
    createElement: tag => {
      const e = makeElement(tag);
      if (String(tag).toLowerCase() === "a") {
        const origClick = e.click.bind(e);
        e.click = () => { createdDownloads.push({ href: e.href, download: e.download }); origClick(); };
      }
      return e;
    },
    addEventListener() {}
  };
  const toasts = [];
  let kernelCallbacks = null;
  const savedPrefsPatches = [];
  const kernel = Object.assign({
    connect() {},
    disconnect() {},
    retry() {},
    listJobs: async () => ({ jobs: [] }),
    getJobItems: async () => ({ items: [{ id: 1, line_number: 1, ja: "テスト", zh_tw: "測試" }], total: 1, unit_label: "句" }),
    getOverlayPrefs: async () => ({ style: "cinema", theme: "cyan_yellow", original_first: false, show_original: false }),
    saveOverlayPrefs: async patch => { savedPrefsPatches.push(patch); return patch; },
    getTelemetry: async () => ({ speed: { chars_per_sec: 12, vram_status: [{ name: "m", gpu_pct: 65 }] }, gpu: { available: false } }),
    uploadJob: async () => ({ id: "j1", status: "queued" }),
    cancelJob: async () => ({}),
    cancelAllJobs: async () => ({}),
    openJobFolder: async () => ({})
  }, kernelOverrides || {});

  const timers = [];
  const ctx = {
    console, Date, Math, Set, Map, Array, Object, String, Number, Boolean, RegExp, JSON, Error, Promise,
    AbortController,
    URL: { createObjectURL: () => "blob:mock", revokeObjectURL() {} },
    Blob: class MockBlob { constructor(parts) { this.parts = parts; } },
    crypto: { randomUUID: () => Math.random().toString(16).slice(2).padEnd(16, "0") + "1234567890abcdef" },
    localStorage: { getItem: () => null, setItem() {} },
    document: doc,
    location: { protocol: "http:" },
    window: {
      location: { protocol: "http:" },
      addEventListener() {},
      createKernel(cbs) { kernelCallbacks = cbs; return kernel; },
      showDirectoryPicker,
      showSaveFilePicker
    },
    fetch: fetchImpl || (async () => ({ ok: true, blob: async () => "content" })),
    setTimeout: (cb, ms) => { const id = timers.length + 1; timers.push({ id, cb, ms, cleared: false }); return id; },
    clearTimeout: id => { const t = timers.find(x => x.id === id); if (t) t.cleared = true; },
    toast: msg => toasts.push(msg),
    matchMedia: () => ({ matches: false })
  };
  ctx.window.document = doc;
  vm.createContext(ctx);
  vm.runInContext(src, ctx, { filename: "app.js" });
  const bringOnline = healthSnap => {
    kernelCallbacks.onStatus({ running: false, starting: false });
    kernelCallbacks.onConnection({ api: "online", ws: "online" });
    if (healthSnap) kernelCallbacks.onHealth(healthSnap);
  };
  return { ctx, els, getEl, kernel, kernelCallbacks, bringOnline, timers, toasts, savedPrefsPatches, createdDownloads };
}

async function flush() {
  for (let i = 0; i < 10; i++) await Promise.resolve();
}

function makeWinDir(label, { foldSigma = false } = {}) {
  const files = new Map();
  const subdirs = new Map();
  const keyOf = name => {
    let k = String(name).toLowerCase();
    if (foldSigma) k = k.replace(/ς|σ|Σ/g, "σ");
    return k;
  };
  const api = {
    name: label,
    _files: files,
    _subdirs: subdirs,
    async *entries() {
      for (const [k, v] of files.entries()) yield [v.actualName, { kind: "file", key: k }];
      for (const [k, v] of subdirs.entries()) yield [v.name, { kind: "directory", key: k }];
    },
    async getDirectoryHandle(name, { create = false } = {}) {
      const k = keyOf(name);
      if (files.has(k)) { const e = new Error("mismatch"); e.name = "TypeMismatchError"; throw e; }
      if (!subdirs.has(k)) {
        if (!create) { const e = new Error("missing"); e.name = "NotFoundError"; throw e; }
        subdirs.set(k, makeWinDir(name, { foldSigma }));
      }
      return subdirs.get(k);
    },
    async getFileHandle(name, { create = false } = {}) {
      const k = keyOf(name);
      if (subdirs.has(k)) { const e = new Error("mismatch"); e.name = "TypeMismatchError"; throw e; }
      if (!files.has(k)) {
        if (!create) { const e = new Error("missing"); e.name = "NotFoundError"; throw e; }
      }
      return {
        async createWritable() {
          let buf = null;
          return {
            async write(b) { buf = b; },
            async abort() { buf = null; },
            async close() { files.set(k, { actualName: name, content: buf }); }
          };
        }
      };
    }
  };
  return api;
}

async function testR3_1_SubfolderToctouAndGreekSigma() {
  // 1. Subfolder export keeps root user files completely untouched + handles TOCTOU + Greek Sigma collision
  const root = makeWinDir("USER_DIR", { foldSigma: true });
  root._files.set("a.zh_tw.txt", { actualName: "a.zh_tw.txt", content: "ORIGINAL_USER_WORK" });

  let fetchIdx = 0;
  const h = makeHarness({
    showDirectoryPicker: async () => root,
    fetchImpl: async () => {
      fetchIdx++;
      // Simulate another app dropping a colliding file inside the active export dir during fetch()
      const sub = Array.from(root._subdirs.values())[0];
      if (fetchIdx === 1 && sub) {
        sub._files.set("aσ1.zh_tw.txt", { actualName: "AΣ1.zh_tw.txt", content: "EXTERNAL_SIGMA" });
      }
      return { ok: true, blob: async () => `EXPORT_${fetchIdx}` };
    },
    kernelOverrides: {
      listJobs: async () => ({
        jobs: [{
          id: "j1", status: "completed", filename: "a.srt",
          outputs: [
            { label: "TXT1", filename: "aσ1.zh_tw.txt", url: "/1" },
            { label: "TXT2", filename: "AΣ1.zh_tw.txt", url: "/2" }
          ]
        }]
      })
    }
  });
  h.bringOnline({ instance_id: "i1", translator: { live_endpoint_sig: "s1", quality_endpoint_sig: "q1" } });
  await flush();
  await h.getEl("fileSaveAllDir").onclick();
  assert.strictEqual(root._files.get("a.zh_tw.txt").content, "ORIGINAL_USER_WORK");
  assert.strictEqual(root._subdirs.size, 1, "expected unique export subfolder");
  const sub = Array.from(root._subdirs.values())[0];
  assert.strictEqual(sub._files.get("aσ1.zh_tw.txt").content, "EXTERNAL_SIGMA", "TOCTOU/Sigma file was overwritten!");
  assert.strictEqual(sub._files.size, 3, `expected 3 distinct files in subfolder, got ${sub._files.size}`);

  // 2. Single-file picker write failure aborts without <a download> fallback
  let aborted = false;
  const h2 = makeHarness({
    showSaveFilePicker: async () => ({
      name: "picked.txt",
      async createWritable() {
        return { async write() { throw new Error("DISK_FULL"); }, async abort() { aborted = true; }, async close() {} };
      }
    }),
    fetchImpl: async () => ({ ok: true, blob: async () => "DATA" }),
    kernelOverrides: {
      listJobs: async () => ({
        jobs: [{ id: "j2", status: "completed", filename: "b.srt", outputs: [{ label: "TXT", filename: "b.zh_tw.txt", url: "/dl" }] }]
      })
    }
  });
  h2.bringOnline({ instance_id: "i1", translator: { live_endpoint_sig: "s1", quality_endpoint_sig: "q1" } });
  await flush();
  await h2.getEl("fileJobGrid").children[0].children[3].children[0].onclick();
  assert.strictEqual(aborted, true);
  assert.strictEqual(h2.createdDownloads.length, 0);
  console.log("PASS [R3-1] unique export subfolder + post-fetch TOCTOU/Greek Sigma protection + no fallback after pick");
}

async function testR3_2_StaleInstanceInvalidation() {
  let resolveSlow;
  let calls = 0;
  const h = makeHarness({
    kernelOverrides: {
      listJobs: () => {
        calls++;
        if (calls === 1) return new Promise(r => { resolveSlow = r; });
        return Promise.resolve({ jobs: [] });
      }
    }
  });
  h.bringOnline({ instance_id: "A", job: null, translator: { busy_mode: null, live_endpoint_sig: "s", quality_endpoint_sig: "q" } });
  await flush();
  assert.strictEqual(calls, 1);

  // Switch to instance B BEFORE instance A's slow listJobs returns
  h.kernelCallbacks.onHealth({ instance_id: "B", job: null, translator: { busy_mode: null, live_endpoint_sig: "s", quality_endpoint_sig: "q" } });
  await flush();
  assert.ok(calls >= 2, "instance B must trigger a fresh fetch even while A's request is in flight");

  // Now instance A's stale response arrives with an old completed job -> must be discarded!
  resolveSlow({ jobs: [{ id: "old", status: "completed", filename: "stale.srt", outputs: [] }] });
  await flush();
  assert.strictEqual(h.getEl("fileJobGrid").children.length, 0, "stale instance A job leaked into instance B!");
  console.log("PASS [R3-2] stale instance A response discarded & instance B refreshed immediately");
}

async function testR3_3_TimeoutReconcileStatusClassification() {
  const cases = [
    { status: "queued", expectRetained: false },
    { status: "failed", expectRetained: true },
    { status: "cancelled", expectRetained: true },
    { status: "missing", expectRetained: true }
  ];
  for (const c of cases) {
    let reqId = null;
    const h = makeHarness({
      kernelOverrides: {
        uploadJob: async (_f, params) => {
          reqId = params.client_request_id;
          const e = new Error("TIMEOUT");
          e.timedOut = true;
          throw e;
        },
        listJobs: async () => ({
          jobs: c.status === "missing" || !reqId ? [] : [{ id: "jx", status: c.status, filename: "t.srt", error: "boom", client_request_id: reqId }]
        })
      }
    });
    h.bringOnline({ instance_id: "i1", translator: { live_endpoint_sig: "s", quality_endpoint_sig: "q" } });
    await flush();
    h.getEl("fileInput").files = [{ name: "t.srt", size: 100, lastModified: 1 }];
    h.getEl("fileInput").onchange();
    await h.getEl("fileStart").onclick();
    const retained = h.getEl("filePickedName").textContent === "t.srt" && !h.getEl("filePicked").hidden;
    assert.strictEqual(retained, c.expectRetained, `status=${c.status}: expected retained=${c.expectRetained}, got ${retained}`);
  }
  console.log("PASS [R3-3] timeout reconcile classifies queued vs failed/cancelled/missing accurately");
}

async function testP2RetryMergeAndP3_2_6_9() {
  // P2 retry merge preserves unsubmitted files and dedups newly added items within cap=20
  let failAll = true;
  const h = makeHarness({
    kernelOverrides: {
      uploadJob: async () => { if (failAll) throw new Error("NET_ERR"); return { id: "ok", status: "queued" }; }
    }
  });
  h.bringOnline({ instance_id: "i1", translator: { live_provider_kind: "openai_compat", quality_provider_kind: "ollama", live_endpoint_sig: "r1", quality_endpoint_sig: "l1" } });
  await flush();
  // P3-2 immediate cloud tag
  h.getEl("trMode").value = "live";
  h.getEl("trMode").onchange();
  h.getEl("fileMode").value = "live";
  h.getEl("fileMode").onchange();
  assert.strictEqual(h.getEl("trCloudTag").hidden, false);
  assert.strictEqual(h.getEl("fileCloudTag").hidden, false);
  // P3-6 show_original sync + single-key PUT
  assert.strictEqual(h.getEl("showOriginal").checked, false);
  h.getEl("subStyle").value = "card";
  h.getEl("subStyle").onchange();
  assert.strictEqual(JSON.stringify(h.savedPrefsPatches), JSON.stringify([{ style: "card" }]));
  // P2 retry merge check
  h.getEl("fileInput").files = Array.from({ length: 15 }, (_, i) => ({ name: `f${i}.srt`, size: 100 + i, lastModified: 1 }));
  h.getEl("fileInput").onchange();
  await h.getEl("fileStart").onclick();
  assert.strictEqual(h.getEl("filePickedList").children.length, 15);
  // GPU semantics check
  assert.strictEqual(h.getEl("perfGpuVal").textContent, "—");
  assert.ok(h.getEl("perfGpuSub").textContent.includes("模型顯存 65%"));

  // P3-9 persistent card & preview DOM identity
  let tick = 0;
  const h9 = makeHarness({
    kernelOverrides: {
      listJobs: async () => ({
        jobs: [
          { id: "done1", status: "completed", filename: "done.srt", total_items: 1, current_item: 1, outputs: [] },
          { id: "run2", status: "running", stage: "translate", progress: (++tick) * 0.2, filename: "run.srt", total_items: 10, current_item: tick, outputs: [] }
        ]
      })
    }
  });
  h9.bringOnline({ instance_id: "i1", job: { id: "run2", status: "running" }, translator: { busy_mode: "job", live_endpoint_sig: "s", quality_endpoint_sig: "q" } });
  await flush();
  const card0 = h9.getEl("fileJobGrid").children[0];
  card0.children[4].children[0].children[0].onclick();
  await flush();
  const tableBefore = card0.children[5].children[1].children[0];
  const pollTimer = h9.timers.find(t => !t.cleared && t.ms === 800);
  await pollTimer.cb();
  await flush();
  assert.strictEqual(h9.getEl("fileJobGrid").children[0], card0);
  assert.strictEqual(card0.children[5].children[1].children[0], tableBefore);
  console.log("PASS [P2+P3-2/6/9+GPU] cloud tags, single-key PUT, retry merge, persistent preview DOM, GPU offload label");
}

(async () => {
  await testR3_1_SubfolderToctouAndGreekSigma();
  await testR3_2_StaleInstanceInvalidation();
  await testR3_3_TimeoutReconcileStatusClassification();
  await testP2RetryMergeAndP3_2_6_9();
  console.log("ALL PHASE 3 FRONTEND REGRESSION TESTS PASSED");
})().catch(err => {
  console.error("FAIL:", err);
  process.exit(1);
});
