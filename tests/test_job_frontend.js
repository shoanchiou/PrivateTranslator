// Real app.js with the same in-memory DOM and mock transports as the Phase 3 suite.
const assert = require("assert");
const fs = require("fs");
const path = require("path");
const vm = require("vm");
const { makeHarness, flush, makeWinDir } = require("./test_phase3_frontend");

const health = id => ({ instance_id: id, translator: { quality_endpoint_sig: "target" } });
const job = overrides => ({
  id: "same", filename: "case.txt", instance_id: "A", status: "paused", revision: 5,
  result_revision: 1, can_resume: true, can_archive: true, ...overrides
});
const card = h => h.getEl("fileJobGrid").children[0];
const button = (h, action) => card(h).children[4].children[0].children.find(el => el.dataset.action === action);
const preview = h => card(h).children[5].children[1].children[0];

async function confirmations() {
  const changes = [];
  const h = makeHarness({ kernelOverrides: {
    listJobs: async () => ({ jobs: [job({ requires_remote_confirmation: true, expected_endpoint_sig: "remote" })] }),
    jobCompatibility: async () => ({ compatible: true, required_confirmations: ["use_original_glossary", "confirm_remote"] }),
    changeJob: async (...args) => { changes.push(args); return { instance_id: "A" }; }
  } });
  h.bringOnline(health("A"));
  await flush();
  assert.strictEqual(button(h, "resume").hidden, false);
  h.ctx.window.confirm = () => false;
  await button(h, "resume").onclick();
  assert.strictEqual(changes.length, 0);
  h.ctx.window.confirm = () => true;
  await button(h, "resume").onclick();
  assert.deepStrictEqual(JSON.parse(JSON.stringify(changes)), [["same", "resume", {
    expected_instance_id: "A", expected_revision: 5, expected_endpoint_sig: "remote",
    use_original_glossary: true, confirm_remote: true
  }]]);
}

async function staleInstance() {
  let instance = "A", resolveItems, resolveCheck, sends = 0;
  const h = makeHarness({ kernelOverrides: {
    listJobs: async () => ({ instance_id: instance, jobs: [job({ instance_id: instance, published_version: 1 })] }),
    jobCompatibility: () => new Promise(resolve => { resolveCheck = resolve; }),
    changeJob: async () => { sends++; },
    getJobItems: () => new Promise(resolve => { resolveItems = resolve; })
  } });
  h.bringOnline(health(instance));
  await flush();
  card(h).children[4].children[0].children[0].onclick();
  const click = button(h, "resume").onclick();
  instance = "B";
  h.kernelCallbacks.onHealth(health(instance));
  await flush();
  resolveCheck({ compatible: true, instance_id: "A" });
  resolveItems({ items: [{ id: 1, ja: "old", zh_tw: "old" }], total: 1, result_revision: 1 });
  await click;
  await flush();
  assert.strictEqual(sends, 0);
  assert.strictEqual(preview(h), undefined);
}

async function exactReconcile() {
  let uploads = 0, queried = "";
  const h = makeHarness({ kernelOverrides: {
    uploadJob: async (_, params) => {
      uploads++;
      assert.strictEqual(params.expected_instance_id, "A");
      queried = params.client_request_id;
      throw Object.assign(new Error("timeout"), { timedOut: true });
    },
    jobByRequest: async id => {
      assert.strictEqual(id, queried);
      return job({ status: "interrupted", client_request_id: id });
    }
  } });
  h.bringOnline(health("A"));
  await flush();
  h.getEl("fileInput").files = [{ name: "case.txt", size: 3, lastModified: 1 }];
  h.getEl("fileInput").onchange();
  await h.getEl("fileStart").onclick();
  assert.ok(queried.length >= 32);
  assert.strictEqual(uploads, 1);
  assert.strictEqual(h.getEl("filePicked").hidden, true);
}

