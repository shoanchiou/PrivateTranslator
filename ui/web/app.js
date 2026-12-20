"use strict";

(() => {
  const $ = id => document.getElementById(id);
  function write(id, value) {
    if ($(id).textContent !== String(value)) $(id).textContent = value;
  }
  function element(tag, content) {
    const node = document.createElement(tag);
    node.textContent = content;
    return node;
  }
  let timer;
  function toast(message) {
    clearTimeout(timer);
    write("toast", message);
    $("toast").hidden = false;
    timer = setTimeout(() => { $("toast").hidden = true; }, 2700);
  }

  const examples = [
    [640, 3380, "次の駅で、海を見に行こう。", "下一站，一起去看海吧。"],
    [4050, 6420, "でも、もう日が暮れちゃうよ。", "可是天就快黑了耶。"],
    [7200, 9550, "だから、今がいいんだ。", "所以才要趁現在啊。"],
    [11400, 14620, "ほら、窓に月が二つ。", "你看，車窗上有兩個月亮。"],
    [15740, 18600, "ひとつは、海に映ってるんだね。", "其中一個是海上的倒影吧。"]
  ].map(([start_ms, end_ms, ja, zh_tw]) => ({ start_ms, end_ms, ja, zh_tw }));
  function timestamp(ms, precise = false) {
    const seconds = Math.floor(ms / 1000);
    const clock = [Math.floor(seconds / 3600), Math.floor(seconds / 60) % 60, seconds % 60]
      .map(n => String(n).padStart(2, "0")).join(":");
    return precise ? clock + "," + String(ms % 1000).padStart(3, "0") : clock;
  }
  const bilingual = line => line.ja + "\r\n" + line.zh_tw;
  function download(format) {
    if (!current.lines.length) return;
    const txt = format === "txt";
    const body = current.lines.map((line, i) => {
      if (txt) return timestamp(line.start_ms) + "\r\n" + bilingual(line);
      const times = timestamp(line.start_ms, true) + " --> " + timestamp(line.end_ms, true);
      return [i + 1, times, format === "srt" ? line.zh_tw : bilingual(line)].join("\r\n");
    }).join("\r\n\r\n");
    const link = document.createElement("a");
    const file = new Blob(["\uFEFF", body, "\r\n"], { type: "text/plain;charset=utf-8" });
    link.href = URL.createObjectURL(file);
    link.download = ["字幕", current.name, format].join("-") + (txt ? ".txt" : ".srt");
    link.click();
    setTimeout(() => URL.revokeObjectURL(link.href), 30000);
  }
  async function copy(line) {
    try {
      await navigator.clipboard.writeText(bilingual(line));
      toast("已複製雙語字幕");
    } catch {
      toast("瀏覽器無法存取剪貼簿，請選取文字後按 Ctrl+C");
    }
  }

  // Only display preferences survive a reload.
  let size = 32;
  try {
    const saved = JSON.parse(localStorage.getItem("subtitle-display"));
    if (Number.isInteger(saved?.size)) size = Math.max(20, Math.min(48, saved.size));
    $("showOriginal").checked = saved?.ja !== false;
  } catch { /* Storage may be blocked for file URLs. */ }
  function display(delta, save = true) {
    size = Math.max(20, Math.min(48, size + delta));
    write("size", size);
    $("smaller").disabled = size <= 20;
    $("larger").disabled = size >= 48;
    $("preview").style.setProperty("--size", size + "px");
    const ja = $("showOriginal").checked;
    $("original").hidden = !ja;
    if (save) {
      try { localStorage.setItem("subtitle-display", JSON.stringify({ size, ja })); }
      catch { /* Settings still apply to this page. */ }
    }
  }
  display(0, false);
  $("showOriginal").onchange = () => display(0);
  $("smaller").onclick = () => display(-2);
  $("larger").onclick = () => display(2);
  $("fullscreen").onclick = async () => {
    try {
      if (document.fullscreenElement) await document.exitFullscreen();
      else await $("preview").requestFullscreen();
    } catch { toast("此瀏覽器無法切換全螢幕"); }
  };
  document.addEventListener("fullscreenchange", () => {
    const label = document.fullscreenElement ? "離開全螢幕" : "全螢幕";
    $("fullscreen").title = label;
    $("fullscreen").setAttribute("aria-label", label);
  });

  let live = {}, health, api = "connecting", ws = "connecting";
  let pending = "", failure = "";
  const file = location.protocol === "file:";
  const demo = { name: "範例", lines: examples, sessionId: -1 };
  let latest = { name: "", lines: [], sessionId: null };
  const sessions = [latest];
  let current = latest, selected = null, matches = 0;
  let needsSession = true, interrupted = false, serial = 0;
  let activeDraft = null;
  const finalizedKeys = new Set();
  const table = document.querySelector(".table-wrap");
  function scrollToLatest() {
    table.scrollTop = table.scrollHeight;
  }
  const available = () => api === "online" && typeof live.running === "boolean";
  const active = () => available() && (live.running || live.starting);
  function preview() {
    const sample = current === demo;
    const preparing = (live.starting || pending === "start") && current === latest && !selected;
    const showingDraft = !sample && !preparing && !selected && current === latest && !!activeDraft;
    const line = preparing ? null : selected || current.lines.at(-1);
    const waiting = active() || pending || live.running;
    $("preview").classList.toggle("real", !sample && !!(line || waiting || showingDraft));
    const content = line || (waiting ? null : examples[0]);
    const reviewing = !preparing && (selected || current !== latest);
    let label = "字幕範例";
    if (sample) label = "範例 · " + timestamp(line.start_ms);
    else if (showingDraft) label = activeDraft.state === "streaming" ? "即時翻譯中" : "辨識完成";
    else if (line) label = reviewing ? "回看 · " + timestamp(line.start_ms)
      : active() ? "即時字幕" : "最後一則字幕";
    else if (waiting) label = "即時字幕";
    write("previewLabel", label);
    if (showingDraft) {
      const zhText = activeDraft.zh_tw && activeDraft.zh_tw.trim()
        ? activeDraft.zh_tw
        : (current.lines.at(-1)?.zh_tw || "翻譯中…");
      write("original", activeDraft.ja === zhText ? "" : activeDraft.ja || "");
      write("translated", zhText);
    } else {
      write("original", content?.ja === content?.zh_tw ? "" : content?.ja || "");
      write("translated", content?.zh_tw || (!available() ? "等待重新連線…" :
        live.starting || pending === "start" ? "模型預熱中…" :
        pending === "stop" ? "停止中…" : "等待語音…"));
    }
    $("resume").hidden = sample || !reviewing;
    $("exitSample").hidden = !sample;
  }

  function selectLine(line) {
    $("rows").querySelector(".selected")?.classList.remove("selected");
    selected = line;
    if (line) $("rows").querySelector('[data-id="' + current.lines.indexOf(line) + '"]')?.classList.add("selected");
    preview();
  }
  function appendRow(line, index) {
    const keyword = $("search").value.trim().toLowerCase();
    if (keyword && !bilingual(line).toLowerCase().includes(keyword)) return;
    matches++;
    const tr = document.createElement("tr");
    tr.tabIndex = 0;
    tr.dataset.id = index;
    if (selected === line) tr.classList.add("selected");
    const ja = element("td", line.ja);
    ja.lang = "ja";
    const action = document.createElement("td");
    const button = document.createElement("button");
    button.type = "button";
    button.className = "copy";
    button.title = "複製雙語字幕";
    button.setAttribute("aria-label", "複製雙語字幕");
    button.innerHTML = '<svg aria-hidden="true"><use href="#i-copy"/></svg>';
    action.append(button);
    const translation = line.zh_tw === line.ja ? "同原文" : line.zh_tw;
    tr.append(element("td", timestamp(line.start_ms)), ja, element("td", translation), action);
    $("rows").append(tr);
  }
  function summary() {
    const total = current.lines.length;
    write("count", matches === total ? total : matches + " / " + total);
    $("empty").hidden = !!matches;
    write("emptyText", total ? "找不到符合的字幕" : active() ? "等待第一句字幕" : "還沒有字幕");
    $("sample").hidden = !!(total || pending || active() || live.running);
    $("export").disabled = $("more").disabled = !total;
  }
  function renderRows() {
    matches = 0;
    $("rows").replaceChildren();
    current.lines.forEach(appendRow);
    summary();
  }
  function updateSessions() {
    $("session").replaceChildren(...sessions.map((s, i) => new Option(s.name, i)));
    $("session").hidden = sessions.length < 2 || current === demo;
    $("session").value = String(sessions.indexOf(current));
  }
  function show(session, line = null) {
    current = session;
    selected = line;
    $("search").value = "";
    updateSessions();
    renderRows();
    preview();
  }
  $("search").oninput = renderRows;
  $("session").onchange = () => {
    show(sessions[$("session").value]);
    if (current === latest) scrollToLatest();
    else table.scrollTop = 0;
  };
  $("sample").onclick = () => show(demo, examples[0]);
  $("exitSample").onclick = () => show(latest);
  $("resume").onclick = () => {
    if (current !== latest || $("search").value) show(latest);
    else selectLine(null);
    scrollToLatest();
  };
  $("rows").onclick = event => {
    const row = event.target.closest("tr");
    if (!row) return;
    const line = current.lines[row.dataset.id];
    if (event.target.closest("button")) copy(line);
    else selectLine(line);
  };
  $("rows").onkeydown = event => {
    if (event.target.matches("tr") && ["Enter", " "].includes(event.key)) {
      event.preventDefault();
      event.target.click();
    }
  };

  // The kernel counts captions across starts, but audio time resets per capture.
  function beginSession(sessionId = null) {
    const reviewing = current !== demo && (current !== latest || selected);
    needsSession = false;
    interrupted = false;
    activeDraft = null;
    finalizedKeys.clear();
    if (latest.lines.length) {
      latest = { lines: [], sessionId };
      sessions.push(latest);
    } else {
      latest.sessionId = sessionId;
    }
    latest.name = "第 " + (++serial) + " 次收音";
    if (reviewing) {
      updateSessions();
      preview();
    } else show(latest);
  }
  function onCaption(line) {
    const sess = line.session_id ?? 0;
    const key = sess + ":" + line.id;
    const rev = line.revision ?? 0;

    if (!needsSession && latest.sessionId !== null && sess < latest.sessionId) return;

    if (line.state === "draft" || line.state === "streaming") {
      if (finalizedKeys.has(key)) return;
      if (activeDraft) {
        const curSess = activeDraft.session_id ?? 0;
        const curRev = activeDraft.revision ?? 0;
        if (sess < curSess) return;
        if (sess === curSess && line.id < activeDraft.id) return;
        if (sess === curSess && line.id === activeDraft.id && rev < curRev) return;
      }
      if (current === demo || needsSession || (latest.sessionId !== null && sess > latest.sessionId)) {
        beginSession(sess);
      } else if (latest.sessionId === null) {
        latest.sessionId = sess;
      }
      activeDraft = line;
      if (current === latest) preview();
      return;
    }

    if (finalizedKeys.has(key)) return;
    finalizedKeys.add(key);
    if (activeDraft) {
      const curSess = activeDraft.session_id ?? 0;
      if (sess === curSess && activeDraft.id === line.id) activeDraft = null;
    }

    if (interrupted && live.running && latest.lines.length && !needsSession) {
      beginSession(sess);
      finalizedKeys.add(key);
      toast("字幕曾中斷，後續紀錄另開場次");
    } else if (current === demo || needsSession || (latest.sessionId !== null && sess > latest.sessionId)) {
      beginSession(sess);
      finalizedKeys.add(key);
    } else if (latest.sessionId === null) {
      latest.sessionId = sess;
    }
    interrupted = false;

    const lastLine = latest.lines.at(-1);
    const inOrder = !lastLine || line.id > lastLine.id;
    if (inOrder) {
      latest.lines.push(line);
      if (current === latest) {
        const follow = !selected && !$("search").value.trim() &&
          table.scrollHeight - table.clientHeight - table.scrollTop <= 48;
        appendRow(line, latest.lines.length - 1);
        summary();
        if (follow) scrollToLatest();
        preview();
      }
    } else {
      const pos = latest.lines.findIndex(x => x.id >= line.id);
      if (pos >= 0 && latest.lines[pos].id === line.id) {
        latest.lines[pos] = line;
      } else if (pos >= 0) {
        latest.lines.splice(pos, 0, line);
      } else {
        latest.lines.push(line);
      }
      if (current === latest) {
        const follow = !selected && !$("search").value.trim() &&
          table.scrollHeight - table.clientHeight - table.scrollTop <= 48;
        renderRows();
        if (follow) scrollToLatest();
        preview();
      }
    }
  }

  const menus = ["export", "more"];
  function closeMenus() {
    for (const id of menus) {
      $(id + "Menu").hidden = true;
      $(id).setAttribute("aria-expanded", "false");
    }
  }
  document.addEventListener("click", event => {
    const trigger = menus.find(id => $(id).contains(event.target));
    const opening = trigger && $(trigger + "Menu").hidden;
    closeMenus();
    if (opening) {
      $(trigger + "Menu").hidden = false;
      $(trigger).setAttribute("aria-expanded", "true");
      $(trigger + "Menu").querySelector("button").focus();
    }
  });
  document.addEventListener("keydown", event => {
    if (event.key !== "Escape") return;
    const open = menus.find(id => !$(id + "Menu").hidden);
    if (open) $(open).focus();
    closeMenus();
  });
  $("exportMenu").onclick = event => {
    const button = event.target.closest("[data-format]");
    if (button) download(button.dataset.format);
  };
  let clearing;
  $("clear").onclick = () => {
    clearing = current;
    $("confirmClear").showModal();
  };
  $("confirm").onclick = () => {
    $("confirmClear").close();
    if (clearing !== demo) {
      clearing.lines.length = 0;
      if (clearing !== latest) sessions.splice(sessions.indexOf(clearing), 1);
    }
    show(latest);
    toast("已清除此場字幕");
  };
  $("help").onclick = () => $("instructions").showModal();
  function renderEnvHealthBar() {
    const bar = $("envHealthBar");
    if (!bar) return;
    const makePill = (label, state, suffix = "") => {
      const pill = element("span", suffix ? `${label}：${suffix}` : label);
      pill.className = "env-pill dot";
      pill.dataset.state = state;
      return pill;
    };
    const ollamaState = !health
      ? "pending"
      : (health.env?.ollama_ok || health.translator?.ollama_reachable === true)
        ? "ok"
        : "error";
    const asrState = !health
      ? "pending"
      : (health.env?.sensevoice_ok !== false && health.asr)
        ? "ok"
        : "error";
    const vadState = !health
      ? "pending"
      : (health.env?.vad_ok !== false)
        ? "ok"
        : "error";
    bar.replaceChildren(
      makePill("Ollama", ollamaState, ollamaState === "ok" ? "正常" : ollamaState === "error" ? "未連線" : "檢查中"),
      makePill("語音辨識", asrState, asrState === "ok" ? "就緒" : asrState === "error" ? "缺少模型" : "檢查中"),
      makePill("VAD 偵測", vadState, vadState === "ok" ? "就緒" : vadState === "error" ? "缺少模型" : "檢查中")
    );
  }
  function syncModelLabels() {
    const tr = health?.translator;
    const qualName = tr?.quality_provider_name || "GalTransl-v4-4B";
    const liveName = tr?.live_provider_name || "Sakura-1.5B";
    for (const selId of ["trMode", "fileMode"]) {
      const sel = $(selId);
      const qOpt = sel?.querySelector?.('option[value="quality"]');
      const lOpt = sel?.querySelector?.('option[value="live"]');
      if (qOpt && qOpt.textContent !== qualName) qOpt.textContent = qualName;
      if (lOpt && lOpt.textContent !== liveName) lOpt.textContent = liveName;
    }
  }
  const connectionName = { online: "已連線", offline: "離線", connecting: "連線中" };
  function diagnose() {
    const dl = document.createElement("dl");
    const add = (key, value) => dl.append(element("dt", key), element("dd", value ?? "—"));
    const advDl = document.createElement("dl");
    const addAdv = (key, value) => advDl.append(element("dt", key), element("dd", value ?? "—"));

    add("本機服務", connectionName[api]);
    add("字幕串流", connectionName[ws]);
    if (failure) add("操作失敗", failure);
    if (available()) {
      const asr = health?.asr;
      const tr = health?.translator;
      if (tr) {
        add("Ollama", tr.ollama_reachable == null ? "檢查中" : tr.ollama_reachable ? "正常" : "未連線");
        add("即時字幕模型", tr.live_provider_name || tr.live_model);
        add("文字／檔案模型", tr.quality_provider_name || tr.quality_model);
        if (tr.circuit_open) add("翻譯暫停原因", tr.circuit_reason || "尚未回報");
      }
      if (asr) {
        add("語音辨識", health?.env?.sensevoice_ok === false ? "缺少模型" : asr.loaded ? "已載入" : "就緒（待命）");
      }
      if (health?.env) {
        add("VAD 偵測", health.env.vad_ok ? "就緒" : "缺少模型");
      }
      add("收音狀態", $("status").textContent);
      if (live.error && !(tr?.circuit_open && live.error.startsWith("翻譯失敗"))) add("錯誤", live.error);
      if (live.degraded_cpu) add("改用 CPU", live.degraded_reason);

      if (live.asr_engine) addAdv("即時辨識引擎", live.asr_engine === "nemotron" ? "Nemotron 3.5 串流" : "SenseVoice");
      addAdv("待處理片段", [live.queue_size, live.queue_maxsize].join(" / "));
      addAdv("捨棄片段", live.dropped_segments);
      if (live.telemetry) {
        const t = live.telemetry;
        const fmt = stat => stat && stat.p50 != null ? `${stat.p50} / ${stat.p95} ms` : "—";
        addAdv("VAD 等待 (P50/P95)", fmt(t.vad_wait_ms));
        addAdv("ASR 耗時 (P50/P95)", fmt(t.asr_ms));
        addAdv("首字 TTFT (P50/P95)", fmt(t.ttft_ms));
        addAdv("後端完成延遲 (P50/P95)", fmt(t.total_ms));
        addAdv("強制切段／譯佇捨棄", `${t.forced_split_count ?? 0} / ${t.translate_dropped ?? 0}`);
      }
      addAdv("音訊溢位", live.raw_overflow_count);
      addAdv("最近辨識", live.last_asr_ms ? live.last_asr_ms + " ms" : "—");
      addAdv("最近翻譯", live.last_translate_ms ? live.last_translate_ms + " ms" : "—");
      if (asr) {
        if (asr.backend) addAdv("辨識後端", asr.backend === "sensevoice" ? "SenseVoice" : asr.backend);
        addAdv("辨識裝置", [asr.device, asr.compute_type].join(" · "));
        if (asr.last_error) addAdv("辨識錯誤", asr.last_error);
      }
      if (tr) {
        addAdv("即時模型 ID", tr.live_model);
        addAdv("使用中模型 ID", tr.active_model || "無");
        for (const model of tr.vram_status || []) addAdv("GPU 載入比例", model.name + " · " + model.gpu_pct + "%");
      }
      if (!health) add("模型狀態", "等待回報");
    }

    const nodes = [dl];
    if (advDl.children.length > 0) {
      const advDetails = document.createElement("details");
      advDetails.className = "adv-box";
      const summaryEl = element("summary", "進階技術數據");
      advDetails.append(summaryEl, advDl);
      nodes.push(advDetails);
    }
    $("details").replaceChildren(...nodes);
  }
  $("connection").onclick = () => {
    diagnose();
    $("diagnostics").showModal();
  };
  function notice() {
    const messages = [];
    if (file) messages.push("離線預覽 · 請從桌面或開始功能表開啟 PrivateTranslator。");
    else if (api === "offline") messages.push("本機連線中斷，無法確認收音狀態。請確認 PrivateTranslator 正在執行。");
    if (available()) {
      if (ws !== "online") messages.push("字幕串流" + connectionName[ws] + "，中斷期間的字幕不會補傳。");
      if (live.backlog_warning) messages.push("待處理片段堆積 " + live.queue_size + " / " + live.queue_maxsize);
      if (live.dropped_segments) messages.push("已捨棄 " + live.dropped_segments + " 段語音");
      if (live.raw_overflow_count) messages.push("音訊緩衝區溢位 " + live.raw_overflow_count + " 次");
      if (live.degraded_cpu) messages.push("翻譯已改用 CPU，可能較慢。");
      if (health?.translator?.circuit_open) {
        messages.push("翻譯暫停，暫時只顯示日文。請確認 Ollama 已啟動，等候自動重試。");
      } else if (health?.translator?.ollama_reachable === false) {
        messages.push("無法連線至 Ollama，請確認服務已啟動。");
      } else if (live.last_translate_fallback || live.error?.startsWith("翻譯失敗")) {
        messages.push("上一句翻譯失敗，已保留日文。請查看系統診斷。");
      }
      if (!failure && live.error && !live.error.startsWith("翻譯失敗")) {
        messages.push("收音或辨識異常，請點選右上角的連線狀態查看診斷。");
      }
    }
    if (failure) messages.push("操作失敗，請點選右上角的連線狀態查看診斷。");
    write("message", messages.join("　"));
    $("notice").hidden = !messages.length;
    $("retry").hidden = !file && api === "online" && ws === "online" && !failure;
    if (file) write("retry", "連接本機");
  }
  function controls() {
    const online = available();
    const running = online && live.running;
    const warming = online && live.starting;
    const stopping = pending === "stop";
    const state = !online ? "離線" : stopping ? "停止中" : warming || pending === "start" ?
      "預熱中" : running ? "收音中" : live.error ? "發生錯誤" : "待機中";
    write("connectionText", file ? "離線預覽" : "本機" + connectionName[api]);
    $("connection").dataset.state = online ? "ok" : api === "connecting" || file ? "pending" : "error";
    write("status", api === "connecting" ? "連線中" : state);
    $("status").dataset.state = stopping || warming || pending ? "pending" :
      online && live.error ? "error" : running ? "live" : "idle";
    const device = running && live.device_name || "系統預設播放裝置";
    write("device", device);
    $("device").title = device;
    const level = running ? Math.round(Math.min(1, Math.max(0, live.level || 0)) * 100) : 0;
    $("meter").style.setProperty("--level", level + "%");
    $("meter").setAttribute("aria-valuenow", level);
    const otherBusy = globalBusyMode() === "translate" || globalBusyMode() === "job" || globalBusyMode() === "cancelling";
    $("start").disabled = !online || stopping || (!running && !warming && otherBusy) || (pending === "start" && !warming && !running);
    $("start").dataset.state = stopping ? "pending" : warming || running ? "live" : "idle";
    write("startText", stopping ? "停止中…" : warming ? "取消預熱" : running ? "停止收音" :
      pending ? "啟動中…" : otherBusy ? "其他功能忙碌中" : "開始收音");
    const overlayBtn = $("showOverlayBtn");
    if (overlayBtn) {
      const ovAvail = online && health?.overlay?.available !== false;
      overlayBtn.disabled = file || !ovAvail;
      overlayBtn.title = ovAvail ? "顯示桌面字幕浮窗" : "目前以純後端模式執行，無桌面浮窗";
    }
    const engineSel = $("liveEngine");
    if (engineSel) {
      const nemOpt = engineSel.querySelector('option[value="nemotron"]');
      const nemAvail = !!live.nemotron_available;
      if (nemOpt) {
        nemOpt.disabled = !nemAvail;
        nemOpt.textContent = nemAvail ? "Nemotron 3.5 串流（實驗性）" : "Nemotron 3.5（尚未安裝）";
      }
      if (live.asr_engine && engineSel.value !== live.asr_engine) {
        engineSel.value = live.asr_engine;
      }
      engineSel.disabled = file || !online || running || warming || !!pending || otherBusy;
    }
    syncModelLabels();
    renderEnvHealthBar();
    syncTranslateAvailability();
    syncFileAvailability();
    notice();
    preview();
    summary();
    if ($("diagnostics").open) diagnose();
  }

  // --- M2/M3: 統一互斥狀態、文字精翻（依端點隔離上文）、術語表抽屜、檔案翻譯 ---
  let trBusy = false;
  const trContextStore = new Map();
  let lastTrProviderSig = "";
  let trContextRev = 0;
  let trLastLines = [];
  let trLastLinesProviderSig = "";
  let glossDraft = {};

  function currentTrProviderInfo() {
    const mode = $("trMode")?.value || "quality";
    const tr = health?.translator;
    const isQuality = mode === "quality";
    const kind = isQuality ? (tr?.quality_provider_kind || "ollama") : (tr?.live_provider_kind || "ollama");
    const promptStyle = isQuality ? (tr?.quality_prompt_style || "galtransl") : (tr?.live_prompt_style || "sakura");
    const serverSig = (isQuality ? tr?.quality_endpoint_sig : tr?.live_endpoint_sig) || "";
    const sig = serverSig || (kind + ":" + mode);
    const name = isQuality
      ? (tr?.quality_provider_name || tr?.quality_model || "GalTransl-v4-4B")
      : (tr?.live_provider_name || tr?.live_model || "Sakura-1.5B");
    return { mode, kind, promptStyle, sig, serverSig, name };
  }

  function _clearTrLineSigs() {
    for (const l of trLastLines) {
      if (l) l.provider_sig = "";
    }
    trLastLinesProviderSig = "";
  }

  function _getActiveTrContext() {
    const info = currentTrProviderInfo();
    if (lastTrProviderSig && lastTrProviderSig !== info.sig) {
      // A3 privacy isolation: switching to remote or across remote endpoints never inherits prior context.
      if (info.kind === "openai_compat" || lastTrProviderSig.startsWith("openai_compat:")) {
        trContextStore.delete(info.sig);
        trContextRev++;
      }
    }
    lastTrProviderSig = info.sig;
    if (!trContextStore.has(info.sig)) trContextStore.set(info.sig, []);
    return trContextStore.get(info.sig);
  }

  function _setActiveTrContext(sig, list) {
    trContextStore.set(sig, list);
  }

  const MEDIA_EXTS = new Set(["mp3", "wav", "mp4", "mkv"]);
  const SUB_EXTS = new Set(["srt", "vtt", "lrc"]);
  const TEXT_EXTS = new Set(["txt"]);
  const MAX_TEXT_BYTES = 20 * 1024 * 1024;
  const MAX_MEDIA_BYTES = 2 * 1024 * 1024 * 1024;
  const ACTIVE_JOB_STATUSES = new Set(["uploading", "running", "cancelling"]);

  let pickedFile = null;
  let fileUploading = false;
  let fileUploadAbort = null;
  let activeJob = null;
  let jobPollTimer = null;
  let recoveredJobs = false;

  function globalBusyMode() {
    if (activeJob?.status === "cancelling") return "cancelling";
    if (fileUploading || (activeJob && ACTIVE_JOB_STATUSES.has(activeJob.status))) return "job";
    if (trBusy) return "translate";
    if (live.running || live.starting || pending === "start" || pending === "stop") return "live";
    const serverBusy = health?.translator?.busy_mode;
    if (serverBusy === "live" || serverBusy === "translate" || serverBusy === "job") return serverBusy;
    if (health?.job && ACTIVE_JOB_STATUSES.has(health.job.status)) {
      return health.job.status === "cancelling" ? "cancelling" : "job";
    }
    return "idle";
  }

  function busyReason(mode) {
    if (mode === "live") return "即時字幕運行中（共用 GPU 顯存），停止收音後才能使用。";
    if (mode === "translate") return "文字精翻進行中，請等待完成後再試。";
    if (mode === "job") return "檔案翻譯任務進行中，請等待完成或取消後再試。";
    if (mode === "cancelling") return "檔案翻譯正在取消與清理資源，請稍候…";
    return "";
  }

  function switchTab(tab) {
    const isLive = tab === "live";
    const isTr = tab === "translate";
    const isFile = tab === "files";
    $("tabLive").setAttribute("aria-selected", String(isLive));
    $("tabTranslate").setAttribute("aria-selected", String(isTr));
    $("tabFiles").setAttribute("aria-selected", String(isFile));
    $("liveView").hidden = !isLive;
    $("translateView").hidden = !isTr;
    $("filesView").hidden = !isFile;
    if (isFile) syncFileAvailability();
  }
  $("tabLive").onclick = () => switchTab("live");
  $("tabTranslate").onclick = () => switchTab("translate");
  $("tabFiles").onclick = () => switchTab("files");

  function syncTranslateAvailability() {
    const busyMode = globalBusyMode();
    const blocked = busyMode !== "idle";
    $("trLiveBusy").textContent = blocked ? busyReason(busyMode) : "";
    $("trLiveBusy").hidden = !blocked;
    $("trSubmit").disabled = file || !available() || blocked || trBusy;
    const info = currentTrProviderInfo();
    const activeCtx = _getActiveTrContext();
    $("trModelHint").textContent = "目前模型：" + info.name;
    $("trCtxInfo").textContent = "上文紀錄：" + activeCtx.length + " 句" + (info.kind === "openai_compat" ? "（遠端隔離）" : "");
  }
  $("trMode").onchange = syncTranslateAvailability;
  $("trClearCtx").onclick = () => {
    const info = currentTrProviderInfo();
    _setActiveTrContext(info.sig, []);
    _clearTrLineSigs();
    trContextRev++;
    syncTranslateAvailability();
    toast("已清空當前引擎翻譯上文");
  };

  function showTrError(msg) {
    write("trError", msg || "");
    $("trError").hidden = !msg;
  }

  function renderTrLines(lines) {
    trLastLines = lines;
    $("trCopyAll").disabled = !lines.some(l => l.zh_tw);
    const box = $("trLines");
    box.replaceChildren();
    if (!lines.length) {
      const empty = element("div", "在左側貼上日文後按「開始翻譯」即可查看逐句結果，每句皆可單獨重譯。");
      empty.className = "gloss-empty";
      box.append(empty);
      return;
    }
    lines.forEach((line, idx) => {
      if (!line.ja && !line.zh_tw) return;
      const card = document.createElement("div");
      card.className = "tr-line";
      const jaEl = element("div", line.ja);
      jaEl.className = "tr-line-ja";
      jaEl.lang = "ja";
      const zhEl = element("div", line.zh_tw);
      zhEl.className = "tr-line-zh";
      const bar = document.createElement("div");
      bar.className = "tr-line-bar";
      let warnText = "";
      if (line.ok === false) warnText = "⚠ 翻譯失敗（已保留原文）：" + (line.error || "");
      else if (line.truncated) warnText = "⚠ 此句可能遭截斷";
      const warn = element("span", warnText);
      warn.className = "tr-warn";
      const btns = document.createElement("div");
      btns.className = "row";
      const copyBtn = element("button", "複製");
      copyBtn.type = "button";
      copyBtn.className = "outline";
      copyBtn.onclick = async () => {
        try {
          await navigator.clipboard.writeText(line.zh_tw);
          toast("已複製此句譯文");
        } catch { toast("無法存取剪貼簿"); }
      };
      const retryBtn = element("button", "重譯");
      retryBtn.type = "button";
      retryBtn.className = "outline";
      retryBtn.onclick = () => retranslateLine(idx);
      btns.append(copyBtn, retryBtn);
      bar.append(warn, btns);
      card.append(jaEl, zhEl, bar);
      box.append(card);
    });
  }

  async function retranslateLine(idx) {
    const target = trLastLines[idx];
    if (!target?.ja || trBusy) return;
    const busyMode = globalBusyMode();
    if (busyMode !== "idle") {
      showTrError(busyReason(busyMode));
      return;
    }
    const info = currentTrProviderInfo();
    if (!info.serverSig) {
      kernel.retry();
      showTrError("正在同步最新引擎狀態，請稍候再按一次重譯。");
      return;
    }
    const mode = info.mode;
    const provSig = info.serverSig;
    const sourceLang = info.promptStyle === "general" ? "auto" : "ja";
    const keepCtx = $("trKeepContext").checked;
    const useGloss = $("trUseGlossary").checked;
    const ctxRevAtStart = trContextRev;

    trBusy = true;
    showTrError("");
    controls();
    try {
      // R2 per-line privacy isolation: only include prior lines produced by the exact same endpoint signature.
      const prior = keepCtx
        ? trLastLines
            .slice(Math.max(0, idx - 6), idx)
            .filter(l => l.ja && l.zh_tw && l.ok !== false && !l.truncated && l.provider_sig === provSig)
            .map(l => ({ ja: l.ja, zh_tw: l.zh_tw }))
        : [];
      const res = await kernel.translate({
        text: target.ja,
        mode,
        source_lang: sourceLang,
        context: prior,
        use_glossary: useGloss,
        expected_endpoint_sig: provSig
      });
      const updated = res.lines?.[0];
      if (updated) {
        trLastLines[idx] = {
          ...target,
          zh_tw: updated.zh_tw,
          ok: updated.ok !== false,
          truncated: !!updated.truncated,
          error: updated.error || null,
          provider_sig: ctxRevAtStart === trContextRev ? provSig : ""
        };
        renderTrLines(trLastLines);
        if (keepCtx && ctxRevAtStart === trContextRev) {
          let ctxList = trContextStore.get(provSig) || [];
          if (updated.ok !== false && !updated.truncated) {
            const matchIdx = ctxList.findIndex(c => c.ja === target.ja);
            if (matchIdx >= 0) ctxList[matchIdx] = { ja: target.ja, zh_tw: updated.zh_tw };
          } else {
            ctxList = ctxList.filter(c => c.ja !== target.ja);
          }
          _setActiveTrContext(provSig, ctxList);
        }
        const label = res.provider_name || res.model || (res.mode === "quality" ? "GalTransl-4B" : "Sakura-1.5B");
        const parts = [label, Math.round(res.elapsed_ms) + " ms"];
        if (res.used_fallback_provider) parts.push("已自動回退本機");
        if (res.degraded_cpu) parts.push("CPU 降級");
        write("trStats", parts.join(" · "));
        toast(updated.ok === false ? "單句重譯失敗，已保留原文" : "已完成單句重譯");
      }
    } catch (err) {
      if (err.status === 409 && /其他分頁變更/.test(err.message || "")) {
        trContextStore.clear();
        _clearTrLineSigs();
        trContextRev++;
        kernel.retry();
      }
      showTrError(err.message);
    } finally {
      trBusy = false;
      controls();
    }
  }

  $("trSubmit").onclick = async () => {
    const text = $("trInput").value;
    if (!text.trim()) {
      showTrError("請先輸入或貼上日文文字。");
      return;
    }
    const info = currentTrProviderInfo();
    if (!info.serverSig) {
      kernel.retry();
      showTrError("正在同步最新引擎狀態，請稍候再按一次翻譯。");
      return;
    }
    const mode = info.mode;
    const provSig = info.serverSig;
    const sourceLang = info.promptStyle === "general" ? "auto" : "ja";
    const keepCtx = $("trKeepContext").checked;
    const useGloss = $("trUseGlossary").checked;
    const ctxSnapshot = keepCtx ? _getActiveTrContext().slice(-6) : [];
    const ctxRevAtStart = trContextRev;

    trBusy = true;
    showTrError("");
    write("trStats", "翻譯中（首次切換模型可能需數秒）…");
    controls();
    try {
      const res = await kernel.translate({
        text,
        mode,
        source_lang: sourceLang,
        context: ctxSnapshot,
        use_glossary: useGloss,
        expected_endpoint_sig: provSig
      });
      const sameRev = ctxRevAtStart === trContextRev;
      const taggedLines = (res.lines || []).map(l => ({
        ...l,
        provider_sig: sameRev ? provSig : ""
      }));
      renderTrLines(taggedLines);
      if (sameRev) {
        trLastLinesProviderSig = provSig;
        if (keepCtx) {
          const added = taggedLines
            .filter(l => l.ja && l.zh_tw && l.ok !== false && !l.truncated)
            .map(l => ({ ja: l.ja, zh_tw: l.zh_tw }));
          const prev = trContextStore.get(provSig) || [];
          _setActiveTrContext(provSig, prev.concat(added).slice(-6));
        }
      } else {
        trLastLinesProviderSig = "";
      }
      const gpuInfo = (res.vram_status || []).map(m => m.gpu_pct + "% GPU").join(", ");
      const label = res.provider_name || res.model || (res.mode === "quality" ? "GalTransl-4B" : "Sakura-1.5B");
      const parts = [label, Math.round(res.elapsed_ms) + " ms"];
      if (res.used_fallback_provider) parts.push("已自動回退本機");
      if (res.degraded_cpu) parts.push("CPU 降級");
      else if (gpuInfo && res.provider_kind === "ollama") parts.push(gpuInfo);
      if (res.failed_lines) parts.push(res.failed_lines + " 句失敗");
      if (res.truncated) parts.push("部分截斷");
      write("trStats", parts.join(" · "));
    } catch (err) {
      if (err.status === 409 && /其他分頁變更/.test(err.message || "")) {
        trContextStore.clear();
        _clearTrLineSigs();
        trContextRev++;
        kernel.retry();
      }
      showTrError(err.message);
      write("trStats", "翻譯失敗");
    } finally {
      trBusy = false;
      controls();
    }
  };

  $("trCopyAll").onclick = async () => {
    const full = trLastLines.map(l => l.zh_tw).join("\n");
    if (!full) return;
    try {
      await navigator.clipboard.writeText(full);
      toast("已複製全部譯文");
    } catch { toast("無法存取剪貼簿，請手動複製"); }
  };

  // --- M3: 檔案翻譯 ---
  const STAGE_LABEL = {
    upload: "上傳檔案中…",
    parse: "解析字幕／文字中…",
    transcribe: "語音辨識中…",
    translate: "翻譯內容中…",
    export: "匯出成品中…"
  };
  const STATUS_LABEL = {
    uploading: "上傳中",
    running: "處理中",
    cancelling: "取消清理中",
    completed: "已完成",
    completed_with_errors: "完成（部分句失敗／截斷）",
    cancelled: "已取消",
    failed: "失敗"
  };

  function fileExt(name) {
    const idx = name.lastIndexOf(".");
    return idx >= 0 ? name.slice(idx + 1).toLowerCase() : "";
  }
  function formatBytes(bytes) {
    if (bytes >= 1024 * 1024 * 1024) return (bytes / (1024 * 1024 * 1024)).toFixed(2) + " GB";
    if (bytes >= 1024 * 1024) return (bytes / (1024 * 1024)).toFixed(1) + " MB";
    if (bytes >= 1024) return Math.round(bytes / 1024) + " KB";
    return bytes + " B";
  }
  function showFileError(msg) {
    write("fileError", msg || "");
    $("fileError").hidden = !msg;
  }

  function pickFile(f) {
    showFileError("");
    if (!f) return;
    const ext = fileExt(f.name);
    const isMedia = MEDIA_EXTS.has(ext);
    const isSub = SUB_EXTS.has(ext);
    const isText = TEXT_EXTS.has(ext);
    if (!isMedia && !isSub && !isText) {
      pickedFile = null;
      $("filePicked").hidden = true;
      showFileError("不支援的檔案格式，請選擇 MP3、WAV、MP4、MKV、SRT、VTT、LRC 或 TXT。");
      syncFileAvailability();
      return;
    }
    const maxBytes = isMedia ? MAX_MEDIA_BYTES : MAX_TEXT_BYTES;
    if (f.size > maxBytes) {
      pickedFile = null;
      $("filePicked").hidden = true;
      showFileError("檔案超過大小上限（" + (isMedia ? "2 GB" : "20 MB") + "）。");
      syncFileAvailability();
      return;
    }
    if (f.size === 0) {
      pickedFile = null;
      $("filePicked").hidden = true;
      showFileError("檔案內容不可為空。");
      syncFileAvailability();
      return;
    }
    pickedFile = f;
    write("filePickedName", f.name);
    write("filePickedMeta", ext.toUpperCase() + " · " + formatBytes(f.size));
    $("filePicked").hidden = false;
    $("fileAsrWrap").hidden = !isMedia;
    $("fileEncodingWrap").hidden = isMedia;
    write("fileStatusHint", isMedia ? "將以串流方式解碼音軌並逐段辨識翻譯" : isText ? "將保留段落與空行，匯出 TXT" : "將保留原始時間軸，匯出 SRT / TXT / LRC");
    syncFileAvailability();
  }

  function syncFileAvailability() {
    const busyMode = globalBusyMode();
    const jobActive = fileUploading || (activeJob && ACTIVE_JOB_STATUSES.has(activeJob.status));
    const blockedByOther = !jobActive && busyMode !== "idle";
    $("fileBusyHint").textContent = blockedByOther ? busyReason(busyMode) : "";
    $("fileBusyHint").hidden = !blockedByOther;
    $("fileStart").disabled = file || !available() || !pickedFile || jobActive || blockedByOther;
    $("fileCancel").hidden = !jobActive;
    $("fileCancel").disabled = activeJob?.status === "cancelling";
    $("fileCancel").textContent = activeJob?.status === "cancelling" ? "清理中…" : "取消";
  }

  let filePreviewState = {
    jobId: null,
    items: [],
    total: 0,
    previewLimit: 20,
    expanded: false,
    collapsedBox: false,
    loading: false,
    unit: "句",
    kind: ""
  };

  function resetFilePreview() {
    filePreviewState = {
      jobId: null,
      items: [],
      total: 0,
      previewLimit: 20,
      expanded: false,
      collapsedBox: false,
      loading: false,
      unit: "句",
      kind: ""
    };
    $("filePreviewBar").hidden = true;
    $("filePreviewWrap").hidden = true;
    $("filePreviewWrap").classList.remove("expanded");
    $("filePreviewMore").hidden = true;
  }

  function renderFilePreviewTable(visibleItems) {
    const tbody = $("filePreviewBody");
    tbody.replaceChildren();
    for (const item of visibleItems) {
      const tr = document.createElement("tr");
      const firstCell = item.start_ms != null
        ? timestamp(item.start_ms)
        : (item.line_number != null ? "L" + item.line_number : "—");
      const tdTime = element("td", firstCell);
      const tdJa = element("td", item.ja || "");
      tdJa.lang = "ja";
      const tdZh = document.createElement("td");
      tdZh.append(element("span", item.zh_tw || ""));
      if (item.error) {
        const errTag = element("span", "⚠ 翻譯失敗（保留原文）");
        errTag.className = "file-err-tag";
        tdZh.append(errTag);
      } else if (item.truncated) {
        const warnTag = element("span", "⚠ 可能截斷");
        warnTag.className = "file-err-tag";
        tdZh.append(warnTag);
      }
      tr.append(tdTime, tdJa, tdZh);
      tbody.append(tr);
    }
  }

  function syncFilePreviewUI() {
    const st = filePreviewState;
    if (!st.items.length) {
      $("filePreviewBar").hidden = true;
      $("filePreviewWrap").hidden = true;
      $("filePreviewMore").hidden = true;
      return;
    }
    $("filePreviewBar").hidden = false;
    write("filePreviewTimeCol", st.kind === "text" ? "行號" : "時間碼");
    const toggleBtn = $("filePreviewToggle");
    const wrap = $("filePreviewWrap");
    const moreBtn = $("filePreviewMore");

    if (st.total <= st.previewLimit) {
      write("filePreviewNote", "譯文結果（共 " + st.total + " " + st.unit + "）");
      toggleBtn.disabled = false;
      toggleBtn.setAttribute("aria-expanded", String(!st.collapsedBox));
      write("filePreviewToggleText", st.collapsedBox ? "展開（共 " + st.total + " " + st.unit + "）" : "收合");
      wrap.hidden = st.collapsedBox;
      wrap.classList.remove("expanded");
      moreBtn.hidden = true;
      if (!st.collapsedBox) renderFilePreviewTable(st.items);
      return;
    }

    wrap.hidden = false;
    toggleBtn.disabled = st.loading;
    if (!st.expanded) {
      const visible = st.items.slice(0, st.previewLimit);
      write("filePreviewNote", "譯文結果（顯示前 " + visible.length + " / " + st.total + " " + st.unit + "）");
      toggleBtn.setAttribute("aria-expanded", "false");
      write("filePreviewToggleText", st.loading ? "載入中…" : "展開全部（" + st.total + " " + st.unit + "）");
      wrap.classList.remove("expanded");
      moreBtn.hidden = true;
      renderFilePreviewTable(visible);
    } else {
      const allLoaded = st.items.length >= st.total;
      write(
        "filePreviewNote",
        allLoaded
          ? "已顯示全部 " + st.total + " " + st.unit
          : "譯文結果（已顯示 " + st.items.length + " / " + st.total + " " + st.unit + "）"
      );
      toggleBtn.setAttribute("aria-expanded", "true");
      write("filePreviewToggleText", st.loading ? "載入中…" : "收合");
      wrap.classList.add("expanded");
      renderFilePreviewTable(st.items);
      if (!allLoaded) {
        const remaining = st.total - st.items.length;
        moreBtn.hidden = false;
        moreBtn.disabled = st.loading;
        moreBtn.textContent = st.loading ? "載入中…" : "▾ 載入更多（剩餘 " + remaining + " " + st.unit + "）";
      } else {
        moreBtn.hidden = true;
      }
    }
  }

  function renderFilePreview(job) {
    const previewItems = job?.preview || [];
    if (!job || !previewItems.length) {
      resetFilePreview();
      return;
    }
    const unit = job.unit_label || (job.kind === "text" ? "非空行" : "句");
    const previewLimit = job.preview_limit || 20;
    const total = Math.max(job.total_items || 0, previewItems.length);
    if (job.id !== filePreviewState.jobId) {
      filePreviewState = {
        jobId: job.id,
        items: previewItems.slice(),
        total,
        previewLimit,
        expanded: false,
        collapsedBox: false,
        loading: false,
        unit,
        kind: job.kind || ""
      };
    } else {
      filePreviewState.total = Math.max(filePreviewState.total, total);
      filePreviewState.unit = unit;
      filePreviewState.kind = job.kind || filePreviewState.kind;
    }
    syncFilePreviewUI();
  }

  async function loadMoreJobItems(batchLimit) {
    const st = filePreviewState;
    if (!st.jobId || st.loading || st.items.length >= st.total) return;
    const reqJobId = st.jobId;
    st.loading = true;
    syncFilePreviewUI();
    try {
      const res = await kernel.getJobItems(reqJobId, {
        offset: st.items.length,
        limit: batchLimit
      });
      if (filePreviewState.jobId !== reqJobId) return;
      const seen = new Set(st.items.map(it => it.id));
      for (const item of res.items || []) {
        if (!seen.has(item.id)) {
          seen.add(item.id);
          st.items.push(item);
        }
      }
      if (typeof res.total === "number") st.total = Math.max(st.items.length, res.total);
      if (res.unit_label) st.unit = res.unit_label;
    } catch (err) {
      if (filePreviewState.jobId === reqJobId) {
        showFileError("載入完整譯文失敗：" + err.message);
      }
    } finally {
      if (filePreviewState.jobId === reqJobId) {
        st.loading = false;
        syncFilePreviewUI();
      }
    }
  }

  $("filePreviewToggle").onclick = async () => {
    const st = filePreviewState;
    if (!st.items.length || st.loading) return;
    if (st.total <= st.previewLimit) {
      st.collapsedBox = !st.collapsedBox;
      syncFilePreviewUI();
      return;
    }
    if (st.expanded) {
      st.expanded = false;
      syncFilePreviewUI();
      return;
    }
    st.expanded = true;
    if (st.items.length < st.total) {
      const remaining = st.total - st.items.length;
      const batchLimit = st.total <= 500 ? remaining : 200;
      await loadMoreJobItems(batchLimit);
    } else {
      syncFilePreviewUI();
    }
  };

  $("filePreviewMore").onclick = () => loadMoreJobItems(200);

  function renderJob(job) {
    activeJob = job;
    if (!job) {
      $("fileProgressBox").hidden = true;
      $("fileOutputsBox").hidden = true;
      resetFilePreview();
      $("fileEmpty").hidden = false;
      write("fileJobBadge", "待機");
      syncFileAvailability();
      return;
    }
    $("fileEmpty").hidden = true;
    $("fileProgressBox").hidden = false;
    write("fileJobBadge", STATUS_LABEL[job.status] || job.status);
    write("fileStageText", STAGE_LABEL[job.stage] || job.stage);

    const fill = $("fileProgressFill");
    if (job.progress == null) {
      fill.classList.add("indeterminate");
      fill.style.width = "";
      write("filePctText", "處理中");
    } else {
      fill.classList.remove("indeterminate");
      const pct = Math.max(0, Math.min(100, Math.round(job.progress * 100)));
      fill.style.width = pct + "%";
      write("filePctText", pct + "%");
    }

    const details = [];
    const unit = job.unit_label || (job.kind === "text" ? "非空行" : "句");
    if (job.filename) details.push(job.filename);
    if (job.detected_encoding && job.detected_encoding !== "audio") details.push("編碼 " + job.detected_encoding);
    if (job.stage === "transcribe" && job.processed_ms != null) {
      details.push("已處理 " + timestamp(job.processed_ms) + (job.duration_ms ? " / " + timestamp(job.duration_ms) : ""));
    }
    if (job.total_items > 0) details.push(job.current_item + " / " + job.total_items + " " + unit);
    if (job.total_chars > 0) details.push("共 " + job.total_chars.toLocaleString() + " 字元");
    if (job.failed_cues > 0) details.push("失敗 " + job.failed_cues + " " + unit + "（已保留原文）");
    if (job.failed_line_numbers?.length) {
      const nums = job.failed_line_numbers.slice(0, 10).join("、");
      details.push("失敗行號：" + nums + (job.failed_line_numbers.length > 10 ? "…" : ""));
    }
    if (job.truncated_cues > 0) details.push("可能截斷 " + job.truncated_cues + " " + unit);
    if (job.elapsed_ms > 0) details.push((job.elapsed_ms / 1000).toFixed(1) + "s");
    write("fileDetailText", details.join(" · "));

    if (job.error) showFileError(job.error);

    const outputs = job.outputs || [];
    $("fileOutputsBox").hidden = !outputs.length;
    if (outputs.length) {
      const box = $("fileOutputs");
      box.replaceChildren();
      for (const out of outputs) {
        const a = document.createElement("a");
        a.href = out.url;
        a.download = out.filename;
        a.textContent = out.label;
        box.append(a);
      }
      write("fileOutputDir", job.output_dir ? "輸出位置：" + job.output_dir : "");
    }

    renderFilePreview(job);
    syncFileAvailability();
  }

  function scheduleJobPoll(jobId) {
    clearTimeout(jobPollTimer);
    jobPollTimer = setTimeout(async () => {
      if (!jobId) return;
      try {
        const data = await kernel.getJob(jobId);
        renderJob(data);
        if (ACTIVE_JOB_STATUSES.has(data.status)) {
          scheduleJobPoll(jobId);
        } else {
          controls();
          if (data.status === "completed") toast("檔案翻譯完成，可下載成品");
          else if (data.status === "completed_with_errors") toast("檔案翻譯完成（部分句失敗已保留原文）");
          else if (data.status === "cancelled") toast("已取消檔案翻譯任務");
        }
      } catch (err) {
        if (err.status === 404) {
          clearTimeout(jobPollTimer);
          jobPollTimer = null;
          renderJob(null);
          showFileError("找不到任務（內核可能已重啟），請重新上傳。");
          controls();
          return;
        }
        showFileError("查詢任務進度失敗：" + err.message);
        jobPollTimer = setTimeout(() => scheduleJobPoll(jobId), 2000);
      }
    }, 800);
  }

  async function maybeRecoverActiveJob() {
    if (recoveredJobs || file || !available()) return;
    recoveredJobs = true;
    try {
      const candidate = health?.job?.id ? health.job : (await kernel.listJobs()).jobs?.[0];
      if (candidate?.id && ACTIVE_JOB_STATUSES.has(candidate.status)) {
        const full = await kernel.getJob(candidate.id);
        renderJob(full);
        scheduleJobPoll(full.id);
      }
    } catch { /* Non-fatal recovery check */ }
  }

  $("fileDrop").onclick = () => $("fileInput").click();
  $("fileDrop").onkeydown = event => {
    if (event.key === "Enter" || event.key === " ") {
      event.preventDefault();
      $("fileInput").click();
    }
  };
  $("fileInput").onchange = () => pickFile($("fileInput").files?.[0]);
  $("fileDrop").ondragover = event => { event.preventDefault(); $("fileDrop").classList.add("drag"); };
  $("fileDrop").ondragleave = () => $("fileDrop").classList.remove("drag");
  $("fileDrop").ondrop = event => {
    event.preventDefault();
    $("fileDrop").classList.remove("drag");
    pickFile(event.dataTransfer?.files?.[0]);
  };

  $("fileStart").onclick = async () => {
    if (!pickedFile || fileUploading) return;
    const busyMode = globalBusyMode();
    if (busyMode !== "idle") {
      showFileError(busyReason(busyMode));
      return;
    }
    showFileError("");
    fileUploading = true;
    fileUploadAbort = new AbortController();
    renderJob({
      id: "",
      filename: pickedFile.name,
      status: "uploading",
      stage: "upload",
      progress: null,
      outputs: [],
      preview: []
    });
    controls();
    const reqId = (crypto?.randomUUID ? crypto.randomUUID().replace(/-/g, "").slice(0, 16) : String(Date.now()) + Math.random().toString(16).slice(2, 8));
    try {
      const params = {
        filename: pickedFile.name,
        mode: $("fileMode").value,
        asr_mode: $("fileAsrMode").value,
        use_glossary: String($("fileUseGlossary").checked),
        encoding: $("fileEncoding").value,
        client_request_id: reqId
      };
      const created = await kernel.uploadJob(pickedFile, params, { signal: fileUploadAbort.signal });
      fileUploading = false;
      fileUploadAbort = null;
      renderJob(created);
      if (ACTIVE_JOB_STATUSES.has(created.status)) scheduleJobPoll(created.id);
      controls();
    } catch (err) {
      fileUploading = false;
      fileUploadAbort = null;
      if (err.timedOut && !err.aborted) {
        try {
          const list = await kernel.listJobs();
          const found = (list.jobs || []).find(j => j.client_request_id === reqId);
          if (found?.id) {
            const full = await kernel.getJob(found.id);
            renderJob(full);
            if (ACTIVE_JOB_STATUSES.has(full.status)) scheduleJobPoll(full.id);
            toast("已接回背景進行中的任務");
            controls();
            return;
          }
        } catch { /* Fall through to standard error display */ }
      }
      renderJob(null);
      if (!err.aborted) showFileError("建立任務失敗：" + err.message);
      else toast("已取消上傳");
      controls();
    }
  };

  $("fileCancel").onclick = async () => {
    if (fileUploading && fileUploadAbort) {
      fileUploadAbort.abort();
      return;
    }
    if (!activeJob?.id) return;
    try {
      const updated = await kernel.cancelJob(activeJob.id);
      renderJob(updated);
      scheduleJobPoll(updated.id);
    } catch (err) {
      showFileError("取消任務失敗：" + err.message);
    }
  };

  function renderGlossary() {
    const entries = Object.entries(glossDraft);
    write("glossCount", entries.length + " 筆");
    const list = $("glossList");
    list.replaceChildren();
    if (!entries.length) {
      const empty = element("div", "目前沒有自訂術語。");
      empty.className = "gloss-empty";
      list.append(empty);
      return;
    }
    for (const [src, dst] of entries) {
      const row = document.createElement("div");
      row.className = "gloss-row";
      const sEl = element("span", src);
      sEl.lang = "ja";
      const dEl = element("span", dst);
      const del = element("button", "刪除");
      del.type = "button";
      del.className = "outline";
      del.style.minHeight = "28px";
      del.onclick = () => { delete glossDraft[src]; renderGlossary(); };
      row.append(sEl, dEl, del);
      list.append(row);
    }
  }

  $("openGlossary").onclick = async () => {
    if (file) return toast("離線預覽無法讀寫術語表");
    try {
      const data = await kernel.getGlossary();
      glossDraft = { ...(data.glossary || {}) };
      renderGlossary();
      $("glossaryDialog").showModal();
    } catch (err) {
      toast("讀取術語表失敗：" + err.message);
    }
  };
  $("glossAdd").onclick = () => {
    const src = $("glossSrc").value.trim();
    const dst = $("glossDst").value.trim();
    if (!src || !dst) return toast("請填寫日文原詞與繁中譯名");
    glossDraft[src] = dst;
    $("glossSrc").value = "";
    $("glossDst").value = "";
    renderGlossary();
  };
  $("glossCancel").onclick = () => $("glossaryDialog").close();
  $("glossSave").onclick = async () => {
    try {
      const data = await kernel.saveGlossary(glossDraft);
      glossDraft = { ...(data.glossary || {}) };
      $("glossaryDialog").close();
      toast("已儲存 " + (data.count ?? Object.keys(glossDraft).length) + " 筆術語");
    } catch (err) {
      toast("儲存失敗：" + err.message);
    }
  };

  const kernel = window.createKernel({
    onCaption,
    onConnection(connection) {
      if (ws === "online" && connection.ws !== "online" && latest.lines.length) interrupted = true;
      ({ api, ws } = connection);
      if (api !== "online") health = null;
      controls();
    },
    onStatus(status) {
      if ((status.starting && !live.starting) || (!status.running && live.running)) {
        needsSession = true;
        activeDraft = null;
      }
      live = status;
      if (live.running && needsSession) beginSession();
      if (live.starting && current === demo) show(latest);
      controls();
    },
    onHealth(snapshot) {
      health = snapshot;
      maybeRecoverActiveJob();
      controls();
    }
  });
  let actionId = 0;
  $("start").onclick = async () => {
    if ($("start").disabled) return;
    const id = ++actionId;
    pending = active() ? "stop" : "start";
    if (pending === "start" && current === demo) show(latest);
    failure = "";
    controls();
    try {
      await kernel[pending]();
    } catch (error) {
      if (id === actionId) failure = (pending === "start" ? "無法開始收音：" : "無法停止收音：") + error.message;
    } finally {
      if (id === actionId) {
        pending = "";
        controls();
      }
    }
  };
  if ($("showOverlayBtn")) {
    $("showOverlayBtn").onclick = async () => {
      if (file) return toast("離線預覽無法呼叫桌面浮窗");
      try {
        await kernel.showOverlay();
        toast("已顯示桌面字幕浮窗");
      } catch (err) {
        toast("顯示浮窗失敗：" + err.message);
      }
    };
  }
  if ($("liveEngine")) {
    $("liveEngine").onchange = async () => {
      const target = $("liveEngine").value;
      try {
        const res = await kernel.setLiveEngine(target);
        live = res;
        toast("已切換辨識引擎為 " + (target === "nemotron" ? "Nemotron 3.5 串流" : "SenseVoice"));
        controls();
      } catch (err) {
        toast("切換引擎失敗：" + err.message);
        if (live.asr_engine) $("liveEngine").value = live.asr_engine;
      }
    };
  }
  // --- Order A: 雲端／模型引擎設定（A1 金鑰端點綁定 + A3 隱私提示與清理） ---
  let provState = { live_profile: "local_sakura", quality_profile: "local_galtransl", profiles: [] };
  let provEditingId = null;

  function _normUrlForCompare(raw) {
    const cleaned = (raw || "").trim();
    if (!cleaned) return "";
    try {
      const u = new URL(cleaned);
      const scheme = u.protocol.toLowerCase();
      const host = u.hostname.toLowerCase();
      const hostFmt = host.includes(":") && !host.startsWith("[") ? `[${host}]` : host;
      const defaultPort = scheme === "https:" ? "443" : (scheme === "http:" ? "80" : "");
      const port = u.port && u.port !== defaultPort ? `:${u.port}` : "";
      const path = (u.pathname || "").replace(/\/+$/, "");
      // RFC 9110: preserve pathname case to match backend normalize_base_url().
      return `${scheme}//${hostFmt}${port}${path}`;
    } catch {
      return cleaned.replace(/\/+$/, "");
    }
  }

  function _profileEndpointSig(kind, url) {
    return `${kind || "openai_compat"}:${_normUrlForCompare(url)}`;
  }

  function _hasValidPendingKey(p, kind, url) {
    return !!(p && p._pending_api_key && p._pending_key_sig === _profileEndpointSig(kind, url));
  }

  function _clearPendingKeyOnProfile(p) {
    if (p) {
      delete p._pending_api_key;
      delete p._pending_key_sig;
    }
    if ($("provApiKey")) $("provApiKey").value = "";
  }

  function _updateProvPrivacyWarn() {
    const warn = $("provPrivacyWarn");
    if (!warn) return;
    const liveP = provState.profiles.find(x => x.id === $("provLiveSelect")?.value);
    const qualP = provState.profiles.find(x => x.id === $("provQualitySelect")?.value);
    const editingRemote = $("provKind")?.value === "openai_compat";
    const anyRemote = editingRemote || liveP?.kind === "openai_compat" || qualP?.kind === "openai_compat";
    warn.hidden = !anyRemote;
  }

  function _refreshProvKeyStatus(p) {
    if (!p) return;
    const curKind = $("provKind").value;
    const curUrl = _normUrlForCompare($("provUrl").value);
    const endpointChanged = (curKind !== p._orig_kind) || (curUrl !== p._orig_base_url);
    const hasPending = _hasValidPendingKey(p, curKind, $("provUrl").value);
    if ($("provClearKey").checked || p._clear_key) {
      $("provKeyStatus").textContent = "將於儲存後清除（測試不帶金鑰）";
    } else if ($("provApiKey").value.trim() || hasPending) {
      $("provKeyStatus").textContent = "已輸入新金鑰（待儲存）";
    } else if (endpointChanged && p.has_api_key) {
      $("provKeyStatus").textContent = "端點已變更，禁止沿用舊金鑰，請重新輸入";
    } else if (p.has_api_key) {
      $("provKeyStatus").textContent = "已設定 " + (p.api_key_hint || "****");
    } else {
      $("provKeyStatus").textContent = "未設定";
    }
    _updateProvPrivacyWarn();
  }

  function _clearProviderDialogSecrets() {
    if ($("provApiKey")) $("provApiKey").value = "";
    if ($("provClearKey")) $("provClearKey").checked = false;
    for (const p of provState.profiles) {
      delete p._pending_api_key;
      delete p._pending_key_sig;
      delete p._clear_key;
    }
  }

  function _commitCurrentProfileEdits() {
    if (!provEditingId) return;
    const p = provState.profiles.find(x => x.id === provEditingId);
    if (!p) return;
    p.name = $("provName").value.trim() || p.id;
    p.kind = $("provKind").value;
    p.base_url = $("provUrl").value.trim();
    p.model = $("provModel").value.trim();
    p.prompt_style = $("provPromptStyle").value;
    p.timeout_sec = Number($("provTimeout").value) || 45;
    p.live_timeout_sec = Number($("provLiveTimeout").value) || 4;
    p.fallback_to_local = $("provFallback").checked;
    const curSig = _profileEndpointSig(p.kind, p.base_url);
    const newKey = $("provApiKey").value.trim();
    if (newKey) {
      p._pending_api_key = newKey;
      p._pending_key_sig = curSig;
      p._clear_key = false;
    } else if ($("provClearKey").checked) {
      delete p._pending_api_key;
      delete p._pending_key_sig;
      p._clear_key = true;
    } else {
      delete p._pending_api_key;
      delete p._pending_key_sig;
      p._clear_key = false;
    }
  }

  function _renderProviderForm(id) {
    provEditingId = id;
    const p = provState.profiles.find(x => x.id === id) || provState.profiles[0];
    if (!p) return;
    provEditingId = p.id;
    $("provEditSelect").value = p.id;
    $("provName").value = p.name || "";
    $("provKind").value = p.kind || "openai_compat";
    $("provUrl").value = p.base_url || "";
    $("provModel").value = p.model || "";
    $("provPromptStyle").value = p.prompt_style || "sakura";
    $("provTimeout").value = String(p.timeout_sec ?? 45);
    $("provLiveTimeout").value = String(p.live_timeout_sec ?? 4);
    $("provFallback").checked = p.fallback_to_local !== false;
    $("provApiKey").value = _hasValidPendingKey(p, p.kind, p.base_url) ? p._pending_api_key : "";
    $("provClearKey").checked = !!p._clear_key;
    _refreshProvKeyStatus(p);
    $("provTestResult").hidden = true;
  }

  function _renderProviderSelects() {
    const opts = provState.profiles.map(p => new Option(p.name || p.id, p.id));
    $("provLiveSelect").replaceChildren(...opts.map(o => o.cloneNode(true)));
    $("provQualitySelect").replaceChildren(...opts.map(o => o.cloneNode(true)));
    $("provEditSelect").replaceChildren(...opts.map(o => o.cloneNode(true)));
    $("provLiveSelect").value = provState.live_profile;
    $("provQualitySelect").value = provState.quality_profile;
  }

  function _onEndpointFieldEdited() {
    const p = provState.profiles.find(x => x.id === provEditingId);
    if (p) {
      const curSig = _profileEndpointSig($("provKind").value, $("provUrl").value);
      if (p._pending_key_sig !== curSig) {
        _clearPendingKeyOnProfile(p);
      }
    }
    _refreshProvKeyStatus(p);
  }

  if ($("providerDialog")) {
    $("providerDialog").addEventListener("close", _clearProviderDialogSecrets);
  }
  if ($("provUrl")) {
    $("provUrl").addEventListener("input", _onEndpointFieldEdited);
  }
  if ($("provKind")) {
    $("provKind").addEventListener("change", _onEndpointFieldEdited);
  }
  if ($("provApiKey")) {
    $("provApiKey").addEventListener("input", () => {
      const p = provState.profiles.find(x => x.id === provEditingId);
      const val = $("provApiKey").value.trim();
      if (p) {
        if (val) {
          p._pending_api_key = val;
          p._pending_key_sig = _profileEndpointSig($("provKind").value, $("provUrl").value);
          p._clear_key = false;
          $("provClearKey").checked = false;
        } else {
          delete p._pending_api_key;
          delete p._pending_key_sig;
        }
      }
      _refreshProvKeyStatus(p);
    });
  }
  if ($("provClearKey")) {
    $("provClearKey").addEventListener("change", () => {
      const p = provState.profiles.find(x => x.id === provEditingId);
      if (p) {
        p._clear_key = !!$("provClearKey").checked;
        if (p._clear_key) _clearPendingKeyOnProfile(p);
      }
      _refreshProvKeyStatus(p);
    });
  }
  if ($("provLiveSelect")) $("provLiveSelect").addEventListener("change", _updateProvPrivacyWarn);
  if ($("provQualitySelect")) {
    $("provQualitySelect").addEventListener("change", () => {
      _updateProvPrivacyWarn();
      const adv = $("provAdvanced");
      const cur = provState.profiles.find(x => x.id === provEditingId);
      const hasUnsaved = !!(
        cur && (
          cur._pending_api_key ||
          cur._clear_key ||
          _normUrlForCompare($("provUrl")?.value) !== cur._orig_base_url ||
          $("provKind")?.value !== cur._orig_kind
        )
      );
      if (adv && !adv.open && !hasUnsaved) {
        _renderProviderForm($("provQualitySelect").value);
      }
    });
  }

  if ($("openProviders")) {
    $("openProviders").onclick = async () => {
      if (file) return toast("離線預覽無法讀寫模型設定");
      try {
        const data = await kernel.getProviders();
        provState = {
          live_profile: data.live_profile || "local_sakura",
          quality_profile: data.quality_profile || "local_galtransl",
          profiles: (data.profiles || []).map(p => ({
            ...p,
            _orig_kind: p.kind || "openai_compat",
            _orig_base_url: _normUrlForCompare(p.base_url)
          }))
        };
        _renderProviderSelects();
        const qualId = provState.quality_profile || provState.profiles[0]?.id;
        _renderProviderForm(qualId);
        renderEnvHealthBar();
        const adv = $("provAdvanced");
        if (adv) {
          const qp = provState.profiles.find(x => x.id === qualId);
          adv.open = !!(qp && qp.kind === "openai_compat" && !qp.base_url);
        }
        $("providerDialog").showModal();
      } catch (err) {
        toast("讀取模型設定失敗：" + err.message);
      }
    };
  }
  if ($("provEditSelect")) {
    $("provEditSelect").onchange = () => {
      _commitCurrentProfileEdits();
      _renderProviderForm($("provEditSelect").value);
    };
  }
  if ($("provCancel")) {
    $("provCancel").onclick = () => $("providerDialog").close();
  }
  if ($("provTest")) {
    $("provTest").onclick = async () => {
      _commitCurrentProfileEdits();
      const p = provState.profiles.find(x => x.id === provEditingId);
      if (!p) return;
      const box = $("provTestResult");
      box.className = "prov-test";
      box.textContent = "測試連線中…";
      box.hidden = false;
      const hasPending = _hasValidPendingKey(p, p.kind, p.base_url);
      const keyMode = p._clear_key ? "clear" : (hasPending ? "override" : "stored");
      try {
        const res = await kernel.testProvider({
          profile: {
            id: p.id,
            name: p.name,
            kind: p.kind,
            base_url: p.base_url,
            model: p.model,
            prompt_style: p.prompt_style,
            timeout_sec: p.timeout_sec,
            live_timeout_sec: p.live_timeout_sec,
            num_ctx: p.num_ctx || 4096,
            fallback_to_local: p.fallback_to_local
          },
          key_mode: keyMode,
          api_key: keyMode === "override" ? p._pending_api_key : undefined
        });
        if (res.ok) {
          box.className = "prov-test ok";
          const ttft = res.ttft_ms != null ? ` / TTFT ${res.ttft_ms} ms` : "";
          box.textContent = `連線成功（${res.latency_ms} ms${ttft}）｜試譯：こんにちは。 → ${res.sample_output}`;
        } else {
          box.className = "prov-test err";
          box.textContent = "連線失敗：" + (res.error || "未知錯誤");
        }
      } catch (err) {
        box.className = "prov-test err";
        box.textContent = "測試失敗：" + err.message;
      }
    };
  }
  if ($("provSave")) {
    $("provSave").onclick = async () => {
      _commitCurrentProfileEdits();
      const apiKeys = {};
      const clearKeys = [];
      const cleanProfiles = provState.profiles.map(p => {
        if (_hasValidPendingKey(p, p.kind, p.base_url)) apiKeys[p.id] = p._pending_api_key;
        if (p._clear_key) clearKeys.push(p.id);
        return {
          id: p.id,
          name: p.name,
          kind: p.kind,
          base_url: p.base_url,
          model: p.model,
          prompt_style: p.prompt_style,
          timeout_sec: p.timeout_sec,
          live_timeout_sec: p.live_timeout_sec,
          num_ctx: p.num_ctx || 4096,
          fallback_to_local: p.fallback_to_local !== false,
          builtin: !!p.builtin
        };
      });
      try {
        await kernel.saveProviders({
          live_profile: $("provLiveSelect").value,
          quality_profile: $("provQualitySelect").value,
          profiles: cleanProfiles,
          api_keys: apiKeys,
          clear_api_keys: clearKeys
        });
        // A3 privacy isolation: reset partitioned contexts and retranslate source upon provider update.
        trContextStore.clear();
        _clearTrLineSigs();
        trContextRev++;
        $("providerDialog").close();
        toast("已儲存引擎設定（已隔離舊有翻譯上文）");
        kernel.retry();
      } catch (err) {
        toast("儲存引擎設定失敗：" + err.message);
      }
    };
  }

  $("retry").onclick = () => {
    if (file) return window.open("http://127.0.0.1:18765/control/", "_blank", "noopener");
    failure = "";
    kernel.retry();
    controls();
  };
  window.addEventListener("pagehide", () => kernel.disconnect());
  window.addEventListener("pageshow", event => { if (event.persisted) kernel.connect(); });
  controls();
  kernel.connect();
})();
