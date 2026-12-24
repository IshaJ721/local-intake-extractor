"use strict";

const $ = (s, root = document) => root.querySelector(s);
const $$ = (s, root = document) => [...root.querySelectorAll(s)];
const el = (tag, props = {}, ...kids) => {
  const e = document.createElement(tag);
  for (const [k, v] of Object.entries(props)) {
    if (v == null) continue;
    if (k === "class") e.className = v;
    else if (k === "text") e.textContent = v;
    else if (k.startsWith("on")) e.addEventListener(k.slice(2), v);
    else if (k === "dataset") Object.assign(e.dataset, v);
    else e[k] = v;
  }
  e.append(...kids.flat().filter((x) => x != null && x !== false));
  return e;
};
const human = (s) => String(s).replace(/_/g, " ");
const badge = (text, cls = "") => el("span", { class: `tag ${cls}`, text });

let SCHEMA = null;
let ME = null;
const isAdmin = () => ME && ME.role === "admin";

async function api(path, opts = {}) {
  const headers = { "X-Intake": "1", ...(opts.headers || {}) };
  const res = await fetch(path, { credentials: "same-origin", ...opts, headers });
  let body = null;
  try { body = await res.clone().json(); } catch { /* non-JSON */ }
  if (res.status === 401 && path !== "/api/login") showLogin("Session expired. Please sign in again.");
  if (!res.ok) {
    const detail = body && body.detail;
    const err = new Error(typeof detail === "string" ? detail : `Request failed (${res.status})`);
    err.detail = detail;
    throw err;
  }
  return body ?? res;
}
const postJSON = (path, data) => api(path, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(data) });
const postFile = (path, file) => { const fd = new FormData(); fd.append("file", file); return api(path, { method: "POST", body: fd }); };

function show(id, on) { $(id).classList.toggle("hidden", !on); }
function notice(sel, text) { $(sel).textContent = text || ""; show(sel, !!text); }

async function download(path, fallbackName) {
  try {
    const res = await api(path);
    const blob = await res.blob();
    const name = (res.headers.get("Content-Disposition") || "").match(/filename="([^"]+)"/)?.[1] || fallbackName;
    const a = el("a", { href: URL.createObjectURL(blob), download: name });
    a.click();
    setTimeout(() => URL.revokeObjectURL(a.href), 1000);
  } catch (err) { alert(err.message); }
}

// ======================= shell =======================

function showLogin(msg = "") {
  show("#shell", false);
  show("#login-view", true);
  $("#login-error").textContent = msg;
  ME = null; clearTimeout(pollTimer);
  QUEUE = []; UPLOADING = []; renderQueue(); closeReview(); // only cleared from the screen; kept on the server
}

async function showApp(me) {
  ME = me;
  show("#login-view", false); show("#shell", true);
  $("#who").textContent = me.user;
  $("#role").textContent = me.role;
  document.body.classList.toggle("is-admin", isAdmin());
  SCHEMA = await api("/api/schema");
  switchTab("new");
  loadInbox();
  const h = await api("/api/health");
  // Shown only when something is broken; nothing when everything is running.
  const problems = [
    !h.ollama.reachable && "Local AI is not running. Start it with: ollama serve",
    h.ollama.reachable && !h.ollama.model_installed && `AI model missing. Run: ollama pull ${h.ollama.model}`,
    !h.tesseract && "OCR is not installed. Run: brew install tesseract",
  ].filter(Boolean);
  $("#health").replaceChildren(...problems.map((t) => el("div", { class: "h-bad", text: t })));
}

const VIEWS = { new: "#new-view", records: "#records-view", patients: "#patients-view", drugs: "#drugs-view" };
function switchTab(tab) {
  $$(".tab").forEach((b) => b.classList.toggle("active", b.dataset.tab === tab));
  for (const [k, sel] of Object.entries(VIEWS)) show(sel, k === tab);
  show("#review", false);
  if (tab === "records") loadRecords();
  if (tab === "patients") loadPatients();
  if (tab === "drugs") loadDrugs();
  window.scrollTo(0, 0);
}

// ======================= document inbox =======================

