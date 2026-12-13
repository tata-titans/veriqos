// VeriQoS dashboard v2: hands-on testing views (devices, device detail, per-device queue, queue & prioritization,
// diagnostics, export). Loaded after the main dashboard script and reuses its helpers ($, esc, css, api, post, fmt,
// chart, toast, LABEL, points). Every value says where it was counted; a missing value is "–" or "Unavailable"
// with a reason, never 0. Sources: docs/DASHBOARD_METRICS.md.
"use strict";
(() => {
window.V2 = true;
const el = x => document.getElementById(x);
const S = {devices: [], counts: {}, sel: null, dWin: "10m", detail: null, dHist: null, qDev: null, qDir: "down",
  qDetail: null, qHist: null, qpDir: "both", qpWin: "10m", queue: null, qSince: 0, qSeries: {down: [], up: []}, qHistory: null,
  priority: null, run: null, health: null, settings: null, receipts: [], devErr: null, lastDev: 0, lastHist: 0};
const CLS = ["--ink2", "--down", "--good", "--up", "--warn", "--bad", "--limit", "--ink2"];
const STATE_TXT = {requested: "requested", verifying: "being verified", active: "active (kept)", expired: "expired",
  cancelled: "cancelled", switched_off: "switched off by a guard", rolled_back: "rolled back", released: "released (flow ended)",
  failed: "not applied"};
const tag = (k, t) => `<span class="tag ${k}">${esc(t || k)}</span>`;
const clk = t => t ? new Date(t * 1000).toLocaleTimeString([], {hour: "2-digit", minute: "2-digit", second: "2-digit"}) : "–";
const ago = t => { if (!t) return "–"; const s = Math.max(0, Date.now() / 1000 - t); return s < 2 ? "now" : s < 90 ? `${Math.round(s)} s ago` : s < 5400 ? `${Math.round(s / 60)} min ago` : clk(t); };
const mb = v => v == null ? "–" : (Math.abs(v) < 10 ? Number(v).toFixed(2) : Number(v).toFixed(1));
const ms = (v, d = 1) => v == null ? "–" : `${Number(v).toFixed(d)} ms`;
const bytes = n => n == null ? "–" : n < 1e3 ? `${Math.round(n)} B` : n < 1e6 ? `${(n / 1e3).toFixed(1)} kB` : n < 1e9 ? `${(n / 1e6).toFixed(2)} MB` : `${(n / 1e9).toFixed(2)} GB`;
const pct = v => v == null ? "–" : `${(100 * v).toFixed(1)}%`;
const kv = (k, v, s = "") => `<div><div class="k">${k}</div><div class="v">${v}</div>${s ? `<div class="s">${s}</div>` : ""}</div>`;
const laneName = lane => { const i = parseInt(String(lane).split(":")[1], 10) - 1; return `${["Bulk", "Best Effort", "Video", "Voice"][i] || "Tin " + i} (${lane})`; };
const devName = ip => { const d = S.devices.find(x => x.addrs.some(a => a.ip === ip)); return d ? d.name : ip; };
const focused = sel => document.activeElement && document.activeElement.closest && document.activeElement.closest(sel);

// ---------------------------------------------------------------- graph marks (events on every graph)
const EV = {load_start: ["--ink2", "L"], load_stop: ["--ink2", "l"], line_step: ["--warn", "S"], phase: ["--ink2", "P"],
  intent: ["--good", "I"], demand: ["--ink2", "D"], note: ["--ink2", "N"]};
function markOf(e) {
  const ev = String(e.event || e.kind || ""), rc = String(e.receipt || "");
  if (ev.startsWith("run_")) { const k = ev.slice(4), m = EV[k] || ["--ink2", "•"]; return {t: e.t, color: m[0], label: m[1]}; }
  if (ev === "commit") return {t: e.t, color: "--good", label: "K"};
  if (ev === "rollback" || /ROLLED BACK|SWITCHED OFF/.test(rc)) return {t: e.t, color: "--bad", label: "R"};
  if (ev === "safe_mode") return {t: e.t, color: "--bad", label: "!"};
  if (ev === "intent_expired") return {t: e.t, color: "--ink2", label: "E"};
  if (ev === "intent_cancelled") return {t: e.t, color: "--ink2", label: "C"};
  if (ev === "experiment") return {t: e.t, color: "--warn", label: "X"};
  if (ev === "failsafe") return {t: e.t, color: "--bad", label: "F"};
  if (ev === "recovered") return {t: e.t, color: "--good", label: "F"};
  return {t: e.t, color: /KEPT/.test(rc) ? "--good" : "--ink2", label: ""};
}
function liveMarks() {
  const out = [];
  for (const e of (S.run && S.run.events) || []) { const m = EV[e.kind] || ["--ink2", "•"]; out.push({t: e.t, color: m[0], label: m[1]}); }
  for (const r of S.receipts) out.push(markOf(r));
  for (const w of ((S.health && S.health.watchdog && S.health.watchdog.recent) || [])) if (/failsafe|recovered/.test(w.event)) out.push(markOf(w));
  return out;
}
window.liveMarks = liveMarks; window.markOf = markOf;

// ---------------------------------------------------------------- devices
async function loadDevices() {
  try {
    const r = await api("/devices");
    S.devices = r.devices; S.counts = r.counts; S.devErr = r.errors; S.devDetector = r.detector; S.lastDev = Date.now();
    renderDevices(); fillIntentSelect();
  } catch (e) {
    el("dev-note").textContent = `Device inventory unavailable: ${e.message}`;
  }
}
function statusOf(d) {
  if (d.status === "connected") return [d.active ? "on" : "idle", d.active ? "Connected · active" : "Connected · idle"];
  if (d.status === "observed") return [d.active ? "on" : "idle", d.active ? "Observed · active" : "Observed · idle"];
  return ["recent", "Recently seen"];
}
function renderDevices() {
  const c = S.counts || {};
  el("n-conn-k").textContent = c.label || "Connected now";
  el("n-conn").textContent = c.connected ?? "–"; el("n-act").textContent = c.active ?? "–"; el("n-rec").textContent = c.recent ?? "–";
  el("n-conn-s").textContent = c.association_available ? "Wi-Fi associated + authorized (iw station dump)"
    : "no association data: traffic, live neighbour entry or Wi-Fi activity in the last 60 s";
  el("dev-src").textContent = `updated ${ago(S.lastDev / 1000)}`;
  const rows = S.devices.map(d => {
    const [dot, st] = statusOf(d), r = d.rate || {};
    const ips = d.addrs.map(a => `<span class="${a.scope === "link-local" ? "ll" : ""}" title="${esc(a.sources.join(", ") + (a.verified ? " · verified by the gateway" : " · seen in traffic only") + (a.scope === "link-local" ? " · link-local" : ""))}">${esc(a.ip)}${a.verified ? "" : " ?"}</span>`).join("");
    const src = r.source === "wifi" ? "Wi-Fi station counter" : r.source === "detector" ? "detector (internet traffic, observed)" : "";
    const rate = v => r.kind === "unavailable" ? `<span class="muted" title="${esc(r.where || "")}">–</span>` : `<span title="${esc(src)}">${mb(v)}</span>`;
    const ls = d.status === "connected" && d.wifi && d.wifi.inactive_ms != null && d.wifi.inactive_ms < 2000 ? "now" : ago(d.last_seen);
    const pr = d.priority || {};
    return `<tr data-id="${esc(d.id)}" class="${d.id === S.sel ? "sel" : ""}">
      <td><b>${esc(d.name)}</b><div class="muted small">${esc(d.mac || "MAC unknown")}${d.name_source === "alias" ? " · alias" : d.name_source === "dhcp" ? " · DHCP name" : ""}</div>
        <div class="show-sm small"><span class="dot ${dot}"></span>${esc(st)}<div class="muted">${esc((d.addrs || []).filter(a => a.scope !== "link-local").map(a => a.ip).join(", "))}</div></div></td>
      <td class="hide-sm"><div class="ips">${ips || '<span class="muted">none</span>'}</div></td>
      <td class="hide-sm"><span class="dot ${dot}"></span>${esc(st)}${d.wifi && d.wifi.signal_dbm != null ? `<div class="muted small">${d.wifi.signal_dbm} dBm</div>` : ""}</td>
      <td class="hide-sm">${esc(ls)}<div class="muted small">${esc(d.last_seen_source || "")}</div></td>
      <td class="num">${rate(r.down_mbit)}</td><td class="num">${rate(r.up_mbit)}</td>
      <td class="small">${esc(pr.summary || "–")}</td></tr>`;
  });
  el("dev-rows").innerHTML = rows.join("") || `<tr><td colspan="7" class="muted">No device connected or seen in the last 10 minutes.</td></tr>`;
  for (const tr of el("dev-rows").querySelectorAll("tr[data-id]")) tr.onclick = () => select(tr.dataset.id);
  for (const b of el("dev-rows").querySelectorAll("button[data-q]")) b.onclick = ev => { ev.stopPropagation(); openQueue(b.dataset.q); };
  const notes = [];
  const src = S.devices.find(d => d.rate && d.rate.source === "wifi") ? "Rates: Wi-Fi station counters for associated devices (download after the CAKE queue, upload before it)." : "";
  if (src) notes.push(src);
  if (S.devices.some(d => d.rate && d.rate.source === "detector")) notes.push("Devices without Wi-Fi counters use detector flows: observed internet traffic only (download captured upstream of the queue).");
  if (!S.devDetector) notes.push("Traffic detector is off: flows, labels and automatic protection are unavailable; Wi-Fi counters still give rates.");
  if (S.devErr && S.devErr.length) notes.push("Missing sources: " + S.devErr.join(" · "));
  notes.push("IPv4 and IPv6 share a row only when the gateway's neighbour table or DHCP lease links them to one MAC (? = seen in traffic only).");
  el("dev-note").textContent = notes.join(" ");
}
function lanV4(ip) {
  if (ip.includes(":")) return false;
  const n = x => x.split(".").reduce((a, b) => a * 256 + Number(b), 0);
  return (info.lan_prefixes || []).some(p => { if (p.includes(":")) return false; const [net, len] = p.split("/"); const m = 2 ** (32 - Number(len)); return Math.floor(n(ip) / m) === Math.floor(n(net) / m); });
}
function intentHosts(d) {
  const v6lan = (info.lan_prefixes || []).some(p => p.includes(":"));
  return d.addrs.filter(a => a.scope !== "link-local" && (lanV4(a.ip) || (v6lan && a.family === 6))).map(a => a.ip);
}
function fillIntentSelect() {
  const sel = $("in-host"); if (!sel || focused("#in-host")) return;
  const keep = sel.value;
  const opts = S.devices.flatMap(d => intentHosts(d).slice(0, 1).map(ip => `<option value="${esc(ip)}">${esc(d.name)} (${esc(ip)})</option>`));
  sel.innerHTML = opts.join("") || `<option value="">(no device seen yet)</option>`;
  if (keep && [...sel.options].some(o => o.value === keep)) sel.value = keep; else sel.selectedIndex = opts.length ? -1 : 0;
}

// ---------------------------------------------------------------- device detail
function select(id) {
  if (S.sel === id) { S.sel = null; el("dd").hidden = true; renderDevices(); return; }
  S.sel = id; S.detail = null; S.dHist = null; skeleton(); renderDevices(); loadDetail(true);
  el("dd").scrollIntoView({behavior: "smooth", block: "nearest"});
}
function seg(idp, val, opts) {
  return `<div class="seg" role="group" id="${idp}">${opts.map(([v, t]) => `<button data-v="${v}" aria-pressed="${v === val}">${t}</button>`).join("")}</div>`;
}
function skeleton() {
  const dd = el("dd"); dd.hidden = false;
  dd.innerHTML = `<div class="hhead"><h2 id="dd-name">Device</h2><span class="muted small" id="dd-id"></span>
      ${seg("dd-win", S.dWin, [["10m", "10 min"], ["1h", "1 hour"], ["1d", "1 day"]])}
      <span style="margin-left:auto" class="row"><button id="dd-q">Queue</button><button id="dd-pri" class="primary">Prioritise UDP 30 min</button><button id="dd-x" aria-label="Close device detail">Close</button></span></div>
    <div class="note" id="dd-ident"></div>
    <div class="row small"><label for="dd-alias">Alias</label><input id="dd-alias" maxlength="40" style="font:inherit;font-size:13px;padding:3px 8px;border-radius:7px;border:1px solid var(--line);background:var(--bg);color:var(--ink)"><button id="dd-alias-go">Save</button><span class="muted" id="dd-wifi"></span></div>
    <h3 class="sec">Speed and consumption</h3><div class="kv" id="dd-speed"></div><div class="note" id="dd-where"></div>
    <div class="hgrid"><div><h3>Download and upload <span class="muted small" id="dd-rate-src"></span></h3><canvas id="dd-c-rate" class="short" aria-label="Device rate"></canvas>
      <div class="legend"><span><i style="background:var(--down)"></i>download</span><span><i style="background:var(--up)"></i>upload</span><span class="muted">gaps = no sample</span></div></div>
      <div><h3>Client probe round trip</h3><canvas id="dd-c-probe" class="short" aria-label="Client probe"></canvas>
      <div class="legend"><span><i style="background:var(--good)"></i>to gateway, median</span><span><i style="background:var(--good);height:1px"></i>p95</span><span><i style="background:var(--up)"></i>to internet, median</span><span><i style="background:var(--up);height:1px"></i>p95</span></div></div></div>
    <h3 class="sec">Latency, jitter and loss</h3>
    <div class="tablewrap"><table><thead><tr><th>Path</th><th>Target</th><th class="num">Samples</th><th class="num">Window</th><th class="num">Median</th><th class="num">p95</th><th class="num">Jitter</th><th class="num">Loss</th><th>Measured</th></tr></thead><tbody id="dd-lat"></tbody></table></div>
    <div class="row small"><button id="dd-ping">Ping from gateway</button><span class="muted" id="dd-ping-r">Two pings from the gateway to this device: the Wi-Fi link only.</span></div>
    <div class="note">Client probe: run <code>python3 tools/vq_client_probe.py</code> on the test client (opt-in, about 100 bytes/s). The gateway attributes each report by the client's address and computes the statistics itself.</div>
    <h3 class="sec">What is running</h3>
    <div class="tablewrap"><table><thead><tr><th>Flow</th><th>Traffic type</th><th>Detector <span class="muted">(◀ decides)</span></th><th>Factors that matched</th><th class="num">Down<br><span class="muted">Mbit/s</span></th><th class="num">Up<br><span class="muted">Mbit/s</span></th><th>Priority</th><th></th></tr></thead><tbody id="dd-flows"></tbody></table></div>
    <div class="note" id="dd-pnote"></div>`;
  for (const b of el("dd-win").querySelectorAll("button")) b.onclick = () => { S.dWin = b.dataset.v; for (const o of el("dd-win").querySelectorAll("button")) o.setAttribute("aria-pressed", o === b); S.dHist = null; loadDetail(true); };
  el("dd-x").onclick = () => select(S.sel);
  el("dd-q").onclick = () => openQueue(S.sel);
  el("dd-alias-go").onclick = () => post("/device-alias", {id: S.sel, alias: el("dd-alias").value}).then(() => { toast("Alias saved"); loadDevices(); }).catch(e => toast(e.message));
  el("dd-ping").onclick = async () => {
    const d = S.detail && S.detail.device; const ip = d && (d.addrs.find(a => a.family === 4) || d.addrs[0]);
    if (!ip) return toast("No address to ping");
    el("dd-ping-r").textContent = "pinging…";
    try { const r = await api(`/queue-state?host=${encodeURIComponent(ip.ip)}`); const v = r.device_probe && r.device_probe.lan_rtt_ms;
      el("dd-ping-r").textContent = v == null ? `No reply from ${ip.ip} (${clk(Date.now() / 1000)}) — phones often ignore pings while asleep` : `Gateway → ${ip.ip}: ${v} ms average of 2 pings (${clk(Date.now() / 1000)}, Wi-Fi link only)`;
    } catch (e) { el("dd-ping-r").textContent = `Ping unavailable: ${e.message}`; }
  };
  el("dd-pri").onclick = () => {
    const d = S.detail && S.detail.device; if (!d) return;
    const hosts = intentHosts(d); if (!hosts.length) return toast("No home-network address for this device");
    post("/intent", {hosts, minutes: 30, who: "dashboard", device: d.id}).then(r => toast(`Requested priority (ledger r${r.ledger_id}): verifying for 5 s…`)).catch(e => toast(e.message));
  };
}
async function loadDetail(force) {
  if (!S.sel) return;
  const id = S.sel;
  try {
    const r = await api(`/device?id=${encodeURIComponent(id)}&window=${S.dWin}`);
    if (S.sel !== id) return;
    S.detail = r; renderDetail();
  } catch (e) {
    if (S.sel !== id) return;
    el("dd-name").textContent = S.devices.find(d => d.id === id)?.name || id;
    el("dd-ident").className = "note bad"; el("dd-ident").textContent = `Detail unavailable: ${e.message}. The panel stays open and retries.`;
  }
  if (force || S.dWin === "10m" || Date.now() - S.lastHist > 15000) {
    try { const h = await api(`/device-history?id=${encodeURIComponent(id)}&window=${S.dWin}`); if (S.sel === id) { S.dHist = h; S.lastHist = Date.now(); drawDetail(); } } catch (e) { /* graphs keep the last data */ }
  }
}
function renderDetail() {
  const r = S.detail, d = r.device, rt = d.rate || {};
  el("dd-name").textContent = d.name;
  el("dd-id").textContent = `${d.mac || d.id} · ${statusOf(d)[1]} · last seen ${ago(d.last_seen)}`;
  el("dd-ident").className = "note"; el("dd-ident").textContent = `Addresses: ${d.addrs.map(a => a.ip + (a.verified ? "" : " (traffic only)")).join(", ") || "none"}. Identity: ${d.identity}.`;
  if (!focused("#dd-alias")) el("dd-alias").value = d.alias || "";
  el("dd-wifi").textContent = d.wifi ? `Wi-Fi: ${d.wifi.signal_dbm ?? "?"} dBm · ${d.wifi.tx_bitrate || "?"} · connected ${d.wifi.connected_s ?? "?"} s · retries ${d.wifi.tx_retries ?? "?"}` : "No Wi-Fi association data for this device.";
  const b = r.bytes, dv = b && b.device, kind = rt.kind || "unavailable";
  const share = (x, all) => all > 0 ? pct(x / all) : "–";
  const wlab = {"10m": "10 min", "1h": "1 hour", "1d": "1 day"}[r.window] || r.window;
  el("dd-speed").innerHTML = [
    kv("Download now", `${mb(rt.down_mbit)} <small>Mbit/s</small>`, tag(kind, kind === "measured" ? "measured (Wi-Fi)" : kind)),
    kv("Upload now", `${mb(rt.up_mbit)} <small>Mbit/s</small>`, tag(kind, kind === "measured" ? "measured (Wi-Fi)" : kind)),
    kv(`Downloaded, ${wlab}`, dv ? bytes(dv.down) : "–", dv ? `${dv.samples} samples${dv.gaps ? `, ${dv.gaps} gaps` : ""}` : "no samples"),
    kv(`Uploaded, ${wlab}`, dv ? bytes(dv.up) : "–", b ? esc(b.store) : ""),
    kv("Share of measured traffic", `${dv ? share(dv.down, b.all_down) : "–"} <small>down</small> · ${dv ? share(dv.up, b.all_up) : "–"} <small>up</small>`, "of all devices counted by the same source"),
    d.detector_rate ? kv("Detector (internet only)", `${mb(d.detector_rate.down_mbit)} / ${mb(d.detector_rate.up_mbit)} <small>Mbit/s</small>`, `${d.detector_rate.flows} active flow(s) · ${tag("observed")}`) : kv("Detector", "–", r.detector ? "no internet flow from this device" : "detector off"),
  ].join("");
  el("dd-where").textContent = `Where counted: ${rt.where || "no rate source for this device yet"}`;
  el("dd-rate-src").textContent = S.dHist ? `(${S.dHist.store || ""})` : "";
  const lat = [];
  const cp = r.client_probe || {};
  for (const [k, lab] of [["gateway", "Client → gateway"], ["internet", "Client → internet"]]) {
    const x = cp[k] || {};
    if (!x.available && !x.sent) lat.push(`<tr><td>${lab}</td><td colspan="8"><span class="tag unavailable">Unavailable</span> <span class="muted">${esc(x.reason || "")}</span></td></tr>`);
    else lat.push(`<tr><td>${lab}${x.available ? "" : ` <span class="tag unavailable">${x.stale ? "stale" : "unavailable"}</span>`}</td><td>${esc(x.target)}</td><td class="num">${x.received}/${x.sent}</td><td class="num">${x.window_s} s</td><td class="num">${ms(x.median_ms)}</td><td class="num">${ms(x.p95_ms)}</td><td class="num">${ms(x.jitter_ms)}</td><td class="num">${fmt(x.loss_pct, 1)}%</td><td class="small">${clk(x.t)}${x.reason ? ` · ${esc(x.reason)}` : ""}</td></tr>`);
  }
  const g = r.gateway_probe || {};
  lat.push(`<tr><td>Gateway probe ${tag("measured", "gateway-wide")}</td><td>${esc(g.mode === "icmp" ? "public reflectors (ICMP)" : "lab echo server")}</td><td class="num" colspan="2">1 s window</td><td class="num">${ms(g.rtt_ms)}</td><td class="num">–</td><td class="num">${ms(g.jitter_ms, 2)}</td><td class="num">${fmt(g.loss_pct, 1)}%</td><td class="small">${clk(g.t)} · not this device</td></tr>`);
  el("dd-lat").innerHTML = lat.join("");
  if (!focused("#dd-flows")) {
    const opts = (info.labels || []).map(l => `<option value="${l}">${l === "clear" ? "undo my correction" : LABEL[l] || l}</option>`).join("");
    el("dd-flows").innerHTML = r.flows.map((f, i) => {
      const p = (r.priority.flows || [])[i] || {};
      const shownL = f.shown_label || f.label, shownD = f.shown_detected || f.detected;
      const shownC = f.shown_confidence ?? f.confidence;
      const eff = (LABEL[shownL] || shownL) + (f.user_corrected ? " · your correction" : f.kept_as_realtime ? " · kept as real-time" : "");
      const one = (x, who) => x ? `${who}: ${LABEL[x.label] || x.label} ${Math.round(x.conf * 100)}%` : `${who}: –`;
      const det = f.ml || f.decided_by === "ml"
        ? `${one(f.shown_rules || f.rules, "Rules")}${f.decided_by === "rules" ? " ◀" : ""} · ${one(f.shown_ml || f.ml, "ML")}${f.decided_by === "ml" ? " ◀" : ""}${f.agree === false ? " · disagree" : ""}`
        : `${LABEL[shownD] || shownD} · score ${Math.round(shownC * 100)}%${shownC < (f.min_confidence || .6) ? " (low)" : ""}`;
      const every = f.display_s ? ` · label: majority of last ${f.display_s} s${f.shown_share != null ? ` (${Math.round(f.shown_share * 100)}%)` : ""}` : "";
      const feat = f.features || {};
      const ft = `avg packet ${fmt(feat.mean_len)} B · ${fmt(feat.pps)} pkt/s · ${fmt(feat.burst_rate, 1)} bursts/s · timing CV ${fmt(feat.gap_cv, 2)} · both-ways ratio ${fmt(feat.sym, 2)}`;
      const stale = f.age_s > 3;
      const pri = p.protected ? `<span class="tag measured">protected</span> ${p.by.map(x => esc(`${x.group === "intent" ? "manual" : "auto"} r${x.rid || "?"}: ${x.scope}`)).join("; ")}${p.state ? ` · ${esc(STATE_TXT[p.state] || p.state)}` : ""}` : `<span class="muted">not prioritised</span>`;
      return `<tr><td class="small">${esc(f.proto.toUpperCase())} :${f.home_port} ↔ ${esc(f.remote)}:${f.remote_port}<div class="muted">${stale ? `stale (${f.age_s} s)` : `seen ${f.age_s} s ago`} · ${f.stable_windows} window(s)${esc(every)}</div></td>
        <td>${esc(eff)}</td><td class="small">${esc(det)}</td><td class="small" title="${esc(ft)}">${esc((f.why || []).join(", ") || "none")}<div class="muted">${esc(ft)}</div></td>
        <td class="num">${stale ? "–" : mb(f.down_kbit_s / 1000)}</td><td class="num">${stale ? "–" : mb(f.up_kbit_s / 1000)}</td><td class="small">${pri}</td>
        <td><select data-t="${esc(f.home + "/" + f.proto)}" aria-label="Correct this flow's label"><option value="">correct…</option>${opts}</select></td></tr>`;
    }).join("") || `<tr><td colspan="8" class="muted">${r.detector ? "No internet flow with enough packets to classify in the last 10 s." : "Detector is off: flows unavailable."}</td></tr>`;
    for (const s of el("dd-flows").querySelectorAll("select")) s.onchange = () => { if (!s.value) return; post("/correct", {target: s.dataset.t, label: s.value}).then(() => toast(`Saved: ${s.dataset.t} is ${LABEL[s.value] || s.value}`)).catch(e => toast(e.message)); };
  }
  const pr = r.priority;
  el("dd-pnote").textContent = `Priority: ${pr.summary}. Rules match addresses and protocol, so one laptop can have a protected call and an unprotected download at the same time.` + (pr.note ? ` ${pr.note}.` : "") + (pr.pending ? " A change for this device is being verified." : "");
  drawDetail();
}
function drawDetail() {
  if (!S.sel || !S.dHist || el("dd").hidden) return;
  const h = S.dHist, now = Date.now() / 1000;
  const span = h.window_s || 600, t0 = (h.end || now) - span;
  const gap = S.dWin === "10m" ? 5 : (h.bucket_s || 10) * 2.5;
  const P = h.points || [];
  chart(el("dd-c-rate"), [{pts: P.map(p => [p.t, p.up_mbit]), color: "--up"}, {pts: P.map(p => [p.t, p.down_mbit]), color: "--down", fill: true}],
    {t0, span, clock: true, gap, ymin: 1, unit: "Mbit/s", events: liveMarks()});
  const pr = h.probes || [], k = (kind, f) => pr.filter(x => x.target_kind === kind).map(x => [x.t, x[f]]);
  chart(el("dd-c-probe"), [{pts: k("internet", "p95_ms"), color: "--up", width: 1, dash: [4, 3]}, {pts: k("internet", "median_ms"), color: "--up"},
    {pts: k("gateway", "p95_ms"), color: "--good", width: 1, dash: [4, 3]}, {pts: k("gateway", "median_ms"), color: "--good"}],
    {t0, span, clock: true, gap: 25, ymin: 10, unit: "ms", events: liveMarks()});
}

// ---------------------------------------------------------------- per-device queue view
function openQueue(id) {
  S.qDev = id; S.qDetail = null; S.qHist = null;
  let o = el("qd");
  if (!o) { o = document.createElement("div"); o.id = "qd"; document.body.appendChild(o);
    o.onclick = ev => { if (ev.target === o) closeQueue(); };
    document.addEventListener("keydown", ev => { if (ev.key === "Escape" && el("qd")) closeQueue(); }); }
  o.innerHTML = `<div class="card" role="dialog" aria-modal="true" aria-labelledby="qd-h"><button class="x" id="qd-x">Close</button>
    <h2 id="qd-h">Queue view</h2><div class="sub" id="qd-sub"></div>
    ${seg("qd-dir", S.qDir, [["down", "Download"], ["up", "Upload"]])}
    <div id="qd-body" style="margin-top:10px"><p class="muted">Loading…</p></div></div>`;
  el("qd-x").onclick = closeQueue;
  for (const b of el("qd-dir").querySelectorAll("button")) b.onclick = () => { S.qDir = b.dataset.v; for (const x of el("qd-dir").querySelectorAll("button")) x.setAttribute("aria-pressed", x === b); renderQueue(); };
  loadQueueDev();
}
function closeQueue() { S.qDev = null; const o = el("qd"); if (o) o.remove(); }
async function loadQueueDev() {
  const id = S.qDev; if (!id) return;
  try {
    S.qDetail = S.sel === id && S.detail ? S.detail : await api(`/device?id=${encodeURIComponent(id)}&window=10m`);
    S.qHist = S.sel === id && S.dHist && S.dWin === "10m" ? S.dHist : await api(`/device-history?id=${encodeURIComponent(id)}&window=10m`);
  } catch (e) { if (el("qd-body")) el("qd-body").innerHTML = `<p class="note bad">Device unavailable: ${esc(e.message)}. The view stays open and retries.</p>`; return; }
  if (S.qDev === id) renderQueue();
}
function renderQueue() {
  const r = S.qDetail; if (!r || !el("qd-body")) return;
  const dir = S.qDir, d = r.device, q = S.queue, lat = q && q.latest ? q.latest[dir] : null;
  const addrs = d.addrs.map(a => a.ip), dn = dir === "down";
  el("qd-h").textContent = `Queue view · ${d.name}`;
  el("qd-sub").textContent = `${addrs.join(", ")} · ${dn ? "download: CAKE on " + (q ? q.devs.down : "LAN") + " (toward the device)" : "upload: CAKE on " + (q ? q.devs.up : "WAN") + " (toward the internet)"}`;
  const rt = d.rate || {};
  const rv = dn ? rt.down_mbit : rt.up_mbit;
  const flows = r.flows.filter(f => f.age_s <= 3 && ((dn ? f.down_kbit_s : f.up_kbit_s) || 0) > 0);
  const kr = ((S.priority && S.priority.kernel && S.priority.kernel.rules) || []).filter(x => addrs.includes(x.host) && x.direction === (dn ? "download" : "upload"));
  const classes = lat && lat.classes ? lat.classes : [];
  const used = new Set([1]); kr.forEach(x => x.tin != null && used.add(x.tin));
  (r.priority.flows || []).forEach(p => { if (p.protected) used.add(q ? q.lane.tin : 2); });
  const flowRows = flows.map(f => {
    const i = r.flows.indexOf(f), p = (r.priority.flows || [])[i] || {};
    const cls = p.protected ? `${laneName(q ? q.lane.priority : "1:3")} via ${p.by.map(x => (x.group === "intent" ? "manual" : "auto") + " r" + (x.rid || "?")).join(", ")}` : "by its DSCP marking (usually Best Effort 1:2; not verified per packet)";
    return `<tr><td class="small">${esc(f.proto.toUpperCase())} :${f.home_port} ↔ ${esc(f.remote)}:${f.remote_port}</td><td>${esc(LABEL[f.shown_label || f.label] || f.shown_label || f.label)}</td><td class="num">${mb((dn ? f.down_kbit_s : f.up_kbit_s) / 1000)}</td><td class="small">${esc(cls)}</td></tr>`;
  }).join("") || `<tr><td colspan="4" class="muted">${r.detector ? "No active internet flow in this direction." : "Detector off: flows unavailable."}</td></tr>`;
  const kerr = S.priority && S.priority.kernel && S.priority.kernel.error;
  const ruleRows = kr.map(x => `<tr><td>${esc(x.comment || "")}</td><td class="small">${esc(x.scope)}<div class="muted">${esc(x.match.join(" · "))}</div></td><td>${esc(laneName(x.priority))}</td><td class="num">${x.packets ?? "–"}</td><td class="num">${x.packets_delta ?? "–"}</td></tr>`).join("")
    || `<tr><td colspan="5" class="muted">${kerr && !/absent/.test(kerr) ? esc(kerr) : "No marking rule for this device in this direction. Its packets go to the class set by their DSCP."}</td></tr>`;
  const clsRows = !lat ? `<tr><td colspan="7" class="muted">No queue sample yet.</td></tr>` : !lat.available ? `<tr><td colspan="7"><span class="tag unavailable">Unavailable</span> ${esc(lat.reason)}</td></tr>`
    : lat.qdisc.kind !== "cake" ? `<tr><td colspan="7"><span class="tag unavailable">CAKE not active</span> qdisc is ${esc(lat.qdisc.kind)}; class counters unavailable.</td></tr>`
    : classes.filter(c => used.has(c.index)).map(c => `<tr><td><span class="cls" style="background:${css(CLS[c.index])}"></span>${esc(c.name)} (${c.lane}) ${tag("shared")}</td>
      <td class="num">${c.backlog_bytes === 0 ? "0 B <span class='muted'>(measured empty)</span>" : bytes(c.backlog_bytes)}</td><td class="num">${ms(c.avg_delay_ms, 2)} / ${ms(c.peak_delay_ms, 1)}</td>
      <td class="num">${c.drops ?? "–"}</td><td class="num">${c.ecn ?? "–"}</td><td class="num">${mb(c.mbit)}</td><td class="small">${c.sparse_flows ?? "–"} sparse / ${c.bulk_flows ?? "–"} bulk</td></tr>`).join("");
  el("qd-body").innerHTML = `
    <div class="kv">${kv(`This device ${dn ? "download" : "upload"} now`, `${mb(rv)} <small>Mbit/s</small>`, tag(rt.kind || "unavailable", rt.source === "wifi" ? "Wi-Fi counter" : rt.source || "unavailable"))}
      ${kv("Per-device queue depth", `<span class="tag unavailable">Unavailable</span>`, "see the measurement limit below")}
      ${kv("Class it uses", esc([...used].map(i => (classes[i] || {}).name || ["Bulk", "Best Effort", "Video", "Voice"][i]).join(", ")), "from the marking rules and flows below")}</div>
    <p class="note warn">Per-device queue depth unavailable. ${esc(q ? q.per_device.reason : "")} An empty class reads "0 B (measured empty)"; a missing reading reads "Unavailable".</p>
    <h3 class="sec">Active flows (${dn ? "download" : "upload"})</h3><div class="tablewrap"><table><thead><tr><th>Flow</th><th>Type</th><th class="num">Rate<br><span class="muted">Mbit/s</span></th><th>CAKE class</th></tr></thead><tbody>${flowRows}</tbody></table></div>
    <h3 class="sec">Marking rules that apply (kernel read-back)</h3><div class="tablewrap"><table><thead><tr><th>Rule</th><th>Scope</th><th>Target class</th><th class="num">Packets</th><th class="num">Δ last read</th></tr></thead><tbody>${ruleRows}</tbody></table></div>
    <h3 class="sec">Class counters for the classes this device uses ${tag("shared", "shared by all devices in the class")}</h3>
    <div class="tablewrap"><table><thead><tr><th>Class</th><th class="num">Backlog</th><th class="num">Delay avg / peak</th><th class="num">Drops</th><th class="num">ECN marks</th><th class="num">Mbit/s</th><th>Flows</th></tr></thead><tbody>${clsRows}</tbody></table></div>
    <div class="note">Drops and ECN marks are per sample interval (${lat && lat.interval_s ? lat.interval_s + " s" : "first sample: no interval yet"}). Delay = CAKE's per-class sojourn EWMA (kernel). Sampled ${lat ? clk(lat.t) : "–"}.</div>
    <div class="hgrid"><div><h3>This device, ${dn ? "download" : "upload"} (10 min)</h3><canvas id="qd-c1" class="short"></canvas>
      <div class="legend"><span><i style="background:var(${dn ? "--down" : "--up"})"></i>${rt.source === "detector" ? "observed (detector)" : "Wi-Fi counter"} Mbit/s</span></div></div>
      <div><h3>Shared class backlog (10 min)</h3><canvas id="qd-c2" class="short"></canvas><div class="legend">${[...used].map(i => `<span><i style="background:var(${CLS[i]})"></i>${esc((classes[i] || {}).name || "class " + i)} kB</span>`).join("")}</div></div></div>`;
  const P = (S.qHist && S.qHist.points) || [], now = Date.now() / 1000;
  chart(el("qd-c1"), [{pts: P.map(p => [p.t, dn ? p.down_mbit : p.up_mbit]), color: dn ? "--down" : "--up"}], {t0: now - 600, span: 600, clock: true, gap: 5, ymin: 1, unit: "Mbit/s"});
  const ser = S.qSeries[dir] || [];
  chart(el("qd-c2"), [...used].map(i => ({pts: ser.map(p => [p.t, p.gap || !p.backlog || p.backlog[i] == null ? null : p.backlog[i] / 1000]), color: CLS[i]})), {t0: now - 600, span: 600, clock: true, gap: 3, ymin: 2, unit: "kB"});
}

// ---------------------------------------------------------------- queue & prioritization (bottom)
async function loadQueue() {
  try {
    const q = await api(`/queue-view?since=${S.qSince}`);
    for (const k of ["down", "up"]) {
      const add = (q.series[k] || []).filter(p => p.t > S.qSince - 0.01);
      S.qSeries[k] = S.qSeries[k].concat(add).filter(p => p.t > Date.now() / 1000 - 600);
    }
    const ts = ["down", "up"].flatMap(k => S.qSeries[k].map(p => p.t));
    if (ts.length) S.qSince = Math.max(...ts);
    S.queue = q; renderQP(); if (S.qDev) renderQueue();
  } catch (e) { el("qp-t").textContent = `queue view unavailable: ${e.message}`; }
}
async function loadQHistory() {
  if (S.qpWin === "10m" || !info.history) return;
  try { S.qHistory = await api(`/history?window=${S.qpWin}`); drawQP(); } catch (e) { S.qHistory = null; }
}
function renderQP() {
  const q = S.queue; if (!q) return;
  el("qp-t").textContent = `sampled ${clk(Math.max(...["down", "up"].map(k => (q.latest[k] || {}).t || 0)))}`;
  const dirs = S.qpDir === "both" ? ["down", "up"] : [S.qpDir];
  const grid = el("qp-grid");
  if (grid.dataset.d !== dirs.join()) {
    grid.dataset.d = dirs.join();
    grid.innerHTML = dirs.map(k => `<div><h3 class="sec" style="font-size:14px">${k === "down" ? "Download" : "Upload"} <span class="muted small">${esc(q.devs[k])}</span></h3>
      <div class="kv" id="qp-kv-${k}"></div><div id="qp-note-${k}"></div>
      <div class="tablewrap"><table><thead><tr><th>Class</th><th class="num">Threshold</th><th class="num">Backlog</th><th class="num">Drain est.</th><th class="num">Delay avg / peak</th><th class="num">Drops</th><th class="num">ECN</th><th class="num">Mbit/s</th></tr></thead><tbody id="qp-cls-${k}"></tbody></table></div>
      <p class="muted small" style="margin:4px 0 0">Backlog per class is in bytes: CAKE reports the packet count only for the whole qdisc (Backlog tile). Drops and ECN are per sample interval.</p>
      <h3 class="sec">Backlog <span class="muted small" id="qp-l1-${k}"></span></h3><canvas id="qp-c1-${k}" class="short"></canvas>
      <h3 class="sec">Delay <span class="muted small" id="qp-l2-${k}"></span></h3><canvas id="qp-c2-${k}" class="short"></canvas>
      <h3 class="sec">Congestion signals <span class="muted small">drops and ECN marks per interval</span></h3><canvas id="qp-c3-${k}" class="short"></canvas>
      <div class="legend" id="qp-lg-${k}"></div></div>`).join("");
  }
  for (const k of dirs) {
    const s = q.latest[k];
    if (!s) { el(`qp-kv-${k}`).innerHTML = ""; el(`qp-note-${k}`).innerHTML = `<p class="note">No sample yet.</p>`; continue; }
    if (!s.available) { el(`qp-note-${k}`).innerHTML = `<p class="note bad">Unavailable: ${esc(s.reason)} (${clk(s.t)})</p>`; el(`qp-cls-${k}`).innerHTML = ""; continue; }
    const qd = s.qdisc || {}, cake = qd.kind === "cake";
    el(`qp-kv-${k}`).innerHTML = [
      kv("Active qdisc", esc(qd.kind || "–"), cake ? esc(`${qd.diffserv} · ${qd.flowmode}${qd.nat ? " · nat" : ""}`) : "not CAKE"),
      kv("Host isolation", esc(cake ? qd.flowmode : "–"), cake ? (String(qd.flowmode).includes("host") ? "per-host fairness in the kernel (not exported per host)" : "") : ""),
      kv("Configured limit", `${cake ? mb(qd.kernel_limit_mbit) : "–"} <small>Mbit/s</small>`, `${tag("configured", "kernel")} controller ${mb(s.controller_limit_mbit)}${s.limit_match === true ? " · match" : s.limit_match === false ? " · MISMATCH" : ""}`),
      kv("Actual throughput", `${mb(s.mbit)} <small>Mbit/s</small>`, tag("measured", "dequeued by CAKE")),
      kv("Backlog (whole qdisc)", `${bytes(qd.backlog_bytes)}`, `${qd.qlen_packets ?? "–"} packets · ${tag("shared")}`),
    ].join("");
    el(`qp-note-${k}`).innerHTML = !cake ? `<p class="note warn">CAKE is not active on ${esc(q.devs[k])} (qdisc ${esc(qd.kind)}${q.limits_mbit ? "" : ""}). Class statistics, delay and ECN are unavailable; the router uses its default queue.</p>` : (s.reset ? `<p class="note warn">Counters restarted (qdisc replaced): interval values resume next sample.</p>` : "");
    el(`qp-cls-${k}`).innerHTML = (s.classes || []).map(c => `<tr><td><span class="cls" style="background:${css(CLS[c.index])}"></span>${esc(c.name)} <span class="muted small">${c.lane}${c.index === q.lane.tin ? " · priority lane" : ""}</span></td>
      <td class="num">${mb(c.threshold_mbit)}</td><td class="num">${c.backlog_bytes === 0 ? "0 B" : bytes(c.backlog_bytes)}</td>
      <td class="num" title="${esc(q.methods.drain)}">${c.drain_ms ? (c.drain_ms[0] === c.drain_ms[1] || c.backlog_bytes === 0 ? ms(c.drain_ms[0]) : `${fmt(c.drain_ms[0], 0)}–${fmt(c.drain_ms[1], 0)} ms`) : "–"}</td>
      <td class="num nw">${fmt(c.avg_delay_ms, 2)} / ${ms(c.peak_delay_ms, 1)}</td><td class="num">${c.drops ?? "–"}</td><td class="num">${c.ecn ?? "–"}</td><td class="num">${mb(c.mbit)}</td></tr>`).join("")
      || `<tr><td colspan="8" class="muted">No classes reported.</td></tr>`;
  }
  drawQP();
}
function drawQP() {
  const q = S.queue; if (!q || el("qp").hidden) return;
  const dirs = S.qpDir === "both" ? ["down", "up"] : [S.qpDir], now = Date.now() / 1000;
  for (const k of dirs) {
    if (!el(`qp-c1-${k}`)) continue;
    const marks = liveMarks();
    if (S.qpWin === "10m") {
      const ser = S.qSeries[k] || [], n = Math.max(0, ...ser.map(p => (p.backlog || []).length));
      const per = (f, i, sc = 1) => ser.map(p => [p.t, p.gap || !p[f] || p[f][i] == null ? null : p[f][i] / sc]);
      const o = {t0: now - 600, span: 600, clock: true, gap: 3, events: marks};
      chart(el(`qp-c1-${k}`), [...Array(n).keys()].map(i => ({pts: per("backlog", i, 1000), color: CLS[i]})), Object.assign({ymin: 2, unit: "kB"}, o));
      chart(el(`qp-c2-${k}`), [...Array(n).keys()].map(i => ({pts: per("delay", i), color: CLS[i]})), Object.assign({ymin: 5, unit: "ms"}, o));
      const sum = f => ser.map(p => [p.t, p.gap || !p[f] || p[f].some(v => v == null) ? null : p[f].reduce((a, b) => a + b, 0)]);
      chart(el(`qp-c3-${k}`), [{pts: sum("ecn"), color: "--warn"}, {pts: sum("drops"), color: "--bad"}], Object.assign({ymin: 5, unit: "pkts"}, o));
      el(`qp-l1-${k}`).textContent = "per class, bytes waiting (kernel, 1 s samples)";
      el(`qp-l2-${k}`).textContent = "per class, CAKE avg sojourn EWMA (kernel)";
      const names = ((q.latest[k] || {}).classes || []).map(c => c.name);
      el(`qp-lg-${k}`).innerHTML = names.map((nm, i) => `<span><i style="background:var(${CLS[i]})"></i>${esc(nm)}</span>`).join("") + `<span><i style="background:var(--warn)"></i>ECN marks</span><span><i style="background:var(--bad)"></i>drops</span><span class="muted">gaps = no sample</span>`;
    } else if (S.qHistory) {
      const h = S.qHistory, col = c => h.points.map(p => [p.t, p[c]]);
      const o = {t0: h.start, span: h.window_s, clock: true, gap: h.bucket_s * 2.5, events: h.events.map(markOf)};
      chart(el(`qp-c1-${k}`), [{pts: h.points.map(p => [p.t, p[`qbk_${k}_max`] == null ? null : p[`qbk_${k}_max`] / 1000]), color: "--down"}], Object.assign({ymin: 2, unit: "kB"}, o));
      chart(el(`qp-c2-${k}`), [{pts: col(`qdelay_${k}_ms_max`), color: "--down"}], Object.assign({ymin: 5, unit: "ms"}, o));
      chart(el(`qp-c3-${k}`), [{pts: col(`qecn_${k}_sum`), color: "--warn"}, {pts: col(`qdrops_${k}_sum`), color: "--bad"}], Object.assign({ymin: 5, unit: "pkts"}, o));
      el(`qp-l1-${k}`).textContent = "all classes, worst sample per slot (history; per-class detail is kept 10 min)";
      el(`qp-l2-${k}`).textContent = "busiest class, worst sample per slot (CAKE avg EWMA)";
      el(`qp-lg-${k}`).innerHTML = `<span><i style="background:var(--down)"></i>backlog / delay</span><span><i style="background:var(--warn)"></i>ECN marks per slot</span><span><i style="background:var(--bad)"></i>drops per slot</span>`;
    }
  }
}
function stageChain(e) {
  const has = st => e.stages.find(s => s.stage === st);
  const final = e.stages.find(s => ["kept", "expired", "cancelled", "switched_off", "rolled_back", "released", "failed"].includes(s.stage) && s.stage !== "kept");
  const parts = [];
  const step = (st, label, okc) => { const s = has(st); parts.push(s ? `<span class="${okc || "ok"}" title="${esc(s.source)}${s.packets ? " · " + s.packets + " packets" : ""}">${label} ${clk(s.t)}</span>` : `<span class="wait">${label}: not confirmed</span>`); };
  step("requested", "requested");
  if (e.state === "failed") { const f = has("failed"); parts.push(`<span class="bad" title="${esc(e.receipt || "")}">not applied ${clk(f && f.t)}</span>`); return parts.join("<i>→</i>"); }
  step("applied", "applied");
  if (S.settings && S.settings.features.marker === "nft") { step("installed", "rule in kernel"); step("traffic", "traffic matched"); }
  else parts.push(`<span class="wait">kernel read-back not available (tc marker)</span>`);
  if (has("kept")) step("kept", "kept");
  if (final) parts.push(`<span class="${["rolled_back", "switched_off", "failed"].includes(final.stage) ? "bad" : ""}" title="${esc(e.receipt || final.source)}">${esc(STATE_TXT[final.stage] || final.stage)} ${clk(final.t)}</span>`);
  else if (e.state === "verifying") parts.push(`<span class="wait">verifying…</span>`);
  return parts.join("<i>→</i>");
}
function renderPriority() {
  const p = S.priority; if (!p) return;
  el("pl-rows").innerHTML = p.entries.map(e => {
    const hosts = [...new Set(e.rules.map(r => r.host))];
    const applied = e.stages.find(s => s.stage === "applied");
    const exp = e.expires ? `${clk(e.expires)}${e.state === "active" || e.state === "verifying" ? ` (${Math.max(0, Math.round((e.expires - Date.now() / 1000) / 60))} min left)` : ""}` : (e.source === "auto" ? "until the flow ends" : "–");
    return `<tr><td>${esc(hosts.map(devName).join(", "))}<div class="muted small">${esc(hosts.join(", "))}</div></td><td class="small">${esc(e.scope)}</td><td class="small">${esc(laneName(e.lane))}</td>
      <td class="small">${tag(e.source === "manual" ? "configured" : "observed", e.source === "manual" ? "manual" : "automatic")} ${esc(e.reason)}</td><td class="small">${applied ? clk(applied.t) : "–"}</td><td class="small">${esc(exp)}</td>
      <td><b class="small">${esc(STATE_TXT[e.state] || e.state)}</b> <span class="muted small">r${esc(e.id)}</span><div class="stages">${stageChain(e)}</div>${e.receipt ? `<div class="muted small">${esc(e.receipt)}</div>` : ""}</td></tr>`;
  }).join("") || `<tr><td colspan="7" class="muted">No priority requested yet. Use "Prioritise" on a device, or turn on automatic protection.</td></tr>`;
  el("pl-skip").innerHTML = p.skips.slice(0, 15).map(s => `<tr><td class="small">${clk(s.last)}</td><td class="small">${esc(s.key)}<div class="muted">${esc(s.detail)}</div></td><td class="small">${esc(s.reason)}</td></tr>`).join("")
    || `<tr><td colspan="3" class="muted">${p.auto_protect ? "No call-like flow was skipped." : "Automatic protection is disabled; flows that would qualify are listed here when seen."}</td></tr>`;
  const st = p.settings || {}, c = st.controller || {}, dt = st.detector || {};
  el("pl-set").innerHTML = `Active settings (live from the controller): automatic protection <b>${p.auto_protect ? "on" : "off"}</b>; needs a call/game label with confidence ≥ ${dt.RT_MIN_CONF ?? c.AUTO_MIN_CONF} in ${dt.STREAK_NEEDED ?? "?"} consecutive ${dt.WINDOW_S ?? 2} s detector windows (flow labels on screen update every ${dt.DISPLAY_S ?? 5} s: majority of those windows); at most ${c.AUTO_MAX_FLOWS} automatic flows; ${c.AUTO_PAUSE_S} s pause after a guard. Every change is verified for ${c.VERIFY_S} s and rolled back if typical delay rises more than ${c.ROLLBACK_MARGIN_MS} ms (and above ${c.BLOAT_MS} ms) or priority-lane loss exceeds ${c.LOSS_LIMIT_PCT}%. Guards: lane loss ${c.GUARD_SOFT_PCT}% twice or ${c.GUARD_HARD_PCT}% once; bulk floor ${Math.round((c.FLOOR_SHARE || 0) * 100)}% of the limit. Manual requests last at most ${c.MAX_INTENT_MIN} min. Priority lane ${esc(c.INTENT_LANE || "")}. Kernel rules ${p.kernel && p.kernel.rules ? `read ${clk(p.kernel.t)}` : esc((p.kernel && p.kernel.error) || "not read")}.${p.checking ? ` Checking now: ${esc(p.checking)}.` : ""}`;
}

// ---------------------------------------------------------------- diagnostics
function renderDiag() {
  const run = S.run, hl = S.health;
  const last = points[points.length - 1] || {};
  if (run) {
    const tp = run.topology, b = run.build;
    el("ctx").hidden = false;
    el("ctx").innerHTML = `<span>Run <b>${esc(run.run_id)}</b></span><span>rev <b>${esc(b.revision)}</b>${b.dirty ? " (local changes)" : ""}</span>
      <span>${esc(tp.site || "")}: WAN <b>${esc(tp.wan_dev)}</b> → LAN <b>${esc(tp.lan_dev)}</b> · marker ${esc(tp.marker)} · probe ${esc(tp.probe)}</span>
      <span>phase <b>${esc(run.phase.name)}</b> since ${clk(run.phase.t)}</span><span>last sample ${ago(run.last_sample_t)}</span>
      <span class="kind ${/replay/.test(tp.data_kind) ? "replayed" : /emulated/.test(tp.data_kind) ? "emulated" : "real"}">${esc(String(tp.data_kind).toUpperCase())}</span>`;
    el("ph-now").textContent = `now: ${run.phase.name}`;
    el("rc-cap").textContent = `Capacity, download: ${run.capacity.down}. Upload: ${run.capacity.up}. Configured line appears only when a line laptop / known step sets it.`;
    const lc = run.limit_changes;
    el("rc-kv").innerHTML = ["down", "up"].map(k => kv(`Limit changes, ${k === "down" ? "download" : "upload"}`, `${lc[k].per_min ?? "–"} <small>per min</small>`, `${lc[k].changes} in last ${lc[k].span_s} s · ${lc[k].line_steady ? "steady line (no known step)" : "includes a known step"}`)).join("")
      + (hl ? ["down", "up"].map(k => { const x = hl.kernel_limits[k]; return kv(`Kernel limit, ${k === "down" ? "download" : "upload"}`, `${mb(x.kernel_mbit)} <small>Mbit/s</small>`, x.match === true ? `matches controller ${mb(x.controller_mbit)}` : x.match === false ? `MISMATCH: controller ${mb(x.controller_mbit)}` : "not confirmed (no CAKE reading)"); }).join("") : "");
    el("rc-ad").innerHTML = run.adaptation.map(a => `<tr><td>${clk(a.t)}</td><td>${a.direction}</td><td class="num">${mb(a.line_mbit)}</td><td class="num">${mb(a.limit_before_mbit)}</td><td class="num">${a.adapt_s != null ? a.adapt_s + " s" : "–"}</td><td class="small">${esc(a.status)}</td></tr>`).join("")
      || `<tr><td colspan="6" class="muted">No known line step marked yet (mark one above, or set the lab line laptop).</td></tr>`;
    el("rc-method").textContent = `Adaptation method: ${(run.adaptation[0] || {}).method || "first sample after the step where the limit is at or below the new line and stays within 70–100% of it for 5 s (1 s resolution, estimated)"}.`;
    el("rc-ch").innerHTML = run.rate_changes.slice().reverse().slice(0, 30).map(c => Object.entries(c).filter(([k]) => k !== "t").map(([k, v]) => `<div>${clk(c.t)} <b>${k === "down" ? "download" : "upload"}</b> ${mb(v.from)} → ${mb(v.to)} Mbit/s · <span class="muted">${esc(v.trigger)}</span></div>`).join("")).join("") || `<div class="muted">No limit change in the last 10 minutes.</div>`;
    const f = run.fairness;
    el("fair-kv").innerHTML = [
      kv("Fairness score", last.fairness == null ? "–" : fmt(last.fairness, 2), `${tag("observed")} Jain index · ${last.bulk_devices ?? 0} device(s) contribute${(last.bulk_devices || 0) < 2 ? " (needs 2+)" : ""}`),
      kv("Slowest competing download", `${mb(last.slowest_bulk_mbit)} <small>Mbit/s</small>`, "now (detector-labelled downloads)"),
      kv("Slowest 1 s rate", `${mb(f.slowest_1s_mbit)} <small>Mbit/s</small>`, `last ${Math.round(f.span_s / 60)} min, ${f.seconds_competing} s with 2+ downloads`),
      kv("Time stalled", `${f.stalled_s} <small>s</small>`, "slowest download < 0.05 Mbit/s"),
    ].join("");
    const dm = run.demand.hosts || [];
    el("fair-floor").innerHTML = `Bulk floor: ${hl && hl.floor ? `guard active while priority is on: other traffic keeps ≥ ${Math.round(hl.floor.share * 100)}% of the limit when it has data waiting; bad seconds ${esc(JSON.stringify(hl.floor.bad_seconds))} (switches off at ${hl.floor.need_bad_s})` : "inactive (no priority on)"}. ` +
      (dm.length ? `Demand confirmed by the harness for ${esc(dm.join(", "))} at ${clk(run.demand.t)}.` : "Demand not confirmed by a harness: fairness and floor status are passive observations.");
    el("ex-kv").innerHTML = [kv("Run ID", esc(run.run_id), `started ${clk(run.started)}`), kv("Build", esc(b.revision), b.dirty ? "uncommitted changes" : b.dirty === false ? "clean checkout" : ""),
      kv("Topology", esc(`${tp.wan_dev} → ${tp.lan_dev}`), esc(`${tp.site} · plan ${tp.plan_mbit.down}/${tp.plan_mbit.up} Mbit/s · ${tp.lan_prefixes.join(", ")}`)),
      kv("Data kind", esc(tp.data_kind), "real = live line and devices"), kv("Test phase", esc(run.phase.name), `since ${clk(run.phase.t)} (${esc(run.phase.source)})`),
      kv("Last successful sample", ago(run.last_sample_t), clk(run.last_sample_t))].join("");
  }
  if (hl) {
    const fresh = (v, ok) => v == null ? "–" : `${fmt(v, 1)} <small>s ago</small>`;
    const det = hl.detector;
    el("hl-kv").innerHTML = [
      kv("Controller mode", esc(hl.mode), hl.pending ? `verifying: ${esc(hl.pending)}` : "no change being verified"),
      kv("Heartbeat", fresh(hl.heartbeat.age_s), hl.heartbeat.age_s == null ? "file missing" : hl.heartbeat.age_s < 1 ? "fresh (watchdog trips after 2 s)" : "STALE"),
      kv("Gateway probe", fresh(hl.probe.last_reply_age_s), `${esc(hl.probe.mode)} · last reply`),
      kv("Detector", det ? (det.error ? "error" : fresh(det.last_window_age_s)) : "off", det ? (det.error ? esc(det.error) : `${det.windows_done} windows · ${det.flows} flows · ${fmt(det.cpu_s, 1)} CPU s`) : "detect.enabled = false"),
      kv("Inventory", hl.inventory ? fresh(hl.inventory.age_s) : "off", hl.inventory ? `${hl.inventory.polls} polls${(hl.inventory.errors || []).length ? " · " + hl.inventory.errors.length + " source(s) missing" : ""}` : ""),
      kv("Controller CPU", `${fmt(hl.process.cpu_pct_one_core, 1)} <small>% of one core</small>`, `RSS ${fmt(hl.process.rss_mb, 1)} MB (whole controller incl. detector)`),
    ].join("");
    const wd = hl.watchdog;
    el("hl-wd").innerHTML = !wd.log_found ? "Watchdog log not found in this controller's log folder (watchdog not started by router/veriqos-router.sh?)."
      : wd.last ? `Last confirmed watchdog ${esc(wd.last.event === "recovered" ? "recovery" : "fallback")}: ${esc(wd.last.receipt)}` : `Watchdog running; no fallback recorded. ${esc(((wd.recent || []).slice(-1)[0] || {}).receipt || "")}`;
  }
  drawRC();
}
function drawRC() {
  if (el("diag").hidden) return;
  const P = points, m = liveMarks();
  for (const p of P) if (p.limit_change) m.push({t: p.t, color: "--limit", label: "", tick: true});
  chart(el("rc-down"), [
    {pts: P.map(p => [p.t, p.line_down_mbit ?? null]), color: "--warn", width: 1.2, dash: [6, 4], step: true},
    {pts: P.map(p => [p.t, p.capacity_mbit ? p.capacity_mbit.down : null]), color: "--good", width: 1.2, dash: [2, 3]},
    {pts: P.map(p => [p.t, p.limit_mbit ? p.limit_mbit.down : null]), color: "--limit", width: 1.2, step: true},
    {pts: P.map(p => [p.t, p.mbit ? p.mbit.down : null]), color: "--down", fill: true}], {ymin: 5, unit: "Mbit/s", gap: 3, events: m});
  chart(el("rc-up"), [
    {pts: P.map(p => [p.t, p.limit_mbit ? p.limit_mbit.up : null]), color: "--limit", width: 1.2, step: true},
    {pts: P.map(p => [p.t, p.mbit ? p.mbit.up : null]), color: "--up", fill: true}], {ymin: 2, unit: "Mbit/s", gap: 3, events: m});
}
async function loadSlow() {
  try { S.priority = await api("/priority"); S.settings = S.priority.settings; renderPriority(); } catch (e) {}
  try { S.run = await api("/run"); } catch (e) {}
  try { S.health = await api("/health"); } catch (e) {}
  try { S.receipts = (await api("/receipts")).receipts; } catch (e) {}
  renderDiag();
}

// ---------------------------------------------------------------- run controls and export
function runEvent(kind, body) { return post("/run/event", Object.assign({kind, who: "dashboard"}, body)).then(e => { toast(`Marked ${kind.replace("_", " ")} at ${clk(e.t)}`); loadSlow(); }).catch(e => toast(e.message)); }
function setupControls() {
  el("ph-go").onclick = () => runEvent("phase", {phase: el("ph").value});
  el("ld-go").onclick = () => runEvent("load_start", {});
  el("ld-stop").onclick = () => runEvent("load_stop", {});
  el("ls-go").onclick = () => { const v = Number(el("ls-v").value); if (!(v > 0)) return toast("Enter the known new line speed in Mbit/s"); runEvent("line_step", {line_mbit: v, direction: el("ls-d").value}); };
  el("dm-go").onclick = () => runEvent("demand", {hosts: el("dm").value.split(/[\s,]+/).filter(Boolean)});
  const ex = () => { const w = el("ex-w").value; el("ex-json").href = `/export?window=${w}&format=json`; el("ex-csv").href = `/export?window=${w}&format=csv`; };
  el("ex-w").onchange = ex; ex();
  for (const b of el("qp-dir").querySelectorAll("button")) b.onclick = () => { S.qpDir = b.dataset.d; for (const o of el("qp-dir").querySelectorAll("button")) o.setAttribute("aria-pressed", o === b); renderQP(); };
  for (const b of el("qp-win").querySelectorAll("button")) b.onclick = () => { S.qpWin = b.dataset.w; for (const o of el("qp-win").querySelectorAll("button")) o.setAttribute("aria-pressed", o === b); loadQHistory().then(drawQP); drawQP(); };
}

// ---------------------------------------------------------------- comparison (baseline vs VeriQoS, from A/B test runs)
const ARM = {off: ["Off", "--ink2"], cake: ["Plain CAKE", "--warn"], rules: ["VeriQoS+rules", "--down"], ml: ["VeriQoS+ML", "--good"], auto: ["VeriQoS", "--down"], prio: ["VeriQoS+prio", "--up"]};
// Fallback names; a run's own setup.json names (arm_names) win. "auto" = VeriQoS with no priority, "ml" = VeriQoS + automatic protection by the ML classifier.
const ARM_LONG = {off: "VeriQoS off (normal router queue)", cake: "Plain CAKE, fixed limit (no VeriQoS)", rules: "VeriQoS + automatic protection (rules)",
  ml: "VeriQoS + automatic protection (ML)", auto: "VeriQoS, no priority", prio: "VeriQoS + 'prioritise my call'"};
// [column, title, unit, lower is better?, what it is, 1 = in the main grid (2 = main only when the run has no game players; the rest fold under "More metrics")]
// "players.x" = column x of every player (p1.x, p2.x, ...): one dot per player per round.
const CMP = [
  ["players.webrtc_slow_rtt_ms", "Game lag while the line is slow", "ms", true, "each player's own WebRTC stats, in the slow minute", 1],
  ["players.webrtc_video_freeze_s", "Game picture frozen", "s", true, "each player's WebRTC stats, per phase", 1],
  ["players.webrtc_video_kbps", "Game picture bitrate", "kbit/s", false, "each player's WebRTC stats: higher = sharper picture", 1],
  ["players.webrtc_rtt_p95_ms", "Game lag, worst moments", "ms", true, "each player's WebRTC stats, whole phase", 1],
  ["players.dl_med_mbit", "Each player's background download", "Mbit/s", false, "median: the download keeps making progress", 1],
  ["call.webrtc_rtt_ms", "Call round trip", "ms", true, "the call's own WebRTC stats", 1],
  ["call.webrtc_audio_jitter_ms", "Call audio jitter", "ms", true, "WebRTC", 1],
  ["call.webrtc_video_loss_pct", "Call video packet loss", "%", true, "WebRTC", 1],
  ["call.webrtc_video_freeze_s", "Call video frozen", "s", true, "WebRTC, per phase"],
  ["call.http_p95_ms", "Call device to internet, p95", "ms", true, "small HTTPS requests from the call device"],
  ["call.hop_p95_ms", "Call device to gateway, p95", "ms", true, "through the download queue and Wi-Fi"],
  ["game.hop_p95_ms", "Game device to gateway, p95", "ms", true, "through the download queue and Wi-Fi", 1],
  ["gw.lane_down_delay_ms", "Priority lane queue delay", "ms", true, "inside the router's CAKE queue only, download", 2],
  ["gw.other_down_delay_ms", "Other traffic queue delay", "ms", true, "inside the router's CAKE queue only, download", 2],
  ["bulk.gw_down_med_mbit", "Download device throughput", "Mbit/s", false, "median: bulk traffic keeps making progress", 1],
  ["bulk.gw_down_p10_mbit", "Download device, slowest 10% of seconds", "Mbit/s", false, "starvation check", 1],
  ["stream.gw_down_med_mbit", "Video streaming throughput", "Mbit/s", false, "median"],
  ["gw.total_down_med_mbit", "Total download through the gateway", "Mbit/s", false, "median", 1],
];
// values of one column in one row: a plain column gives one value, a "players." column one per player
const cmpVals = (d, r, k) => (k.startsWith("players.") ? (d.players || []).map(p => r[`${p}.${k.slice(8)}`]) : [r[k]]).filter(v => v != null);
const armShort = a => ARM[a] ? ARM[a][0] : a, armLong = (d, a) => (d.arm_names && d.arm_names[a]) || ARM_LONG[a] || a;
const median = a => { const b = a.slice().sort((x, y) => x - y), n = b.length; return n ? (n % 2 ? b[(n - 1) / 2] : (b[n / 2 - 1] + b[n / 2]) / 2) : null; };
function dotChart(canvas, groups, unit) {
  const dpr = window.devicePixelRatio || 1, w = canvas.clientWidth, h = canvas.clientHeight;
  if (!w) return;
  canvas.width = Math.round(w * dpr); canvas.height = Math.round(h * dpr);
  const g = canvas.getContext("2d"); g.setTransform(dpr, 0, 0, dpr, 0, 0); g.clearRect(0, 0, w, h);
  const L = 40, R = 8, T = 18, B = 22;
  let ymax = 0; for (const gr of groups) for (const v of gr.vals) ymax = Math.max(ymax, v);
  ymax = ymax > 0 ? ymax : 1;
  const step = niceMax(ymax * 1.15 / 4); ymax = Math.ceil(ymax * 1.15 / step) * step;
  const Y = v => T + (1 - v / ymax) * (h - T - B), cw = (w - L - R) / groups.length;
  g.font = "12px " + chartFont(); g.strokeStyle = css("--line"); g.fillStyle = css("--ink2"); g.lineWidth = 1;
  for (let v = 0; v <= ymax + 1e-9; v += step) {
    const y = Math.round(Y(v)) + .5; g.beginPath(); g.moveTo(L, y); g.lineTo(w - R, y); g.stroke();
    g.textAlign = "right"; g.textBaseline = "middle"; g.fillText(String(+v.toFixed(2)), L - 6, y);
  }
  g.textAlign = "left"; g.textBaseline = "alphabetic"; g.fillText(unit, 2, 11);
  groups.forEach((gr, i) => {
    const cx = L + cw * (i + .5), col = css(gr.color), m = median(gr.vals);
    g.fillStyle = css("--ink2"); g.textAlign = "center";
    let lab = `${gr.label} · ${gr.vals.length}`;                 // narrow column: drop the count, then shrink the font
    if (g.measureText(lab).width > cw - 6) lab = gr.label;
    if (g.measureText(lab).width > cw - 6) g.font = "10.5px " + chartFont();
    g.fillText(lab, cx, h - 6); g.font = "12px " + chartFont();
    if (m == null) { g.fillText("no data", cx, Y(ymax / 2)); return; }
    const bw = Math.min(44, cw * .5);
    g.globalAlpha = .22; g.fillStyle = col; g.fillRect(cx - bw / 2, Y(m), bw, Y(0) - Y(m)); g.globalAlpha = 1;
    g.fillRect(cx - bw / 2, Math.round(Y(m)) - 1, bw, 2.5);
    gr.vals.forEach((v, j) => { g.beginPath(); g.arc(cx + (gr.vals.length > 1 ? (j / (gr.vals.length - 1) - .5) * bw * .7 : 0), Y(v), 3, 0, 7); g.fill(); });
    g.fillStyle = css("--ink"); g.font = "600 12.5px " + chartFont();
    g.fillText(Math.abs(m) < 1 ? String(+m.toFixed(2)) : Math.abs(m) < 10 ? m.toFixed(1) : m.toFixed(0), cx, Math.max(11, Y(m) - 6)); g.font = "12px " + chartFont();
  });
}
const C = {runs: [], name: null, data: null, err: null, loaded: 0};
async function loadCompareRuns() {
  try {
    const st = await api("/abtest-state");
    C.runs = (st.runs || []).filter(r => r.report);
    const live = st.run && !["done", "stopped", "failed"].includes(st.run.state) ? st.run.name : null;
    const sel = el("cmp-run");
    if (!focused("#cmp-run")) {
      sel.innerHTML = C.runs.map(r => `<option value="${esc(r.name)}">${esc(r.name)}${r.name === live ? " (running)" : ""}</option>`).join("") || `<option value="">no finished A/B test yet</option>`;
      if (C.name && C.runs.some(r => r.name === C.name)) sel.value = C.name; else C.name = sel.value || null;
    }
    if (C.name && (!C.data || C.data.name !== C.name)) await loadCompare();
    else if (!C.name) renderCompare();
  } catch (e) { el("cmp-head").innerHTML = `<p class="note bad">A/B test results unavailable: ${esc(e.message)}</p>`; }
}
async function loadCompare() {
  const n = C.name; if (!n) return;
  el("cmp-rep").href = `/abtest/report?run=${encodeURIComponent(n)}`; el("cmp-zip").href = `/abtest/zip?run=${encodeURIComponent(n)}`;
  try { const d = await api(`/abtest/compare?run=${encodeURIComponent(n)}`); if (C.name === n) { C.data = d; C.err = null; } }
  catch (e) { if (C.name === n) { C.data = null; C.err = e.message; } }
  renderCompare();
}
function renderCompare() {
  const head = el("cmp-head"), grid = el("cmp-grid");
  if (!C.name) { head.innerHTML = `<p class="note">No finished A/B test on this gateway yet. Run one from the <a href="/test">A/B test</a> page; its graphs appear here when it ends.</p>`; grid.innerHTML = ""; return; }
  if (C.err) { head.innerHTML = `<p class="note bad">${esc(C.err)}</p>`; grid.innerHTML = ""; return; }
  const d = C.data; if (!d) return;
  const s = d.setup || {}, isP = !!(d.players && d.players.length);
  const rounds = new Set(d.rows.map(r => r.round)).size;
  head.innerHTML = (d.notes ? `<p class="note bad"><b>Setup problems noted for this run, so don't quote it:</b> ${esc(d.notes.split("\n").slice(0, 3).join(" "))}</p>` : "")
    + `<p class="note">${esc([s.network && `network ${s.network}`, s.line, s.fixed && (d.arms.includes("cake") ? `plain CAKE fixed at ${String(s.fixed).replace(",", "/")} Mbit/s` : `VeriQoS limit fixed at ${s.fixed} Mbit/s`), `${rounds} round(s)`, s.phase_s && `${s.phase_s} s phases (first ${s.settle_s} s not scored)`].filter(Boolean).join(" · "))}`
    + (d.report.length ? `<br>${d.report.map(esc).join("<br>")}` : "") + `</p>`
    + (isP ? `<p class="note">Cloud game run: the game charts come from each player's own WebRTC stats (one dot per player per round). The queue-delay charts under "More metrics" only measure the router's internal CAKE queue, not the lag the game feels: when the line drops, the lag builds up in the line's own buffer, outside that queue.</p>` : "")
    + `<div class="legend">${d.arms.map(a => `<span><i style="background:var(${ARM[a] ? ARM[a][1] : "--ink2"});height:8px"></i><b>${esc(armShort(a))}</b>: ${esc(armLong(d, a))}</span>`).join("")}</div>`;
  const shown = CMP.map((m, i) => [m, i]).filter(([[k]]) => d.rows.some(r => cmpVals(d, r, k).length));
  const cell = ([[k, t, u, low, what], i]) => `<div><h3>${esc(t)} <span class="muted">${low ? "lower is better" : "higher is better"}</span></h3>
    <canvas id="cmp-c${i}" class="cmp" aria-label="${esc(t)} by arm"></canvas><div class="muted">${esc(what)}</div></div>`;
  const isMain = m => m[5] === 1 || (m[5] === 2 && !isP);
  const main = shown.filter(([m]) => isMain(m)), more = shown.filter(([m]) => !isMain(m));
  grid.innerHTML = main.map(cell).join("") || `<p class="muted">This run has no per-phase numbers to compare.</p>`;
  el("cmp-more").innerHTML = more.map(cell).join("");
  el("cmp-more-box").hidden = !more.length; el("cmp-more-sum").textContent = `More metrics (${more.length})`;
  drawCompare();
}
function drawCompare() {
  const d = C.data; if (!d || !el("cmp-grid")) return;
  CMP.forEach(([k, t, u], i) => {
    const c = el(`cmp-c${i}`); if (!c) return;
    dotChart(c, d.arms.map(a => ({label: armShort(a), color: ARM[a] ? ARM[a][1] : "--ink2",
      vals: d.rows.filter(r => r.arm === a).flatMap(r => cmpVals(d, r, k))})), u);
  });
}

// ---------------------------------------------------------------- start
async function start() {
  let inf;
  try { inf = await api("/info"); } catch (e) { window.V2 = false; return; }
  if (inf.mode === "monitor" || !inf.dashboard) { window.V2 = false; return; }   // monitor-only mode / older controller
  for (const x of ["dev-card", "diag", "qp", "tab-devices", "tab-queues", "tab-compare", "tab-diag"]) el(x).hidden = false;
  if (window.showTab) showTab(location.hash.slice(1) || "overview", false);   // a link to #queues etc. works now
  setupControls();
  el("cmp-more-box").addEventListener("toggle", drawCompare);
  el("cmp-run").onchange = () => { C.name = el("cmp-run").value || null; C.data = null; loadCompare(); };
  const wait = () => new Promise(r => { const t = setInterval(() => { if (info && info.name !== undefined) { clearInterval(t); r(); } }, 100); });
  await wait();
  loadDevices(); loadQueue(); loadSlow();
  setInterval(() => { loadDevices(); if (S.sel) loadDetail(false); if (S.qDev) loadQueueDev(); }, 2000);
  setInterval(loadQueue, 2000);
  setInterval(loadSlow, 3000);
  setInterval(() => { if (S.qpWin !== "10m") loadQHistory(); }, 30000);
  setInterval(drawRC, 1000);
  loadCompareRuns(); setInterval(loadCompareRuns, 30000);
  window.addEventListener("resize", () => { drawDetail(); drawQP(); drawRC(); drawCompare(); if (S.qDev) renderQueue(); });
}
start();
})();
