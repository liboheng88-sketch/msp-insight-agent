// MSP Insight Agent console. Vanilla JS, no third-party code (strict CSP: script-src 'self').
"use strict";

const $ = (id) => document.getElementById(id);
const state = { cfg: null, token: sessionStorage.getItem("idToken"), user: null, role: null,
                period: null, detail: null, poll: null, mask: sessionStorage.getItem("mask") === "1" };

// Judges always get masked data from the API; the account team can switch it on (e.g. to record a public demo).
const maskQuery = (sep) => (state.role === "tam" && state.mask ? `${sep}mask=1` : "");

function maskToggle() {
  const judge = state.role === "judge";
  const box = el("input", { type: "checkbox", id: "mask", ...(judge || state.mask ? { checked: "" } : {}), ...(judge ? { disabled: "" } : {}),
    onchange: (e) => {
      state.mask = e.target.checked; sessionStorage.setItem("mask", state.mask ? "1" : "0");
      if (state.detail && !$("detail").classList.contains("hidden")) openDetail(state.detail.summary.tenant_id); else loadPortfolio();
    } });
  return el("label", { class: "mask", title: judge ? "Always on for judges" : "Mask e-mail addresses and AWS account ids" }, box, " Mask personal data");
}

// ---------------------------------------------------------------- utilities

function esc(s) {
  return String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
}

function el(tag, attrs = {}, ...children) {
  const n = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs)) {
    if (k === "class") n.className = v; else if (k.startsWith("on")) n.addEventListener(k.slice(2), v); else n.setAttribute(k, v);
  }
  for (const c of children) n.append(c instanceof Node ? c : document.createTextNode(String(c ?? "")));
  return n;
}

function lastMonth() {
  const d = new Date(); d.setDate(1); d.setMonth(d.getMonth() - 1);
  return `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, "0")}`;
}

const STATE_LABEL = { none: "Not generated", running: "Running", awaiting_approval: "Awaiting approval",
  approved: "Approved", review_failed: "Review failed", failed: "Failed",
  done: "Done (verified)", partially_done: "Partially done", open: "Still open", manual: "Needs confirmation",
  unknown: "Unknown" };

function badge(s) { return el("span", { class: `badge ${s}` }, STATE_LABEL[s] || s); }

// Same rounding rules as the backend (Evidence.display)
function display(ev) {
  const v = ev.value;
  if (ev.unit === "USD") return "$" + Number(v).toLocaleString("en-US", { minimumFractionDigits: 2, maximumFractionDigits: 2 });
  if (ev.unit === "percent") return Number(v).toFixed(1) + "%";
  if (ev.unit === "count" || ev.unit === "days") return String(Math.trunc(Number(v)));
  return String(v);
}

// ---------------------------------------------------------------- auth + api

async function api(path, opts = {}) {
  const res = await fetch(path, { ...opts, headers: { "Content-Type": "application/json", "X-Auth-Token": state.token || "", ...(opts.headers || {}) } });
  if (res.status === 401) { logout(); throw new Error("session expired"); }
  const body = await res.json().catch(() => ({}));
  if (!res.ok) throw new Error(body.error || `HTTP ${res.status}`);
  return body;
}

async function login(email, password) {
  const res = await fetch(`https://cognito-idp.${state.cfg.region}.amazonaws.com/`, {
    method: "POST",
    headers: { "Content-Type": "application/x-amz-json-1.1", "X-Amz-Target": "AWSCognitoIdentityProviderService.InitiateAuth" },
    body: JSON.stringify({ AuthFlow: "USER_PASSWORD_AUTH", ClientId: state.cfg.clientId, AuthParameters: { USERNAME: email, PASSWORD: password } }),
  });
  const body = await res.json();
  if (!res.ok || !body.AuthenticationResult) throw new Error(body.message || "sign-in failed");
  state.token = body.AuthenticationResult.IdToken;
  sessionStorage.setItem("idToken", state.token);
}

function logout() {
  sessionStorage.removeItem("idToken"); state.token = null; stopPoll(); show("login"); $("who").textContent = "";
}

// ---------------------------------------------------------------- views

function show(id) {
  for (const s of ["login", "portfolio", "detail"]) $(s).classList.toggle("hidden", s !== id);
}

function stopPoll() { if (state.poll) clearTimeout(state.poll); state.poll = null; }