// The inbox lives on the server (encrypted), so it survives reloads, sign-outs and restarts.
let QUEUE = []; // [{id, name, status, error, note}] as returned by /api/inbox
let UPLOADING = []; // files still being sent: [{name, status: "uploading"|"error", error}]
let reviewing = null; // {id, ...}
let pollTimer = null;
let seenReady = new Set(); // auto-open documents that finish reading while you wait

const STATUS = {
  uploading: ["Uploading…", "st-busy"], queued: ["Waiting", "st-muted"], extracting: ["Reading…", "st-busy"],
  ready: ["Ready to review", "st-ready"], saved: ["Saved", "st-ok"], error: ["Failed", "st-err"],
};

async function loadInbox() {
  if (!ME) return;
  const prevReady = new Set(QUEUE.filter((q) => q.status === "ready").map((q) => q.id));
  try { QUEUE = await api("/api/inbox"); } catch { return; }
  renderQueue();
  const busy = QUEUE.some((q) => ["queued", "extracting"].includes(q.status));
  clearTimeout(pollTimer);
  if (busy) pollTimer = setTimeout(loadInbox, 2500);
  // Open a document that just finished, if you're on the Documents page and not mid-review.
  const fresh = QUEUE.find((q) => q.status === "ready" && !prevReady.has(q.id) && seenReady.has(q.id));
  if (fresh && !reviewing && onDocs()) openReview(fresh);
  QUEUE.forEach((q) => { if (q.status !== "ready") seenReady.add(q.id); });
}

function renderQueue() {
  const n = (s) => QUEUE.filter((q) => q.status === s).length;
  const all = [...QUEUE, ...UPLOADING];
  const busy = n("queued") + n("extracting") + UPLOADING.filter((u) => u.status === "uploading").length;
  $("#queue-summary").textContent = all.length
    ? [busy && `${busy} reading`, n("ready") && `${n("ready")} to review`, n("saved") && `${n("saved")} saved`].filter(Boolean).join(", ")
      || "PDF, fax TIFF or image. You can select several, or drag them onto this page."
    : "PDF, fax TIFF or image. You can select several, or drag them onto this page.";
  $("#inbox-count").textContent = n("ready");
  show("#inbox-count", n("ready") > 0);
  show("#queue-empty", all.length === 0);
  show("table.inbox", all.length > 0);
  show("#new-view .panel-head", all.length > 0);
  $("#queue").replaceChildren(...all.map((q) => {
    const [label, cls] = STATUS[q.status];
    const act = (fn) => async () => { try { await fn(); } catch (err) { alert(err.message); } loadInbox(); };
    return el("tr", {},
      el("td", { text: q.name }),
      el("td", {}, el("span", { class: `pill ${cls}`, text: label })),
      el("td", { class: `q-result${q.status === "error" ? " err" : ""}`, text: q.status === "saved" ? q.note : q.status === "error" ? q.error : "" }),
      el("td", {},
        q.status === "ready" ? el("button", { class: "small", text: "Review", onclick: () => openReview(q) }) : null,
        q.id && q.status === "error" ? el("button", { class: "secondary small", text: "Retry", onclick: act(() => api(`/api/inbox/${q.id}/retry`, { method: "POST" })) }) : null,
        q.id && ["queued", "error", "ready"].includes(q.status)
          ? el("button", { class: "link muted", text: "Remove", onclick: act(async () => {
            if (q.status === "ready" && !confirm("Remove this document without saving it?")) return;
            await api(`/api/inbox/${q.id}/delete`, { method: "POST" });
          }) }) : null,
        !q.id && q.status === "error" ? el("button", { class: "link muted", text: "Remove", onclick: () => { UPLOADING.splice(UPLOADING.indexOf(q), 1); renderQueue(); } }) : null));
  }));
}

async function enqueue(files) {
  const items = files.map((f) => ({ name: f.name, file: f, status: "uploading" }));
  UPLOADING.push(...items);
  renderQueue();
  for (const u of items) {
    try {
      const r = await postFile("/api/inbox", u.file);
      seenReady.add(r.id);
      UPLOADING.splice(UPLOADING.indexOf(u), 1);
    } catch (err) { u.status = "error"; u.error = err.message; }
    u.file = null;
    await loadInbox();
  }
}

