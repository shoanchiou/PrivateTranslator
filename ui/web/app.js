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
  function _fallbackBlobDownload(blob, filename) {
    const link = document.createElement("a");
    link.href = URL.createObjectURL(blob);
    link.download = filename;
    link.click();
    setTimeout(() => URL.revokeObjectURL(link.href), 30000);
  }
  function _pickerTypesFor(filename) {
    const extIdx = filename.lastIndexOf(".");
    const ext = extIdx >= 0 ? filename.slice(extIdx).toLowerCase() : ".txt";
    const descMap = { ".srt": "SRT 字幕檔", ".vtt": "VTT 字幕檔", ".lrc": "LRC 歌詞檔", ".txt": "文字檔" };
    return [{ description: descMap[ext] || "文字檔案", accept: { "text/plain": [ext] } }];
  }
  function _normFilenameKey(name) {
    return String(name || "").normalize("NFC").toLowerCase();
  }
  function _splitFilename(rawName) {
    const base = String(rawName || "output.txt").trim() || "output.txt";
    const dot = base.lastIndexOf(".");
    return {
      base,
      stem: dot > 0 ? base.slice(0, dot) : base,
      ext: dot > 0 ? base.slice(dot) : ""
    };
  }
  function _pickUniqueFilename(rawName, usedLower) {
    const { base, stem, ext } = _splitFilename(rawName);
    let idx = 0;
    while (true) {
      const candidate = idx === 0 ? base : `${stem} (${idx})${ext}`;
      const key = _normFilenameKey(candidate);
      if (!usedLower.has(key)) {
        usedLower.add(key);
        return candidate;
      }
      idx++;
    }
  }
  function _exportTimestampTag() {
    const d = new Date();
    const pad = n => String(n).padStart(2, "0");
    const rand = (crypto?.randomUUID
      ? crypto.randomUUID().replace(/-/g, "").slice(0, 4)
      : Math.floor(Math.random() * 0xffff).toString(16).padStart(4, "0"));
    return `PrivateTranslator-${d.getFullYear()}${pad(d.getMonth() + 1)}${pad(d.getDate())}-${pad(d.getHours())}${pad(d.getMinutes())}${pad(d.getSeconds())}-${rand}`;
  }
  async function _createUniqueExportSubdir(rootHandle) {
    for (let attempt = 0; attempt < 8; attempt++) {
      const cand = _exportTimestampTag();
      let dirExists = false;
      try {
        await rootHandle.getDirectoryHandle(cand, { create: false });
        dirExists = true;
      } catch (err) {
        if (!(err && err.name === "NotFoundError")) {
          if (err && err.name === "TypeMismatchError") dirExists = true;
          else throw err;
        }
      }
      if (dirExists) continue;
      let fileExists = false;
      if (typeof rootHandle.getFileHandle === "function") {
        try {
          await rootHandle.getFileHandle(cand, { create: false });
          fileExists = true;
        } catch (err) {
          if (!(err && err.name === "NotFoundError")) {
            if (err && err.name === "TypeMismatchError") fileExists = true;
            else throw err;
          }
        }
      }
      if (fileExists) continue;
      const sub = await rootHandle.getDirectoryHandle(cand, { create: true });
      return { handle: sub, name: cand };
    }
    throw new Error("無法建立不重複的匯出子資料夾");
  }
  async function _allocateUniqueFileHandle(targetDir, rawName, usedLower) {
    const { base, stem, ext } = _splitFilename(rawName);
    for (let idx = 0; idx <= 500; idx++) {
      const candidate = idx === 0 ? base : `${stem} (${idx})${ext}`;
      const key = _normFilenameKey(candidate);
      if (usedLower.has(key)) continue;

      let occupied = false;
      try {
        await targetDir.getFileHandle(candidate, { create: false });
        occupied = true;
      } catch (err) {
        if (err && err.name === "TypeMismatchError") {
          occupied = true;
        } else if (!(err && err.name === "NotFoundError")) {
          throw err;
        }
      }
      if (!occupied && typeof targetDir.getDirectoryHandle === "function") {
        try {
          await targetDir.getDirectoryHandle(candidate, { create: false });
          occupied = true;
        } catch (err) {
          if (err && err.name === "TypeMismatchError") {
            occupied = true;
          } else if (!(err && err.name === "NotFoundError")) {
            throw err;
          }
        }
      }
      if (occupied) {
        usedLower.add(key);
        continue;
      }
      const handle = await targetDir.getFileHandle(candidate, { create: true });
      usedLower.add(key);
      return { name: candidate, handle };
    }
    throw new Error("找不到可用的不重複檔名：" + base);
  }
  async function saveBlobWithPicker(blob, suggestedName) {
    let handle = null;
    if (typeof window.showSaveFilePicker === "function") {
      try {
        handle = await window.showSaveFilePicker({
          suggestedName,
          id: "pt-downloads",
          types: _pickerTypesFor(suggestedName)
        });
      } catch (err) {
        if (err && err.name === "AbortError") return false;
        if (!(err && (err.name === "SecurityError" || err.name === "TypeError" || err.name === "NotSupportedError"))) {
          toast("無法開啟另存視窗：" + (err?.message || err));
          return false;
        }
        handle = null;
      }
    }
    if (handle) {
      let writable = null;
      try {
        writable = await handle.createWritable();
        await writable.write(blob);
        await writable.close();
        toast("已儲存：" + (handle.name || suggestedName));
        return true;
      } catch (err) {
        if (writable && typeof writable.abort === "function") {
          try { await writable.abort(); } catch { /* ignore */ }
        }
        toast("儲存失敗：" + (err?.message || err));
        return false;
      }
    }
    _fallbackBlobDownload(blob, suggestedName);
    toast("已下載：" + suggestedName);
    return true;
  }
  async function saveUrlWithPicker(url, suggestedName) {
    let handle = null;
    if (typeof window.showSaveFilePicker === "function") {
      try {
        handle = await window.showSaveFilePicker({
          suggestedName,
          id: "pt-downloads",
          types: _pickerTypesFor(suggestedName)
        });
      } catch (err) {
        if (err && err.name === "AbortError") return false;
        if (!(err && (err.name === "SecurityError" || err.name === "TypeError" || err.name === "NotSupportedError"))) {
          toast("無法開啟另存視窗：" + (err?.message || err));
          return false;
        }
        handle = null;
      }
    }
    if (handle) {
      let writable = null;
      try {
        const resp = await fetch(url, { cache: "no-store", mode: "same-origin" });
        if (!resp.ok) throw new Error("HTTP " + resp.status);
        const blob = await resp.blob();
        writable = await handle.createWritable();
        await writable.write(blob);
        await writable.close();
        toast("已儲存：" + (handle.name || suggestedName));
        return true;
      } catch (err) {
        if (writable && typeof writable.abort === "function") {
          try { await writable.abort(); } catch { /* ignore */ }
        }
        toast("儲存失敗：" + (err?.message || err));
        return false;
      }
    }
    const link = document.createElement("a");
    link.href = url;
    link.download = suggestedName;
    link.click();
    return true;
  }
  function download(format) {
    if (!current.lines.length) return;
    const txt = format === "txt";
    const body = current.lines.map((line, i) => {
      if (txt) return timestamp(line.start_ms) + "\r\n" + bilingual(line);
      const times = timestamp(line.start_ms, true) + " --> " + timestamp(line.end_ms, true);
      return [i + 1, times, format === "srt" ? line.zh_tw : bilingual(line)].join("\r\n");
    }).join("\r\n\r\n");
    const blob = new Blob(["\uFEFF", body, "\r\n"], { type: "text/plain;charset=utf-8" });
    const filename = ["字幕", current.name, format].join("-") + (txt ? ".txt" : ".srt");
    saveBlobWithPicker(blob, filename);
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
  let subStyle = "card";
  let subTheme = "yellow_white";
  let subOrder = "ja_first";
  try {
    const saved = JSON.parse(localStorage.getItem("subtitle-display"));
    if (Number.isInteger(saved?.size)) size = Math.max(20, Math.min(48, saved.size));
    $("showOriginal").checked = saved?.ja !== false;
    if (saved?.style === "cinema" || saved?.style === "card") subStyle = saved.style;
    if (saved?.theme === "cyan_yellow" || saved?.theme === "yellow_white") subTheme = saved.theme;
    if (saved?.order === "zh_first" || saved?.order === "ja_first") subOrder = saved.order;
  } catch { /* Storage may be blocked for file URLs. */ }
  function applySubAppearanceToPreview() {
    const previewEl = $("preview");
    previewEl.classList.toggle("style-card", subStyle === "card");
    previewEl.classList.toggle("style-cinema", subStyle === "cinema");
    previewEl.classList.toggle("theme-cyan_yellow", subTheme === "cyan_yellow");
    previewEl.classList.toggle("zh-first", subOrder === "zh_first");
    if ($("subStyle") && $("subStyle").value !== subStyle) $("subStyle").value = subStyle;
    if ($("subTheme") && $("subTheme").value !== subTheme) $("subTheme").value = subTheme;
    if ($("subOrder") && $("subOrder").value !== subOrder) $("subOrder").value = subOrder;
  }
  function pushOverlayPrefsSilently(patch) {
    if (file || api !== "online" || typeof kernel?.saveOverlayPrefs !== "function") return;
    kernel.saveOverlayPrefs(patch).catch(() => { /* Non-fatal sync */ });
  }
  function display(delta, save = true, remotePatch = null) {
    size = Math.max(20, Math.min(48, size + delta));
    write("size", size);
    $("smaller").disabled = size <= 20;
    $("larger").disabled = size >= 48;
    $("preview").style.setProperty("--size", size + "px");
    const ja = $("showOriginal").checked;
    $("original").hidden = !ja;
    applySubAppearanceToPreview();
    if (save) {
      try {
        localStorage.setItem("subtitle-display", JSON.stringify({
          size, ja, style: subStyle, theme: subTheme, order: subOrder
        }));
      } catch { /* Settings still apply to this page. */ }
    }
    if (remotePatch && typeof remotePatch === "object" && Object.keys(remotePatch).length > 0) {
      pushOverlayPrefsSilently(remotePatch);
    }
  }
  display(0, false, null);
  $("showOriginal").onchange = () => display(0, true, { show_original: $("showOriginal").checked });
  if ($("subStyle")) {
    $("subStyle").onchange = () => {
      subStyle = $("subStyle").value === "cinema" ? "cinema" : "card";
      display(0, true, { style: subStyle });
    };
  }
  if ($("subTheme")) {
    $("subTheme").onchange = () => {
      subTheme = $("subTheme").value === "cyan_yellow" ? "cyan_yellow" : "yellow_white";
      display(0, true, { theme: subTheme });
    };
  }
  if ($("subOrder")) {
    $("subOrder").onchange = () => {
      subOrder = $("subOrder").value === "zh_first" ? "zh_first" : "ja_first";
      display(0, true, { original_first: subOrder === "ja_first" });
    };
  }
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
  let languageChoicesKey = "";
  const defaultTargetLang = "zh-TW";
  const streamReviseLanguages = ["zh-TW", "zh", "en", "ja"];
  const languageLabel = code => health?.languages?.choices?.find(choice => choice.code === code)?.label ||
    (code === defaultTargetLang ? "繁體中文（台灣）" : code === "auto" ? "自動偵測" : code);
  const languagePair = prefix => ({
    source_lang: $(prefix + "SourceLang")?.value || "auto",
    target_lang: $(prefix + "TargetLang")?.value || defaultTargetLang
  });
  const isStreamReviseLive = () => health?.translator?.live_prompt_style === "streamrevise";

  function syncLanguageOptions() {
    const catalog = health?.languages;
    if (!catalog?.choices?.length) return;
    const engine = live.asr_engine || "sensevoice";
    const hasMedia = pickedFiles.some(f => MEDIA_EXTS.has(fileExt(f.name)));
    const trial = isStreamReviseLive();
    const key = [health.instance_id, engine, hasMedia, trial].join("|");
    if (languageChoicesKey === key) return;
    languageChoicesKey = key;
    const fill = (id, codes, source, prefix) => {
      const select = $(id);
      if (!select) return;
      const current = select.value;
      const fallback = source ? "auto" : defaultTargetLang;
      const choices = catalog.choices.filter(choice => (!source || choice.code !== defaultTargetLang) &&
        (!codes || codes.includes(choice.code)));
      if (source) choices.unshift({ code: "auto", label: "自動偵測" });
      select.replaceChildren(...choices.map(({ code, label }) => {
        const option = element("option", prefix + label);
        option.value = code;
        return option;
      }));
      select.value = choices.some(choice => choice.code === current) ? current : fallback;
    };
    const liveCodes = catalog.live?.[engine];
    fill("liveSourceLang", trial ? (liveCodes || []).filter(code => streamReviseLanguages.includes(code)) : liveCodes, true, "");
    fill("liveTargetLang", trial ? streamReviseLanguages : null, false, "");
    fill("trSourceLang", null, true, "來源 · ");
    fill("trTargetLang", null, false, "目標 · ");
    fill("fileSourceLang", hasMedia ? catalog.media : null, true, "來源 · ");
    fill("fileTargetLang", null, false, "目標 · ");
  }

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
    const visible = showingDraft ? activeDraft : content;
    const sourceLang = visible?.detected_source_lang || visible?.source_lang;
    $("original").lang = sourceLang && sourceLang !== "auto" ? sourceLang : "";
    $("translated").lang = visible?.target_lang || "";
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
    const sourceLang = line.detected_source_lang || line.source_lang || (current === demo ? "ja" : "");
    if (sourceLang && sourceLang !== "auto") ja.lang = sourceLang;
    const action = document.createElement("td");
    const button = document.createElement("button");
    button.type = "button";
    button.className = "copy";
    button.title = "複製雙語字幕";
    button.setAttribute("aria-label", "複製雙語字幕");
    button.innerHTML = '<svg aria-hidden="true"><use href="#i-copy"/></svg>';
    action.append(button);
    const translation = line.zh_tw === line.ja ? "同原文" : line.zh_tw;
    const translated = element("td", translation);
    if (line.target_lang) translated.lang = line.target_lang;
    tr.append(element("td", timestamp(line.start_ms)), ja, translated, action);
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
    if (line.discarded === true) {
      if (current === latest) preview();
      return;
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
  function modelChoiceLabel(mode, prefix) {
    const tr = health?.translator;
    const quality = mode === "quality";
    const kind = quality ? tr?.quality_provider_kind : tr?.live_provider_kind;
    const style = quality ? tr?.quality_prompt_style : tr?.live_prompt_style;
    const name = quality ? (tr?.quality_provider_name || "GalTransl-v4-4B") : (tr?.live_provider_name || "Sakura-1.5B");
    if (!health?.languages || kind !== "ollama" || !["sakura", "galtransl"].includes(style)) return name;
    const pair = languagePair(prefix);
    if (pair.source_lang === "ja" && pair.target_lang === defaultTargetLang && !(prefix === "file" && style === "galtransl")) return name;
    return quality ? "本機自動選擇（精翻）" : "本機自動選擇（即時）";
  }

  function syncModelLabels() {
    const tr = health?.translator;
    for (const selId of ["trMode", "fileMode"]) {
      const sel = $(selId);
      const prefix = selId === "trMode" ? "tr" : "file";
      for (const mode of ["quality", "live"]) {
        const option = sel?.querySelector?.('option[value="' + mode + '"]');
        const label = modelChoiceLabel(mode, prefix);
        if (option && option.textContent !== label) option.textContent = label;
      }
    }
    const liveRemote = tr?.live_provider_kind === "openai_compat";
    const qualRemote = tr?.quality_provider_kind === "openai_compat";
    const trModeVal = $("trMode")?.value || "quality";
    const fileModeVal = $("fileMode")?.value || "quality";
    if ($("liveCloudTag")) $("liveCloudTag").hidden = !liveRemote;
    if ($("trCloudTag")) $("trCloudTag").hidden = !(trModeVal === "live" ? liveRemote : qualRemote);
    if ($("fileCloudTag")) $("fileCloudTag").hidden = !(fileModeVal === "live" ? liveRemote : qualRemote);
  }
  const connectionName = { online: "已連線", offline: "離線", connecting: "連線中" };
  let diagSummaryDl = null;
  let diagAdvDetails = null;
  let diagAdvDl = null;
  function diagnose() {
    const detailsEl = $("details");
    const summaryNodes = [];
    const advNodes = [];
    const add = (key, value) => summaryNodes.push(element("dt", key), element("dd", value ?? "—"));
    const addAdv = (key, value) => advNodes.push(element("dt", key), element("dd", value ?? "—"));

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

    if (!diagSummaryDl) {
      diagSummaryDl = document.createElement("dl");
    }
    diagSummaryDl.replaceChildren(...summaryNodes);

    if (advNodes.length > 0) {
      if (!diagAdvDetails) {
        diagAdvDetails = document.createElement("details");
        diagAdvDetails.className = "adv-box";
        const summaryEl = element("summary", "進階技術數據");
        diagAdvDl = document.createElement("dl");
        diagAdvDetails.append(summaryEl, diagAdvDl);
      }
      diagAdvDl.replaceChildren(...advNodes);
      if (detailsEl.children.length !== 2 || detailsEl.children[0] !== diagSummaryDl || detailsEl.children[1] !== diagAdvDetails) {
        detailsEl.replaceChildren(diagSummaryDl, diagAdvDetails);
      }
    } else if (detailsEl.children.length !== 1 || detailsEl.children[0] !== diagSummaryDl) {
      detailsEl.replaceChildren(diagSummaryDl);
    }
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
      if (isStreamReviseLive() && live.asr_engine === "sensevoice") {
        messages.push("請選擇 Nemotron 3.5 串流以試用 StreamRevise。");
      }
      if (health?.translator?.circuit_open) {
        messages.push("翻譯暫停，暫時只顯示原文。請確認 Ollama 已啟動，等候自動重試。");
      } else if (health?.translator?.ollama_reachable === false) {
        messages.push("無法連線至 Ollama，請確認服務已啟動。");
      } else if (live.last_translate_fallback || live.error?.startsWith("翻譯失敗")) {
        messages.push("上一句翻譯失敗，已保留原文。請查看系統診斷。");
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
    syncLanguageOptions();
    const online = available();
    const running = online && live.running;
    const warming = online && live.starting;
    const stopping = pending === "stop";
    const switching = pending === "engine";
    const state = !online ? "離線" : stopping ? "停止中" : switching ? "切換引擎中" : warming || pending === "start" ?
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
    $("start").disabled = !online || stopping || switching || (!running && !warming && otherBusy) || (pending === "start" && !warming && !running);
    $("start").dataset.state = stopping || switching ? "pending" : warming || running ? "live" : "idle";
    write("startText", stopping ? "停止中…" : switching ? "切換引擎中…" : warming ? "取消預熱" : running ? "停止收音" :
      pending ? "啟動中…" : otherBusy ? "其他功能忙碌中" : "開始收音");
    const hStop = $("headerStopLive");
    if (hStop) {
      const showHeaderStop = online && (running || warming || stopping);
      hStop.hidden = !showHeaderStop;
      hStop.disabled = !online || stopping;
      write("headerStopLiveText", stopping ? "停止中…" : warming ? "取消預熱" : "停止收音");
    }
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
      if (!switching && live.asr_engine && engineSel.value !== live.asr_engine) {
        engineSel.value = live.asr_engine;
      }
      engineSel.disabled = file || !online || running || warming || !!pending || otherBusy;
    }
    for (const id of ["liveSourceLang", "liveTargetLang"]) {
      if ($(id)) $(id).disabled = file || !online || running || warming || !!pending || otherBusy;
    }
    const liveDetected = $("liveDetectedLanguage");
    if (liveDetected) {
      const detected = live.detected_source_lang;
      liveDetected.hidden = !running || live.source_lang !== "auto" || !detected || detected === "auto";
      if (!liveDetected.hidden) liveDetected.textContent = "偵測 · " + languageLabel(detected);
    }
    syncModelLabels();
    renderEnvHealthBar();
    syncTranslateAvailability();
    syncTrStaleUI();
    syncFileAvailability();
    notice();
    preview();
    summary();
    if ($("diagnostics").open) diagnose();
  }

  // --- M2/M3: 統一互斥狀態、文字精翻（依端點隔離上文）、術語表抽屜、檔案翻譯 ---
  let trBusy = false;
  let trSubmitPending = false;
  let trRetranslatingIdx = -1;
  let trPrevFailed = false;
  let trLineCards = [];
  const trContextStore = new Map();
  let lastTrProviderSig = "";
  let trContextRev = 0;
  let trLastLines = [];
  let glossDraft = {};

  function currentTrProviderInfo() {
    const mode = $("trMode")?.value || "quality";
    const tr = health?.translator;
    const isQuality = mode === "quality";
    const kind = isQuality ? (tr?.quality_provider_kind || "ollama") : (tr?.live_provider_kind || "ollama");
    const promptStyle = isQuality ? (tr?.quality_prompt_style || "galtransl") : (tr?.live_prompt_style || "sakura");
    const serverSig = (isQuality ? tr?.quality_endpoint_sig : tr?.live_endpoint_sig) || "";
    const sig = serverSig || (kind + ":" + mode);
    const pair = health?.languages ? languagePair("tr") : {
      source_lang: promptStyle === "general" ? "auto" : "ja",
      target_lang: defaultTargetLang
    };
    return { mode, kind, sig, serverSig, pair, name: modelChoiceLabel(mode, "tr") };
  }

  const trContextKey = (sig, pair) => JSON.stringify([sig, pair.source_lang, pair.target_lang]);

  function _clearTrLineSigs() {
    for (const l of trLastLines) {
      if (l) l.provider_sig = "";
    }
  }

  function _getActiveTrContext() {
    const info = currentTrProviderInfo();
    if (lastTrProviderSig && lastTrProviderSig !== info.sig) {
      // A3 privacy isolation: switching to remote or across remote endpoints never inherits prior context.
      if (info.kind === "openai_compat" || lastTrProviderSig.startsWith("openai_compat:")) {
        trContextStore.clear();
        trContextRev++;
      }
    }
    lastTrProviderSig = info.sig;
    const key = trContextKey(info.sig, info.pair);
    return trContextStore.get(key) || [];
  }

  function _setActiveTrContext(sig, list) {
    trContextStore.set(sig, list);
  }

  const MEDIA_EXTS = new Set(["mp3", "wav", "mp4", "mkv"]);
  const SUB_EXTS = new Set(["srt", "vtt", "lrc"]);
  const TEXT_EXTS = new Set(["txt"]);
  const MAX_TEXT_BYTES = 20 * 1024 * 1024;
  const MAX_MEDIA_BYTES = 2 * 1024 * 1024 * 1024;
  const ACTIVE_JOB_STATUSES = new Set(["uploading", "queued", "running", "pausing", "cancelling"]);

  let pickedFile = null;
  let pickedFiles = [];
  let fileUploading = false;
  let fileUploadAbort = null;
  let activeJob = null;
  let jobsList = [];
  let fileCols = 2;
  try {
    const savedCols = localStorage.getItem("pt-file-cols");
    if (savedCols === "1" || savedCols === "2") fileCols = Number(savedCols);
  } catch { /* ignore */ }
  const expandedJobs = new Map(); // jobId -> { open, items, total, loading, unit, kind }
  const jobCardCache = new Map(); // jobId -> persistent DOM record
  let jobPollTimer = null;
  let recoveredJobs = false;
  let syncedOverlayPrefs = false;
  let lastInstanceId = "";
  let jobsFetchSeq = 0;
  let jobGeneration = 0;
  const RECENT_COMPLETED_LIMIT = 3;
  let showArchived = false;
  let historyOpen = false;
  let histQuery = "";
  let histSearchTimer = null;
  let nextCursor = null;
  const cursors = [null];
  const pendingUploads = new WeakMap();
  let uploadRemaining = null;
  const isCurrentJob = (generation, data) => generation === jobGeneration && available() &&
    (!data?.instance_id || data.instance_id === lastInstanceId);
  let jobsFetchInFlight = false;
  let overlayPrefsSeq = 0;
  let fileUploadProgressText = "";
  let fileSavingBatch = false;
  const CONFIRMED_JOB_STATUSES = new Set(["queued", "running", "pausing", "paused", "interrupted", "completed", "completed_with_errors"]);
  const PENDING_UPLOAD_STATUSES = new Set(["uploading", "cancelling"]);
  const FAILED_JOB_STATUSES = new Set(["failed", "cancelled"]);

  function _pickedFileKey(f) {
    return `${f.name}|${f.size}|${f.lastModified}`;
  }
  function _mergePickedFiles(baseList, extraList, cap = 20) {
    const out = [];
    const seen = new Set();
    let skippedDup = 0;
    let droppedNew = 0;
    for (const f of baseList || []) {
      const k = _pickedFileKey(f);
      if (seen.has(k)) { skippedDup++; continue; }
      seen.add(k);
      out.push(f);
    }
    for (const f of extraList || []) {
      const k = _pickedFileKey(f);
      if (seen.has(k)) { skippedDup++; continue; }
      if (out.length >= cap) { droppedNew++; continue; }
      seen.add(k);
      out.push(f);
    }
    return { files: out, skippedDup, droppedNew };
  }
  function invalidateJobRequests(resetOverlaySync = true) {
    ++jobGeneration;
    if (uploadRemaining) {
      fileUploadAbort?.abort();
      pickedFiles = _mergePickedFiles(uploadRemaining, pickedFiles).files;
      pickedFile = pickedFiles[0] || null;
      uploadRemaining = fileUploadAbort = null;
      fileUploadProgressText = "";
      fileUploading = false;
      renderPickedFiles();
    }
    cursors.length = 1;
    nextCursor = null;
    showArchived = false;
    historyOpen = false;
    histQuery = "";
    if (histSearchTimer) { clearTimeout(histSearchTimer); histSearchTimer = null; }
    if ($("fileHistSearch")) $("fileHistSearch").value = "";
    expandedJobs.clear();
    jobCardCache.clear();
    ++jobsFetchSeq;
    jobsFetchInFlight = false;
    recoveredJobs = false;
    clearTimeout(jobPollTimer);
    jobPollTimer = null;
    if (resetOverlaySync) {
      ++overlayPrefsSeq;
      syncedOverlayPrefs = false;
    }
  }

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
    if (mode === "live") return "即時字幕收音中（共用 GPU 顯存），點右上角「停止收音」後即可使用。";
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
    for (const id of ["trSourceLang", "trTargetLang"]) {
      if ($(id)) $(id).disabled = file || !available() || trBusy;
    }
    const activeCtx = _getActiveTrContext();
    $("trModelHint").textContent = "目前模型：" + info.name;
    $("trCtxInfo").textContent = "上文紀錄：" + activeCtx.length + " 句" + (info.kind === "openai_compat" ? "（遠端隔離）" : "");
  }
  $("trMode").onchange = () => {
    syncModelLabels();
    syncTranslateAvailability();
  };
  for (const id of ["trSourceLang", "trTargetLang"]) {
    if ($(id)) $(id).onchange = () => {
      syncModelLabels();
      syncTranslateAvailability();
    };
  }
  for (const id of ["fileSourceLang", "fileTargetLang"]) {
    if ($(id)) $(id).onchange = syncModelLabels;
  }
  if ($("fileMode")) {
    $("fileMode").onchange = () => {
      syncModelLabels();
      syncFileAvailability();
    };
  }
  $("trClearCtx").onclick = () => {
    const info = currentTrProviderInfo();
    _setActiveTrContext(trContextKey(info.sig, info.pair), []);
    _clearTrLineSigs();
    trContextRev++;
    syncTranslateAvailability();
    toast("已清空當前引擎翻譯上文");
  };

  function showTrError(msg) {
    write("trError", msg || "");
    $("trError").hidden = !msg;
  }

  function syncTrStaleUI() {
    const linesBox = $("trLines");
    const hasLines = trLastLines.some(l => l.ja || l.zh_tw);
    const staleAll = trSubmitPending && hasLines;
    if (linesBox) linesBox.classList.toggle("stale", staleAll);
    const copyAllBtn = $("trCopyAll");
    if (copyAllBtn) copyAllBtn.disabled = trBusy || !trLastLines.some(l => l.zh_tw);
    const prevNote = $("trPrevNote");
    if (prevNote) {
      if (staleAll) {
        prevNote.textContent = "翻譯中…（下方為上一筆結果，完成後自動更新）";
        prevNote.className = "tr-prev-note";
        prevNote.hidden = false;
      } else if (trPrevFailed && hasLines) {
        prevNote.textContent = "本次翻譯失敗，下方仍保留上一筆結果。";
        prevNote.className = "tr-prev-note err";
        prevNote.hidden = false;
      } else {
        prevNote.textContent = "";
        prevNote.hidden = true;
      }
    }
    for (const item of trLineCards) {
      const isThisRetranslating = trRetranslatingIdx === item.idx;
      item.card.classList.toggle("retranslating", isThisRetranslating);
      item.copyBtn.disabled = trBusy;
      item.retryBtn.disabled = trBusy;
      item.retryBtn.textContent = isThisRetranslating ? "重譯中…" : "重譯";
    }
  }

  function renderTrLines(lines) {
    trLastLines = lines;
    trLineCards = [];
    const box = $("trLines");
    box.replaceChildren();
    if (!lines.length) {
      const empty = element("div", "在左側貼上原文後按「開始翻譯」即可查看逐句結果，每句皆可單獨重譯。");
      empty.className = "gloss-empty";
      box.append(empty);
      syncTrStaleUI();
      return;
    }
    lines.forEach((line, idx) => {
      if (!line.ja && !line.zh_tw) return;
      const card = document.createElement("div");
      card.className = "tr-line";
      const jaEl = element("div", line.ja);
      jaEl.className = "tr-line-ja";
      const source = line.detected_source_lang || line.source_lang;
      if (source && source !== "auto") jaEl.lang = source;
      const zhEl = element("div", line.zh_tw);
      zhEl.className = "tr-line-zh";
      if (line.target_lang) zhEl.lang = line.target_lang;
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
        if (trBusy) return;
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
      trLineCards.push({ idx, card, copyBtn, retryBtn });
    });
    syncTrStaleUI();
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
    const pair = {
      source_lang: target.source_lang || info.pair.source_lang,
      target_lang: target.target_lang || info.pair.target_lang
    };
    const ctxKey = trContextKey(info.sig, pair);
    const keepCtx = $("trKeepContext").checked;
    const useGloss = $("trUseGlossary").checked;
    const ctxRevAtStart = trContextRev;

    trBusy = true;
    trRetranslatingIdx = idx;
    showTrError("");
    controls();
    try {
      // R2 per-line privacy isolation: only include prior lines produced by the exact same endpoint signature.
      const prior = keepCtx
        ? trLastLines
            .slice(Math.max(0, idx - 6), idx)
            .filter(l => l.ja && l.zh_tw && l.ok !== false && !l.truncated && l.provider_sig === provSig &&
              l.source_lang === target.source_lang && l.target_lang === target.target_lang)
            .map(l => ({ ja: l.ja, zh_tw: l.zh_tw }))
        : [];
      const res = await kernel.translate({
        text: target.ja,
        mode,
        source_lang: target.detected_source_lang || pair.source_lang,
        ...(health?.languages ? { target_lang: pair.target_lang } : {}),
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
          let ctxList = trContextStore.get(ctxKey) || [];
          if (updated.ok !== false && !updated.truncated) {
            const matchIdx = ctxList.findIndex(c => c.ja === target.ja);
            if (matchIdx >= 0) ctxList[matchIdx] = { ja: target.ja, zh_tw: updated.zh_tw };
          } else {
            ctxList = ctxList.filter(c => c.ja !== target.ja);
          }
          _setActiveTrContext(ctxKey, ctxList);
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
      trRetranslatingIdx = -1;
      controls();
      if (typeof pollTelemetryNow === "function") pollTelemetryNow();
    }
  }

  $("trSubmit").onclick = async () => {
    const text = $("trInput").value;
    if (!text.trim()) {
      showTrError("請先輸入或貼上原文。");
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
    const pair = info.pair;
    const ctxKey = trContextKey(info.sig, pair);
    const keepCtx = $("trKeepContext").checked;
    const useGloss = $("trUseGlossary").checked;
    const ctxSnapshot = keepCtx ? _getActiveTrContext().slice(-6) : [];
    const ctxRevAtStart = trContextRev;

    trBusy = true;
    trSubmitPending = true;
    trPrevFailed = false;
    showTrError("");
    write("trStats", "翻譯中（首次切換模型可能需數秒）…");
    controls();
    try {
      const res = await kernel.translate({
        text,
        mode,
        source_lang: pair.source_lang,
        ...(health?.languages ? { target_lang: pair.target_lang } : {}),
        context: ctxSnapshot,
        use_glossary: useGloss,
        expected_endpoint_sig: provSig
      });
      const sameRev = ctxRevAtStart === trContextRev;
      const taggedLines = (res.lines || []).map(l => ({
        ...l,
        source_lang: pair.source_lang,
        target_lang: res.target_lang || pair.target_lang,
        detected_source_lang: res.detected_source_lang === "auto" ? "" : res.detected_source_lang,
        provider_sig: sameRev ? provSig : ""
      }));
      trPrevFailed = false;
      renderTrLines(taggedLines);
      if ($("trOutputTitle")) write("trOutputTitle", languageLabel(res.target_lang || pair.target_lang) + "譯文");
      if (sameRev && keepCtx) {
        const added = taggedLines
          .filter(l => l.ja && l.zh_tw && l.ok !== false && !l.truncated)
          .map(l => ({ ja: l.ja, zh_tw: l.zh_tw }));
        const prev = trContextStore.get(ctxKey) || [];
        _setActiveTrContext(ctxKey, prev.concat(added).slice(-6));
      }
      const gpuInfo = (res.vram_status || []).map(m => m.gpu_pct + "% GPU").join(", ");
      const label = res.provider_name || res.model || (res.mode === "quality" ? "GalTransl-4B" : "Sakura-1.5B");
      const parts = [label, Math.round(res.elapsed_ms) + " ms"];
      if (pair.source_lang === "auto" && res.detected_source_lang && res.detected_source_lang !== "auto") {
        parts.push("偵測 · " + languageLabel(res.detected_source_lang));
      }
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
      trPrevFailed = trLastLines.some(l => l.ja || l.zh_tw);
      showTrError(err.message);
      write("trStats", "翻譯失敗");
    } finally {
      trBusy = false;
      trSubmitPending = false;
      controls();
      if (typeof pollTelemetryNow === "function") pollTelemetryNow();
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

  // --- M3: Plan B 批次檔案排隊、雙格展開預覽卡片與自選資料夾下載 ---
  const STAGE_LABEL = {
    retry: "重試失敗句…",
    upload: "上傳檔案中…",
    queued: "排隊等待中…",
    parse: "解析字幕／文字中…",
    transcribe: "語音辨識中…",
    translate: "翻譯內容中…",
    export: "匯出成品中…"
  };
  const STATUS_LABEL = {
    pausing: "暫停中",
    paused: "已暫停",
    interrupted: "等待繼續",
    legacy: "已完成",
    uploading: "上傳中",
    queued: "排隊中",
    running: "處理中",
    cancelling: "取消中",
    completed: "已完成",
    completed_with_errors: "部分異常",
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

  function renderPickedFiles() {
    syncLanguageOptions();
    const listBox = $("filePickedList");
    const singleBox = $("filePicked");
    if (!pickedFiles.length) {
      if (singleBox) singleBox.hidden = true;
      if (listBox) { listBox.hidden = true; listBox.replaceChildren(); }
      if ($("fileAsrWrap")) $("fileAsrWrap").hidden = true;
      if ($("fileEncodingWrap")) $("fileEncodingWrap").hidden = true;
      write("fileStatusHint", "尚未選擇檔案");
      return;
    }
    const hasMedia = pickedFiles.some(f => MEDIA_EXTS.has(fileExt(f.name)));
    const hasTextOrSub = pickedFiles.some(f => !MEDIA_EXTS.has(fileExt(f.name)));
    if ($("fileAsrWrap")) $("fileAsrWrap").hidden = !hasMedia;
    if ($("fileEncodingWrap")) $("fileEncodingWrap").hidden = !hasTextOrSub;

    if (singleBox) singleBox.hidden = true;
    if (listBox) {
      listBox.hidden = false;
      listBox.replaceChildren(...pickedFiles.map((f, idx) => {
        const row = document.createElement("div");
        row.className = "picked-item";
        const nameEl = element("span", f.name);
        nameEl.className = "picked-item-name";
        const metaEl = element("span", fileExt(f.name).toUpperCase() + " · " + formatBytes(f.size));
        metaEl.className = "tr-meta";
        const rmBtn = element("button", "移除");
        rmBtn.type = "button";
        rmBtn.className = "outline";
        rmBtn.disabled = fileUploading;
        rmBtn.onclick = () => {
          pickedFiles.splice(idx, 1);
          pickedFile = pickedFiles[0] || null;
          renderPickedFiles();
          syncFileAvailability();
        };
        row.append(nameEl, metaEl, rmBtn);
        return row;
      }));
    }
    if (pickedFiles.length === 1) {
      const f = pickedFiles[0];
      const ext = fileExt(f.name);
      const isMedia = MEDIA_EXTS.has(ext);
      const isText = TEXT_EXTS.has(ext);
      const modeHint = isMedia ? "將解碼音軌並逐段辨識翻譯" : isText ? "保留段落與空行，預設匯出雙語 TXT" : "保留原始時間軸，預設匯出雙語 SRT";
      write("fileStatusHint", `已選 1 個檔案（${formatBytes(f.size)}）· ${modeHint}`);
      return;
    }
    const totalBytes = pickedFiles.reduce((acc, f) => acc + f.size, 0);
    write("fileStatusHint", `已選 ${pickedFiles.length} 個檔案（共 ${formatBytes(totalBytes)}），可繼續新增或移除；按下開始後依序排隊`);
  }

  function pickFiles(fileList) {
    showFileError("");
    const incoming = Array.from(fileList || []).filter(Boolean);
    if (!incoming.length) return;
    const errs = [];
    let added = 0;
    for (const f of incoming) {
      const ext = fileExt(f.name);
      const isMedia = MEDIA_EXTS.has(ext);
      const isSub = SUB_EXTS.has(ext);
      const isText = TEXT_EXTS.has(ext);
      if (!isMedia && !isSub && !isText) {
        errs.push(`不支援格式：${f.name}`);
        continue;
      }
      const maxBytes = isMedia ? MAX_MEDIA_BYTES : MAX_TEXT_BYTES;
      if (f.size > maxBytes) {
        errs.push(`超過上限（${isMedia ? "2 GB" : "20 MB"}）：${f.name}`);
        continue;
      }
      if (f.size === 0) {
        errs.push(`檔案為空：${f.name}`);
        continue;
      }
      if (!pickedFiles.some(x => x.name === f.name && x.size === f.size && x.lastModified === f.lastModified)) {
        pickedFiles.push(f);
        added++;
      } else {
        errs.push(`已略過重複檔案（若內容不同請先改名）：${f.name}`);
      }
    }
    if (pickedFiles.length > 20) {
      pickedFiles = pickedFiles.slice(0, 20);
      errs.push("單批最多加入 20 個檔案");
    }
    pickedFile = pickedFiles[0] || null;
    if (errs.length) showFileError(errs.join("　"));
    else if (added > 0 && pickedFiles.length > 1) toast(`已加入佇列（共 ${pickedFiles.length} 檔）`);
    renderPickedFiles();
    syncFileAvailability();
  }

  function syncFileColsUI() {
    const grid = $("fileJobGrid");
    if (grid) grid.classList.toggle("cols-2", false);
    if ($("fileCols1")) $("fileCols1").setAttribute("aria-pressed", "true");
    if ($("fileCols2")) $("fileCols2").setAttribute("aria-pressed", "false");
  }
  if ($("fileCols1")) {
    $("fileCols1").onclick = () => {
      fileCols = 1;
      try { localStorage.setItem("pt-file-cols", "1"); } catch { /* ignore */ }
      syncFileColsUI();
    };
  }
  if ($("fileCols2")) {
    $("fileCols2").onclick = () => {
      fileCols = 2;
      try { localStorage.setItem("pt-file-cols", "2"); } catch { /* ignore */ }
      syncFileColsUI();
    };
  }
  syncFileColsUI();

  function _hasActiveServerJobs() {
    return jobsList.some(j => ACTIVE_JOB_STATUSES.has(j.status));
  }
  function _hasCompletedOutputs() {
    return jobsList.some(j => (j.outputs || []).length > 0);
  }

  function syncFileAvailability() {
    const busyMode = globalBusyMode();
    const jobActive = fileUploading || _hasActiveServerJobs() || (activeJob && ACTIVE_JOB_STATUSES.has(activeJob.status));
    const blockedByOther = busyMode === "live" || busyMode === "translate";
    $("fileBusyHint").textContent = blockedByOther ? busyReason(busyMode) : "";
    $("fileBusyHint").hidden = !blockedByOther;
    const canQueueMore = !fileUploading && !blockedByOther && pickedFiles.length > 0;
    $("fileStart").disabled = file || !available() || !canQueueMore;
    for (const id of ["fileSourceLang", "fileTargetLang"]) {
      if ($(id)) $(id).disabled = file || !available() || fileUploading;
    }
    $("fileStart").textContent = fileUploading && fileUploadProgressText
      ? fileUploadProgressText
      : _hasActiveServerJobs() ? "加入排隊" : (pickedFiles.length > 1 ? `開始批次（${pickedFiles.length}）` : "開始處理");
    $("fileCancel").hidden = !fileUploading;
    $("fileCancel").disabled = !fileUploading;
    if ($("fileCancelAll")) {
      const showCancelAll = _hasActiveServerJobs();
      $("fileCancelAll").hidden = !showCancelAll;
      $("fileCancelAll").disabled = !showCancelAll;
    }
    $("filePauseAll").hidden = historyOpen || !jobsList.some(j => j.can_pause);
    if ($("fileCancelAll") && historyOpen) $("fileCancelAll").hidden = true;
    write("filePanelTitle", historyOpen ? "歷史紀錄" : "目前任務");
    $("fileHistory").setAttribute("aria-pressed", String(historyOpen));
    $("fileHistory").textContent = historyOpen ? "返回目前任務" : "歷史紀錄";
    if ($("fileHistAll")) $("fileHistAll").setAttribute("aria-pressed", String(!showArchived));
    if ($("fileShowArchived")) $("fileShowArchived").setAttribute("aria-pressed", String(showArchived));
    if ($("fileActiveWrap")) $("fileActiveWrap").hidden = historyOpen;
    if ($("fileHistoryPanel")) $("fileHistoryPanel").hidden = !historyOpen;
    $("filePages").hidden = !historyOpen || (!nextCursor && cursors.length === 1);
    $("filePrev").disabled = cursors.length === 1;
    $("fileNext").disabled = !nextCursor;
    write("filePageLabel", "第 " + cursors.length + " 頁");
    if ($("fileSaveAllDir")) {
      const totalOutputs = jobsList.reduce((acc, j) => acc + ((j.outputs || []).length), 0);
      const showSaveAll = totalOutputs > 0 || fileSavingBatch;
      $("fileSaveAllDir").hidden = !showSaveAll;
      $("fileSaveAllDir").disabled = !showSaveAll || fileSavingBatch;
      if (fileSavingBatch) $("fileSaveAllDir").textContent = "儲存中…";
      else if (totalOutputs > 0) $("fileSaveAllDir").textContent = `儲存本頁成品（${totalOutputs}）`;
    }
  }

  function _buildPreviewTableEl(items, kind, job) {
    const wrap = document.createElement("div");
    wrap.className = "job-preview-scroll";
    const table = document.createElement("table");
    table.setAttribute("aria-label", "翻譯結果");
    table.setAttribute("translate", "no");
    const thead = document.createElement("thead");
    const htr = document.createElement("tr");
    htr.append(
      element("th", kind === "text" ? "行號" : "時間碼"),
      element("th", "原文"),
      element("th", job.target_lang ? languageLabel(job.target_lang) + "譯文" : "譯文")
    );
    thead.append(htr);
    const tbody = document.createElement("tbody");
    for (const item of items) {
      const tr = document.createElement("tr");
      const firstCell = item.start_ms != null
        ? timestamp(item.start_ms)
        : (item.line_number != null ? "L" + item.line_number : "—");
      const tdTime = element("td", firstCell);
      const tdJa = element("td", item.ja || "");
      const source = job.detected_source_lang || job.source_lang;
      if (source && source !== "auto") tdJa.lang = source;
      const tdZh = document.createElement("td");
      if (job.target_lang) tdZh.lang = job.target_lang;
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
    table.append(thead, tbody);
    wrap.append(table);
    return wrap;
  }

  async function _loadCardItems(job, limit = 50) {
    const generation = jobGeneration;
    let st = expandedJobs.get(job.id);
    if (!st) {
      st = { open: true, items: [], total: job.total_items || 0, loading: false, unit: job.unit_label || "句", kind: job.kind || "" };
      expandedJobs.set(job.id, st);
    }
    if (st.loading) return;
    st.loading = true;
    st.revision = job.result_revision;
    renderJobGrid();
    try {
      const res = await kernel.getJobItems(job.id, { offset: st.items.length, limit });
      if (!isCurrentJob(generation, res) || expandedJobs.get(job.id) !== st ||
          (job.result_revision != null && res.result_revision !== job.result_revision)) return;
      const seen = new Set(st.items.map(x => x.id));
      for (const it of res.items || []) {
        if (!seen.has(it.id)) {
          seen.add(it.id);
          st.items.push(it);
        }
      }
      if (typeof res.total === "number") st.total = Math.max(st.items.length, res.total);
      if (res.unit_label) st.unit = res.unit_label;
    } catch (err) {
      if (isCurrentJob(generation) && expandedJobs.get(job.id) === st) showFileError("載入預覽失敗：" + err.message);
    } finally {
      st.loading = false;
      if (isCurrentJob(generation) && expandedJobs.get(job.id) === st) renderJobGrid();
    }
  }

  function _toggleCardExpand(job) {
    let st = expandedJobs.get(job.id);
    if (!st) {
      st = { open: false, items: [], total: job.total_items || 0, loading: false, unit: job.unit_label || "句", kind: job.kind || "" };
      expandedJobs.set(job.id, st);
    }
    st.open = !st.open;
    st.kind = job.kind || st.kind;
    st.unit = job.unit_label || st.unit;
    if (st.open && !st.items.length && (job.published_version || job.status === "completed" || job.status === "completed_with_errors")) {
      _loadCardItems(job, 50);
    } else {
      renderJobGrid();
    }
  }

  function _jobCardRecord(job) {
    let rec = jobCardCache.get(job.id);
    if (!rec) {
      rec = _createJobCardRecord(job.id);
      jobCardCache.set(job.id, rec);
    }
    rec.job = job;
    return rec;
  }

  function _createJobCardRecord(jobId) {
    const card = document.createElement("article");
    card.className = "job-card";
    card.dataset.jobId = jobId;

    const head = document.createElement("div");
    head.className = "job-card-head";
    const title = element("span", "未命名檔案");
    title.className = "job-card-title";
    const badge = element("span", "");
    badge.className = "job-badge";
    head.append(title, badge);

    const track = document.createElement("div");
    track.className = "progress-track";
    const fill = document.createElement("div");
    fill.className = "progress-fill";
    track.append(fill);

    const metaEl = document.createElement("div");
    metaEl.className = "tr-meta";

    const dlRow = document.createElement("div");
    dlRow.className = "job-dl-row";

    const actions = document.createElement("div");
    actions.className = "job-card-actions";
    const leftBtns = document.createElement("div");
    leftBtns.className = "row";
    leftBtns.style.gap = "6px";

    const chevBtn = document.createElement("button");
    chevBtn.type = "button";
    chevBtn.className = "outline job-chev";
    const chevLabel = element("span", "展開預覽");
    const svgWrap = document.createElement("span");
    svgWrap.innerHTML = '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="m6 9 6 6 6-6"/></svg>';
    chevBtn.append(chevLabel, svgWrap.firstChild);

    const openDirBtn = document.createElement("button");
    openDirBtn.textContent = "開啟資料夾";
    openDirBtn.type = "button";
    openDirBtn.className = "outline";
    openDirBtn.style.minHeight = "28px";
    openDirBtn.style.height = "28px";
    openDirBtn.style.fontSize = "12px";
    leftBtns.append(chevBtn, openDirBtn);
    const actionBtns = {};
    for (const [action, label] of Object.entries({
      pause: "暫停", resume: "繼續", "retry-failed": "僅重試失敗", archive: "封存", restore: "復原"
    })) {
      const button = element("button", label);
      button.type = "button";
      button.className = "outline job-action";
      button.dataset.action = action;
      actionBtns[action] = button;
      leftBtns.append(button);
    }

    const cancelBtn = document.createElement("button");
    cancelBtn.type = "button";
    cancelBtn.className = "outline";
    cancelBtn.style.minHeight = "28px";
    cancelBtn.style.height = "28px";
    cancelBtn.style.fontSize = "12px";
    actions.append(leftBtns, cancelBtn);

    const pBox = document.createElement("div");
    pBox.className = "job-preview-box";
    const pMeta = element("span", "");
    pMeta.className = "tr-meta";
    const pTableSlot = document.createElement("div");
    const pMoreBtn = element("button", "");
    pMoreBtn.type = "button";
    pMoreBtn.className = "outline file-preview-more";
    pBox.append(pMeta, pTableSlot, pMoreBtn);

    card.append(head, track, metaEl, dlRow, actions, pBox);
    return {
      card, title, badge, track, fill, metaEl, dlRow,
      chevBtn, chevLabel, openDirBtn, cancelBtn, actionBtns,
      pBox, pMeta, pTableSlot, pMoreBtn,
      outputsSig: "", itemsSig: "", job: null
    };
  }

  const jobMessages = {
    CONFIG_MISMATCH: "請切回原任務的模型、來源語言與翻譯設定。",
    ENDPOINT_MISMATCH: "請切回原任務的模型端點。",
    STALE_INSTANCE: "內核已重新啟動，請重新確認任務。",
    REVISION_CONFLICT: "任務狀態已更新，請重新確認。",
    CHECKPOINT_INVALID: "任務記錄損毀，請確認本機備份。",
    INPUT_DAMAGED: "原始檔遺失或已變更，請重新建立任務。",
    LOCAL_VRAM_LIMIT: "此模型超過檔案翻譯的本機顯存上限 3 GB。請在雲端／模型設定選擇雲端模型後重新提交。",
    QUEUE_FULL: "佇列已滿，請稍後再試。"
  };

  async function changeJob(rec, action) {
    if (rec.pending) return;
    const job = rec.job;
    const generation = jobGeneration;
    const body = { expected_instance_id: lastInstanceId, expected_revision: job.revision };
    rec.pending = true;
    renderJobGrid();
    try {
      if (action === "resume" || action === "retry-failed") {
        const report = await kernel.jobCompatibility(job.id);
        if (!isCurrentJob(generation, report) || rec !== jobCardCache.get(job.id)) return;
        if (!report.compatible) {
          showFileError(report.blocking_codes.map(code => jobMessages[code] || code).join(" "));
          return;
        }
        const needs = report.required_confirmations || [];
        if (needs.includes("use_original_glossary")) {
          if (!window.confirm("術語表已變更。要沿用這筆任務建立時的術語表嗎？")) return;
          body.use_original_glossary = true;
        }
        if (job.requires_remote_confirmation || needs.includes("confirm_remote")) {
          if (!window.confirm("繼續後將傳送尚待翻譯的內容至原遠端引擎。\n" + job.expected_endpoint_sig + "\n確定繼續嗎？")) return;
          body.confirm_remote = true;
        }
        body.expected_endpoint_sig = job.expected_endpoint_sig;
      }
      if (!isCurrentJob(generation) || rec !== jobCardCache.get(job.id)) return;
      const result = action === "cancel" ? await kernel.cancelJob(job.id, body) : await kernel.changeJob(job.id, action, body);
      if (!isCurrentJob(generation, result)) return;
      showFileError("");
      if (action === "resume" || action === "retry-failed") {
        historyOpen = false;
        showArchived = false;
        cursors.length = 1;
      }
      await refreshJobsNow();
    } catch (err) {
      if (isCurrentJob(generation)) {
        showFileError(jobMessages[err.code] || err.message);
        await refreshJobsNow();
      }
    } finally {
      rec.pending = false;
      if (isCurrentJob(generation)) renderJobGrid();
    }
  }

  function _updateJobCardRecord(rec) {
    const job = rec.job;
    const exp = expandedJobs.get(job.id);
    const isOpen = !!exp?.open;
    rec.card.className = isOpen ? "job-card expanded" : "job-card";

    const nextTitle = job.filename || "未命名檔案";
    if (rec.title.textContent !== nextTitle) rec.title.textContent = nextTitle;
    const nextBadge = STATUS_LABEL[job.status] || job.status;
    if (rec.badge.textContent !== nextBadge) rec.badge.textContent = nextBadge;
    if (rec.badge.dataset.status !== job.status) rec.badge.dataset.status = job.status;

    const isActive = ACTIVE_JOB_STATUSES.has(job.status);
    const showProgress = isActive || job.status === "completed" || job.status === "completed_with_errors";
    rec.track.hidden = !showProgress;
    if (showProgress) {
      if (job.progress == null && isActive) {
        rec.fill.classList.add("indeterminate");
        rec.fill.style.width = "";
      } else {
        rec.fill.classList.remove("indeterminate");
        const pct = Math.max(0, Math.min(100, Math.round((job.progress ?? (job.status === "queued" ? 0 : 1)) * 100)));
        rec.fill.style.width = pct + "%";
      }
    }

    const unit = job.unit_label || (job.kind === "text" ? "非空行" : "句");
    const metaParts = [];
    if (isActive) metaParts.push(STAGE_LABEL[job.stage] || job.stage);
    if (job.source_lang && job.target_lang) {
      const source = job.detected_source_lang || job.source_lang;
      metaParts.push(languageLabel(source) + " → " + languageLabel(job.target_lang));
    }
    if (job.asr_name || job.asr_engine) metaParts.push(job.asr_name || job.asr_engine);
    if (job.translation_model) metaParts.push(job.translation_model);
    if (job.total_items > 0) metaParts.push(`${job.current_item} / ${job.total_items} ${unit}`);
    if (job.stage === "transcribe" && job.processed_ms != null) {
      metaParts.push(timestamp(job.processed_ms) + (job.duration_ms ? " / " + timestamp(job.duration_ms) : ""));
    }
    if (job.failed_cues > 0) metaParts.push(`失敗 ${job.failed_cues} ${unit}`);
    if (job.truncated_cues > 0) metaParts.push(`截斷 ${job.truncated_cues} ${unit}`);
    if (job.elapsed_ms > 0) metaParts.push(`${(job.elapsed_ms / 1000).toFixed(1)}s`);
    if (job.error) metaParts.push(jobMessages[job.error_code] || job.error);
    const nextMeta = metaParts.join(" · ");
    rec.metaEl.hidden = !nextMeta;
    if (rec.metaEl.textContent !== nextMeta) rec.metaEl.textContent = nextMeta;

    const formats = _getJobFormats(job);
    const nextOutputsSig = job.published_version + "|" + formats.map(o => `${o.key}|${o.filename}|${o.url}|${o.label}|${o.sha256 || ""}`).join(";");
    rec.dlRow.hidden = !formats.length;
    if (rec.outputsSig !== nextOutputsSig) {
      rec.outputsSig = nextOutputsSig;
      rec.dlRow.replaceChildren(..._buildDownloadControls(formats, { primaryPrefix: "下載", alignRight: false }));
    }

    const canPreview = !!job.published_version || job.status === "completed" || job.status === "completed_with_errors";
    rec.chevBtn.hidden = !canPreview;
    rec.openDirBtn.hidden = !(job.can_open_folder ?? canPreview);
    if (canPreview || job.can_open_folder) {
      rec.chevBtn.setAttribute("aria-expanded", String(isOpen));
      rec.chevLabel.textContent = isOpen ? "收合預覽" : "展開預覽";
      rec.chevBtn.onclick = () => _toggleCardExpand(rec.job);
      rec.openDirBtn.onclick = async () => {
        try { await kernel.openJobFolder(rec.job.id); }
        catch (err) { toast("開啟資料夾失敗：" + err.message); }
      };
    }

    for (const [action, button] of Object.entries(rec.actionBtns)) {
      button.hidden = !job["can_" + action.replace("-", "_")];
      button.disabled = !!rec.pending;
      button.onclick = () => changeJob(rec, action);
    }
    const showCancel = (job.can_cancel ?? isActive) && !!job.id;
    rec.cancelBtn.hidden = !showCancel;
    if (showCancel) {
      rec.cancelBtn.textContent = job.status === "cancelling" ? "清理中…" : "取消";
      rec.cancelBtn.disabled = job.status === "cancelling" || !!rec.pending;
      rec.cancelBtn.onclick = () => changeJob(rec, "cancel");
    }

    rec.pBox.hidden = !(isOpen && exp);
    if (isOpen && exp) {
      if (exp.items.length) {
        const nextPMeta = `預覽譯文（已載入 ${exp.items.length} / ${exp.total || exp.items.length} ${exp.unit}）`;
        if (rec.pMeta.textContent !== nextPMeta) rec.pMeta.textContent = nextPMeta;
        const nextItemsSig = `${job.result_revision}:${exp.kind}:${exp.items.length}:${exp.items[exp.items.length - 1]?.id ?? ""}`;
        if (rec.itemsSig !== nextItemsSig) {
          rec.itemsSig = nextItemsSig;
          rec.pTableSlot.replaceChildren(_buildPreviewTableEl(exp.items, exp.kind, job));
        }
        const rem = exp.total - exp.items.length;
        rec.pMoreBtn.hidden = !(rem > 0);
        if (rem > 0) {
          rec.pMoreBtn.textContent = exp.loading ? "載入中…" : `▾ 載入更多（剩餘 ${rem} ${exp.unit}）`;
          rec.pMoreBtn.disabled = exp.loading;
          rec.pMoreBtn.onclick = () => _loadCardItems(rec.job, 200);
        }
      } else {
        rec.pMeta.textContent = exp.loading ? "正在載入譯文預覽…" : "目前無可預覽內容。";
        if (rec.itemsSig !== "") {
          rec.itemsSig = "";
          rec.pTableSlot.replaceChildren();
        }
        rec.pMoreBtn.hidden = true;
      }
    }
  }

  function _closeFmtMenus() {
    for (const menu of document.querySelectorAll(".fmt-menu:not([hidden])")) {
      menu.hidden = true;
    }
  }
  document.addEventListener("click", ev => {
    if (!ev.target?.closest?.(".fmt-dd")) _closeFmtMenus();
  });
  document.addEventListener("keydown", ev => {
    if (ev.key === "Escape") _closeFmtMenus();
  });

  function _getJobFormats(job) {
    if (Array.isArray(job.available_formats) && job.available_formats.length) {
      return job.available_formats;
    }
    const raw = (job.outputs || []).slice();
    const order = {
      srt_bilingual: 0,
      srt_zh: 1,
      txt_bilingual: 2,
      txt_zh: 3,
      lrc_bilingual: 4,
      lrc_zh: 5
    };
    return raw.sort((a, b) => (order[a?.key] ?? 99) - (order[b?.key] ?? 99));
  }

  function _buildDownloadControls(formats, { primaryPrefix = "", alignRight = false } = {}) {
    if (!formats.length) return [];
    const primary = formats[0];
    const primaryText = primaryPrefix && primary.label && !primary.label.startsWith(primaryPrefix)
      ? `${primaryPrefix}${primary.label}`
      : (primary.label || "下載");
    const dlBtn = element("button", primaryText);
    dlBtn.type = "button";
    dlBtn.className = "job-dl-btn primary-dl";
    dlBtn.title = "選擇資料夾儲存 " + (primary.filename || "");
    dlBtn.onclick = () => saveUrlWithPicker(primary.url, primary.filename);
    const nodes = [dlBtn];
    if (formats.length > 1) {
      const dd = document.createElement("div");
      dd.className = "fmt-dd";
      const toggle = element("button", "其他格式 ▾");
      toggle.type = "button";
      toggle.className = "fmt-toggle";
      toggle.setAttribute("aria-expanded", "false");
      const menu = document.createElement("div");
      menu.className = alignRight ? "fmt-menu align-right" : "fmt-menu";
      menu.hidden = true;
      for (const fmt of formats.slice(1)) {
        const item = element("button", fmt.label || fmt.filename || fmt.key);
        item.type = "button";
        item.title = "選擇資料夾儲存 " + (fmt.filename || "");
        item.onclick = ev => {
          ev?.stopPropagation?.();
          menu.hidden = true;
          toggle.setAttribute("aria-expanded", "false");
          saveUrlWithPicker(fmt.url, fmt.filename);
        };
        menu.append(item);
      }
      toggle.onclick = ev => {
        ev?.stopPropagation?.();
        const willOpen = menu.hidden;
        _closeFmtMenus();
        menu.hidden = !willOpen;
        toggle.setAttribute("aria-expanded", String(willOpen));
      };
      dd.append(toggle, menu);
      nodes.push(dd);
    }
    return nodes;
  }

  function _formatJobTime(ms) {
    if (!ms) return "";
    const d = new Date(ms);
    if (Number.isNaN(d.getTime())) return "";
    const pad = n => String(n).padStart(2, "0");
    return `${d.getFullYear()}/${pad(d.getMonth() + 1)}/${pad(d.getDate())} ${pad(d.getHours())}:${pad(d.getMinutes())}`;
  }

  function _partitionMainJobs(list) {
    const visible = [];
    let recentDone = 0;
    let hiddenCount = 0;
    for (const job of list) {
      if (job.archived) { hiddenCount++; continue; }
      const isUrgent = ACTIVE_JOB_STATUSES.has(job.status) || job.status === "paused" || job.status === "interrupted";
      if (isUrgent) {
        visible.push(job);
      } else if (!job.legacy && job.status !== "legacy" && recentDone < RECENT_COMPLETED_LIMIT) {
        visible.push(job);
        recentDone++;
      } else {
        hiddenCount++;
      }
    }
    return { visible, hiddenCount };
  }

  function _renderHistoryList() {
    const listEl = $("fileHistoryList");
    const emptyEl = $("fileHistoryEmpty");
    if (!listEl || !emptyEl) return;
    if (!jobsList.length) {
      listEl.hidden = true;
      listEl.replaceChildren();
      emptyEl.hidden = false;
      write("fileJobBadge", showArchived ? "已封存 0" : "0 筆");
      return;
    }
    emptyEl.hidden = true;
    listEl.hidden = false;
    write("fileJobBadge", `${showArchived ? "已封存 " : ""}${jobsList.length} 筆${nextCursor ? "+" : ""}`);
    listEl.replaceChildren(...jobsList.map(job => {
      const row = document.createElement("div");
      row.className = "history-row";
      const main = document.createElement("div");
      main.className = "history-row-main";
      const title = element("div", job.filename || "未命名檔案");
      title.className = "history-row-title";
      title.title = job.filename || "";
      const metaBits = [];
      const ts = _formatJobTime(job.updated_at_ms || job.created_at_ms);
      if (ts) metaBits.push(ts);
      metaBits.push(STATUS_LABEL[job.status] || job.status);
      if (job.failed_cues > 0) metaBits.push(`失敗 ${job.failed_cues}`);
      const meta = element("div", metaBits.join(" · "));
      meta.className = "history-row-meta";
      main.append(title, meta);

      const acts = document.createElement("div");
      acts.className = "history-row-actions";
      const formats = _getJobFormats(job);
      if (formats.length) {
        acts.append(..._buildDownloadControls(formats, { primaryPrefix: "", alignRight: true }));
      }
      if (job.can_open_folder ?? ((job.outputs || []).length > 0)) {
        const openBtn = element("button", "開啟資料夾");
        openBtn.type = "button";
        openBtn.className = "outline job-action";
        openBtn.onclick = async () => {
          try { await kernel.openJobFolder(job.id); }
          catch (err) { toast("開啟資料夾失敗：" + err.message); }
        };
        acts.append(openBtn);
      }
      for (const [action, label] of [["resume", "繼續"], ["retry-failed", "僅重試失敗"], ["archive", "封存"], ["restore", "復原"]]) {
        if (!job["can_" + action.replace("-", "_")]) continue;
        const btn = element("button", label);
        btn.type = "button";
        btn.className = "outline job-action";
        btn.disabled = !!jobCardCache.get(job.id)?.pending;
        btn.onclick = () => changeJob(_jobCardRecord(job), action);
        acts.append(btn);
      }
      row.append(main, acts);
      return row;
    }));
  }

  function renderJobGrid() {
    const grid = $("fileJobGrid");
    if (!grid) return;
    if ($("fileProgressBox")) $("fileProgressBox").hidden = true;
    if ($("fileOutputsBox")) $("fileOutputsBox").hidden = true;
    if ($("filePreviewBar")) $("filePreviewBar").hidden = true;
    if ($("filePreviewWrap")) $("filePreviewWrap").hidden = true;
    if ($("filePreviewMore")) $("filePreviewMore").hidden = true;

    const aliveIds = new Set(jobsList.map(j => j.id));
    for (const id of Array.from(jobCardCache.keys())) {
      if (!aliveIds.has(id)) jobCardCache.delete(id);
    }
    for (const id of Array.from(expandedJobs.keys())) {
      if (!aliveIds.has(id)) expandedJobs.delete(id);
    }

    if (historyOpen) {
      grid.hidden = true;
      grid.replaceChildren();
      if ($("fileEmpty")) $("fileEmpty").hidden = true;
      if ($("fileQueueMore")) $("fileQueueMore").hidden = true;
      _renderHistoryList();
      syncFileAvailability();
      return;
    }

    const { visible, hiddenCount } = _partitionMainJobs(jobsList);
    const moreNote = $("fileQueueMore");
    if (moreNote) {
      if (hiddenCount > 0 || nextCursor) {
        moreNote.textContent = hiddenCount > 0
          ? `還有 ${hiddenCount}${nextCursor ? "+" : ""} 筆較早紀錄，點「歷史紀錄」查看`
          : "點「歷史紀錄」查看較早紀錄";
        moreNote.hidden = false;
      } else {
        moreNote.hidden = true;
      }
    }

    if (!visible.length) {
      grid.hidden = true;
      grid.replaceChildren();
      if ($("fileEmpty")) $("fileEmpty").hidden = false;
      write("fileJobBadge", "待機");
      syncFileAvailability();
      return;
    }
    if ($("fileEmpty")) $("fileEmpty").hidden = true;
    grid.hidden = false;
    syncFileColsUI();

    const activeCount = visible.filter(j => j.status === "running" || j.status === "uploading" || j.status === "cancelling").length;
    const queuedCount = visible.filter(j => j.status === "queued").length;
    const doneCount = visible.filter(j => j.status === "completed" || j.status === "completed_with_errors").length;
    const badgeParts = [];
    if (activeCount) badgeParts.push(`處理中 ${activeCount}`);
    if (queuedCount) badgeParts.push(`排隊 ${queuedCount}`);
    if (doneCount) badgeParts.push(`完成 ${doneCount}`);
    write("fileJobBadge", badgeParts.join(" · ") || `${visible.length} 筆`);

    const orderedCards = [];
    for (const job of visible) {
      const rec = _jobCardRecord(job);
      _updateJobCardRecord(rec);
      orderedCards.push(rec.card);
    }

    // Reconcile children in place without replacing persistent preview nodes.
    const desiredSet = new Set(orderedCards);
    for (const child of Array.from(grid.children || [])) {
      if (!desiredSet.has(child)) child.remove();
    }
    for (let i = 0; i < orderedCards.length; i++) {
      const node = orderedCards[i];
      if (grid.children[i] !== node) {
        grid.insertBefore(node, grid.children[i] || null);
      }
    }
    syncFileAvailability();
  }

  async function refreshJobsNow() {
    if (file || !available()) {
      clearTimeout(jobPollTimer);
      jobPollTimer = null;
      return;
    }
    const seq = ++jobsFetchSeq;
    const generation = jobGeneration;
    const reqInstanceId = lastInstanceId;
    jobsFetchInFlight = true;
    try {
      const data = await kernel.listJobs({ archived: historyOpen && showArchived, cursor: historyOpen ? cursors[cursors.length - 1] : null, q: historyOpen ? histQuery : "" });
      if (!isCurrentJob(generation, data)) return;
      if (seq !== jobsFetchSeq || !available() || (reqInstanceId && lastInstanceId && reqInstanceId !== lastInstanceId)) return;
      recoveredJobs = true;
      nextCursor = data.next_cursor || null;
      jobsList = Array.isArray(data.jobs) ? data.jobs : [];
      const reload = [];
      for (const job of jobsList) {
        const st = expandedJobs.get(job.id);
        if (st && st.revision !== job.result_revision) {
          expandedJobs.delete(job.id);
          if (st.open && job.published_version) reload.push(job);
        }
      }
      activeJob = jobsList.find(j => ACTIVE_JOB_STATUSES.has(j.status)) || null;
      renderJobGrid();
      for (const job of reload) _loadCardItems(job);
      if (_hasActiveServerJobs()) {
        scheduleJobsPoll();
      } else {
        clearTimeout(jobPollTimer);
        jobPollTimer = null;
        controls();
      }
    } catch (err) {
      if (seq === jobsFetchSeq && available() && (!reqInstanceId || !lastInstanceId || reqInstanceId === lastInstanceId) && _hasActiveServerJobs()) {
        clearTimeout(jobPollTimer);
        jobPollTimer = setTimeout(() => refreshJobsNow(), 2000);
      }
    } finally {
      if (seq === jobsFetchSeq) jobsFetchInFlight = false;
    }
  }

  function scheduleJobsPoll() {
    const generation = jobGeneration;
    clearTimeout(jobPollTimer);
    jobPollTimer = setTimeout(async () => {
      if (file || !available()) {
        jobPollTimer = null;
        return;
      }
      const prevActive = new Set(jobsList.filter(j => ACTIVE_JOB_STATUSES.has(j.status)).map(j => j.id));
      await refreshJobsNow();
      if (!isCurrentJob(generation)) return;
      const finished = jobsList.filter(j => prevActive.has(j.id) && (j.status === "completed" || j.status === "completed_with_errors"));
      if (finished.length === 1) {
        toast(`完成：${finished[0].filename}`);
      } else if (finished.length > 1) {
        toast(`已完成 ${finished.length} 個檔案翻譯`);
      }
    }, 800);
  }

  async function maybeSyncOverlayPrefs() {
    if (syncedOverlayPrefs || file || !available() || typeof kernel.getOverlayPrefs !== "function") return;
    const pSeq = ++overlayPrefsSeq;
    const reqInstanceId = lastInstanceId;
    try {
      const prefs = await kernel.getOverlayPrefs();
      if (pSeq !== overlayPrefsSeq || !available() || (reqInstanceId && lastInstanceId && reqInstanceId !== lastInstanceId)) return;
      if (prefs && typeof prefs === "object") {
        syncedOverlayPrefs = true;
        if (prefs.style === "cinema" || prefs.style === "card") subStyle = prefs.style;
        if (prefs.theme === "cyan_yellow" || prefs.theme === "yellow_white") subTheme = prefs.theme;
        if (typeof prefs.original_first === "boolean") subOrder = prefs.original_first ? "ja_first" : "zh_first";
        if (typeof prefs.show_original === "boolean" && $("showOriginal")) {
          $("showOriginal").checked = prefs.show_original;
          if ($("original")) $("original").hidden = !prefs.show_original;
        }
        applySubAppearanceToPreview();
      }
    } catch { /* Non-fatal; retry on next health/reconnect */ }
  }

  async function maybeRecoverActiveJob(force = false) {
    if ((!force && recoveredJobs) || file || !available()) return;
    maybeSyncOverlayPrefs();
    await refreshJobsNow();
  }

  $("fileDrop").onclick = () => $("fileInput").click();
  $("fileDrop").onkeydown = event => {
    if (event.key === "Enter" || event.key === " ") {
      event.preventDefault();
      $("fileInput").click();
    }
  };
  $("fileInput").onchange = () => {
    pickFiles($("fileInput").files);
    $("fileInput").value = "";
  };
  $("fileDrop").ondragover = event => { event.preventDefault(); $("fileDrop").classList.add("drag"); };
  $("fileDrop").ondragleave = () => $("fileDrop").classList.remove("drag");
  $("fileDrop").ondrop = event => {
    event.preventDefault();
    $("fileDrop").classList.remove("drag");
    pickFiles(event.dataTransfer?.files);
  };

  async function _reconcileTimedOutUpload(reqId) {
    const generation = jobGeneration;
    let lastMatched = null;
    for (let attempt = 0; attempt < 3; attempt++) {
      try {
        let matched;
        if (kernel.jobByRequest) {
          matched = await kernel.jobByRequest(reqId);
        } else {
          const check = await kernel.listJobs();
          matched = (check.jobs || []).find(j => j.client_request_id === reqId);
        }
        if (!isCurrentJob(generation, matched)) return { outcome: "stale" };
        if (!matched) return { outcome: "unconfirmed", job: null };
        lastMatched = matched;
        if (CONFIRMED_JOB_STATUSES.has(matched.status) || (matched.status === "failed" && matched.can_resume)) {
          return { outcome: "confirmed", job: matched };
        }
        if (FAILED_JOB_STATUSES.has(matched.status)) {
          return { outcome: "failed", job: matched };
        }
        if (PENDING_UPLOAD_STATUSES.has(matched.status) && attempt < 2) {
          await new Promise(resolve => setTimeout(resolve, 400));
          continue;
        }
        return { outcome: "unconfirmed", job: matched };
      } catch (err) {
        if (err.status === 404 && attempt < 2 && isCurrentJob(generation)) {
          await new Promise(resolve => setTimeout(resolve, 400));
          continue;
        }
        if (err.status === 404) return { outcome: "missing" };
        return { outcome: "unconfirmed", job: lastMatched };
      }
    }
    return { outcome: "unconfirmed", job: lastMatched };
  }

  $("fileStart").onclick = async () => {
    if (!pickedFiles.length || fileUploading) return;
    const busyMode = globalBusyMode();
    if (busyMode === "live" || busyMode === "translate") {
      showFileError(busyReason(busyMode));
      return;
    }
    showFileError("");
    const batchSettings = {
      mode: $("fileMode").value,
      asr_mode: $("fileAsrMode").value,
      use_glossary: String($("fileUseGlossary").checked),
      encoding: $("fileEncoding").value,
      ...(health?.languages ? languagePair("file") : {})
    };
    const expectedSig = batchSettings.mode === "live"
      ? (health?.translator?.live_endpoint_sig || "")
      : (health?.translator?.quality_endpoint_sig || "");
    if (!expectedSig) {
      kernel.retry();
      showFileError("正在同步最新模型端點狀態，請稍候再按開始。");
      return;
    }
    const batch = pickedFiles.slice();
    const remaining = batch.slice();
    const generation = jobGeneration;
    uploadRemaining = remaining;
    historyOpen = false;
    showArchived = false;
    histQuery = "";
    if ($("fileHistSearch")) $("fileHistSearch").value = "";
    cursors.length = 1;
    pickedFiles = [];
    pickedFile = null;
    fileUploading = true;
    fileUploadProgressText = `上傳中 0 / ${batch.length}…`;
    fileUploadAbort = new AbortController();
    renderPickedFiles();
    write("fileStatusHint", `正在上傳批次（已提交 0 / ${batch.length}，請勿關閉主視窗）`);
    controls();
    const errs = [];
    let queuedOk = 0;
    try {
      for (let idx = 0; idx < batch.length; idx++) {
        if (!isCurrentJob(generation)) return;
        const f = batch[idx];
        if (fileUploadAbort.signal.aborted) break;
        if (pendingUploads.has(f)) {
          const previous = await _reconcileTimedOutUpload(pendingUploads.get(f));
          if (!isCurrentJob(generation)) return;
          if (previous.outcome === "confirmed") {
            pendingUploads.delete(f);
            remaining.splice(remaining.indexOf(f), 1);
            queuedOk++;
            continue;
          }
          if (!["failed", "missing"].includes(previous.outcome)) {
            errs.push(f.name + "：上次提交狀態尚未確認，未重新上傳。");
            continue;
          }
        }
        const reqId = crypto?.randomUUID ? crypto.randomUUID() : String(Date.now()) + Math.random().toString(16).slice(2);
        fileUploadProgressText = `上傳中 ${queuedOk} / ${batch.length}…`;
        write("fileStatusHint", `正在上傳第 ${idx + 1} / ${batch.length} 個檔案：${f.name}（已提交 ${queuedOk} / ${batch.length}，請勿關閉主視窗）`);
        syncFileAvailability();
        try {
          const params = {
            filename: f.name,
            ...batchSettings,
            client_request_id: reqId,
            expected_instance_id: lastInstanceId,
            expected_endpoint_sig: expectedSig
          };
          pendingUploads.set(f, reqId);
          const response = await kernel.uploadJob(f, params, { signal: fileUploadAbort.signal });
          if (!isCurrentJob(generation, response)) return;
          pendingUploads.delete(f);
          const rIdx = remaining.indexOf(f);
          if (rIdx >= 0) remaining.splice(rIdx, 1);
          queuedOk++;
          await refreshJobsNow();
        } catch (err) {
          if (!isCurrentJob(generation)) return;
          if (err.aborted) break;
          if (err.timedOut && typeof kernel.listJobs === "function") {
            const rec = await _reconcileTimedOutUpload(reqId);
            if (!isCurrentJob(generation)) return;
            if (rec.outcome === "confirmed") {
              pendingUploads.delete(f);
              const rIdx = remaining.indexOf(f);
              if (rIdx >= 0) remaining.splice(rIdx, 1);
              queuedOk++;
              await refreshJobsNow();
              continue;
            }
            if (rec.outcome === "failed") {
              pendingUploads.delete(f);
              const label = rec.job?.status === "cancelled" ? "已取消" : "失敗";
              const detail = rec.job?.error ? `（${rec.job.error}）` : "";
              errs.push(`${f.name}：上傳${label}${detail}，已保留供重試`);
              continue;
            }
            errs.push(`${f.name}：上傳逾時且伺服器狀態未確認，請先確認任務清單避免重複提交`);
            continue;
          }
          if (err.status || !kernel.jobByRequest) pendingUploads.delete(f);
          if (err.code === "STALE_INSTANCE" || err.code === "ENDPOINT_MISMATCH" || (err.status === 409 && /其他視窗變更/.test(err.message || ""))) {
            kernel.retry();
            errs.push(`${f.name}：${err.message}`);
            break;
          }
          errs.push(`${f.name}：${err.message}`);
        }
      }
      if (queuedOk > 0) toast(queuedOk === 1 ? "已加入翻譯任務" : `已將 ${queuedOk} 個檔案加入背景排隊`);
      if (remaining.length > 0 && queuedOk < batch.length) {
        errs.push(`尚有 ${remaining.length} 個檔案未確認提交成功，已保留在清單供確認或重試`);
      }
      if (errs.length) showFileError(errs.join("　"));
    } finally {
      if (generation !== jobGeneration) return;
      uploadRemaining = null;
      fileUploading = false;
      fileUploadProgressText = "";
      fileUploadAbort = null;
      if (remaining.length > 0) {
        const merged = _mergePickedFiles(remaining, pickedFiles, 20);
        pickedFiles = merged.files;
        pickedFile = pickedFiles[0] || null;
        if (merged.droppedNew > 0) {
          toast(`待重試與新加入檔案合計超過 20 件，已保留未提交檔案並略過 ${merged.droppedNew} 個新檔`);
        }
      }
      renderPickedFiles();
      await refreshJobsNow();
      controls();
    }
  };

  $("fileCancel").onclick = async () => {
    if (fileUploading && fileUploadAbort) {
      fileUploadAbort.abort();
      toast("已中止上傳批次");
    }
  };

  function openHistoryView() {
    historyOpen = true;
    cursors.length = 1;
    renderJobGrid();
    return refreshJobsNow();
  }
  $("fileHistory").onclick = () => {
    historyOpen = !historyOpen;
    if (!historyOpen) {
      showArchived = false;
      histQuery = "";
      if ($("fileHistSearch")) $("fileHistSearch").value = "";
    }
    cursors.length = 1;
    renderJobGrid();
    return refreshJobsNow();
  };
  if ($("fileQueueMore")) $("fileQueueMore").onclick = openHistoryView;
  if ($("fileHistAll")) {
    $("fileHistAll").onclick = () => {
      showArchived = false;
      cursors.length = 1;
      return refreshJobsNow();
    };
  }
  if ($("fileShowArchived")) {
    $("fileShowArchived").onclick = () => {
      showArchived = true;
      cursors.length = 1;
      return refreshJobsNow();
    };
  }
  if ($("fileHistSearch")) {
    $("fileHistSearch").addEventListener("input", () => {
      histQuery = $("fileHistSearch").value.trim();
      cursors.length = 1;
      if (histSearchTimer) clearTimeout(histSearchTimer);
      histSearchTimer = setTimeout(() => { histSearchTimer = null; refreshJobsNow(); }, 200);
    });
  }
  $("filePrev").onclick = () => {
    if (cursors.length > 1) cursors.pop();
    return refreshJobsNow();
  };
  $("fileNext").onclick = () => {
    if (nextCursor) cursors.push(nextCursor);
    nextCursor = null;
    return refreshJobsNow();
  };
  $("filePauseAll").onclick = async () => {
    const generation = jobGeneration;
    try {
      const data = await kernel.pauseAllJobs({ expected_instance_id: lastInstanceId });
      if (isCurrentJob(generation, data)) await refreshJobsNow();
    } catch (err) {
      if (isCurrentJob(generation)) showFileError("全部暫停失敗：" + err.message);
    }
  };
  if ($("fileCancelAll")) {
    $("fileCancelAll").onclick = async () => {
      const generation = jobGeneration;
      if (fileUploading && fileUploadAbort) fileUploadAbort.abort();
      try {
        const response = await kernel.cancelAllJobs({ expected_instance_id: lastInstanceId });
        if (!isCurrentJob(generation, response)) return;
        toast("已取消全部排隊與進行中的任務");
        await refreshJobsNow();
      } catch (err) {
        if (isCurrentJob(generation)) showFileError("全部取消失敗：" + err.message);
      }
    };
  }

  if ($("fileSaveAllDir")) {
    $("fileSaveAllDir").onclick = async () => {
      if (fileSavingBatch) return;
      const generation = jobGeneration;
      const allOuts = [];
      for (const job of jobsList) {
        for (const out of job.outputs || []) {
          const version = job.published_version;
          const url = version ? "/v1/jobs/" + encodeURIComponent(job.id) + "/download/" +
            encodeURIComponent(out.key) + "?version=" + version : out.url;
          allOuts.push(Object.freeze({ ...out, jobId: job.id, version, url }));
        }
      }
      if (!allOuts.length) return;
      if (typeof window.showDirectoryPicker !== "function") {
        toast("此視窗不支援資料夾批次寫入，請逐一點擊下載按鈕。");
        return;
      }
      fileSavingBatch = true;
      syncFileAvailability();
      try {
        let dirHandle;
        try {
          dirHandle = await window.showDirectoryPicker({ id: "pt-batch-dir", mode: "readwrite" });
        } catch (err) {
          if (err && err.name === "AbortError") return;
          toast("無法開啟資料夾選擇器：" + (err.message || err));
          return;
        }
        if (typeof dirHandle.entries !== "function" && typeof dirHandle.values !== "function") {
          showFileError("無法列舉目的資料夾既有檔案，已取消批次寫入以保護原檔。");
          return;
        }
        let targetDir = dirHandle;
        let displayFolder = dirHandle.name || "所選資料夾";
        if (typeof dirHandle.getDirectoryHandle === "function") {
          const sub = await _createUniqueExportSubdir(dirHandle);
          targetDir = sub.handle;
          displayFolder = `${displayFolder}/${sub.name}`;
        }

        const usedLower = new Set();
        try {
          if (typeof targetDir.entries === "function") {
            for await (const [entryName] of targetDir.entries()) {
              usedLower.add(_normFilenameKey(entryName));
            }
          } else if (typeof targetDir.values === "function") {
            for await (const entry of targetDir.values()) {
              if (entry?.name) usedLower.add(_normFilenameKey(entry.name));
            }
          }
        } catch (err) {
          showFileError("無法讀取目的資料夾既有檔案清單，已取消批次寫入以保護原檔：" + (err?.message || err));
          return;
        }

        let savedCount = 0;
        const errors = [];
        for (const out of allOuts) {
          if (!isCurrentJob(generation)) {
            showFileError("內核已重新啟動，已停止寫入。請重新匯出。");
            return;
          }
          const rawName = out.filename || "output.txt";
          let w = null;
          let finalName = rawName;
          try {
            // Fetch content BEFORE allocating the native file handle to minimize TOCTOU window.
            const resp = await fetch(out.url, { cache: "no-store", mode: "same-origin" });
            if (!resp.ok) throw new Error("HTTP " + resp.status);
            const blob = await resp.blob();
            if (!isCurrentJob(generation)) throw new Error("內核已重新啟動，請重新匯出。");
            const alloc = await _allocateUniqueFileHandle(targetDir, rawName, usedLower);
            finalName = alloc.name;
            w = await alloc.handle.createWritable();
            if (!isCurrentJob(generation)) throw new Error("內核已重新啟動，請重新匯出。");
            await w.write(blob);
            if (!isCurrentJob(generation)) throw new Error("內核已重新啟動，請重新匯出。");
            await w.close();
            savedCount++;
          } catch (err) {
            if (w && typeof w.abort === "function") {
              try { await w.abort(); } catch { /* ignore */ }
            }
            errors.push(`${finalName}: ${err.message || err}`);
          }
        }
        if (savedCount > 0) toast(`已將 ${savedCount} 個成品存至「${displayFolder}」`);
        if (errors.length) showFileError("部分檔案儲存失敗：" + errors.join("　"));
      } catch (err) {
        showFileError("批次儲存失敗：" + (err?.message || err));
      } finally {
        fileSavingBatch = false;
        syncFileAvailability();
      }
    };
  }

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
    if (!src || !dst) return toast("請填寫原文詞語與繁中譯名");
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
      if (api !== "online") {
        health = null;
        invalidateJobRequests(true);
      }
      controls();
      if (typeof syncPerfDock === "function") syncPerfDock();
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
      if (snapshot?.instance_id) {
        if (lastInstanceId && snapshot.instance_id !== lastInstanceId) {
          invalidateJobRequests(true);
          jobsList = [];
          activeJob = null;
          expandedJobs.clear();
          jobCardCache.clear();
          renderJobGrid();
        }
        lastInstanceId = snapshot.instance_id;
      }
      const serverHasJob = !!(snapshot?.job && ACTIVE_JOB_STATUSES.has(snapshot.job.status)) || snapshot?.translator?.busy_mode === "job";
      const localHasJob = _hasActiveServerJobs() || !!(activeJob && ACTIVE_JOB_STATUSES.has(activeJob.status));
      const idMismatch = Boolean(snapshot?.job?.id && activeJob?.id && snapshot.job.id !== activeJob.id);
      const firstPage = !historyOpen && !showArchived && cursors.length === 1;
      if ((!recoveredJobs || (firstPage && (serverHasJob !== localHasJob || idMismatch))) && !jobsFetchInFlight) {
        maybeRecoverActiveJob(true);
      } else if (!syncedOverlayPrefs) {
        maybeSyncOverlayPrefs();
      }
      controls();
    }
  });
  let actionId = 0;
  $("start").onclick = async () => {
    if ($("start").disabled) return;
    const action = active() ? "stop" : "start";
    let startPayload;
    if (action === "start") {
      const liveSig = health?.translator?.live_endpoint_sig || "";
      const instId = health?.instance_id || "";
      let stopGen = health?.live?.stop_generation;
      if (!liveSig || !instId || !Number.isSafeInteger(stopGen) || stopGen < 0) {
        kernel.retry();
        failure = "正在同步最新收音狀態與模型端點，請稍候再按開始收音。";
        controls();
        return;
      }
      // Stop or engine selection can return before the next health snapshot.
      if (live.instance_id === instId && Number.isSafeInteger(live.stop_generation)) {
        stopGen = Math.max(stopGen, live.stop_generation);
      }
      startPayload = {
        expected_endpoint_sig: liveSig,
        expected_stop_gen: stopGen,
        expected_instance_id: instId,
        ...(health?.languages ? languagePair("live") : {})
      };
    }
    const id = ++actionId;
    pending = action;
    if (pending === "start" && current === demo) show(latest);
    failure = "";
    controls();
    try {
      const res = await (action === "start" ? kernel.start(startPayload) : kernel.stop());
      if (action === "start" && res?.cancelled) {
        kernel.retry();
        toast("收音啟動已取消，正在同步最新狀態");
      }
    } catch (error) {
      if (error.status === 409) {
        kernel.retry();
      }
      if (id === actionId) failure = (pending === "start" ? "無法開始收音：" : "無法停止收音：") + error.message;
    } finally {
      if (id === actionId) {
        pending = "";
        controls();
      }
    }
  };
  if ($("headerStopLive")) {
    $("headerStopLive").onclick = () => {
      if (active() && !$("start").disabled) $("start").onclick();
    };
  }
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
      if ($("liveEngine").disabled) return;
      const target = $("liveEngine").value;
      pending = "engine";
      controls();
      try {
        await kernel.setLiveEngine(target);
        toast("已切換辨識引擎為 " + (target === "nemotron" ? "Nemotron 3.5 串流" : "SenseVoice"));
      } catch (err) {
        toast("切換引擎失敗：" + err.message);
      } finally {
        pending = "";
        controls();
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

  function _syncTestButtonLabel() {
    const btn = $("provTest");
    if (!btn) return;
    const p = provState.profiles.find(x => x.id === provEditingId);
    const label = ($("provName")?.value?.trim()) || p?.name || p?.id || "連線";
    btn.textContent = "測試 " + label;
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
    _syncTestButtonLabel();
    $("provTestResult").hidden = true;
  }

  function _renderProviderSelects() {
    const option = p => new Option(p.name || p.id, p.id);
    $("provLiveSelect").replaceChildren(...provState.profiles.map(option));
    $("provQualitySelect").replaceChildren(...provState.profiles.filter(p => p.prompt_style !== "streamrevise").map(option));
    $("provEditSelect").replaceChildren(...provState.profiles.map(option));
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
  if ($("provName")) {
    $("provName").addEventListener("input", _syncTestButtonLabel);
  }
  if ($("provLiveSelect")) {
    $("provLiveSelect").addEventListener("change", () => {
      _updateProvPrivacyWarn();
      const adv = $("provAdvanced");
      if (adv && !adv.open) {
        _commitCurrentProfileEdits();
        _renderProviderForm($("provLiveSelect").value);
      }
    });
  }
  if ($("provQualitySelect")) {
    $("provQualitySelect").addEventListener("change", () => {
      _updateProvPrivacyWarn();
      const adv = $("provAdvanced");
      if (adv && !adv.open) {
        _commitCurrentProfileEdits();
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
        const targetLabel = p.name || p.id;
        if (res.ok) {
          box.className = "prov-test ok";
          const ttft = res.ttft_ms != null ? ` / TTFT ${res.ttft_ms} ms` : "";
          box.textContent = `[${targetLabel}] 連線成功（${res.latency_ms} ms${ttft}）｜試譯：こんにちは。 → ${res.sample_output}`;
        } else {
          box.className = "prov-test err";
          box.textContent = `[${targetLabel}] 連線失敗：` + (res.error || "未知錯誤");
        }
      } catch (err) {
        box.className = "prov-test err";
        box.textContent = `[${p.name || p.id}] 測試失敗：` + err.message;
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

  // --- Bottom-Right Dual Speedometer Telemetry HUD (All 3 Tabs, Collapsible) ---
  const PERF_ARC_LEN = 119.38;
  const PERF_MAX_CPS = 80;
  let perfTimer = null;
  let perfBusy = false;
  let perfCollapsed = false;
  try {
    perfCollapsed = localStorage.getItem("pt-perf-collapsed") === "1";
  } catch { /* ignore */ }

  function _setGauge(arcId, needleId, ratio) {
    const clamped = Math.max(0, Math.min(1, Number.isFinite(ratio) ? ratio : 0));
    const arc = $(arcId);
    if (arc && arc.style) {
      arc.style.strokeDashoffset = String(PERF_ARC_LEN * (1 - clamped));
    }
    const needle = $(needleId);
    if (needle && needle.style) {
      const deg = -90 + clamped * 180;
      needle.style.transform = `rotate(${deg.toFixed(1)}deg)`;
    }
  }

  function applyPerfCollapsed() {
    const dock = $("perfDock");
    if (!dock) return;
    dock.classList.toggle("collapsed", perfCollapsed);
  }

  function renderPerfDock(data) {
    const dock = $("perfDock");
    if (!dock) return;
    const speed = data?.speed || {};
    const gpu = data?.gpu || {};
    const cps = Number(speed.chars_per_sec) || 0;
    const lastCps = speed.last_chars_per_sec != null ? Number(speed.last_chars_per_sec) : null;
    const ttft = speed.ttft_ms != null ? Math.round(Number(speed.ttft_ms)) : null;

    _setGauge("perfSpeedArc", "perfSpeedNeedle", cps / PERF_MAX_CPS);
    if ($("perfSpeedVal")) $("perfSpeedVal").textContent = cps > 0 ? (cps >= 10 ? String(Math.round(cps)) : cps.toFixed(1)) : "0";
    if ($("perfSpeedSub")) {
      if (ttft != null && cps > 0) $("perfSpeedSub").textContent = `首字 ${ttft} ms`;
      else if (lastCps != null && lastCps > 0) $("perfSpeedSub").textContent = `上次 ${lastCps >= 10 ? Math.round(lastCps) : lastCps.toFixed(1)} 字/s`;
      else $("perfSpeedSub").textContent = "待機";
    }
    if ($("perfModelName")) {
      $("perfModelName").textContent = speed.provider_name || health?.translator?.active_model || "";
    }

    let gpuPct = null;
    let offloadPct = null;
    let gpuSub = "VRAM —";
    if (gpu.available && typeof gpu.gpu_util_pct === "number") {
      gpuPct = gpu.gpu_util_pct;
      const usedG = (Number(gpu.vram_used_mb || 0) / 1024).toFixed(1);
      const totalG = (Number(gpu.vram_total_mb || 0) / 1024).toFixed(1);
      const tempPart = gpu.temp_c != null ? ` · ${gpu.temp_c}°C` : "";
      gpuSub = `${usedG}/${totalG}G${tempPart}`;
    } else if (Array.isArray(speed.vram_status) && speed.vram_status.length > 0) {
      offloadPct = Math.round(Number(speed.vram_status[0].gpu_pct) || 0);
      gpuSub = `模型顯存 ${offloadPct}%`;
    }

    _setGauge("perfGpuArc", "perfGpuNeedle", gpuPct != null ? gpuPct / 100 : 0);
    if ($("perfGpuVal")) $("perfGpuVal").textContent = gpuPct != null ? String(Math.round(gpuPct)) : "—";
    if ($("perfGpuSub")) $("perfGpuSub").textContent = gpuSub;
    const gpuArc = $("perfGpuArc");
    if (gpuArc?.classList) {
      gpuArc.classList.toggle("gpu-ok", gpuPct == null || gpuPct < 70);
      gpuArc.classList.toggle("gpu-warn", gpuPct != null && gpuPct >= 70 && gpuPct < 90);
      gpuArc.classList.toggle("gpu-hot", gpuPct != null && gpuPct >= 90);
    }
    const dotState = speed.busy_mode ? "live" : available() ? "ok" : "error";
    if ($("perfStatusDot")?.dataset) $("perfStatusDot").dataset.state = dotState;
    if ($("perfPillDot")?.dataset) $("perfPillDot").dataset.state = dotState;
    if ($("perfPillText")) {
      const spTxt = cps > 0 ? `${Math.round(cps)} 字/s` : "0 字/s";
      const gpTxt = gpuPct != null
        ? `GPU ${Math.round(gpuPct)}%`
        : offloadPct != null
          ? `模型顯存 ${offloadPct}%`
          : "GPU —";
      $("perfPillText").textContent = `${spTxt} · ${gpTxt}`;
    }
  }

  function stopPerfPolling() {
    clearTimeout(perfTimer);
    perfTimer = null;
  }

  async function pollTelemetryNow() {
    if (perfBusy || file || document.hidden || !available() || typeof kernel.getTelemetry !== "function") {
      return;
    }
    perfBusy = true;
    try {
      const data = await kernel.getTelemetry();
      renderPerfDock(data);
    } catch { /* Non-fatal telemetry miss */ }
    finally {
      perfBusy = false;
      if (!file && !document.hidden && available()) {
        clearTimeout(perfTimer);
        perfTimer = setTimeout(pollTelemetryNow, 1200);
      }
    }
  }

  function syncPerfDock() {
    const dock = $("perfDock");
    if (!dock) return;
    dock.hidden = file;
    applyPerfCollapsed();
    if (!file && !document.hidden && available()) {
      if (!perfTimer && !perfBusy) pollTelemetryNow();
    } else {
      stopPerfPolling();
    }
  }

  if ($("perfToggleBtn")) {
    $("perfToggleBtn").onclick = () => {
      perfCollapsed = true;
      try { localStorage.setItem("pt-perf-collapsed", "1"); } catch { /* ignore */ }
      applyPerfCollapsed();
    };
  }
  if ($("perfPill")) {
    $("perfPill").onclick = () => {
      perfCollapsed = false;
      try { localStorage.setItem("pt-perf-collapsed", "0"); } catch { /* ignore */ }
      applyPerfCollapsed();
      pollTelemetryNow();
    };
  }
  document.addEventListener("visibilitychange", () => syncPerfDock());

  $("retry").onclick = () => {
    if (file) return window.open("http://127.0.0.1:18765/control/", "_blank", "noopener");
    failure = "";
    kernel.retry();
    controls();
    syncPerfDock();
  };
  window.addEventListener("beforeunload", event => {
    if (fileUploading) {
      event.preventDefault();
      event.returnValue = "";
    }
  });
  window.addEventListener("pagehide", () => {
    stopPerfPolling();
    invalidateJobRequests(true);
    kernel.disconnect();
  });
  window.addEventListener("pageshow", event => {
    if (event.persisted) {
      kernel.connect();
      syncPerfDock();
    }
  });
  controls();
  kernel.connect();
  syncPerfDock();
})();
