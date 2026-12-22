"use strict";

window.createKernel = function createKernel({ onStatus, onHealth, onConnection, onCaption }) {
  const connection = { api: "offline", ws: "offline" };
  const pending = new Set();
  let active = false;
  let revision = 0;
  let socket = null;
  let wsTimer;
  let wsDelay = 1000;
  let adminToken = "";
  let instance = "";

  function update(channel, state) {
    if (connection[channel] === state) return;
    connection[channel] = state;
    onConnection({ ...connection });
  }

  async function requestJson(path, { method = "GET", body, timeoutMs, extraHeaders } = {}) {
    const controller = new AbortController();
    pending.add(controller);
    const ms = timeoutMs ?? (method === "GET" ? 4000 : 120000);
    const timeout = setTimeout(() => controller.abort(), ms);
    const headers = { ...(extraHeaders || {}) };
    const init = { method, signal: controller.signal, cache: "no-store", mode: "same-origin", redirect: "error", headers };
    if (body !== undefined) {
      headers["Content-Type"] = "application/json";
      init.body = JSON.stringify(body);
    }
    try {
      const response = await fetch(path, init);
      const data = await response.json().catch(() => null);
      if (!response.ok) {
        const err = new Error(data?.detail || "HTTP " + response.status);
        err.status = response.status;
        err.code = data?.code;
        throw err;
      }
      if (!data || typeof data !== "object") throw new Error("內核回應格式錯誤");
      return data;
    } catch (error) {
      if (controller.signal.aborted) throw new Error("請求逾時或已中斷，請確認內核狀態");
      throw error;
    } finally {
      clearTimeout(timeout);
      pending.delete(controller);
    }
  }

  async function request(path, method = "GET") {
    const data = await requestJson(path, { method });
    const live = path === "/health" ? data?.live : data;
    if (typeof live?.running !== "boolean" || typeof live.starting !== "boolean") {
      throw new Error("內核回應格式錯誤");
    }
    return data;
  }

  // Keep the level meter responsive even when a health check is slow.
  function polling(path, interval, receive) {
    let timer;
    let busy = false;
    let refresh = false;
    let delay = interval;
    async function poll() {
      clearTimeout(timer);
      if (!active) return;
      if (busy) {
        refresh = true;
        return;
      }
      busy = true;
      const version = revision;
      let data;
      try {
        data = await request(path);
        if (version === revision) delay = interval;
      } catch {
        if (version !== revision) return;
        delay = Math.min(15000, Math.max(1000, delay * 2));
        if (path !== "/health") update("api", "offline");
      } finally {
        busy = false;
        if (active) timer = setTimeout(poll, refresh ? 0 : delay);
        refresh = false;
      }
      if (version !== revision || !data) return;
      if (path !== "/health") update("api", "online");
      receive(data);
    }
    return { poll, cancel: () => clearTimeout(timer) };
  }

  const status = polling("/v1/live/status", 400, onStatus);
  const health = polling("/health", 5000, data => {
    if (instance !== data.instance_id) {
      instance = data.instance_id;
      adminToken = "";
    }
    onHealth(data);
  });

  async function control(action, body, timeoutMs = 30000) {
    if (!active) throw new Error("尚未連線至本機內核");
    // Stop must reach the server while start is still warming up.
    const version = ++revision;
    try {
      const live = body !== undefined
        ? await requestJson("/v1/live/" + action, { method: "POST", body, timeoutMs })
        : await request("/v1/live/" + action, "POST");
      if (typeof live?.running !== "boolean" || typeof live.starting !== "boolean") {
        throw new Error("內核回應格式錯誤");
      }
      if (version !== revision) throw new Error("操作已被取代");
      update("api", "online");
      onStatus(live);
      return live;
    } finally {
      if (version === revision) {
        ++revision; // Discard GETs begun before the command completed.
        status.poll();
        health.poll();
      }
    }
  }

  function readCaption(event) {
    if (event.target !== socket || typeof event.data !== "string") return;
    let msg;
    try { msg = JSON.parse(event.data); } catch { return; }
    const state = msg?.state;
    if (!["draft", "streaming", "final"].includes(state)) return;
    if (!Number.isSafeInteger(msg.id) || msg.id < 1) return;
    const discarded = state === "final" && msg.discarded === true;
    if (typeof msg.ja !== "string" || (!discarded && !msg.ja.trim())) return;
    if (typeof msg.zh_tw !== "string" || (state === "final" && !discarded && !msg.zh_tw.trim())) return;
    if (msg.start_ms != null && (!Number.isSafeInteger(msg.start_ms) || msg.start_ms < 0)) return;
    if (msg.end_ms != null && (!Number.isSafeInteger(msg.end_ms) || msg.end_ms < (msg.start_ms ?? 0))) return;
    onCaption(msg);
  }

  function subscribe() {
    if (!active || socket) return;
    clearTimeout(wsTimer);
    update("ws", "connecting");
    let ws = null;
    function lost() {
      if (!active || socket !== ws) return;
      socket = null;
      ws?.close();
      clearTimeout(wsTimer);
      update("ws", "offline");
      wsTimer = setTimeout(subscribe, wsDelay);
      wsDelay = Math.min(15000, wsDelay * 2);
    }
    try {
      const scheme = location.protocol === "https:" ? "wss:" : "ws:";
      socket = ws = new WebSocket(scheme + "//" + location.host + "/v1/captions");
    } catch {
      lost();
      return;
    }
    wsTimer = setTimeout(lost, 8000);
    ws.onopen = () => {
      if (socket !== ws) return;
      clearTimeout(wsTimer);
      wsDelay = 1000;
      update("ws", "online");
    };
    ws.onmessage = readCaption;
    ws.onerror = ws.onclose = lost;
  }

  function retry() {
    if (!active) return connect();
    if (connection.api === "offline") update("api", "connecting");
    status.poll();
    health.poll();
    subscribe();
  }

  function visible() {
    if (!document.hidden) retry();
  }

  function connect() {
    if (active) return;
    if (!["http:", "https:"].includes(location.protocol)) {
      onConnection({ ...connection });
      return;
    }
    active = true;
    document.addEventListener("visibilitychange", visible);
    retry();
  }

  function disconnect() {
    active = false;
    ++revision;
    document.removeEventListener("visibilitychange", visible);
    status.cancel();
    health.cancel();
    clearTimeout(wsTimer);
    wsDelay = 1000;
    for (const controller of pending) controller.abort();
    const previous = socket;
    socket = null;
    previous?.close();
    connection.api = connection.ws = "offline";
    onConnection({ ...connection });
  }

  async function requestBinary(path, file, { signal, timeoutMs = 1800000 } = {}) {
    const controller = new AbortController();
    pending.add(controller);
    let timedOut = false;
    let manualAbort = false;
    const onAbort = () => {
      manualAbort = true;
      controller.abort();
    };
    if (signal) {
      if (signal.aborted) {
        manualAbort = true;
        controller.abort();
      } else {
        signal.addEventListener("abort", onAbort, { once: true });
      }
    }
    const timeout = setTimeout(() => {
      timedOut = true;
      controller.abort();
    }, timeoutMs);
    try {
      const response = await fetch(path, {
        method: "POST",
        body: file,
        headers: { "Content-Type": "application/octet-stream" },
        signal: controller.signal,
        cache: "no-store",
        mode: "same-origin",
        redirect: "error"
      });
      const data = await response.json().catch(() => null);
      if (!response.ok) {
        const err = new Error(data?.detail || "HTTP " + response.status);
        err.status = response.status;
        err.code = data?.code;
        throw err;
      }
      if (!data || typeof data !== "object") throw new Error("內核回應格式錯誤");
      return data;
    } catch (error) {
      if (controller.signal.aborted) {
        const err = new Error(manualAbort ? "上傳已取消" : "上傳逾時或已中斷");
        err.aborted = manualAbort;
        err.timedOut = timedOut && !manualAbort;
        throw err;
      }
      throw error;
    } finally {
      clearTimeout(timeout);
      if (signal) signal.removeEventListener("abort", onAbort);
      pending.delete(controller);
    }
  }

  async function fetchProviders() {
    const from = instance;
    const data = await requestJson("/v1/providers", { method: "GET", timeoutMs: 6000 });
    if (from !== instance) throw new Error("內核已重新啟動，請重新整理引擎設定");
    if (typeof data.admin_token === "string" && data.admin_token) {
      adminToken = data.admin_token;
    }
    return data;
  }

  async function ensureAdminToken() {
    if (!adminToken) await fetchProviders();
    return adminToken;
  }

  return {
    connect,
    disconnect,
    retry,
    start: opts => control("start", opts),
    stop: () => control("stop"),
    showOverlay: () => requestJson("/v1/overlay/show", { method: "POST", timeoutMs: 4000 }),
    getTelemetry: () => requestJson("/v1/telemetry", { method: "GET", timeoutMs: 3000 }),
    getOverlayPrefs: () => requestJson("/v1/overlay/prefs", { method: "GET", timeoutMs: 4000 }),
    saveOverlayPrefs: payload => requestJson("/v1/overlay/prefs", { method: "PUT", body: payload, timeoutMs: 6000 }),
    setLiveEngine: engine => control("engine", { engine }, 8000),
    getProviders: fetchProviders,
    saveProviders: async payload => {
      const token = await ensureAdminToken();
      return requestJson("/v1/providers", {
        method: "PUT",
        body: payload,
        timeoutMs: 8000,
        extraHeaders: token ? { "X-PT-Admin-Token": token } : undefined
      });
    },
    testProvider: async payload => {
      const token = await ensureAdminToken();
      return requestJson("/v1/providers/test", {
        method: "POST",
        body: payload,
        timeoutMs: 35000,
        extraHeaders: token ? { "X-PT-Admin-Token": token } : undefined
      });
    },
    translate: payload => requestJson("/v1/translate", { method: "POST", body: payload, timeoutMs: 180000 }),
    getGlossary: () => requestJson("/v1/glossary", { method: "GET", timeoutMs: 6000 }),
    saveGlossary: glossary => requestJson("/v1/glossary", { method: "PUT", body: { glossary }, timeoutMs: 6000 }),
    uploadJob: (file, params, opts) => {
      const qs = new URLSearchParams(params);
      return requestBinary("/v1/jobs?" + qs.toString(), file, opts);
    },
    listJobs: ({ archived = false, cursor, q } = {}) => {
      const qs = new URLSearchParams({ archived: String(archived) });
      if (cursor) qs.set("cursor", cursor);
      if (q) qs.set("q", q);
      return requestJson("/v1/jobs?" + qs, { timeoutMs: 6000 });
    },
    jobByRequest: id => requestJson("/v1/jobs/by-request/" + encodeURIComponent(id)),
    jobCompatibility: id => requestJson("/v1/jobs/" + encodeURIComponent(id) + "/compatibility", { timeoutMs: 120000 }),
    changeJob: (id, action, body) => requestJson("/v1/jobs/" + encodeURIComponent(id) + "/" + action,
      { method: "POST", body, timeoutMs: 120000 }),
    getJob: id => requestJson("/v1/jobs/" + encodeURIComponent(id), { method: "GET", timeoutMs: 6000 }),
    getJobItems: (id, { offset = 0, limit = 200 } = {}) => {
      const qs = new URLSearchParams({ offset: String(offset), limit: String(limit) });
      return requestJson("/v1/jobs/" + encodeURIComponent(id) + "/items?" + qs.toString(), { method: "GET", timeoutMs: 8000 });
    },
    cancelJob: (id, body) => requestJson("/v1/jobs/" + encodeURIComponent(id) + "/cancel", { method: "POST", body, timeoutMs: 8000 }),
    cancelAllJobs: body => requestJson("/v1/jobs/cancel-all", { method: "POST", body, timeoutMs: 8000 }),
    pauseAllJobs: body => requestJson("/v1/jobs/pause-all", { method: "POST", body, timeoutMs: 8000 }),
    openJobFolder: id => requestJson("/v1/jobs/" + encodeURIComponent(id) + "/open-folder", { method: "POST", timeoutMs: 6000 })
  };
};