$("#file").addEventListener("change", (e) => { enqueue([...e.target.files]); e.target.value = ""; });
// Drag files anywhere on the Documents page.
let dragDepth = 0;
const onDocs = () => !$("#new-view").classList.contains("hidden");
const hasFiles = (e) => [...(e.dataTransfer?.types || [])].includes("Files");
window.addEventListener("dragenter", (e) => { if (hasFiles(e) && onDocs()) { dragDepth++; show("#drop-overlay", true); } });
window.addEventListener("dragleave", () => { if (--dragDepth <= 0) { dragDepth = 0; show("#drop-overlay", false); } });
window.addEventListener("dragover", (e) => { if (hasFiles(e)) e.preventDefault(); });
window.addEventListener("drop", (e) => {
  if (!hasFiles(e)) return;
  e.preventDefault(); dragDepth = 0; show("#drop-overlay", false);
  if (onDocs()) enqueue([...e.dataTransfer.files]);
});

$("#queue-clear").addEventListener("click", async () => {
  UPLOADING = UPLOADING.filter((u) => u.status === "uploading");
  await api("/api/inbox/clear-finished", { method: "POST" }).catch(() => {});
  loadInbox();
});

// ======================= review =======================

let zoom = 1;
function setZoom(z) { zoom = Math.min(2.5, Math.max(0.5, z)); $("#doc-pages").style.setProperty("--zoom", zoom); }
$("#zoom-in").addEventListener("click", () => setZoom(zoom + 0.15));
$("#zoom-out").addEventListener("click", () => setZoom(zoom - 0.15));
function setViewer(mode) {
  const pages = mode === "page";
  $("#view-page").classList.toggle("active", pages);
  $("#view-text").classList.toggle("active", !pages);
  show("#doc-pages", pages); show("#doc-text", !pages);
  $("#zoom-in").disabled = $("#zoom-out").disabled = !pages;
}
$("#view-page").addEventListener("click", () => setViewer("page"));
$("#view-text").addEventListener("click", () => setViewer("text"));

function closeReview() {
  reviewing = null;
  $("#review-fields").replaceChildren();
  $("#doc-pages").replaceChildren();
  $("#doc-text").textContent = "";
  show("#review", false);
}

$("#review-back").addEventListener("click", () => { closeReview(); loadInbox(); });

async function openReview(q) {
  let r;
  try { r = await api(`/api/inbox/${q.id}`); } catch (err) { alert(err.message); loadInbox(); return; }
  reviewing = { ...q, result: r };
  const ready = QUEUE.filter((x) => x.status === "ready");
  $("#review-file").textContent = q.name;
  const pos = ready.findIndex((x) => x.id === q.id);
  $("#review-pos").textContent = ready.length > 1 ? `${pos + 1} of ${ready.length} to review` : "";
  $("#doc-pages").replaceChildren(...(r.page_images || []).map((src, i) => el("img", { src, alt: `Page ${i + 1}` })));
  $("#doc-text").textContent = r.document_text;
  setViewer(r.page_images && r.page_images.length ? "page" : "text");
  $("#view-page").disabled = !(r.page_images && r.page_images.length);
  setZoom(1);
  const warns = [...r.warnings];
  if (r.ocr_pages.length) warns.push(`Page ${r.ocr_pages.join(", ")} was scanned and read with OCR. Check values closely.`);
  $("#doc-warnings").textContent = warns.join(" ");
  show("#doc-warnings", warns.length > 0);
  renderMatches(r);
  renderReview(r);
  $("#confirm").checked = false;
  $("#save-btn").disabled = true;
  $("#save-status").textContent = "";
  show("#review", true);
  $(".fields-scroll").scrollTop = 0;
  $(".viewer").scrollTop = 0;
  renderQueue();
}

function renderMatches(r) {
  const pm = r.patient_match;
  const hasPatient = r.fields.patient_last_name?.value || r.fields.insurance_member_id?.value;
  const patient = pm
    ? el("div", { class: "match ok" }, el("strong", { text: "Patient" }), `${pm.name} (${pm.patient_code})`)
    : el("div", { class: "match" }, el("strong", { text: "Patient" }), hasPatient ? "New. An ID is assigned on save." : "None found on this document.");
  const dm = r.drug_matches || [];
  const med = r.fields.medication_name?.value;
  const drug = dm.length
    ? el("div", { class: "match ok" }, el("strong", { text: "Drug" }),
      dm.map((d) => [d.brand_name, d.generic_name && `(${d.generic_name})`, d.route && `· ${d.route}`, d.hcpcs && `· HCPCS ${d.hcpcs}`].filter(Boolean).join(" ")).join("; "))
    : el("div", { class: "match" + (med ? " warn" : "") }, el("strong", { text: "Drug" }), med ? `${med}: not in the drug list` : "None found on this document.");
  $("#matches").replaceChildren(patient, drug);
}