async function pagesAndRevisions() {
  let version = 1, reads = 0;
  const urls = [], directory = makeWinDir("out");
  const h = makeHarness({
    showDirectoryPicker: async () => { version++; return directory; },
    fetchImpl: async url => { urls.push(url); return { ok: true, blob: async () => "data" }; },
    kernelOverrides: {
      listJobs: async ({cursor, archived}) => ({
        jobs: archived ? [] : cursor ? [job({filename:"older.txt"})] : [
          job({ status: "completed", published_version: version, result_revision: version, total_items: 1,
                outputs: [{ key: "txt_zh", filename: "out.txt", label: "TXT", url: "/latest" }] }),
          job({ id: "live", status: "running", progress: 0.5 })
        ],
        next_cursor: !cursor && !archived ? "more" : null
      }),
      getJobItems: async () => {
        reads++;
        return { result_revision: version, items: [{ id: 1, ja: "source", zh_tw: "version-" + version }], total: 1 };
      }
    }
  });
  h.bringOnline(health("A"));
  await flush();
  card(h).children[4].children[0].children[0].onclick();
  await flush();
  const original = preview(h);
  assert.ok(original);
  const poll = () => h.timers.filter(t => !t.cleared && t.ms === 800).at(-1).cb();
  await poll();
  assert.strictEqual(preview(h), original);
  version++;
  await poll();
  await flush();
  assert.strictEqual(reads, 2);
  assert.notStrictEqual(preview(h), original);
  await h.getEl("fileSaveAllDir").onclick();
  assert.deepStrictEqual(urls, ["/v1/jobs/same/download/txt_zh?version=2"]);
  await h.getEl("fileHistory").onclick();
  assert.strictEqual(h.getEl("fileJobGrid").hidden, true);
  assert.strictEqual(h.getEl("fileHistoryPanel").hidden, false);
  await h.getEl("fileNext").onclick();
  assert.strictEqual(h.getEl("fileNext").disabled, true);
  await h.getEl("fileShowArchived").onclick();
  assert.strictEqual(h.getEl("fileHistoryList").hidden, true);
  assert.strictEqual(h.getEl("fileHistoryEmpty").hidden, false);
}

async function uxAndHistoryView() {
  let stopCalled = 0;
  let resolveTr;
  const h = makeHarness({
    kernelOverrides: {
      stop: async () => { stopCalled++; return { running: false, starting: false }; },
      translate: () => new Promise(resolve => { resolveTr = resolve; }),
      listJobs: async () => ({
        instance_id: "A",
        jobs: [
          { id: "r1", filename: "run.srt", status: "running", progress: 0.3 },
          { id: "c1", filename: "done1.srt", status: "completed", outputs: [] },
          { id: "c2", filename: "done2.srt", status: "completed", outputs: [] },
          { id: "c3", filename: "done3.srt", status: "completed", outputs: [] },
          { id: "c4", filename: "done4.srt", status: "completed", outputs: [] },
          { id: "old1", filename: "legacy.srt", status: "legacy", legacy: true, outputs: [{ key: "srt_bilingual", label: "雙語 SRT", filename: "legacy.bilingual.srt", url: "/l" }] }
        ]
      })
    }
  });
  h.ctx.Option = class Option { constructor(text, value) { this.text = text; this.value = value; } };
  h.bringOnline({ instance_id: "A", live: { running: true, starting: false }, translator: { live_endpoint_sig: "s", quality_endpoint_sig: "q" } });
  h.kernelCallbacks.onStatus({ running: true, starting: false });
  await flush();

  // 1. Cross-page header Stop Live button works when live is running
  assert.strictEqual(h.getEl("headerStopLive").hidden, false);
  await h.getEl("headerStopLive").onclick();
  await flush();
  assert.strictEqual(stopCalled, 1);

  // 2. Single file uses unified list with working Remove button
  h.getEl("fileInput").files = [{ name: "one.srt", size: 100, lastModified: 1 }];
  h.getEl("fileInput").onchange();
  assert.strictEqual(h.getEl("filePicked").hidden, true);
  assert.strictEqual(h.getEl("filePickedList").hidden, false);
  assert.strictEqual(h.getEl("filePickedList").children.length, 1);
  const rmBtn = h.getEl("filePickedList").children[0].children[2];
  assert.strictEqual(rmBtn.textContent, "移除");
  rmBtn.onclick();
  assert.strictEqual(h.getEl("filePickedList").hidden, true);

  // 3. Main view keeps active + 3 recent completed jobs, hides legacy/older behind History
  assert.strictEqual(h.getEl("fileJobGrid").children.length, 4);
  assert.strictEqual(h.getEl("fileQueueMore").hidden, false);
  assert.ok(h.getEl("fileQueueMore").textContent.includes("2"));
  await h.getEl("fileHistory").onclick();
  assert.strictEqual(h.getEl("fileHistoryList").children.length, 6);
  const legacyRowText = h.getEl("fileHistoryList").children[5].children[0].children[1].textContent;
  assert.ok(!legacyRowText.includes("舊版成品"), legacyRowText);
  assert.ok(legacyRowText.includes("已完成"), legacyRowText);

  // 4. Text refine dims stale result and disables copy during next submit
  h.kernelCallbacks.onStatus({ running: false, starting: false });
  h.getEl("trKeepContext").checked = false;
  h.getEl("trUseGlossary").checked = false;
  h.getEl("trInput").value = "A";
  const p1 = h.getEl("trSubmit").onclick();
  resolveTr({ lines: [{ ja: "A", zh_tw: "甲", ok: true }], elapsed_ms: 10 });
  await p1;
  assert.strictEqual(h.getEl("trCopyAll").disabled, false);
  assert.strictEqual(h.getEl("trLines").classList.contains("stale"), false);

  h.getEl("trInput").value = "B";
  const p2 = h.getEl("trSubmit").onclick();
  assert.strictEqual(h.getEl("trLines").classList.contains("stale"), true);
  assert.strictEqual(h.getEl("trCopyAll").disabled, true);
  assert.strictEqual(h.getEl("trPrevNote").hidden, false);
  resolveTr({ lines: [{ ja: "B", zh_tw: "乙", ok: true }], elapsed_ms: 10 });
  await p2;
  assert.strictEqual(h.getEl("trLines").classList.contains("stale"), false);
  assert.strictEqual(h.getEl("trCopyAll").disabled, false);
  assert.strictEqual(h.getEl("trPrevNote").hidden, true);
}

