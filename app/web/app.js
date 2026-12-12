const $ = (id) => document.getElementById(id);
const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
const DAYS = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"];
let tab = "overview";
let timer = null;
let models = [];
let editing = null;

async function api(path, opts = {}) {
  const res = await fetch(path, {
    credentials: "same-origin", ...opts,
    headers: { "X-Ops": "1", ...(opts.body ? { "Content-Type": "application/json" } : {}) },
    body: opts.body ? JSON.stringify(opts.body) : undefined,
  });
  if (res.status === 401 && path !== "/api/login") { showLogin(); throw new Error("Please sign in"); }
  const data = res.headers.get("content-type")?.includes("json") ? await res.json() : {};
  if (!res.ok) throw new Error(typeof data.detail === "string" ? data.detail : (data.detail ? JSON.stringify(data.detail) : `${res.status}`));
  return data;
}

const fmtN = (n) => (n ?? 0).toLocaleString("en-IN");
const fmt$ = (n) => "$" + (n ?? 0).toFixed((n ?? 0) < 1 ? 4 : 2);
const bytes = (b) => { if (b == null) return "—"; const u = ["B", "KB", "MB", "GB", "TB"]; let i = 0; while (b >= 1024 && i < 4) { b /= 1024; i++; } return `${b.toFixed(i > 1 ? 1 : 0)} ${u[i]}`; };
const when = (iso) => iso ? new Date(iso).toLocaleString(undefined, { day: "2-digit", month: "short", hour: "2-digit", minute: "2-digit" }) : "—";
const meter = (pct) => `<span class="meter"><i style="width:${Math.min(100, Math.max(0, pct || 0))}%"></i></span>`;
function flash(text, kind = "info") { $("msg").innerHTML = text ? `<div class="banner ${kind}">${esc(text)}</div>` : ""; if (text) setTimeout(() => flash(""), 7000); }

function showLogin() { $("app").hidden = true; $("login").hidden = false; clearTimeout(timer); }

// ------------------------------------------------------------------ overview
async function overview() {
  const d = await api("/api/overview");
  const s = d.last_24h;
  $("kpis").innerHTML = [
    ["Requests (24h)", fmtN(s.requests)], ["Errors", fmtN(s.errors)],
    ["Tokens in", fmtN(s.prompt_tokens)], ["Tokens out", fmtN(s.completion_tokens)],
    ["Cost (24h)", fmt$(s.cost)], ["Latency p50 / p95", s.p50_ms ? `${s.p50_ms} / ${s.p95_ms} ms` : "—"],
    ["Scheduled model", d.schedule.wanted || "none"],
  ].map(([k, v]) => `<div class="stat"><span>${esc(k)}</span><b>${esc(v)}</b></div>`).join("");
  $("serverState").innerHTML = d.server_error ? `<div class="banner warn">${esc(d.server_error)} ${d.upstream_url ? `(${esc(d.upstream_url)})` : ""}</div>` : "";
  const m = d.server;
  if (m) {
    const gpus = m.gpus.length ? m.gpus.map((g) => `<dt>${esc(g.name)}</dt><dd>${meter(g.util)} ${g.util ?? "—"}% · ${fmtN(g.mem_used_mb)} / ${fmtN(g.mem_total_mb)} MB · ${g.temp_c ?? "—"}°C · ${g.power_w ?? "—"} W</dd>`).join("")
      : `<dt>GPU</dt><dd>None found (CPU inference)</dd>`;
    $("server").innerHTML = `<dl class="kv">
      <dt>Host</dt><dd>${esc(m.host)} · up ${Math.round(m.uptime_s / 3600)} h</dd>
      <dt>CPU</dt><dd>${meter(m.cpu.percent)} ${m.cpu.percent}% of ${m.cpu.cores} cores · load ${m.cpu.load.map((x) => x.toFixed(2)).join(" ")}</dd>
      <dt>Memory</dt><dd>${meter(m.memory.percent)} ${bytes(m.memory.used)} / ${bytes(m.memory.total)}</dd>
      <dt>Disk</dt><dd>${meter(m.disk.percent)} ${bytes(m.disk.used)} / ${bytes(m.disk.total)}</dd>
      ${gpus}
      <dt>Ollama</dt><dd>${m.ollama.up ? `v${esc(m.ollama.version)} · ${m.ollama.installed} installed` : '<span class="bad">down</span>'}</dd>
      <dt>Loaded now</dt><dd>${(m.ollama.running || []).map((r) => `<span class="tag">${esc(r.name)} · ${bytes(r.size_vram || r.size)}</span>`).join(" ") || "nothing loaded"}</dd>
    </dl>`;
  } else {
    $("server").innerHTML = `<p class="sub">No data from the model server yet.</p>`;
  }
  const max = Math.max(1, ...d.hourly.map((h) => h.requests));
  $("chart").innerHTML = d.hourly.map((h) => `<div class="col" title="${esc(h.hour)}: ${h.requests} requests, ${fmtN(h.tokens)} tokens, ${h.errors} errors">
      <i style="height:${(h.requests / max) * 100}%"></i>${h.errors ? `<em style="height:${(h.errors / max) * 100}%"></em>` : ""}<span>${h.hour.slice(0, 2)}</span></div>`).join("");
  $("chartNote").textContent = d.schedule.error ? `Scheduler: ${d.schedule.error}` : (d.schedule.last_action ? `Scheduler: ${d.schedule.last_action}` : "");
}