function markEdited() { $("#confirm").checked = false; $("#save-btn").disabled = true; }

function renderReview(r) {
  const root = $("#review-fields");
  root.replaceChildren();
  const hideEmpty = $("#hide-empty").checked;
  const bySection = {};
  for (const f of SCHEMA.fields) (bySection[f.section] ||= []).push(f);
  for (const [section, fields] of Object.entries(bySection)) {
    const tbody = el("tbody");
    let shown = 0;
    for (const f of fields) {
      const v = r.fields[f.name] || { value: null, status: "missing", message: "Not found" };
      const tr = el("tr", { class: `s-${v.status}` });
      if (v.status === "missing") { tr.classList.add("empty-row"); if (hideEmpty) tr.classList.add("hidden"); } else shown++;
      const msg = el("span", { class: "f-msg", text: v.status === "ok" || v.status === "missing" ? "" : v.message });
      const input = el("input", { value: v.value || "", dataset: { field: f.name },
        oninput: () => { tr.className = "s-edited"; msg.textContent = "Edited"; markEdited(); } });
      tr.append(
        el("td", { class: "f-name", text: f.label, title: f.name }),
        el("td", {}, input, msg, v.source ? el("div", { class: "source", text: v.source }) : null));
      tbody.append(tr);
    }
    root.append(el("details", { open: shown > 0, class: "section" },
      el("summary", {}, section, el("span", { class: "count", text: `${shown} found` })),
      el("table", { class: "fields" }, tbody)));
  }
  for (const [lname, meta] of Object.entries(SCHEMA.lists)) root.append(listEditor(lname, meta.label, meta.columns, r.lists[lname] || []));
  root.append(listEditor("other_fields", "Other fields on this form", ["label", "value"], r.other_fields.map((o) => ({ row: o, issues: o.issues || [] }))));
}

function listEditor(name, label, cols, rows) {
  const tbody = el("tbody", { dataset: { list: name } });
  const addRow = (row = {}, issues = []) => {
    const tr = el("tr", { class: issues.length ? "s-warn" : "" });
    for (const c of cols) tr.append(el("td", {}, el("input", { value: row[c] || "", dataset: { col: c }, oninput: markEdited })));
    tr.append(el("td", { class: "row-actions" },
      issues.length ? el("span", { class: "issue", text: "!", title: issues.join("; ") }) : null,
      el("button", { class: "link muted", text: "Remove", onclick: () => { tr.remove(); markEdited(); } })));
    tbody.append(tr);
  };
  rows.forEach((r) => addRow(r.row, r.issues));
  return el("details", { open: rows.length > 0, class: "section" },
    el("summary", {}, label, el("span", { class: "count", text: `${rows.length} rows` })),
    el("div", { class: "table-scroll" }, el("table", { class: "list" }, el("thead", {}, el("tr", {}, cols.map((c) => el("th", { text: human(c) })), el("th"))), tbody)),
    el("button", { class: "link", text: "+ Add row", onclick: () => { addRow(); markEdited(); } }));
}

function collect() {
  const fields = {};
  $$("#review-fields input[data-field]").forEach((i) => { fields[i.dataset.field] = i.value.trim() || null; });
  const lists = {};
  let other = [];
  $$("#review-fields tbody[data-list]").forEach((tb) => {
    const rows = [...tb.querySelectorAll("tr")].map((tr) => {
      const o = {};
      tr.querySelectorAll("input[data-col]").forEach((i) => { o[i.dataset.col] = i.value.trim() || null; });
      return o;
    }).filter((o) => Object.values(o).some(Boolean));
    if (tb.dataset.list === "other_fields") other = rows; else lists[tb.dataset.list] = rows;
  });
  return { fields, lists, other_fields: other };
}

async function advance(doneId) {
  await loadInbox();
  const next = QUEUE.find((x) => x.status === "ready" && x.id !== doneId);
  if (next) openReview(next);
  else closeReview();
}