async function retryOlderJobFromHistory() {
  let retried = false;
  const recent = [1, 2, 3].map(i => job({ id: "recent" + i, status: "completed" }));
  const h = makeHarness({ kernelOverrides: {
    listJobs: async () => {
      const older = job({ id: "older", filename: "older.srt", can_resume: false,
        status: retried ? "running" : "completed_with_errors", can_retry_failed: !retried });
      return { instance_id: "A", jobs: retried ? [older, ...recent] : [...recent, older] };
    },
    jobCompatibility: async () => ({ instance_id: "A", compatible: true }),
    changeJob: async (id, action) => {
      assert.deepStrictEqual([id, action], ["older", "retry-failed"]);
      retried = true;
      return { instance_id: "A" };
    }
  } });
  h.bringOnline(health("A"));
  await flush();
  assert.strictEqual(h.getEl("fileJobGrid").children.length, 3);
  await h.getEl("fileHistory").onclick();
  const actions = h.getEl("fileHistoryList").children[3].children[1];
  await actions.children.find(el => el.textContent === "僅重試失敗").onclick();
  assert.ok(retried);
  assert.strictEqual(h.getEl("fileHistoryPanel").hidden, true);
  assert.strictEqual(h.getEl("fileJobGrid").children.length, 4);
  assert.strictEqual(card(h).children[0].children[0].textContent, "older.srt");
}

async function credentialsFollowInstance() {
  const sent = [];
  let id = "A";
  const live = { running: false, starting: false };
  const ctx = {
    window: {}, location: { protocol: "http:", host: "localhost" },
    document: { addEventListener() {} }, WebSocket: class {},
    AbortController, setTimeout() {}, clearTimeout() {},
    fetch: async (url, opts) => {
      if (opts.method === "PUT") sent.push(opts.headers["X-PT-Admin-Token"]);
      const data = url === "/health" ? { instance_id: id, live }
        : url === "/v1/providers" ? { admin_token: id + "-token" } : live;
      return { ok: true, json: async () => data };
    }
  };
  vm.runInNewContext(fs.readFileSync(path.join(__dirname, "../ui/web/kernel.js"), "utf8"), ctx);
  const kernel = ctx.window.createKernel({ onStatus() {}, onHealth() {}, onConnection() {} });
  kernel.connect();
  await flush();
  await kernel.saveProviders({});
  id = "B";
  kernel.retry();
  await flush();
  await kernel.saveProviders({});
  assert.deepStrictEqual(sent, ["A-token", "B-token"]);
}

(async () => {
  await confirmations();
  await staleInstance();
  await exactReconcile();
  await pagesAndRevisions();
  await uxAndHistoryView();
  await retryOlderJobFromHistory();
  await credentialsFollowInstance();
  console.log("PASS Jobs UI confirmations, instance guards, exact reconcile, previews, paging, UX fixes, history view and pinned downloads");
})().catch(err => { console.error(err); process.exitCode = 1; });