// ------------------------------------------------------------------ models
async function loadModels() {
  const d = await api("/api/models");
  models = d.installed.map((m) => m.name);
  $("modelNote").textContent = d.error || `default: ${d.default || "none"} · scheduled now: ${d.scheduled || "none"}`;
  $("modelRows").innerHTML = d.installed.map((m) => `<tr>
      <td><b>${esc(m.name)}</b>${m.name === d.default ? ' <span class="tag on">default</span>' : ""}${m.name === d.scheduled ? ' <span class="tag">scheduled</span>' : ""}</td>
      <td>${bytes(m.size)}</td><td class="sub">${esc([m.family, m.parameters, m.quantization].filter(Boolean).join(" · "))}</td>
      <td>${m.running ? `<span class="ok">● loaded</span> <span class="sub">${bytes(m.vram)} in GPU</span>` : '<span class="sub">idle</span>'}</td>
      <td class="acts">${m.running ? `<button class="btn small" data-m="unload" data-n="${esc(m.name)}">Unload</button>` : `<button class="btn small" data-m="load" data-n="${esc(m.name)}">Load</button>`}
        ${m.name !== d.default ? `<button class="btn small" data-m="default" data-n="${esc(m.name)}">Make default</button>` : ""}
        <button class="btn small danger-t" data-m="delete" data-n="${esc(m.name)}">Delete</button></td></tr>`).join("")
    || `<tr><td colspan="5" class="sub">${d.error ? "" : "No models yet. Download one below."}</td></tr>`;
  $("pulls").innerHTML = Object.entries(d.pulls).map(([n, p]) => `<div class="pull"><b>${esc(n)}</b> ${esc(p.status)}${p.total ? ` ${meter((p.completed / p.total) * 100)} ${Math.round((p.completed / p.total) * 100)}%` : ""}${p.error ? ` <span class="bad">${esc(p.error)}</span>` : ""}</div>`).join("");
  const opts = models.map((n) => `<option>${esc(n)}</option>`).join("");
  $("tryModel").innerHTML = opts;
  $("ruleModel").innerHTML = opts;
}

// ------------------------------------------------------------------ schedule
async function loadSchedule() {
  if (!models.length) await loadModels().catch(() => {});
  const d = await api("/api/schedule");
  $("schedNow").textContent = `Now ${d.now_ist} IST · running by schedule: ${d.wanted || "none"}`;
  $("enforce").checked = d.enforce === "on";
  $("exclusive").checked = d.exclusive === "on";
  $("schedState").textContent = d.state.error ? `Last check: ${d.state.error}` : (d.state.last_run ? `Last check ${when(d.state.last_run)}${d.state.last_action ? ` · ${d.state.last_action}` : ""}` : "");
  $("ruleRows").innerHTML = d.rules.map((r) => `<tr class="${d.rule && d.rule.id === r.id ? "live" : ""}">
      <td><b>${esc(r.model)}</b></td><td>${esc(r.days.split(",").join(" "))}</td><td>${esc(r.start)}</td><td>${esc(r.end)}</td>
      <td><input type="checkbox" data-toggle="${r.id}" ${r.enabled ? "checked" : ""} aria-label="On"></td><td class="sub">${esc(r.note)}</td>
      <td><button class="btn small danger-t" data-delrule="${r.id}">Delete</button></td></tr>`).join("")
    || `<tr><td colspan="7" class="sub">No rules: the default model runs all the time.</td></tr>`;
  $("ruleRows").dataset.rules = JSON.stringify(d.rules);
}