$("#hide-empty").addEventListener("change", (e) => $$(".empty-row").forEach((tr) => tr.classList.toggle("hidden", e.target.checked)));
$("#confirm").addEventListener("change", (e) => { $("#save-btn").disabled = !e.target.checked; });

$("#save-btn").addEventListener("click", async () => {
  const q = reviewing;
  const btn = $("#save-btn");
  if (!q || btn.disabled) return;
  btn.disabled = true; // no double saves
  btn.textContent = "Saving…";
  try {
    await postJSON("/api/records", { ...collect(), file_type: q.result.file_type, pages: q.result.pages,
      confirmed: $("#confirm").checked, remove_pii: $("#remove-pii-on-save").checked, inbox_id: q.id });
    reviewing = null; // drop extracted text and page images from memory
    advance(q.id);
  } catch (err) {
    const d = err.detail;
    const label = (k) => (SCHEMA.fields.find((f) => f.name === k) || {}).label || k;
    $("#save-status").textContent = d && d.errors
      ? "Fix before saving: " + Object.entries(d.errors).map(([k, m]) => `${label(k)}: ${m}`).join("; ")
      : err.message;
    btn.disabled = !$("#confirm").checked;
  } finally {
    btn.textContent = "Save and next";
  }
});

$("#skip-btn").addEventListener("click", async () => {
  if (!reviewing || !confirm("Discard this document without saving? It will be permanently erased.")) return;
  const id = reviewing.id;
  try { await api(`/api/inbox/${id}/delete`, { method: "POST" }); } catch (err) { alert(err.message); return; }
  reviewing = null;
  advance(id);
});

// ======================= generic table =======================

function renderTable(sel, columns, rows, { onRow, format = {} } = {}) {
  $(`${sel} thead`).replaceChildren(el("tr", {}, columns.map(([, label]) => el("th", { text: label }))));
  $(`${sel} tbody`).replaceChildren(...rows.map((r) =>
    el("tr", { class: onRow ? "clickable" : "", onclick: onRow ? () => onRow(r) : null },
      columns.map(([k]) => el("td", {}, format[k] ? format[k](r[k], r) : (r[k] ?? ""))))));
}

function detailHead(title, extra, actions) {
  return el("div", { class: "detail-head" },
    el("h2", {}, title, extra),
    el("div", { class: "toolbar" }, actions));
}

// ======================= records =======================

let RECORDS = { rows: [] };
const RECORD_COLS = [["id", "#"], ["created_at", "Saved"], ["patient_code", "Patient ID"], ["patient_last_name", "Last name"],
  ["patient_first_name", "First name"], ["patient_dob", "DOB"], ["form_type", "Form"], ["issuer_name", "Issuer"],
  ["medication_name", "Medication"], ["icd_code", "ICD"], ["prescriber_name", "Prescriber"], ["deidentified", "PII"]];

async function loadRecords() { RECORDS = await api("/api/records"); renderRecords(); }

function renderRecords() {
  const q = $("#records-filter").value.trim().toLowerCase();
  const rows = RECORDS.rows.filter((r) => !q || Object.values(r).some((v) => String(v ?? "").toLowerCase().includes(q)));
  renderTable("#records-table", RECORD_COLS, rows, {
    onRow: (r) => showRecord(r.id),
    format: { deidentified: (v) => (v ? badge("Removed", "muted") : ""), form_type: (v) => (v ? human(v) : "") },
  });
  show("#records-empty", RECORDS.rows.length === 0);
}

