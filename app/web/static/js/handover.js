/* 交接：新增（專案／論文）、背景分析進度、結果分頁（怎麼打開、架構與運作邏輯、程式地圖、實驗對照、測驗）。 */
(() => {
  const byId = id => document.getElementById(id);
  const el = (tag, content, className) => { const node = document.createElement(tag); if (content !== undefined && content !== null) node.textContent = content; if (className) node.className = className; return node; };
  const btn = (label, action, className = "secondary-button") => { const node = el("button", label, className); node.type = "button"; node.onclick = action; return node; };
  const STEPS = [["map", "程式地圖與事實清單"], ["open", "找出怎麼打開"], ["files", "逐檔分析"], ["modules", "模組整理"], ["arch", "架構與運作邏輯"], ["experiments", "實驗與程式對照"], ["questions", "出題"]];
  const STATUS = { queued: ["排隊中", "warn"], running: ["分析中", "warn"], done: ["已完成", "green"], failed: ["失敗", "red"], stopped: ["已停止", "gray"] };
  const KIND = { project: ["專案", "blue"], paper: ["論文", "violet"] };
  const chip = ([label, tone]) => el("span", label, `chip chip-${tone}`);
  const plain = text => String(text || "").replace(/[*_`#>]/g, "").trim();  // 出處原文去掉 Markdown 符號再顯示
  const status = message => { byId("ho-status").textContent = message || ""; };
  let list = [], projects = [], current = null, tab = "arch", poll = null, quiz = { index: 0, data: null, manage: false };

  // 程式位置 `path:12-30` 用等寬字體標出
  function markdown(text) {
    const node = el("div", undefined, "prose ho-doc");
    if (typeof marked === "undefined") { node.textContent = text || ""; node.style.whiteSpace = "pre-wrap"; return node; }  // Markdown 套件沒載入時顯示純文字
    node.append(...renderMarkdown(text || "").childNodes);
    return node;
  }

  async function load() {
    try {
      const data = await api("/api/handover");
      list = data.handovers; projects = data.projects;
      renderList();
      if (current) await open(current.id, true); else if (list.length) await open(list[0].id); else newForm();
    } catch (error) { status(error.message); }
  }
  window.loadHandover = load;

  function renderList() {
    byId("ho-list").replaceChildren(...(list.length ? list.map(item => {
      const row = el("button", undefined, `ho-item${current && current.id === item.id ? " is-active" : ""}`); row.type = "button";
      const meta = el("span", undefined, "ho-meta");
      const pct = item.status === "running" ? percent(item) : null;
      meta.append(chip(KIND[item.kind]), chip(item.status === "running" && pct !== null ? [`分析中 ${pct}%`, "warn"] : STATUS[item.status]), el("span", `${item.file_count} 個檔案`, "help-text"));
      row.append(el("strong", item.name), meta);
      row.onclick = () => open(item.id);
      return row;
    }) : [el("p", "還沒有交接。按「新增」開始。", "help-text")]));
  }

  function percent(item) {
    const prog = item.progress || {}, steps = STEPS.filter(([k]) => k !== "experiments" || item.kind === "paper");
    let score = 0;
    for (const [key] of steps) {
      const p = prog[key]; if (!p) continue;
      score += p.total ? Math.min(1, (p.done || 0) / p.total) : (item.step === key ? 0.3 : 1);
    }
    return Math.round(score / steps.length * 100);
  }

  function header(item) {
    byId("ho-heading").textContent = item ? item.name : "新增交接";
    byId("ho-badges").replaceChildren(...(item ? [chip(KIND[item.kind]), chip(STATUS[item.status])] : []));
    const actions = [];
    if (item) {
      actions.push(btn("分享", () => openShare(item)));
      if (["queued", "running"].includes(item.status)) actions.push(btn("停止", async () => { await call(`/api/handover/${item.id}/stop`, "POST"); }));
      else actions.push(btn("重新分析", async () => {
        if (!confirm("重新分析？沒改過的檔案會沿用舊摘要；有人修改過的文件與題目會保留。")) return;
        await call(`/api/handover/${item.id}/reanalyze`, "POST");
      }));
      if (item.can_delete) actions.push(btn("刪除", async () => {
        if (!confirm(`刪除交接「${item.name}」？分析結果、題目與作答紀錄都會刪除。`)) return;
        await call(`/api/handover/${item.id}`, "DELETE"); current = null; await load();
      }, "secondary-button danger"));
    }
    byId("ho-actions").replaceChildren(...actions);
  }
  async function call(url, method, body) {
    try { status(""); const data = await api(url, method, body); if (current) await open(current.id, true); else await load(); return data; }
    catch (error) { status(error.message); throw error; }
  }

  // ---------------- 分享 ----------------
  async function openShare(item) {
    const box = el("div", undefined, "ho-card ho-share");
    byId("ho-share-slot").replaceChildren(box);
    async function render(data) {
      box.replaceChildren();
      const head = el("div", undefined, "ho-doc-head");
      head.append(el("h3", "分享這份交接"), el("span", "", "ho-spacer"), btn("關閉", () => box.remove(), "text-button"));
      box.append(head, el("p", "被分享的人可以閱讀、修改文件與題目，也能作答。", "help-text"));
      const all = el("label", undefined, "ho-share-all");
      const check = Object.assign(el("input"), { type: "checkbox", checked: data.share_all, disabled: !data.can_manage });
      check.onchange = async () => { try { render(await api(`/api/handover/${item.id}/share_all`, "POST", { value: check.checked })); await refreshList(); } catch (e) { status(e.message); } };
      all.append(check, el("span", "全實驗室的人都看得到"));
      box.append(all);
      const list = el("div", undefined, "ho-share-list");
      list.append(Object.assign(el("div", undefined, "ho-share-row"), {}));
      list.lastChild.append(el("strong", data.owner_name), el("span", "交接人", "help-text"));
      if (data.project) { const row = el("div", undefined, "ho-share-row"); row.append(el("strong", `共享專案「${data.project}」的成員`), el("span", "跟著專案成員自動更新", "help-text")); list.append(row); }
      for (const m of data.members) {
        const row = el("div", undefined, "ho-share-row");
        row.append(el("strong", m.real_name ? `${m.real_name}（${m.username}）` : m.username), el("span", "成員", "help-text"));
        if (data.can_manage || m.id === currentUser.id) row.append(btn(m.id === currentUser.id ? "退出" : "移除", async () => {
          try { const r = await api(`/api/handover/${item.id}/members/${encodeURIComponent(m.id)}`, "DELETE"); if (r.left) { current = null; await load(); } else render(r); }
          catch (e) { status(e.message); }
        }, "text-button danger"));
        list.append(row);
      }
      box.append(list);
      if (data.can_manage) {
        const form = el("form", undefined, "button-row");
        const input = Object.assign(el("input"), { placeholder: "輸入對方的帳號", maxLength: 32, required: true });
        input.setAttribute("aria-label", "要分享的帳號");
        form.append(input, el("button", "加入", "primary-button"));
        form.onsubmit = async event => {
          event.preventDefault();
          try { render(await api(`/api/handover/${item.id}/members`, "POST", { username: input.value })); status(""); }
          catch (e) { status(e.message); }
        };
        box.append(form); input.focus();
      } else box.append(el("p", "只有交接人或管理員可以新增分享對象。", "help-text"));
    }
    try { render(await api(`/api/handover/${item.id}/members`)); } catch (e) { status(e.message); box.remove(); }
  }
  async function refreshList() {
    try { list = (await api("/api/handover")).handovers; renderList(); } catch (_) { /* 下次再更新 */ }
  }

  // ---------------- 新增 ----------------
  function newForm() {
    byId("ho-share-slot").replaceChildren();
    current = null; clearInterval(poll); renderList(); header(null); byId("ho-tabs").hidden = true; status("");
    const form = el("form", undefined, "ho-new admin-create-box");
    let kind = "project", zip = null, pdf = null;
    const seg = el("div", undefined, "ho-seg");
    const opt = (key, title, desc) => { const b = el("button", undefined, "ho-seg-item"); b.type = "button"; b.dataset.kind = key;
      b.append(el("strong", title), el("span", desc, "help-text")); b.onclick = () => { kind = key; sync(); }; return b; };
    seg.append(opt("project", "專案", "怎麼打開、架構與運作邏輯、程式地圖、測驗"), opt("paper", "論文", "專案的全部內容，再加上「實驗與程式對照」"));
    const name = Object.assign(el("input"), { maxLength: 80, required: true, placeholder: "例如：影像分割 U-Net 實驗" });
    const source = el("select");
    source.append(Object.assign(el("option", "上傳 .zip"), { value: "" }), ...projects.map(p => Object.assign(el("option", `共享專案：${p.name}`), { value: p.id })));
    const zipInput = Object.assign(el("input"), { type: "file", accept: ".zip,application/zip" });
    const pdfInput = Object.assign(el("input"), { type: "file", accept: "application/pdf,.pdf" });
    const zipRow = el("label"); zipRow.append("程式碼壓縮檔（.zip，50 MB 以內）", zipInput);
    const pdfRow = el("label"); pdfRow.append("論文 PDF", pdfInput);
    const label = (text, input, hint) => { const row = el("label"); row.append(text, input, ...(hint ? [el("span", hint, "help-text")] : [])); return row; };
    const err = el("p", undefined, "runtime-error");
    const submit = el("button", "開始分析", "primary-button");
    function sync() {
      seg.querySelectorAll(".ho-seg-item").forEach(b => b.classList.toggle("is-active", b.dataset.kind === kind));
      zipRow.hidden = Boolean(source.value); pdfRow.hidden = kind !== "paper";
    }
    source.onchange = sync;
    async function send(file) {
      const response = await fetch("/api/handover/uploads", { method: "POST", body: file, headers: { "Content-Type": "application/octet-stream" } });
      const data = await response.json(); if (!response.ok) throw new Error(`${file.name}：${data.detail}`); return data.id;
    }
    form.onsubmit = async event => {
      event.preventDefault(); err.textContent = ""; submit.disabled = true;
      try {
        if (!source.value && !zipInput.files[0]) throw new Error("請選擇共享專案，或上傳程式碼 .zip。");
        if (kind === "paper" && !pdfInput.files[0]) throw new Error("論文類型請上傳論文 PDF。");
        submit.textContent = "上傳中…";
        zip = !source.value ? await send(zipInput.files[0]) : null;
        pdf = kind === "paper" ? await send(pdfInput.files[0]) : null;
        submit.textContent = "建立中…";
        const item = await api("/api/handover", "POST", { kind, name: name.value, project_id: source.value || null, zip_upload: zip, pdf_upload: pdf, pdf_name: pdfInput.files[0]?.name || "" });
        current = item; await load();
      } catch (error) { err.textContent = error.message; }
      finally { submit.disabled = false; submit.textContent = "開始分析"; }
    };
    form.append(el("h3", "類型"), seg, label("名稱", name), label("程式碼來源", source, "選共享專案時，專案成員都看得到這份交接；只分析程式與說明文件，資料與模型檔不用放。建議 50 個檔案以內。"),
      zipRow, pdfRow, err, Object.assign(el("div", undefined, "button-row ho-new-foot"), {}));
    form.lastChild.append(el("span", "分析會在背景執行，視模型速度約需數十分鐘。", "help-text"), submit);
    byId("ho-view").replaceChildren(form); sync(); name.focus();
  }
  byId("ho-new").onclick = newForm;

  // ---------------- 開啟一份交接 ----------------
  async function open(id, keepTab = false) {
    clearInterval(poll);
    if (!current || current.id !== id) byId("ho-share-slot").replaceChildren();  // 換到別份交接就收起分享面板
    try { current = await api(`/api/handover/${id}`); }
    catch (error) { status(error.message); current = null; return; }
    const index = list.findIndex(item => item.id === current.id);
    if (index >= 0) list[index] = { ...list[index], ...current }; else list.unshift(current);
    renderList(); header(current);
    if (!keepTab) { tab = "arch"; quiz = { index: 0, data: null, manage: false }; }
    if (["queued", "running"].includes(current.status)) {
      byId("ho-tabs").hidden = true; renderProgress();
      poll = setInterval(async () => {
        if (document.body.dataset.view !== "handover" || !current) return;
        const was = current.status; await open(current.id, true);
        if (!["queued", "running"].includes(current.status) && was !== current.status) status(current.status === "done" ? "分析完成。" : "");
      }, 4000);
      return;
    }
    renderTabs(); renderTab();
  }
  window.openHandover = id => open(id);

  function renderProgress() {
    const item = current, prog = item.progress || {}, pct = percent(item);
    const left = el("div", undefined, "ho-card ho-progress");
    const bar = el("div", undefined, "ho-bar"); const fill = el("div"); fill.style.width = `${pct}%`; bar.append(fill);
    left.append(Object.assign(el("div", undefined, "ho-progress-head"), {}), bar, el("p", item.status === "queued" ? "排隊中，前一份交接分析完就會開始。" : `目前步驟：${(STEPS.find(([k]) => k === item.step) || [, "準備中"])[1]}`, "help-text"));
    left.firstChild.append(el("h3", "分析進度"), el("strong", `${pct}%`, "ho-pct"));
    for (const [key, title] of STEPS) {
      if (key === "experiments" && item.kind !== "paper") continue;
      const p = prog[key], state = !p ? "wait" : item.step === key && !(p.total && p.done >= p.total) ? "run" : "done";
      const row = el("div", undefined, `ho-step is-${state}`);
      const detail = p ? (p.total && key === "files" ? `${p.done} / ${p.total} 個檔案${p.note ? `・${p.note}` : ""}` : p.note || "") : "";
      row.append(el("span", state === "done" ? "✓" : "", "ho-dot"), Object.assign(el("div"), {}));
      row.lastChild.append(el("strong", title), el("span", detail, "help-text"));
      left.append(row);
    }
    left.append(el("p", "可以關掉這個頁面，分析會繼續；完成時「通知」會提醒你。逐檔分析每完成一個檔案就存檔，中斷後可從中斷處繼續。", "pane-note"));
    const right = el("div", undefined, "ho-card ho-files");
    right.append(el("h3", "逐檔分析"), el("p", "已完成的檔案可以先看。", "help-text"));
    for (const f of item.files) {
      const row = el("details", undefined, "ho-file");
      const sum = el("summary"); sum.append(el("span", "", `ho-fdot is-${f.status}`), el("code", f.path), el("span", f.status === "done" ? "" : "等待中", "help-text"));
      row.append(sum, ...(f.summary ? [markdown(f.summary)] : [])); right.append(row);
    }
    if (!item.files.length) right.append(el("p", "逐檔分析開始後會列在這裡。", "help-text"));
    byId("ho-view").replaceChildren(Object.assign(el("div", undefined, "ho-two"), {}));
    byId("ho-view").firstChild.append(left, right);
  }

  // ---------------- 結果分頁 ----------------
  function renderTabs() {
    const tabs = [["open", "怎麼打開"], ["arch", "架構與運作邏輯"], ["modules", "模組說明"], ["map", "程式地圖"], ...(current.kind === "paper" ? [["exp", "實驗對照"]] : []), ["quiz", "測驗"]];
    if (!tabs.some(([k]) => k === tab)) tab = "arch";
    const nav = byId("ho-tabs"); nav.hidden = false;
    nav.replaceChildren(...tabs.map(([key, title]) => {
      const b = el("button", title, "ho-tab"); b.type = "button"; b.setAttribute("role", "tab"); b.setAttribute("aria-selected", String(key === tab));
      b.onclick = () => { tab = key; renderTabs(); renderTab(); }; return b;
    }));
  }
  function renderTab() {
    status(current.status === "failed" ? `分析失敗：${current.error}。按「重新分析」會從中斷處繼續。` : current.status === "stopped" ? "分析已停止，按「重新分析」可以繼續。" : "");
    if (tab === "map") return renderMap();
    if (tab === "exp") return renderExperiments();
    if (tab === "quiz") return renderQuiz();
    renderDoc(tab);
  }

  function renderDoc(key) {
    const doc = current.docs[key];
    const wrap = el("div", undefined, key === "modules" ? "ho-two" : "ho-one");
    const card = el("div", undefined, "ho-card ho-doc-card");
    const head = el("div", undefined, "ho-doc-head");
    const who = doc ? (doc.edited_by_name ? `已由 ${doc.edited_by_name} 修改・${doc.updated_at.slice(5, 16)}` : `AI 產生・${doc.updated_at.slice(5, 16)}`) : "";
    head.append(el("span", who, "help-text"), el("span", "", "ho-spacer"));
    const body = doc ? markdown(doc.content) : el("p", "這部分還沒有產生。", "help-text");
    if (doc) head.append(btn("編輯", () => {
      const area = Object.assign(el("textarea", undefined, "ho-editor"), { value: doc.content, rows: 24 });
      const save = btn("儲存", async () => {
        try { await api(`/api/handover/${current.id}/docs/${key}`, "POST", { content: area.value }); await open(current.id, true); status("已儲存，修改前的版本保留在修改紀錄。"); }
        catch (error) { status(error.message); }
      }, "primary-button");
      const cancel = btn("取消", () => renderDoc(key), "text-button");
      card.replaceChildren(el("p", "用 Markdown 編輯。測驗的標準答案以這些文件為準，改了內容請一併檢查題目。", "help-text"), area, Object.assign(el("div", undefined, "button-row"), {}));
      card.lastChild.append(save, cancel); area.focus();
    }));
    card.append(head, body);
    const history = current.history.filter(h => h.key === key);
    if (history.length) {
      const box = el("details", undefined, "ho-history"); box.append(el("summary", `修改紀錄（${history.length}）`));
      for (const h of history) {
        const row = btn(`${h.created_at.slice(0, 16)}　${h.editor_name} 寫的版本`, async () => {
          try { const old = await api(`/api/handover/${current.id}/history/${h.id}`); const view = el("div", undefined, "ho-old"); view.append(el("p", `${old.editor_name} 寫的版本（${old.created_at}）`, "help-text"), markdown(old.content)); row.after(view); row.disabled = true; }
          catch (error) { status(error.message); }
        }, "text-button");
        box.append(row);
      }
      card.append(box);
    }
    wrap.append(card);
    if (key === "modules") {
      const files = el("div", undefined, "ho-card ho-files");
      files.append(el("h3", "逐檔摘要"));
      for (const f of current.files) { const row = el("details", undefined, "ho-file"); const s = el("summary"); s.append(el("code", f.path), el("span", `${f.lines} 行`, "help-text")); row.append(s, markdown(f.summary)); files.append(row); }
      wrap.append(files);
    }
    byId("ho-view").replaceChildren(wrap);
  }

  async function renderMap() {
    const card = el("div", undefined, "ho-card");
    byId("ho-view").replaceChildren(card);
    card.append(el("p", "載入中…", "help-text"));
    try {
      const data = await api(`/api/handover/${current.id}/map`);
      card.replaceChildren(el("p", "由程式直接解析產生（不經 AI）：上方是檔案之間的使用關係，下方是事實清單（每個檔案定義的函式、使用關係、外部套件、入口）。AI 寫文件時只能依這份清單。", "help-text"));
      if (data.graph && data.graph.includes("-->")) {
        const box = el("div", undefined, "ho-graph"), graph = el("div", data.graph, "mermaid"); box.append(graph); card.append(box);
        try {
          mermaid.initialize({ startOnLoad: false, theme: document.documentElement.dataset.theme === "dark" ? "dark" : "default", flowchart: { useMaxWidth: false } });
          await mermaid.run({ nodes: [graph] });
        } catch (_) { box.replaceChildren(el("p", "呼叫圖太大或格式無法繪製，請看下方結構清單。", "help-text")); }
      }
      card.append(Object.assign(el("pre", data.map || "沒有可分析的結構。", "ho-map"), {}));
    } catch (error) { card.replaceChildren(el("p", error.message, "runtime-error")); }
  }

  // ---------------- 實驗對照 ----------------
  const EXP = { confirmed: ["已確認", "green"], ai: ["AI 推測，待確認", "warn"], missing: ["找不到對應程式", "red"] };
  function renderExperiments() {
    const rows = current.experiments, wrap = el("div", undefined, "ho-one");
    const stats = el("div", undefined, "ho-stats");
    for (const [label, n] of [["表與圖", rows.length], ["已確認", rows.filter(r => r.status === "confirmed").length], ["AI 推測待確認", rows.filter(r => r.status === "ai").length], ["找不到對應程式", rows.filter(r => r.status === "missing").length]]) {
      const box = el("div", undefined, "ho-card ho-stat"); box.append(el("span", label, "help-text"), el("strong", String(n))); stats.append(box);
    }
    const table = el("table", undefined, "admin-table ho-exp"), head = el("tr");
    for (const h of ["論文位置", "內容", "執行的程式", "設定檔／參數", "資料", "狀態", ""]) head.append(el("th", h));
    const tbody = el("tbody");
    for (const r of rows) {
      const tr = el("tr");
      const label = el("td"); label.append(el("strong", r.label));
      const st = el("td"); st.append(chip(EXP[r.status]));
      const act = el("td", undefined, "admin-actions-cell");
      if (r.status === "ai") act.append(btn("確認", () => saveExp(r.id, { status: "confirmed" }), "text-button"));
      act.append(btn("編輯", () => editExp(r), "text-button"), btn("刪除", async () => { if (confirm(`刪除「${r.label}」這一列？`)) { try { await api(`/api/handover/${current.id}/experiments/${r.id}`, "DELETE"); await open(current.id, true); } catch (e) { status(e.message); } } }, "text-button danger"));
      tr.append(label, el("td", r.content), Object.assign(el("td"), {}), Object.assign(el("td"), {}), el("td", r.data || "—"), st, act);
      tr.children[2].append(el("code", r.script || "—")); tr.children[3].append(el("code", r.config || "—"));
      tbody.append(tr);
      if (r.how) { const howRow = el("tr", undefined, "ho-how"); const td = el("td"); td.colSpan = 7; td.append(el("span", "怎麼重現：", "help-text"), markdown(r.how)); howRow.append(td); tbody.append(howRow); }
    }
    const thead = el("thead"); thead.append(head); table.append(thead, tbody);
    const box = el("div", undefined, "admin-table-wrap"); box.append(rows.length ? table : el("p", "沒有找到表或圖，可以手動新增。", "help-text ho-pad"));
    wrap.append(stats, box, Object.assign(el("div", undefined, "button-row"), {}));
    wrap.lastChild.append(btn("新增一列", () => editExp(null)));
    byId("ho-view").replaceChildren(wrap);
  }
  async function saveExp(id, body) {
    try { await api(id ? `/api/handover/${current.id}/experiments/${id}` : `/api/handover/${current.id}/experiments`, "POST", body); await open(current.id, true); }
    catch (error) { status(error.message); }
  }
  function editExp(r) {
    const form = el("form", undefined, "admin-create-box ho-exp-form");
    const fields = [["label", "論文位置（例如 表 3）"], ["content", "內容"], ["script", "執行的程式"], ["config", "設定檔／參數"], ["data", "資料"]];
    const inputs = {};
    form.append(el("h3", r ? `編輯「${r.label}」` : "新增一列"));
    const grid = el("div", undefined, "ho-grid");
    for (const [key, label] of fields) { const row = el("label"); inputs[key] = Object.assign(el("input"), { value: r?.[key] || "", maxLength: 500 }); row.append(label, inputs[key]); grid.append(row); }
    const st = el("select"); for (const [k, [l]] of Object.entries(EXP)) st.append(Object.assign(el("option", l), { value: k }));
    st.value = r?.status || "confirmed"; const stRow = el("label"); stRow.append("狀態", st); grid.append(stRow);
    inputs.how = Object.assign(el("textarea"), { value: r?.how || "", rows: 4, maxLength: 3000 });
    const howRow = el("label"); howRow.append("怎麼重現", inputs.how);
    form.append(grid, howRow, Object.assign(el("div", undefined, "button-row"), {}));
    form.lastChild.append(el("button", "儲存", "primary-button"), btn("取消", renderExperiments, "text-button"));
    form.onsubmit = event => { event.preventDefault(); const body = { status: st.value }; for (const k in inputs) body[k] = inputs[k].value; saveExp(r?.id, body); };
    byId("ho-view").prepend(form); inputs.label.focus();
  }

  // ---------------- 測驗（四選一） ----------------
  const LETTERS = ["A", "B", "C", "D"];
  async function renderQuiz() {
    try { quiz.data = await api(`/api/handover/${current.id}/questions`); }
    catch (error) { byId("ho-view").replaceChildren(el("p", error.message, "runtime-error")); return; }
    if (quiz.manage) return renderManage();
    const questions = quiz.data.questions.filter(q => q.options.length === 4);
    const main = el("div", undefined, "ho-quiz-main");
    if (!questions.length) {
      const card = el("div", undefined, "ho-card");
      card.append(el("p", "還沒有選擇題。可以按「重新分析」讓 AI 出題，或到「管理題目」手動新增。", "help-text"), btn("管理題目", () => { quiz.manage = true; renderQuiz(); }));
      main.append(card); byId("ho-view").replaceChildren(main); return;
    }
    quiz.index = Math.min(quiz.index, questions.length - 1);
    const q = questions[quiz.index];
    const mine = id => quiz.data.attempts.find(a => a.question_id === id && a.user_id === currentUser.id);
    const card = el("div", undefined, "ho-card ho-q");
    const top = el("div", undefined, "ho-q-top");
    top.append(el("span", `第 ${quiz.index + 1} 題 / 共 ${questions.length} 題`, "chip chip-blue"), ...(q.module ? [el("span", q.module, "chip chip-gray")] : []), el("span", "", "ho-spacer"));
    const nav = el("div", undefined, "ho-qnav");
    questions.forEach((item, i) => {
      const a = mine(item.id), b = el("button", String(i + 1), `ho-qn${i === quiz.index ? " is-current" : a ? (a.correct ? " is-ok" : " is-bad") : ""}`);
      b.type = "button"; b.setAttribute("aria-label", `第 ${i + 1} 題${a ? (a.correct ? "，上次答對" : "，上次答錯") : ""}`); b.onclick = () => { quiz.index = i; renderQuiz(); }; nav.append(b);
    });
    top.append(nav);
    const group = el("div", undefined, "ho-options"); group.setAttribute("role", "radiogroup"); group.setAttribute("aria-label", "選項");
    let picked = null;
    const result = el("div");
    q.options.forEach((option, i) => {
      const label = el("label", undefined, "ho-option");
      const radio = Object.assign(el("input"), { type: "radio", name: `ho-q-${q.id}`, value: String(i) });
      radio.onchange = () => { picked = i; submit.disabled = false; };
      label.append(radio, el("span", LETTERS[i], "ho-letter"), el("span", option));
      group.append(label);
    });
    const submit = btn("送出答案", async () => {
      if (picked === null) return;
      submit.disabled = true; status("");
      try {
        const r = await api(`/api/handover/${current.id}/questions/${q.id}/answer`, "POST", { choice: picked });
        group.querySelectorAll(".ho-option").forEach((label, i) => {
          label.classList.toggle("is-right", i === r.correct_index); label.classList.toggle("is-wrong", i === picked && !r.correct);
          label.querySelector("input").disabled = true;
        });
        const box = el("div", undefined, `ho-card ho-result ${r.correct ? "is-ok" : "is-bad"}`);
        box.append(el("strong", r.correct ? "正確" : `錯誤，正確答案是 ${LETTERS[r.correct_index]}`, `chip ${r.correct ? "chip-green" : "chip-red"}`),
          ...(r.explanation ? [el("p", r.explanation)] : []), ...(r.source ? [el("p", `出處（統整文件）：「${plain(r.source)}」`, "help-text")] : []));
        const row = el("div", undefined, "button-row");
        row.append(btn("再作答一次", () => renderQuiz()));
        if (quiz.index < questions.length - 1) row.append(btn("下一題", () => { quiz.index++; renderQuiz(); }, "primary-button"));
        box.append(row); result.replaceChildren(box);
        quiz.data = await api(`/api/handover/${current.id}/questions`); renderSide();
      } catch (error) { status(error.message); submit.disabled = false; }
    }, "primary-button");
    submit.disabled = true;
    card.append(top, el("p", q.question, "ho-question"), group, Object.assign(el("div", undefined, "button-row ho-q-foot"), {}));
    card.lastChild.append(el("span", "答案以「架構與運作邏輯」「模組說明」為準。", "help-text"), el("span", "", "ho-spacer"), submit);
    main.append(card, result);
    const side = el("aside", undefined, "ho-card ho-quiz-side");
    function renderSide() {
      const qs = quiz.data.questions.filter(item => item.options.length === 4), at = quiz.data.attempts;
      const ok = qs.filter(item => mine(item.id)?.correct).length, done = qs.filter(item => mine(item.id)).length;
      side.replaceChildren(el("h3", "我的作答"), el("p", `已作答 ${done} / ${qs.length} 題，最近一次答對 ${ok} 題。`, "help-text"),
        btn("管理題目", () => { quiz.manage = true; renderQuiz(); }), el("h3", "所有人的作答紀錄"));
      const log = el("div", undefined, "ho-attempts");
      for (const a of at.slice(0, 40)) {
        const n = qs.findIndex(item => item.id === a.question_id);
        const row = el("details", undefined, "ho-attempt"); const s = el("summary");
        s.append(el("span", a.correct ? "正確" : "錯誤", `chip ${a.correct ? "chip-green" : "chip-red"}`), el("span", `${a.user_name}・第 ${n + 1 || "?"} 題`), el("span", a.created_at.slice(5, 16), "help-text"));
        row.append(s, el("p", `選了：${a.answer}`)); log.append(row);
      }
      side.append(at.length ? log : el("p", "還沒有人作答。", "help-text"));
    }
    renderSide();
    const wrap = el("div", undefined, "ho-two"); wrap.append(main, side);
    byId("ho-view").replaceChildren(wrap);
  }

  function renderManage() {
    const wrap = el("div", undefined, "ho-one");
    const head = el("div", undefined, "button-row");
    head.append(el("p", "交接的上一代與下一代都可以修改題目、選項與正確答案。題目請檢查概念理解，正確答案要能在統整文件中找到。", "help-text ho-grow"),
      btn("新增題目", () => editQ(null)), btn("回到測驗", () => { quiz.manage = false; renderQuiz(); }, "primary-button"));
    wrap.append(head);
    quiz.data.questions.forEach((q, i) => {
      const card = el("div", undefined, "ho-card ho-qedit");
      const top = el("div", undefined, "ho-doc-head");
      top.append(el("strong", `第 ${i + 1} 題`), ...(q.module ? [el("span", q.module, "chip chip-gray")] : []),
        el("span", `${q.updated_by_name === "AI" ? "AI 出題" : `${q.updated_by_name} 修改`}・${q.updated_at.slice(5, 16)}`, "help-text"),
        el("span", "", "ho-spacer"), btn("編輯", () => editQ(q, card), "text-button"),
        btn("刪除", async () => { if (confirm(`刪除第 ${i + 1} 題？`)) { try { await api(`/api/handover/${current.id}/questions/${q.id}`, "DELETE"); renderQuiz(); } catch (e) { status(e.message); } } }, "text-button danger"));
      card.append(top, el("p", q.question, "ho-question"));
      if (q.options.length === 4) {
        const list = el("ol", undefined, "ho-opt-list");
        q.options.forEach((o, k) => list.append(el("li", `${LETTERS[k]}. ${o}${k === q.correct ? "　✓ 正確答案" : ""}`, k === q.correct ? "is-right" : "")));
        card.append(list);
      } else card.append(el("p", "這題是舊版的簡答題，請按「編輯」補上 4 個選項，或刪除。", "runtime-error"));
      if (q.answer) card.append(el("p", `解析：${q.answer}`, "help-text"));
      if (q.source) card.append(el("p", `出處：「${plain(q.source)}」`, "help-text"));
      wrap.append(card);
    });
    byId("ho-view").replaceChildren(wrap);
  }
  function editQ(q, anchor) {
    const form = el("form", undefined, "admin-create-box");
    const input = (value, max, rows) => rows ? Object.assign(el("textarea"), { value: value || "", rows, maxLength: max }) : Object.assign(el("input"), { value: value || "", maxLength: max });
    const question = input(q?.question, 500, 2); question.required = true;
    const options = [0, 1, 2, 3].map(k => { const box = input(q?.options?.[k], 300); box.required = true; return box; });
    const correct = el("select"); LETTERS.forEach((l, k) => correct.append(Object.assign(el("option", l), { value: String(k) })));
    correct.value = String(q?.correct ?? 0);
    const module = input(q?.module, 80), answer = input(q?.answer, 2000, 3), source = input(q?.source, 1000, 2);
    const row = (label, node) => { const r = el("label"); r.append(label, node); return r; };
    form.append(el("h3", q ? "編輯題目" : "新增題目"), row("題目", question), ...options.map((box, k) => row(`選項 ${LETTERS[k]}`, box)),
      row("正確答案", correct), row("類別（選填，例如 核心概念、流程）", module), row("解析：為什麼正確（選填）", answer), row("出處：統整文件中的原文（選填）", source),
      Object.assign(el("div", undefined, "button-row"), {}));
    form.lastChild.append(el("button", "儲存", "primary-button"), btn("取消", renderManage, "text-button"));
    form.onsubmit = async event => {
      event.preventDefault();
      const body = { question: question.value, options: options.map(o => o.value), correct: Number(correct.value), module: module.value, answer: answer.value, source: source.value };
      try { await api(q ? `/api/handover/${current.id}/questions/${q.id}` : `/api/handover/${current.id}/questions`, "POST", body); renderQuiz(); }
      catch (error) { status(error.message); }
    };
    if (anchor) anchor.replaceWith(form); else byId("ho-view").firstChild.after(form);
    question.focus();
  }
})();