// ------------------------------------------------------------------ accounts
async function loadAccounts() {
  const d = await api("/api/accounts");
  $("baseUrl").textContent = `${location.origin}/v1`;
  $("acctRows").dataset.defaults = JSON.stringify([d.default_price_in, d.default_price_out]);
  $("acctRows").dataset.accounts = JSON.stringify(d.accounts);
  $("acctRows").innerHTML = d.accounts.map((a) => {
    const lim = a.monthly_token_limit ? `${meter((a.month.tokens / a.monthly_token_limit) * 100)} ${fmtN(a.monthly_token_limit)}` : "none";
    return `<tr class="${a.active ? "" : "off"}"><td><b>${esc(a.name)}</b>${a.active ? "" : ' <span class="tag">disabled</span>'}<div class="sub">${esc(a.note)}${a.models.length ? ` · ${esc(a.models.join(", "))}` : ""}</div></td>
      <td><code>${esc(a.key_prefix)}…</code></td>
      <td class="num">${fmtN(a.month.tokens)}<div class="sub">${fmtN(a.month.requests)} req · ${fmtN(a.month.prompt_tokens)} in / ${fmtN(a.month.completion_tokens)} out</div></td>
      <td class="num">${fmt$(a.month.cost)}<div class="sub">$${a.price_in} / $${a.price_out} per 1M</div></td>
      <td class="num">${fmtN(a.since_reset.tokens)}<div class="sub">${fmt$(a.since_reset.cost)}</div></td>
      <td>${lim}</td><td class="sub">${when(a.last_used_at)}</td>
      <td class="acts"><button class="btn small" data-a="key" data-id="${a.id}">Show key</button>
        <button class="btn small" data-a="edit" data-id="${a.id}">Edit</button>
        <button class="btn small" data-a="rotate" data-id="${a.id}">New key</button>
        <button class="btn small" data-a="reset" data-id="${a.id}">Reset usage</button>
        <button class="btn small danger-t" data-a="delete" data-id="${a.id}">Delete</button></td></tr>`;
  }).join("") || `<tr><td colspan="8" class="sub">No accounts yet. Create one for each app (e.g. "Astra Voice").</td></tr>`;
}

function showKey(key, note) {
  $("keyOut").textContent = key;
  $("keyNote").textContent = note;
  $("keyDlg").showModal();
}

function openAcct(a) {
  editing = a ? a.id : null;
  const [pin, pout] = JSON.parse($("acctRows").dataset.defaults || "[0.1,0.4]");
  $("acctTitle").textContent = a ? `Edit ${a.name}` : "New account";
  $("aName").value = a?.name || ""; $("aNote").value = a?.note || ""; $("aModels").value = (a?.models || []).join(", ");
  $("aLimit").value = a?.monthly_token_limit || 0; $("aRpm").value = a?.rpm_limit || 0;
  $("aIn").value = a ? a.price_in : pin; $("aOut").value = a ? a.price_out : pout; $("aActive").checked = a ? a.active : true;
  $("acctDlg").showModal();
}

// ------------------------------------------------------------------ requests, settings
async function loadRequests() {
  const d = await api("/api/requests?limit=200");
  $("reqRows").innerHTML = d.requests.map((r) => `<tr><td>${when(r.at)}</td><td>${esc(r.account || r.account_id)}</td><td>${esc(r.model)}</td>
      <td class="num">${fmtN(r.prompt_tokens)}</td><td class="num">${fmtN(r.completion_tokens)}</td><td class="num">${fmtN(r.latency_ms)}</td>
      <td class="num">${r.cost.toFixed(5)}</td><td>${r.status < 400 ? `<span class="ok">${r.status}</span>` : `<span class="bad" title="${esc(r.error)}">${r.status}</span>`}${r.stream ? ' <span class="tag">stream</span>' : ""}</td></tr>`).join("")
    || `<tr><td colspan="8" class="sub">No requests yet.</td></tr>`;
  $("evRows").innerHTML = d.events.map((e) => `<tr><td class="sub">${when(e.at)}</td><td>${esc(e.action)}</td><td class="sub">${esc(e.detail)}</td></tr>`).join("");
}