async function showRecord(id) {
  const r = await api(`/api/records/${id}`);
  const box = $("#record-detail");
  const bySection = {};
  for (const f of SCHEMA.fields) if (r[f.name]) (bySection[f.section] ||= []).push(f);
  const lists = { ...Object.fromEntries(Object.entries(SCHEMA.lists).map(([k, m]) => [k, [m.label, m.columns]])), other_fields: ["Other fields", ["label", "value"]] };
  box.replaceChildren(
    detailHead(`Record #${r.id}`, r.deidentified ? badge("PII removed", "muted") : null, [
      el("span", { class: "muted-text", text: `Saved ${r.created_at} by ${r.reviewed_by}${r.patient_code ? ` · ${r.patient_code}` : ""}` }),
      isAdmin() && !r.deidentified ? el("button", { class: "secondary small", text: "Remove PII", onclick: () => removePii(r.id) }) : null,
      isAdmin() ? el("button", { class: "danger small", text: "Delete", onclick: () => deleteRecord(r.id) }) : null,
      el("button", { class: "secondary small", text: "Close", onclick: () => show("#record-detail", false) })]),
    el("div", { class: "detail-grid" }, Object.entries(bySection).map(([section, fields]) =>
      el("div", {}, el("h3", { text: section }),
        el("table", { class: "kv" }, el("tbody", {}, fields.map((f) => el("tr", {}, el("th", { text: f.label }), el("td", { text: r[f.name] })))))))),
    Object.entries(lists).filter(([k]) => r[k] && r[k].length).map(([k, [label, cols]]) => [
      el("h3", { text: label }),
      el("div", { class: "table-scroll" }, el("table", { class: "data" },
        el("thead", {}, el("tr", {}, cols.map((c) => el("th", { text: human(c) })))),
        el("tbody", {}, r[k].map((row) => el("tr", {}, cols.map((c) => el("td", { text: row[c] ?? "" })))))))]));
  show("#record-detail", true);
  box.scrollIntoView({ behavior: "smooth" });
}

async function removePii(id) {
  if (!confirm(`Remove patient identifiers from record #${id}?\n\nNames, address, phone, member ID and exact dates are removed. The patient ID, birth year and clinical data stay. This can't be undone.`)) return;
  await api(`/api/records/${id}/remove-pii`, { method: "POST" });
  await loadRecords(); showRecord(id);
}

async function deleteRecord(id) {
  if (!confirm(`Permanently delete record #${id}?`)) return;
  await api(`/api/records/${id}/delete`, { method: "POST" });
  show("#record-detail", false); loadRecords();
}

$("#records-filter").addEventListener("input", renderRecords);
$("#csv-btn").addEventListener("click", () => download("/api/records.csv", "records.csv"));
$("#csv-deid-btn").addEventListener("click", () => download("/api/records.csv?deidentified=true", "records-deidentified.csv"));
$("#deid-all-btn").addEventListener("click", async () => {
  if (!confirm("Remove patient identifiers from ALL records?\n\nEach record keeps its patient ID, birth year and clinical data. The patient list still links IDs to identities until you erase a patient there. This can't be undone.")) return;
  try {
    const r = await api("/api/records/remove-pii-all", { method: "POST" });
    alert(`PII removed from ${r.count} record(s).`);
    show("#record-detail", false); loadRecords();
  } catch (err) { alert(err.message); }
});

// ======================= patients =======================

const PATIENT_FIELDS = [["mrn", "MRN"], ["first_name", "First name"], ["middle_initial", "Middle initial"], ["last_name", "Last name"],
  ["dob", "Date of birth"], ["sex", "Sex (M/F/O/U)"], ["phone", "Phone"], ["address_line1", "Address"], ["city", "City"],
  ["state", "State"], ["zip", "ZIP"], ["member_id", "Member / Medicaid ID"], ["group_no", "Group #"], ["notes", "Notes"]];
const PATIENT_COLS = [["patient_code", "Patient ID"], ["mrn", "MRN"], ["last_name", "Last name"], ["first_name", "First name"],
  ["dob", "DOB"], ["sex", "Sex"], ["phone", "Phone"], ["member_id", "Member ID"], ["records", "Documents"], ["updated_at", "Updated"]];

let patientSearchTimer = null;
async function loadPatients() {
  const r = await api(`/api/patients?q=${encodeURIComponent($("#patients-filter").value.trim())}`);
  renderTable("#patients-table", PATIENT_COLS, r.rows, {
    onRow: (p) => showPatient(p.id),
    format: { last_name: (v, p) => (p.erased ? badge("Identity erased", "muted") : v ?? "") },
  });
  show("#patients-empty", r.rows.length === 0 && !$("#patients-filter").value);
}
$("#patients-filter").addEventListener("input", () => { clearTimeout(patientSearchTimer); patientSearchTimer = setTimeout(loadPatients, 200); });