async function loadPortfolio() {
  stopPoll();
  state.period = $("period").value;
  const data = await api(`/api/tenants?period=${encodeURIComponent(state.period)}${maskQuery("&")}`);
  state.role = data.role; state.user = data.user;
  $("who").replaceChildren(`${data.user} (${data.role})`, " ", maskToggle(), " ",
    el("button", { class: "secondary", onclick: logout }, "Sign out"));
  const rows = data.tenants.map((t) => el("tr", {},
    el("td", {}, t.label, el("div", { class: "hint" }, t.tenant_id)),
    el("td", {}, badge(t.state), t.error ? el("div", { class: "error" }, t.error) : ""),
    el("td", {}, t.rounds ?? "—"),
    el("td", {}, t.recommendations ?? "—"),
    el("td", {}, t.elapsed_s ? `${t.elapsed_s} s` : "—"),
    el("td", {},
      el("button", { onclick: () => startJob(t.tenant_id), ...(t.state === "running" ? { disabled: "" } : {}) },
        t.state === "none" ? "Generate report" : "Regenerate"), " ",
      t.state !== "none" && t.state !== "running" ? el("button", { class: "secondary", onclick: () => openDetail(t.tenant_id) }, "Open") : "")));
  $("tenant-rows").replaceChildren(...rows);
  show("portfolio");
  if (data.tenants.some((t) => t.state === "running")) state.poll = setTimeout(loadPortfolio, 5000);
}

async function startJob(tenantId) {
  try { await api("/api/jobs", { method: "POST", body: JSON.stringify({ tenant_id: tenantId, period: state.period }) }); }
  catch (e) { alert(e.message); }
  loadPortfolio();
}

async function openDetail(tenantId) {
  stopPoll();
  const d = await api(`/api/jobs/${encodeURIComponent(tenantId)}/${encodeURIComponent(state.period)}${maskQuery("?")}`);
  state.detail = d;
  $("detail-title").textContent = `${tenantId} · ${state.period}`;
  $("detail-state").replaceWith(Object.assign(badge(d.summary.state), { id: "detail-state" }));
  const evidence = Object.fromEntries((d.evidence || []).map((e) => [e.evidence_id, e]));
  $("report").innerHTML = renderMarkdown(d.draft || "_No report yet._", evidence);
  $("report").querySelectorAll(".ev").forEach((n) => n.addEventListener("click", () => showEvidence(n, evidence[n.dataset.ev])));
  $("evidence-panel").innerHTML = '<p class="hint">Click any highlighted figure in the report to see where it comes from.</p>';
  renderHistory(d.job); renderTracking(d.job); renderApproval(d);
  show("detail");
  if (d.summary.state === "running") state.poll = setTimeout(() => openDetail(tenantId), 5000);
}

function showEvidence(node, ev) {
  document.querySelectorAll(".ev.active").forEach((n) => n.classList.remove("active"));
  node.classList.add("active");
  if (!ev) { $("evidence-panel").textContent = "Evidence record not found."; return; }
  const rows = [["Value", display(ev)], ["Metric", ev.metric], ["Source", `${ev.source.dataset || ""} ${ev.source.ref ? "· " + ev.source.ref : ""}`],
    ["Derivation", ev.derivation], ["Raw data", ev.raw_ref], ["Raw data SHA-256", ev.raw_sha256], ["Collected at", ev.collected_at],
    ["Evidence id", ev.evidence_id]];
  const dl = el("dl");
  for (const [k, v] of rows) dl.append(el("dt", {}, k), el("dd", {}, el("code", {}, v)));
  $("evidence-panel").replaceChildren(dl);
}

function renderHistory(job) {
  const items = (job?.review_history || []).map((h) => el("li", {},
    el("span", { class: h.passed ? "pass" : "fail" }, `Round ${h.round}: ${h.passed ? "passed" : "sent back"}`),
    h.issues?.length ? el("ul", {}, ...h.issues.slice(0, 8).map((i) => el("li", {}, el("code", {}, i.rule), " ", i.detail))) : ""));
  $("review-history").replaceChildren(...(items.length ? items : [el("li", { class: "hint" }, "No review yet.")]));
}

function renderTracking(job) {
  const prev = job?.tracked_previous || [];
  const items = prev.map((p) => el("li", {}, badge(p.status), " ", p.title,
    p.resolved_resource_ids?.length ? el("div", { class: "hint ok" }, "Gone from inventory: " + p.resolved_resource_ids.join(", ")) : "",
    p.remaining_resource_ids?.length ? el("div", { class: "hint" }, "Still present: " + p.remaining_resource_ids.join(", ")) : ""));
  $("tracking").replaceChildren(...(items.length ? items : [el("li", { class: "hint" }, "No previous period on record.")]));
}