async function loadSettings() {
  const d = await api("/api/settings");
  $("sUrl").value = d.upstream_url; $("sTok").value = "";
  $("sTokHint").textContent = d.upstream_token_set ? `(set, ends ${d.upstream_token_hint})` : "(not set)";
  $("sIn").value = d.price_in; $("sOut").value = d.price_out; $("sCost").value = d.server_cost_month;
}

const LOADERS = { overview, models: loadModels, schedule: loadSchedule, accounts: loadAccounts, requests: loadRequests, settings: loadSettings };
async function show(name) {
  tab = name;
  document.querySelectorAll("[data-pane]").forEach((p) => { p.hidden = p.dataset.pane !== name; });
  document.querySelectorAll("#tabs button").forEach((b) => b.classList.toggle("on", b.dataset.tab === name));
  clearTimeout(timer);
  try { await LOADERS[name](); } catch (e) { flash(e.message, "bad"); }
  if (["overview", "models", "requests"].includes(name)) timer = setTimeout(() => show(tab), name === "models" ? 4000 : 10000);
}

// ------------------------------------------------------------------ events
$("tabs").addEventListener("click", (e) => { const b = e.target.closest("button"); if (b) show(b.dataset.tab); });

$("loginForm").addEventListener("submit", async (e) => {
  e.preventDefault();
  $("loginMsg").textContent = "";
  try {
    await api("/api/login", { method: "POST", body: { email: $("email").value, password: $("password").value } });
    $("password").value = "";
    start();
  } catch (err) { $("loginMsg").textContent = err.message; }
});
$("logout").addEventListener("click", async () => { await api("/api/logout", { method: "POST" }).catch(() => {}); showLogin(); });

document.addEventListener("click", async (e) => {
  const b = e.target.closest("button");
  if (!b) return;
  try {
    if (b.dataset.m) {
      const n = b.dataset.n;
      if (b.dataset.m === "delete" && !confirm(`Delete ${n} from the model server? You can download it again later.`)) return;
      b.disabled = true;
      if (b.dataset.m === "load") flash(`Loading ${n} into memory… this can take a minute.`);
      await api(`/api/models/${b.dataset.m}`, { method: "POST", body: { name: n } });
      flash(`${n}: done.`);
      loadModels();
    } else if (b.dataset.delrule) {
      if (!confirm("Delete this rule?")) return;
      await api(`/api/schedule/${b.dataset.delrule}`, { method: "DELETE" });
      loadSchedule();
    } else if (b.dataset.a) {
      const id = b.dataset.id;
      const a = JSON.parse($("acctRows").dataset.accounts).find((x) => x.id === id);
      if (b.dataset.a === "key") showKey((await api(`/api/accounts/${id}/key`)).key, `${a.name}: use it as the Bearer token with base URL ${location.origin}/v1`);
      else if (b.dataset.a === "edit") openAcct(a);
      else if (b.dataset.a === "rotate") {
        if (!confirm(`Make a new key for ${a.name}? The old key stops working immediately.`)) return;
        showKey((await api(`/api/accounts/${id}/rotate`, { method: "POST" })).key, `New key for ${a.name}. Update the app that uses it (e.g. Astra Voice → Secrets → Own model API key).`);
        loadAccounts();
      } else if (b.dataset.a === "reset") {
        if (!confirm(`Reset ${a.name}'s usage counters to zero? History stays in Requests.`)) return;
        await api(`/api/accounts/${id}/reset-usage`, { method: "POST" });
        loadAccounts();
      } else if (b.dataset.a === "delete") {
        if (!confirm(`Delete ${a.name}? Its key stops working.`)) return;
        await api(`/api/accounts/${id}`, { method: "DELETE" });
        loadAccounts();
      }
    }
  } catch (err) { flash(err.message, "bad"); b.disabled = false; }
});