function formGrid(fields, values, disabled = false) {
  return el("div", { class: "form-grid" }, fields.map(([k, label]) =>
    el("label", {}, label, el("input", { value: values[k] ?? "", dataset: { k }, disabled }))));
}
const readForm = (box) => Object.fromEntries($$("input[data-k]", box).map((i) => [i.dataset.k, i.value.trim() || null]));

async function showPatient(id) {
  const box = $("#patient-detail");
  const p = id ? await api(`/api/patients/${id}`) : { record_list: [] };
  const status = el("p", { class: "status-text" });
  const save = async () => {
    try {
      const r = id ? await postJSON(`/api/patients/${id}`, { data: readForm(box) }) : await postJSON("/api/patients", { data: readForm(box) });
      status.textContent = "Saved.";
      await loadPatients();
      if (!id) showPatient(r.id);
    } catch (err) { status.textContent = err.message; }
  };
  const erase = async () => {
    if (!confirm(`Erase ${p.patient_code}'s identity?\n\nTheir name, DOB, contact details, MRN and member ID are deleted from the patient list, and PII is removed from all ${p.record_list.length} of their records. Only the ID ${p.patient_code} remains. This can't be undone.`)) return;
    try { await api(`/api/patients/${id}/erase`, { method: "POST" }); await loadPatients(); showPatient(id); } catch (err) { status.textContent = err.message; }
  };
  box.replaceChildren(
    detailHead(id ? p.patient_code : "New patient", p.erased ? badge("Identity erased", "muted") : null, [
      id ? el("span", { class: "muted-text", text: `Added ${p.created_at} (${p.source || "manual"})` }) : null,
      id && !p.erased && isAdmin() ? el("button", { class: "danger small", text: "Erase identity", onclick: erase }) : null,
      el("button", { class: "secondary small", text: "Close", onclick: () => show("#patient-detail", false) })]),
    formGrid(PATIENT_FIELDS, p, !!p.erased),
    p.erased ? null : el("div", { class: "actions" }, el("button", { text: id ? "Save changes" : "Add patient", onclick: save })),
    status,
    id ? el("h3", { text: `Documents (${p.record_list.length})` }) : null,
    id && p.record_list.length ? el("table", { class: "data" },
      el("thead", {}, el("tr", {}, ["#", "Saved", "Form", "Issuer", "Medication", "PII"].map((t) => el("th", { text: t })))),
      el("tbody", {}, p.record_list.map((r) => el("tr", { class: "clickable", onclick: () => { switchTab("records"); showRecord(r.id); } },
        el("td", { text: r.id }), el("td", { text: r.created_at }), el("td", { text: r.form_type ? human(r.form_type) : "" }),
        el("td", { text: r.issuer_name ?? "" }), el("td", { text: r.medication_name ?? "" }),
        el("td", {}, r.deidentified ? badge("Removed", "muted") : ""))))) : null);
  show("#patient-detail", true);
  box.scrollIntoView({ behavior: "smooth" });
}

$("#patient-add").addEventListener("click", () => showPatient(null));
$("#patients-import").addEventListener("change", async (e) => {
  const f = e.target.files[0]; e.target.value = "";
  if (!f) return;
  notice("#patients-status", "Importing…");
  try {
    const r = await postFile("/api/patients/import", f);
    notice("#patients-status", `Imported ${r.rows} rows: ${r.added} new patients, ${r.matched_existing} matched existing, ${r.skipped} skipped (no name, MRN or member ID).`);
    loadPatients();
  } catch (err) { notice("#patients-status", err.message); }
});

// ======================= drugs =======================

const DRUG_FIELDS = [["brand_name", "Brand name"], ["generic_name", "Generic name"], ["strength", "Strength"], ["dosage_form", "Dosage form"],
  ["route", "Route"], ["ndc", "NDC"], ["rxcui", "RxCUI"], ["hcpcs", "HCPCS"], ["pa_required", "PA required"], ["notes", "Notes"]];
const DRUG_COLS = [["brand_name", "Brand"], ["generic_name", "Generic"], ["strength", "Strength"], ["dosage_form", "Form"],
  ["route", "Route"], ["ndc", "NDC"], ["hcpcs", "HCPCS"], ["pa_required", "PA"], ["source", "Source"]];

