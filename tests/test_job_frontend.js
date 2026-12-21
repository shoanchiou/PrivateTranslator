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
  await h.getEl("fileNext").onclick();
  assert.strictEqual(h.getEl("fileNext").disabled, true);
  await h.getEl("fileHistory").onclick();
  assert.strictEqual(h.getEl("fileJobGrid").hidden, true);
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
  await credentialsFollowInstance();
  console.log("PASS Jobs UI confirmations, instance guards, exact reconcile, previews, paging and pinned downloads");
})().catch(err => { console.error(err); process.exitCode = 1; });