function renderApproval(d) {
  const a = d.approval, old = d.superseded_approval;
  $("approval").replaceChildren(a ? el("p", {}, `Approved by ${a.approved_by} at ${a.approved_at}`, a.comment ? el("div", { class: "hint" }, a.comment) : "")
    : el("p", { class: "hint" }, "Not approved yet.",
        old ? el("div", {}, `An earlier version of this report was approved by ${old.approved_by} at ${old.approved_at}. ` +
                            "That approval does not carry over to this version.") : ""));
  const can = d.role === "tam" && d.job?.status === "awaiting_approval" && !a;
  $("approve").disabled = !can;
  $("approve-msg").textContent = d.role !== "tam" ? "Only the account team (tam role) can approve." : "";
}

async function approve() {
  const t = state.detail.summary.tenant_id;
  try {
    await api(`/api/jobs/${encodeURIComponent(t)}/${encodeURIComponent(state.period)}/approve`,
      { method: "POST", body: JSON.stringify({ comment: $("approve-comment").value, job_version: state.detail.job_version }) });
    openDetail(t);
  } catch (e) { $("approve-msg").textContent = e.message; }
}

// ---------------------------------------------------------------- markdown (escaped first; small subset)

function inline(text, evidence) {
  let s = esc(text);
  s = s.replace(/\[\[ev:([A-Za-z0-9-]+)\]\]/g, (_, id) => {
    const ev = evidence[id];
    return ev ? `<span class="ev" data-ev="${esc(id)}" title="${esc(ev.metric)}">${esc(display(ev))}</span>` : `<span class="error">[missing ${esc(id)}]</span>`;
  });
  s = s.replace(/\*\*([^*]+)\*\*/g, "<strong>$1</strong>").replace(/`([^`]+)`/g, "<code>$1</code>");
  return s;
}

function renderMarkdown(md, evidence) {
  const lines = md.replace(/\r/g, "").split("\n");
  const out = []; let i = 0;
  while (i < lines.length) {
    const line = lines[i];
    let m;
    if (!line.trim()) { i++; continue; }
    if ((m = line.match(/^(#{1,6})\s+(.*)$/))) { const n = m[1].length; out.push(`<h${n}>${inline(m[2], evidence)}</h${n}>`); i++; continue; }
    if (/^-{3,}\s*$/.test(line)) { out.push("<hr>"); i++; continue; }
    if (/^\s*\|/.test(line)) {
      const rows = [];
      while (i < lines.length && /^\s*\|/.test(lines[i])) rows.push(lines[i++]);
      const cells = (r) => r.trim().replace(/^\||\|$/g, "").split("|").map((c) => c.trim());
      const body = rows.filter((r) => !/^\s*\|[\s:|-]+\|\s*$/.test(r));
      const [head, ...rest] = body;
      out.push("<table><thead><tr>" + cells(head).map((c) => `<th>${inline(c, evidence)}</th>`).join("") + "</tr></thead><tbody>" +
        rest.map((r) => "<tr>" + cells(r).map((c) => `<td>${inline(c, evidence)}</td>`).join("") + "</tr>").join("") + "</tbody></table>");
      continue;
    }
    if (/^\s*[-*]\s+/.test(line)) {
      const items = [];
      while (i < lines.length && /^\s*[-*]\s+/.test(lines[i])) items.push(lines[i++].replace(/^\s*[-*]\s+/, ""));
      out.push("<ul>" + items.map((t) => `<li>${inline(t, evidence)}</li>`).join("") + "</ul>"); continue;
    }
    if (/^\s*\d+\.\s+/.test(line)) {
      const items = [];
      while (i < lines.length && /^\s*\d+\.\s+/.test(lines[i])) items.push(lines[i++].replace(/^\s*\d+\.\s+/, ""));
      out.push("<ol>" + items.map((t) => `<li>${inline(t, evidence)}</li>`).join("") + "</ol>"); continue;
    }
    const para = [];
    while (i < lines.length && lines[i].trim() && !/^(#{1,6}\s|\s*\||\s*[-*]\s|\s*\d+\.\s|-{3,}\s*$)/.test(lines[i])) para.push(lines[i++]);
    if (para.length) out.push(`<p>${para.map((p) => inline(p, evidence)).join("<br>")}</p>`);
    else i++;
  }
  return out.join("\n");
}

// ---------------------------------------------------------------- boot

async function boot() {
  $("period").value = lastMonth();
  $("period").addEventListener("change", loadPortfolio);
  $("refresh").addEventListener("click", loadPortfolio);
  $("back").addEventListener("click", loadPortfolio);
  $("approve").addEventListener("click", approve);
  $("login-form").addEventListener("submit", async (e) => {
    e.preventDefault(); $("login-error").textContent = "";
    try { await login($("email").value.trim(), $("password").value); await loadPortfolio(); }
    catch (err) { $("login-error").textContent = err.message; }
  });
  state.cfg = await fetch("/api/config").then((r) => r.json());
  if (state.token) { try { await loadPortfolio(); return; } catch { /* fall through to login */ } }
  show("login");
}

boot();