let drugSearchTimer = null;
async function loadDrugs() {
  const r = await api(`/api/drugs?q=${encodeURIComponent($("#drugs-filter").value.trim())}`);
  renderTable("#drugs-table", DRUG_COLS, r.rows, { onRow: (d) => showDrug(d) });
  const fdaNote = r.fda.fda_synced_at
    ? `FDA data from ${r.fda.fda_last_updated || "?"}, synced ${r.fda.fda_synced_at}`
    : "FDA data not loaded yet";
  $("#drugs-count").textContent = `${r.total.toLocaleString()} drugs` + (r.rows.length < r.total ? ` (showing ${r.rows.length})` : "") + `. ${fdaNote}.`;
}
$("#drugs-filter").addEventListener("input", () => { clearTimeout(drugSearchTimer); drugSearchTimer = setTimeout(loadDrugs, 200); });

function showDrug(d) {
  const box = $("#drug-detail");
  const status = el("p", { class: "status-text" });
  const save = async () => {
    try {
      if (d) await postJSON(`/api/drugs/${d.id}`, { data: readForm(box) }); else await postJSON("/api/drugs", { data: readForm(box) });
      status.textContent = "Saved."; loadDrugs();
      if (!d) show("#drug-detail", false);
    } catch (err) { status.textContent = err.message; }
  };
  const del = async () => {
    if (!confirm(`Delete ${d.brand_name || d.generic_name} from the drug list?`)) return;
    await api(`/api/drugs/${d.id}/delete`, { method: "POST" }); show("#drug-detail", false); loadDrugs();
  };
  box.replaceChildren(
    detailHead(d ? d.brand_name || d.generic_name : "New drug", null, [
      d && isAdmin() ? el("button", { class: "danger small", text: "Delete", onclick: del }) : null,
      el("button", { class: "secondary small", text: "Close", onclick: () => show("#drug-detail", false) })]),
    formGrid(DRUG_FIELDS, d || {}),
    el("div", { class: "actions" }, el("button", { text: d ? "Save changes" : "Add drug", onclick: save })),
    status);
  show("#drug-detail", true);
  box.scrollIntoView({ behavior: "smooth" });
}

$("#drug-add").addEventListener("click", () => showDrug(null));
$("#fda-sync").addEventListener("click", async () => {
  if (!confirm("Download the FDA's public drug list (about 27 MB) and update the local copy?\n\nOnly the public FDA file is downloaded. No patient or document data is sent.")) return;
  const btn = $("#fda-sync");
  btn.disabled = true; btn.textContent = "Updating…";
  notice("#drugs-status", "Downloading the FDA NDC Directory. This takes about a minute.");
  try {
    const r = await api("/api/drugs/sync-fda", { method: "POST" });
    notice("#drugs-status", `Updated: ${r.added.toLocaleString()} prescription drugs from FDA (FDA data dated ${r.fda_last_updated}). Your own entries were kept.`);
    loadDrugs();
  } catch (err) { notice("#drugs-status", err.message); }
  finally { btn.disabled = false; btn.textContent = "Update from FDA"; }
});
$("#drugs-import").addEventListener("change", async (e) => {
  const f = e.target.files[0]; e.target.value = "";
  if (!f) return;
  notice("#drugs-status", "Importing… large files can take a minute.");
  try {
    const r = await postFile("/api/drugs/import", f);
    notice("#drugs-status", `Imported ${r.added.toLocaleString()} drugs.`);
    loadDrugs();
  } catch (err) { notice("#drugs-status", err.message); }
});

// ======================= sign in =======================

$("#login-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  const fd = new FormData(e.target);
  try {
    await postJSON("/api/login", { username: fd.get("username"), password: fd.get("password") });
    e.target.reset();
    await showApp(await api("/api/me"));
  } catch (err) { $("#login-error").textContent = err.message; }
});

$("#logout").addEventListener("click", async () => {
  if (UPLOADING.some((u) => u.status === "uploading") && !confirm("Some files are still uploading and will be lost. Sign out anyway?")) return;
  await api("/api/logout", { method: "POST" }).catch(() => {});
  showLogin();
});

$$(".tab").forEach((b) => b.addEventListener("click", () => switchTab(b.dataset.tab)));

(async () => {
  try {
    const me = await api("/api/me");
    if (me.user) await showApp(me);
    else showLogin(me.setup_needed ? "No users yet. Run: python -m scripts.add_user <name> --role admin" : "");
  } catch { showLogin(); }
})();