$("newAcct").addEventListener("click", () => openAcct(null));
$("acctForm").addEventListener("submit", async (e) => {
  if (e.submitter?.value !== "ok") return;
  e.preventDefault();
  const body = { name: $("aName").value, note: $("aNote").value, models: $("aModels").value.split(",").map((s) => s.trim()).filter(Boolean),
    monthly_token_limit: +$("aLimit").value || 0, rpm_limit: +$("aRpm").value || 0, price_in: +$("aIn").value, price_out: +$("aOut").value, active: $("aActive").checked };
  try {
    if (editing) await api(`/api/accounts/${editing}`, { method: "PATCH", body });
    else { const r = await api("/api/accounts", { method: "POST", body }); $("acctDlg").close(); showKey(r.key, `Key for ${body.name}. You can show it again from the account list.`); }
    $("acctDlg").close();
    loadAccounts();
  } catch (err) { flash(err.message, "bad"); }
});
$("closeKey").addEventListener("click", () => $("keyDlg").close());
$("copyKey").addEventListener("click", () => navigator.clipboard.writeText($("keyOut").textContent).then(() => { $("copyKey").textContent = "Copied"; setTimeout(() => { $("copyKey").textContent = "Copy"; }, 1500); }));

$("pullForm").addEventListener("submit", async (e) => {
  e.preventDefault();
  try { await api("/api/models/pull", { method: "POST", body: { name: $("pullName").value.trim() } }); $("pullName").value = ""; loadModels(); }
  catch (err) { flash(err.message, "bad"); }
});
$("tryForm").addEventListener("submit", async (e) => {
  e.preventDefault();
  $("tryOut").textContent = "Thinking…";
  try {
    const r = await api("/api/models/try", { method: "POST", body: { model: $("tryModel").value, prompt: $("tryPrompt").value } });
    $("tryOut").textContent = `${r.reply}\n\n— ${r.ms} ms · ${r.usage ? `${r.usage.prompt_tokens} in / ${r.usage.completion_tokens} out tokens` : ""}`;
  } catch (err) { $("tryOut").textContent = err.message; }
});

$("ruleDays").innerHTML = DAYS.map((d) => `<label class="day"><input type="checkbox" value="${d}" checked>${d}</label>`).join("");
$("ruleForm").addEventListener("submit", async (e) => {
  e.preventDefault();
  const days = [...$("ruleDays").querySelectorAll("input:checked")].map((i) => i.value);
  try {
    await api("/api/schedule", { method: "POST", body: { model: $("ruleModel").value, days, start: $("ruleStart").value, end: $("ruleEnd").value, note: $("ruleNote").value } });
    $("ruleNote").value = "";
    loadSchedule();
  } catch (err) { flash(err.message, "bad"); }
});
$("ruleRows").addEventListener("change", async (e) => {
  const id = e.target.dataset.toggle;
  if (!id) return;
  const r = JSON.parse($("ruleRows").dataset.rules).find((x) => String(x.id) === id);
  await api(`/api/schedule/${id}`, { method: "PUT", body: { model: r.model, days: r.days.split(","), start: r.start, end: r.end, note: r.note, enabled: e.target.checked } }).catch((err) => flash(err.message, "bad"));
  loadSchedule();
});
["enforce", "exclusive"].forEach((id) => $(id).addEventListener("change", () =>
  api("/api/schedule-options", { method: "PUT", body: { enforce: $("enforce").checked, exclusive: $("exclusive").checked } }).catch((err) => flash(err.message, "bad"))));

$("setForm").addEventListener("submit", async (e) => {
  e.preventDefault();
  try {
    await api("/api/settings", { method: "PUT", body: { upstream_url: $("sUrl").value, upstream_token: $("sTok").value || null,
      price_in: +$("sIn").value, price_out: +$("sOut").value, server_cost_month: +$("sCost").value } });
    flash("Saved.");
    loadSettings();
  } catch (err) { flash(err.message, "bad"); }
});

async function start() {
  try {
    const me = await api("/api/me");
    $("who").textContent = me.email;
    $("login").hidden = true; $("app").hidden = false;
    show(tab);
  } catch { showLogin(); }
}
start();
