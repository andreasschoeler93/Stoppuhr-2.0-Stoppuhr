/* Stoppuhr – UI Logic */

function byId(id) { return document.getElementById(id); }

function pageIsVisible() { return document.visibilityState !== "hidden"; }

function formatTime(ms) {
  if (!ms) return "–";
  try { return new Date(ms).toLocaleTimeString(); } catch { return "–"; }
}

function escapeHtml(str) {
  return String(str ?? "").replace(/[&<>"']/g, (m) => ({
    "&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#039;"
  }[m]));
}

function displayPersonName(value) {
  const name = String(value ?? "").trim();
  if (name.includes(",")) {
    const [surname, ...givenNames] = name.split(",");
    return `${givenNames.join(",").trim()} ${surname.trim()}`.trim();
  }
  const parts = name.split(/\s+/);
  return parts.length > 1 ? `${parts.slice(1).join(" ")} ${parts[0]}` : name;
}

// -----------------------------
// Global State (UI)
// -----------------------------
let startcards = { rows: [], max_lane: 0, runs: [], source_url: null, last_fetch_ts: null, error: null };
let currentRun = null;

let buttons = []; // from backend
let laneAssignments = {}; // lane -> {active, pending}
let maxLane = 0;
let tasterSoundsRevision = 0;
const sdBackupRefreshPending = new Set();
const sdBackupData = {};

// -----------------------------
// Vitaldaten-Diagramme (Canvas, ohne Bibliothek)
// -----------------------------
const VITAL_CHARTS = [
  { idx: 1, title: "Akku", unit: "%", color: "#198754", min: 0, max: 100, limits: [["taster", "battery"]] },
  { idx: 2, title: "Akkuspannung", unit: "V", color: "#0d6efd", decimals: 2, min: 3, max: 4.2, expandRange: true, limits: [["taster", "vbat"]] },
  { idx: 3, title: "Temperatur", unit: "°C", color: "#dc3545", decimals: 1, min: 15, max: 40, expandRange: true, limits: [["taster", "temp"]] },
  { idx: 4, title: "Luftfeuchte", unit: "%", color: "#0dcaf0", decimals: 0, min: 0, max: 100, limits: [["taster", "humidity"]] },
  { idx: 5, title: "WLAN-Stärke", unit: "dBm", color: "#6f42c1", decimals: 0, min: -100, max: -30, expandRange: true, limits: [["taster", "rssi"]] },
];
// Pi-Diagramme: idx zeigt auf die Spalte im Pi-Messpunkt [ts, CPU-Temperatur, CPU-Last, Speicher]
const PI_CHARTS = [
  { id: "pi1", idx: 1, idx2: 2, title: "Pi CPU-Temperatur (durchgezogen) und CPU-Last (gestrichelt)", unit: "°C / %", pi: true, min: 0, max: 100,
    limits: [["pi", "cpu_temp"], ["pi", "cpu_percent"]] },
];
const CHARGER_CURRENT_CHART = {
  id: "charger-current", idx: 1, title: "Ladekoffer – Gesamtstrom", unit: "A",
  decimals: 2, min: 0, max: 10, expandRange: true,
};
const PI_COLORS = { "Koffer-Pi": "#0d6efd", "Bad-Pi": "#fd7e14", "Pi": "#0d6efd" };
let vitalsData = null;
let chargerSeries = [];
let chargerCurrentSeries = [];
// Per Klick auf die Legende ausgeblendete Kurven (nach Name), bleibt im Browser gespeichert
const hiddenSeries = new Set(JSON.parse(localStorage.getItem("vitalsHidden") || "[]"));
function toggleSeries(label) {
  if (!hiddenSeries.delete(label)) hiddenSeries.add(label);
  localStorage.setItem("vitalsHidden", JSON.stringify([...hiddenSeries]));
  drawVitals();
  drawLongtermVitals();
}
const TASTER_COLORS = ["#0d6efd", "#dc3545", "#198754", "#fd7e14", "#6f42c1", "#0dcaf0", "#d63384", "#795548", "#6c757d", "#20c997"];

let vitalsEnd = null;      // Ende des Zeitfensters in ms; null = jetzt (live)
let vitalsArchive = null;  // geladener Wettkampf, solange das Archiv als Datenquelle dient
const VITALS_MAX_H = 48;
let vitalsRefreshPromise = null;

function vitalsWindowMs() { return Number(byId("vitalsHours").value) * 3600 * 1000; }

// Verschiebegrenzen des Zeitfensterendes: [fruehestes Ende, spaetestes Ende]
function vitalsEndBounds() {
  const win = vitalsWindowMs();
  if (vitalsArchive) {
    const first = vitalsArchive.first_ts;
    return [Math.min(vitalsArchive.ended_ts, first + win), vitalsArchive.ended_ts];
  }
  const now = Date.now();
  return [now - VITALS_MAX_H * 3600 * 1000 + win, now];
}

function panVitals(direction) {
  const [lo, hi] = vitalsEndBounds();
  const cur = vitalsEnd ?? hi;
  let next = cur + direction * vitalsWindowMs() / 2;
  next = Math.max(lo, Math.min(hi, next));
  vitalsEnd = (!vitalsArchive && next >= hi - 1000) ? null : next;
  if (vitalsArchive && next >= hi) vitalsEnd = null;
  refreshVitals().catch(() => {});
}

function vitalsRangeText(t1, win) {
  const f = t => new Date(t).toLocaleString([], { day: "2-digit", month: "2-digit", hour: "2-digit", minute: "2-digit" });
  return `${f(t1 - win)} – ${f(t1)}`;
}

function buildArchiveVitals(a) {
  const list = (a.tasters || []).slice().sort((x, y) => String(x.letter || "~").localeCompare(String(y.letter || "~")));
  const series = list.map((t, i) => ({
    label: `Taster ${t.letter || "?"}`, color: TASTER_COLORS[i % TASTER_COLORS.length], points: (a.vitals || {})[t.mac] || [],
  }));
  const piSeries = Object.entries(a.pi || {}).map(([n, pts]) => ({ label: n, color: PI_COLORS[n] || "#0d6efd", points: pts }));
  chargerSeries = a.charger?.length
    ? [{ label: "Ladekoffer", color: "#20a4a8", points: a.charger.map(([ts, temp, humidity]) => [ts, null, null, temp, humidity, null]) }]
    : [];
  chargerCurrentSeries = (a.charger || []).some(p => p[3] !== null && p[3] !== undefined)
    ? [{ label: "Ladekoffer Strom", color: "#20a4a8", points: a.charger.map(p => [p[0], p[3] ?? null]) }] : [];
  const stamps = series.concat(piSeries, chargerSeries).flatMap(s => s.points.map(p => p[0]));
  const first = stamps.length ? Math.min(...stamps) : (a.since_ts || a.ended_ts);
  vitalsArchive = { id: a.id, name: a.name, ended_ts: a.ended_ts, first_ts: first, series, piSeries, starts: a.starts || [] };
  vitalsEnd = null;
}

function refreshVitals() {
  if (!vitalsRefreshPromise) {
    vitalsRefreshPromise = loadVitals().finally(() => {
      vitalsRefreshPromise = null;
    });
  }
  return vitalsRefreshPromise;
}

async function loadVitals() {
  const hours = Number(byId("vitalsHours").value);
  const win = hours * 3600 * 1000;
  byId("vitalsLive").classList.toggle("d-none", !vitalsArchive);
  byId("vitalsArchiveBadge").textContent = vitalsArchive ? `Archiv: ${vitalsArchive.name}` : "";
  if (vitalsArchive) {
    const t1 = vitalsEnd ?? vitalsArchive.ended_ts;
    vitalsData = { hours, t1, series: vitalsArchive.series, starts: vitalsArchive.starts, tasters: [], piNodes: [], piSeries: vitalsArchive.piSeries, archive: true };
    byId("vitalsRange").textContent = vitalsRangeText(t1, win);
    drawVitals();
    return;
  }
  const [tasterData, knownData] = await Promise.all([
    apiGet("/api/taster"),
    apiGet("/api/vitals/known?hours=" + VITALS_MAX_H)
      .catch(() => ({ tasters: [] })),
  ]);
  const list = (tasterData.tasters || [])
    .slice().sort((a, b) => String(a.letter || "~").localeCompare(String(b.letter || "~")));
  // Auch Taster zeigen, die nach Wettkampfende nicht mehr angemeldet sind, deren Verlauf aber noch da ist
  const known = knownData.tasters || [];
  const plotted = list.map(t => ({ mac: t.mac, letter: t.letter, old: false }))
    .concat(known.filter(k => !list.some(t => t.mac === k.mac)).map(k => ({ mac: k.mac, letter: k.letter, old: true })))
    .sort((a, b) => String(a.letter || "~").localeCompare(String(b.letter || "~")));
  const now = Date.now();
  const t1 = vitalsEnd ?? now;
  // Der Server liefert ab "jetzt minus Stunden"; bei verschobenem Fenster entsprechend weiter zurueck
  const fetchH = Math.min(VITALS_MAX_H, (now - (t1 - win)) / 3600000);
  let starts = [];
  const chargerRefresh = refreshCharger().catch(() => {});
  const [series, pi] = await Promise.all([
    Promise.all(plotted.map(async (t, i) => {
      const d = await apiGet(`/api/vitals/history?mac=${encodeURIComponent(t.mac)}&hours=${fetchH}`).catch(() => ({ points: [] }));
      if (d.starts && d.starts.length) starts = d.starts;
      return { label: `Taster ${t.letter || "?"}${t.old ? " (früher)" : ""}`, color: TASTER_COLORS[i % TASTER_COLORS.length], points: d.points || [] };
    })),
    apiGet(`/api/vitals/pi?hours=${fetchH}`).catch(() => ({ nodes: [] })),
  ]);
  if (!starts.length && pi.starts) starts = pi.starts;
  const piNodes = pi.nodes || [];
  await chargerRefresh;
  const piSeries = piNodes.map(n => ({ label: n.name, color: PI_COLORS[n.name] || "#0d6efd", points: n.points || [] }));
  chargerSeries = pi.charger?.length
    ? [{ label: "Ladekoffer", color: "#20a4a8", points: pi.charger.map(([ts, temp, humidity]) => [ts, null, null, temp, humidity, null]) }]
    : [];
  chargerCurrentSeries = (pi.charger || []).some(p => p[3] !== null && p[3] !== undefined)
    ? [{ label: "Ladekoffer Strom", color: "#20a4a8", points: pi.charger.map(p => [p[0], p[3] ?? null]) }] : [];
  vitalsData = { hours, t1: vitalsEnd, series, starts: starts || [], tasters: list, piNodes, piSeries };
  byId("vitalsRange").textContent = vitalsEnd ? vitalsRangeText(t1, win) : "";
  drawVitals();
}

let longtermData = null;
let longtermRequest = 0;
let longtermMacs = [];
let longtermRequestedMacs = null;

function updateLongtermDownload() {
  const mac = byId("longtermMac").value;
  byId("longtermDownload").href = mac
    ? `/api/vitals/longterm/${encodeURIComponent(mac)}`
    : "";
}

function localDateValue(date) {
  const pad = n => String(n).padStart(2, "0");
  return `${date.getFullYear()}-${pad(date.getMonth() + 1)}-${pad(date.getDate())}`;
}

async function refreshLongtermVitals() {
  const box = byId("longtermVitals");
  const select = byId("longtermMac");
  try {
    const data = await apiGet("/api/vitals/longterm");
    const previous = select.value;
    const options = data.macs.map(mac => `<option value="${escapeHtml(mac)}">${escapeHtml(mac)}</option>`).join("");
    if (select.innerHTML !== options) select.innerHTML = options;
    if (data.macs.includes(previous)) select.value = previous;
    longtermMacs = data.macs;
    updateLongtermDownload();
    select.disabled = !data.macs.length;
    byId("longtermShow").disabled = !data.macs.length;
    byId("longtermDownload").classList.toggle("d-none", !data.macs.length);
    if (!data.macs.length) {
      longtermRequest++;
      longtermData = null;
      longtermRequestedMacs = null;
      byId("longtermCharts").innerHTML = "";
      byId("longtermInfo").innerHTML = "";
      box.textContent = "Noch keine Langzeitdaten vorhanden.";
    } else if (longtermRequestedMacs !== JSON.stringify(data.macs)) {
      await showLongtermVitals();
    }
  } catch (error) {
    box.textContent = "Langzeitlogs konnten nicht geladen werden: " + error.message;
    box.className = "text-danger small";
    return;
  }
}

async function showLongtermVitals() {
  const macs = longtermMacs.length ? longtermMacs : [byId("longtermMac").value].filter(Boolean);
  const box = byId("longtermVitals");
  const revision = ++longtermRequest;
  longtermRequestedMacs = JSON.stringify(macs);
  longtermData = null;
  byId("longtermCharts").innerHTML = "";
  byId("longtermInfo").innerHTML = "";
  updateLongtermDownload();
  const from = byId("longtermFrom").value, to = byId("longtermTo").value;
  const start = new Date(`${from}T00:00:00`), end = new Date(`${to}T00:00:00`);
  end.setDate(end.getDate() + 1);
  const t0 = start.getTime(), t1 = end.getTime();
  const days = (Date.parse(to + "T00:00:00Z") - Date.parse(from + "T00:00:00Z")) / 86400000 + 1;
  if (!from || !to || !Number.isFinite(days) || days < 1 || days > 31 || !Number.isFinite(t0) || !Number.isFinite(t1)) {
    box.className = "text-danger small";
    box.textContent = "Bitte einen Zeitraum von höchstens 31 Kalendertagen wählen.";
    return;
  }
  box.className = "text-muted small";
  box.textContent = "Langzeitdaten werden geladen …";
  try {
    const series = await Promise.all(macs.map(async (mac, i) => {
      const data = await apiGet(`/api/vitals/longterm/${encodeURIComponent(mac)}/points?from=${t0}&to=${t1}`);
      return {
        label: mac,
        color: TASTER_COLORS[i % TASTER_COLORS.length],
        points: data.points.map(p => [p.ts, ...data.fields.map(f => p[f] ?? null)]),
      };
    }));
    if (revision !== longtermRequest) return;
    longtermData = { macs, t0, t1, series };
    box.className = "text-muted small";
    const pointCount = series.reduce((count, item) => count + item.points.length, 0);
    box.textContent = pointCount
      ? `${macs.length} Taster, ${pointCount} Minutenwerte. Zeiten in lokaler Zeitzone.`
      : "Für diesen Zeitraum sind keine Langzeitdaten vorhanden.";
    drawLongtermVitals();
  } catch (error) {
    if (revision !== longtermRequest) return;
    box.className = "text-danger small";
    box.textContent = "Langzeitdaten konnten nicht geladen werden: " + error.message;
  }
}

function drawLongtermVitals() {
  if (!longtermData) return;
  const box = byId("longtermCharts");
  const legend = byId("longtermInfo");
  const series = longtermData.series;
  if (!series.some(s => s.points.length)) {
    box.innerHTML = "";
    legend.innerHTML = "";
    return;
  }
  legend.innerHTML = series.map(s => `<span class="me-3 vitals-legend" role="button"
    data-series="${escapeHtml(s.label)}" title="Klicken zum Ein-/Ausblenden"
    style="cursor:pointer;user-select:none;${hiddenSeries.has(s.label) ? "opacity:.4;text-decoration:line-through;" : ""}">
    <span style="display:inline-block;width:12px;height:12px;border-radius:2px;background:${s.color};vertical-align:-1px"></span>
    ${escapeHtml(s.label)}</span>`).join("");
  if (!legend.dataset.bound) {
    legend.dataset.bound = "1";
    legend.addEventListener("click", e => {
      const el = e.target.closest("[data-series]");
      if (el) toggleSeries(el.dataset.series);
    });
  }
  box.innerHTML = VITAL_CHARTS.map(c => `<div class="col-lg-6"><div class="card"><div class="card-body p-2">
    <strong class="small">${c.title} (${c.unit})</strong>
    <canvas id="longterm-vc-${c.idx}" style="width:100%;height:180px"></canvas></div></div></div>`).join("");
  VITAL_CHARTS.forEach(c => drawVitalChart(c, series, {
    canvasId: "longterm-vc-" + c.idx, t0: longtermData.t0, t1: longtermData.t1, longterm: true,
  }));
}

// Grenzwerte: low = Wert darunter, high = Wert darüber. [gelb ab, rot ab]
// Standardwerte; die gespeicherten Werte kommen vom Server (GET /api/limits, Einstellungen → Grenzwerte)
const LIMITS = {
  taster: {
    battery: { low: [30, 15] }, vbat: { low: [3.5, 3.3] }, temp: { high: [45, 55] },
    humidity: { high: [80, 90] }, rssi: { low: [-75, -85] },
  },
  pi: {
    cpu_temp: { high: [70, 80] }, cpu_percent: { high: [85, 95] },
    mem_percent: { high: [85, 95] }, disk_percent: { high: [85, 95] },
  },
  charger: { temp: { high: [45, 60] }, humidity: { high: [80, 90] }, rssi: { low: [-75, -85] } },
  finish: { diff: { high: [0.5, 1] } },
};

// Beschriftung der Einstellungen: [Gruppe, Schlüssel, Name, Einheit, Schrittweite]
const LIMIT_DEFS = [
  ["taster", "battery", "Taster: Akku", "%", 1],
  ["taster", "vbat", "Taster: Akkuspannung", "V", 0.01],
  ["taster", "temp", "Taster: Temperatur", "°C", 1],
  ["taster", "humidity", "Taster: Luftfeuchte", "%", 1],
  ["taster", "rssi", "Taster: WLAN-Signal", "dBm", 1],
  ["pi", "cpu_temp", "Pi: CPU-Temperatur", "°C", 1],
  ["pi", "cpu_percent", "Pi: CPU-Last", "%", 1],
  ["pi", "mem_percent", "Pi: Speicher", "%", 1],
  ["pi", "disk_percent", "Pi: SD-Karte", "%", 1],
  ["charger", "temp", "Ladekoffer: Temperatur", "°C", 1],
  ["charger", "humidity", "Ladekoffer: Luftfeuchte", "%", 1],
  ["charger", "rssi", "Ladekoffer: WLAN-Signal", "dBm", 1],
  ["finish", "diff", "Zieleinlauf: Abweichung zur Bahnzeit (±)", "s", 0.1],
];

function applyLimits(serverLimits) {
  Object.entries(serverLimits || {}).forEach(([group, rules]) => {
    Object.entries(rules).forEach(([key, rule]) => {
      if (LIMITS[group] && LIMITS[group][key] && Array.isArray(rule.values)) {
        LIMITS[group][key] = { [rule.dir]: rule.values.map(Number) };
      }
    });
  });
}

function renderLimitsForm() {
  byId("limitsBody").innerHTML = LIMIT_DEFS.map(([group, key, label, unit, step]) => {
    const rule = LIMITS[group][key], low = !!rule.low, values = rule.low || rule.high;
    const input = (i, color) => `<input type="number" step="${step}" class="form-control form-control-sm limit-input"
      data-group="${group}" data-key="${key}" data-idx="${i}" value="${values[i]}" style="border-color:${color}">`;
    return `<tr><td>${label}</td><td class="small text-muted">${low ? "Wert darunter ist schlecht" : "Wert darüber ist schlecht"}</td>
      <td>${input(0, "#ffc107")}</td><td>${input(1, "#dc3545")}</td><td>${unit}</td></tr>`;
  }).join("");
}

async function loadLimits() {
  const data = await apiGet("/api/limits");
  applyLimits(data.limits);
  renderLimitsForm();
}

async function saveLimits(reset) {
  const err = byId("limitsError");
  err.classList.add("d-none");
  const limits = {};
  document.querySelectorAll(".limit-input").forEach(inp => {
    const { group, key, idx } = inp.dataset;
    limits[group] = limits[group] || {};
    limits[group][key] = limits[group][key] || { values: [null, null] };
    limits[group][key].values[Number(idx)] = inp.value;
  });
  try {
    const res = await apiPost("/api/limits", reset ? { reset: true } : { limits });
    applyLimits(res.limits);
    renderLimitsForm();
    const msg = byId("limitsSavedMsg");
    msg.classList.remove("d-none");
    setTimeout(() => msg.classList.add("d-none"), 1500);
    refreshAllAlerts();
    loadButtons().catch(() => {});
    if (vitalsData && byId("vitals").classList.contains("active")) drawVitals();
  } catch (e) {
    err.textContent = e.message;
    err.classList.remove("d-none");
  }
}

// Liefert "danger" (rot), "warning" (gelb) oder null
function limitLevel(value, rule) {
  if (value === null || value === undefined || !rule || Number.isNaN(Number(value))) return null;
  const v = Number(value);
  if (rule.low) return v <= rule.low[1] ? "danger" : v <= rule.low[0] ? "warning" : null;
  if (rule.high) return v >= rule.high[1] ? "danger" : v >= rule.high[0] ? "warning" : null;
  return null;
}

function levelHtml(text, level) {
  return level ? `<span class="val-${level}">${text}</span>` : text;
}

// Banner oben für Taster, Pis und Ladekoffer-Messwerte (Ladeplatine-Fehler kommen aus refreshCharger)
function sensorAlerts(tasters, piNodes) {
  const alerts = [];
  const push = (level, text) => { if (level) alerts.push({ level, text }); };
  const word = level => level === "danger" ? "kritisch" : "auffällig";
  const check = (who, value, rule, label, dec, unit) => {
    const level = limitLevel(value, rule);
    push(level, `${who}: ${label} ${word(level)} (${Number(value).toFixed(dec)} ${unit}).`);
  };
  tasters.forEach(t => {
    const who = `Taster ${t.letter || "?"}`, lim = LIMITS.taster;
    if (!t.online) {
      // Nur Taster mit Rolle (Starter oder Bahn) sind im Betrieb gebraucht; freie Taster dürfen im Koffer liegen
      if (t.roleText) push("danger", `${who} (${t.roleText}) ist offline.`);
      return;
    }
    check(who, t.battery_raw ?? t.battery, lim.battery, "Akku", 0, "%");
    check(who, t.vbat, lim.vbat, "Akkuspannung", 2, "V");
    check(who, t.temp, lim.temp, "Temperatur", 1, "°C");
    check(who, t.humidity, lim.humidity, "Luftfeuchte", 0, "%");
    check(who, t.rssi, lim.rssi, "WLAN-Signal", 0, "dBm");
  });
  piNodes.forEach(n => {
    const who = n.name || "Pi", lim = LIMITS.pi;
    if (!n.reachable) { push("danger", `${who}: nicht erreichbar.`); return; }
    check(who, n.cpu_temp, lim.cpu_temp, "CPU-Temperatur", 1, "°C");
    check(who, n.cpu_percent, lim.cpu_percent, "CPU-Last", 0, "%");
    check(who, n.mem_percent, lim.mem_percent, "Speicher", 0, "%");
    check(who, n.disk_percent, lim.disk_percent, "SD-Karte", 0, "%");
  });
  const c = chargerData && chargerData.known && chargerData.online ? chargerData.status : null;
  if (c) {
    check("Ladekoffer", c.temp, LIMITS.charger.temp, "Temperatur", 1, "°C");
    check("Ladekoffer", c.humidity, LIMITS.charger.humidity, "Luftfeuchte", 0, "%");
    check("Ladekoffer", c.rssi, LIMITS.charger.rssi, "WLAN-Signal", 0, "dBm");
  }
  return alerts;
}

async function refreshSensorAlerts() {
  const [map, pi] = await Promise.all([
    apiGet("/api/mapping"),
    apiGet("/api/vitals/pi?hours=1"),
  ]);
  const tasters = [];
  if (map.starter) tasters.push({ ...map.starter, roleText: "Starter" });
  if (map.finish) tasters.push({ ...map.finish, roleText: "Zieleinlauf" });
  Object.keys(map.mapping || {}).forEach(lane => {
    if (map.mapping[lane]) tasters.push({ ...map.mapping[lane], roleText: `Bahn ${lane}` });
  });
  (map.unmapped_taster || []).forEach(t => tasters.push(t));
  const alerts = sensorAlerts(tasters, pi.nodes || []);
  byId("sensorAlerts").innerHTML = alerts
    .map(a => alertBannerHtml(a.level, a.text)).join("");
}

function piStatusHtml() {
  const nodes = vitalsData.piNodes || [];
  if (!nodes.length) return "";
  const num = (v, dec, unit, rule) => (v === null || v === undefined) ? "–" : levelHtml(`${Number(v).toFixed(dec)} ${unit}`, limitLevel(v, rule));
  const up = s => s === null || s === undefined ? "–" : (s >= 86400 ? `${Math.floor(s / 86400)} d ${Math.floor(s % 86400 / 3600)} h` : `${Math.floor(s / 3600)} h ${Math.floor(s % 3600 / 60)} min`);
  const rows = [
    ["Status", n => !n.reachable ? '<span class="badge text-bg-danger">nicht erreichbar</span>'
      : (n.active ? '<span class="badge text-bg-success">arbeitet</span>' : '<span class="badge text-bg-secondary">Bereitschaft</span>')],
    ["CPU-Temp.", n => num(n.cpu_temp, 1, "°C", LIMITS.pi.cpu_temp)],
    ["CPU-Last", n => num(n.cpu_percent, 0, "%", LIMITS.pi.cpu_percent)],
    ["Speicher", n => num(n.mem_percent, 0, "%", LIMITS.pi.mem_percent)],
    ["SD-Karte", n => num(n.disk_percent, 0, "%", LIMITS.pi.disk_percent)],
    ["Laufzeit", n => up(n.uptime_s)],
  ];
  const head = nodes.map(n => `<th class="text-center" style="color:${PI_COLORS[n.name] || "#0d6efd"}">${escapeHtml(n.name)}</th>`).join("");
  const body = rows.map(([name, f]) => `<tr><th class="text-nowrap fw-normal">${name}</th>${
    nodes.map(n => `<td class="text-center text-nowrap">${f(n)}</td>`).join("")}</tr>`).join("");
  return `<div class="table-responsive mt-2"><table class="table table-sm align-middle mb-0"><thead><tr><th></th>${head}</tr></thead><tbody>${body}</tbody></table></div>`;
}

function onlineSinceHtml(t) {
  if (!t.online || !t.online_since) return "–";
  const s = Math.max(0, Math.floor((Date.now() - t.online_since) / 1000));
  const h = Math.floor(s / 3600), m = Math.floor((s % 3600) / 60);
  const dauer = h > 0 ? `${h} h ${m} min` : m > 0 ? `${m} min` : `${s} s`;
  const uhr = new Date(t.online_since).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" });
  return `${uhr}<br><span class="small text-muted">${dauer}</span>`;
}

function vitalsStatusHtml() {
  const list = vitalsData.tasters || [];
  const num = (v, dec, unit, rule) => (v === null || v === undefined) ? "–" : levelHtml(`${Number(v).toFixed(dec)} ${unit}`, limitLevel(v, rule));
  const calibration = t => {
    if (!t.mac) return "–";
    const state = t.battery_calibration || {};
    const cycles = Math.min(2, Number(state.cycles_completed) || 0);
    const disabled = !t.online || t.battery_shutdown_mv === 0 || t.vbat == null;
    const button = (action, label, title, cls, isDisabled = false) =>
      `<button type="button" class="btn btn-sm px-1 py-0 ${cls} btn-battery-calibration" title="${escapeHtml(title)}" aria-label="${escapeHtml(title)}" data-battery-calibration-action="${action}" data-mac="${escapeHtml(t.mac)}" data-letter="${escapeHtml(t.letter || "?")}"${isDisabled ? " disabled" : ""}>${label}</button>`;
    if (state.active) {
      const progress = state.near_cutoff
        ? ["Neustart", "Abschaltspannung erkannt; Referenz wird nach dem Neustart gespeichert"]
        : t.online ? ["Läuft", "Akku-Referenzlauf läuft"] : ["Prüft", "Taster offline; Referenzzyklus wird geprüft"];
      return `<span class="d-inline-flex align-items-center gap-1"><span class="small" title="${escapeHtml(progress[1])}">${progress[0]}</span>${button("cancel", "Stop", "Akku-Referenz abbrechen", "btn-outline-secondary")}</span>`;
    }

    let warning = "";
    if (state.last_result === "interrupted" || state.last_result === "incomplete") {
      warning = '<span class="text-warning fw-bold" role="img" aria-label="Letzter Referenzlauf unvollständig" title="Letzter Referenzlauf unvollständig">!</span>';
    } else if (state.last_result === "cutoff_changed") {
      warning = '<span class="text-warning fw-bold" role="img" aria-label="Abschaltspannung geändert; Referenz neu starten" title="Abschaltspannung geändert; Referenz neu starten">!</span>';
    }
    const startLabel = cycles === 0 ? "Start" : cycles < 2 ? "Weiter" : "Neu";
    const startTitle = cycles === 0 ? "Akku-Referenz starten"
      : cycles < 2 ? "Zweiten Referenzzyklus starten"
        : "Neuen Referenzzyklus starten; nach Abschluss wird die älteste Messung ersetzt";
    return `<span class="d-inline-flex flex-column align-items-center gap-1"><span class="d-inline-flex align-items-center gap-1"><span class="small" aria-label="${cycles} von 2 gültigen Messungen" title="${cycles} von 2 gültigen Messungen">${cycles}/2</span>${warning}</span><span class="d-inline-flex align-items-center gap-1">${button("start", startLabel, startTitle, "btn-outline-primary", disabled)}${
      cycles ? button("reset", "Reset", "Gelernte Akku-Referenz zurücksetzen", "btn-outline-secondary") : ""}</span></span>`;
  };
  const remaining = t => {
    if (!t.online) return "–";
    if (t.battery_shutdown_mv === 0) return "aus";
    if (t.battery_remaining_min == null) return "-";
    const minutes = Number(t.battery_remaining_min);
    if (!Number.isFinite(minutes)) return "-";
    if (minutes <= 0) return "Abschaltspannung erreicht";
    if (minutes > 7 * 24 * 60) return "über 7 Tage";
    const rounded = Math.round(minutes);
    if (rounded === 0) return "unter 1 min";
    const days = Math.floor(rounded / 1440);
    const hours = Math.floor(rounded % 1440 / 60);
    const mins = rounded % 60;
    const duration = days ? `${days} d ${hours} h`
      : hours ? `${hours} h ${mins} min` : `${mins} min`;
    return duration;
  };
  const rows = [
    ["Status", t => t.online ? '<span class="badge text-bg-success">online</span>' : '<span class="badge text-bg-secondary">offline</span>'],
    ["Online seit", t => onlineSinceHtml(t)],
    ["Akku", t => t.battery == null ? "–" : levelHtml(`${Number(t.battery).toFixed(0)} %`, limitLevel(t.battery_raw ?? t.battery, LIMITS.taster.battery))],
    ["Spannung", t => num(t.vbat, 2, "V", LIMITS.taster.vbat)],
    ["Restzeit bis Abschaltung", t => remaining(t)],
    ["Akku-Referenz", t => calibration(t)],
    ["Temperatur", t => num(t.temp, 1, "°C", LIMITS.taster.temp)],
    ["Luftfeuchte", t => num(t.humidity, 0, "%", LIMITS.taster.humidity)],
    ["WLAN", t => num(t.rssi, 0, "dBm", LIMITS.taster.rssi)],
    ["Logs", t => t.mac
      ? `<a href="/api/device-logs/taster/${encodeURIComponent(t.mac)}" download aria-label="Logs für Taster ${escapeHtml(t.letter || t.mac)} herunterladen">Download</a>`
      : "–"],
  ];
  if (!list.length) return '<span class="text-muted small">Noch kein Taster angemeldet.</span>';
  const head = list.map((t, i) => `<th class="text-center" style="color:${TASTER_COLORS[i % TASTER_COLORS.length]}">${escapeHtml(t.letter || "?")}</th>`).join("");
  const body = rows.map(([name, f]) => `<tr><th class="text-nowrap fw-normal">${name}</th>${
    list.map(t => `<td class="text-center text-nowrap${t.online || name === "Status" ? "" : " text-muted"}">${f(t)}</td>`).join("")}</tr>`).join("");
  return `<div class="table-responsive"><table class="table table-sm align-middle mb-0"><thead><tr><th></th>${head}</tr></thead><tbody>${body}</tbody></table></div>
    <div class="small text-muted mt-1">Die Restzeit wird je Taster aus bis zu zwei manuell gestarteten Referenzzyklen gelernt. Akkuwechsel: Kalibrierung zurücksetzen. Die Anzeige bleibt eine grobe Orientierung.</div>`;
}

async function handleBatteryCalibration(button) {
  const action = button.dataset.batteryCalibrationAction;
  const letter = button.dataset.letter || "?";
  const confirmations = {
    start: `Taster ${letter} nur jetzt kalibrieren, wenn der Akku voll geladen ist und nach dem Laden kurz ruhen konnte. Der Referenzlauf endet an der eingestellten Abschaltspannung; danach den Taster laden und wieder einschalten.`,
    cancel: `Laufende Akku-Kalibrierung für Taster ${letter} abbrechen?`,
    reset: `Gelernte Akku-Referenz für Taster ${letter} löschen? Das ist nach einem Akkutausch erforderlich.`,
  };
  if (!window.confirm(confirmations[action])) return;
  try {
    await apiPost("/api/taster/battery-calibration", { mac: button.dataset.mac, action });
    await refreshVitals();
  } catch (e) {
    alert("Akku-Kalibrierung fehlgeschlagen: " + e.message);
  }
}

document.addEventListener("click", ev => {
  const button = ev.target.closest(".btn-battery-calibration");
  if (button) handleBatteryCalibration(button);
});

// Ladekoffer: Status der Ladeplatine (kommt per WLAN an den Pi, GET /api/charger)
let chargerData = null;
const CHARGER_STATE = {
  ruhig: ["text-bg-secondary", "Ladekoffer: kein Ladevorgang"],
  laedt: ["text-bg-warning", "Ladekoffer: lädt"],
  fehler: ["text-bg-danger", "Ladekoffer: Fehler"],
  offline: ["text-bg-secondary", "Ladekoffer: offline"],
};
const CHARGER_LEVEL = { error: "danger", warn: "warning", info: "info", ok: "success" };

function alertBannerHtml(level, text) {
  const button = level === "danger" || level === "warning"
    ? `<button type="button" class="btn btn-sm btn-outline-${level === "danger" ? "danger" : "dark"} ms-2 alert-mute">Stumm</button>`
    : "";
  return `<div class="alert alert-${level} py-1 px-2 small mb-2 d-flex align-items-center justify-content-between gap-2"><span class="alert-text">${escapeHtml(text)}</span>${button}</div>`;
}

async function refreshCharger() {
  chargerData = await apiGet("/api/charger");
  const badge = byId("chargerBadge"), box = byId("chargerAlerts");
  if (!chargerData.known) { badge.classList.add("d-none"); box.innerHTML = ""; return; }
  const [cls, label] = CHARGER_STATE[chargerData.state] || CHARGER_STATE.offline;
  badge.className = "badge " + cls;
  badge.textContent = label;
  // Oben nur, was Aufmerksamkeit braucht; alles andere steht im Tab "Vitaldaten"
  box.innerHTML = chargerData.messages.filter(m => m.level === "error" || m.level === "warn")
    .map(m => alertBannerHtml(CHARGER_LEVEL[m.level], m.text)).join("");
  if (vitalsData && byId("vitals").classList.contains("active")) drawVitals();
}

let refreshingAlerts = false;
async function refreshAllAlerts() {
  if (refreshingAlerts) return;
  refreshingAlerts = true;
  try {
    await refreshCharger();
    await refreshSensorAlerts();
    await reportAlerts();
  } catch (error) {
    console.error("Warnmeldungen konnten nicht aktualisiert werden:", error);
  } finally {
    refreshingAlerts = false;
  }
}

function updateMutedAlerts(level, mutedTexts) {
  document.querySelectorAll(`#chargerAlerts .alert-${level}, #sensorAlerts .alert-${level}`).forEach(el => {
    const button = el.querySelector(".alert-mute");
    if (!button) return;
    const muted = mutedTexts.includes(el.querySelector(".alert-text").textContent.trim());
    button.disabled = muted;
    button.textContent = muted ? "Stummgeschaltet" : "Stumm";
  });
}

async function reportAlerts() {
  const result = await apiPost("/api/alert-state", {});
  updateMutedAlerts("danger", result.muted_texts || []);
  updateMutedAlerts("warning", result.yellow_muted_texts || []);
}

async function muteAlert(event) {
  const button = event.target.closest(".alert-mute");
  if (!button) return;
  button.disabled = true;
  try {
    const banner = button.closest(".alert");
    const level = banner.classList.contains("alert-warning") ? "warning" : "danger";
    await apiPost("/api/alert-state/mute", {
      alert: banner.querySelector(".alert-text").textContent.trim(),
      level,
    });
    await reportAlerts();
  } catch (error) {
    button.disabled = false;
    alert("Stummschalten fehlgeschlagen: " + error.message);
  }
}

// -----------------------------
// Ladekoffer-Firmware (Update per WLAN)
// -----------------------------
async function refreshChargerFw() {
  const d = await apiGet("/api/charger-firmware");
  byId("chargerFwRunning").textContent = d.running || "–";
  byId("chargerFwUploaded").textContent = d.uploaded ? d.uploaded.version : "nichts";
  const sel = byId("chargerFwSelect"), keep = sel.value;
  const tags = (d.releases || []).map(r => r.tag);
  if (d.uploaded && !tags.includes(d.uploaded.version)) tags.unshift(d.uploaded.version);
  sel.innerHTML = tags.map(t => `<option value="${escapeHtml(t)}">${escapeHtml(t)}${t === d.running ? " (läuft)" : ""}</option>`).join("")
    || '<option value="">keine Version verfügbar</option>';
  if (tags.includes(keep)) sel.value = keep;
  const err = byId("chargerFwError");
  err.textContent = d.error || "";
  err.classList.toggle("d-none", !d.error);
  return d;
}

async function deployChargerFw() {
  const tag = byId("chargerFwSelect").value, msg = byId("chargerFwMsg");
  if (!tag) return;
  const btn = byId("btnChargerFwDeploy");
  const originalLabel = btn.textContent;
  let offered = false;
  btn.disabled = true;
  btn.textContent = "Wird bereitgestellt …";
  msg.className = "small text-muted mt-2";
  msg.textContent = `Lade ${tag} von GitHub und stelle die Firmware bereit …`;
  try {
    const result = await apiPost("/api/charger-firmware/deploy", { tag });
    if (result.uploaded?.version !== tag) throw new Error("Der Pi hat nicht die ausgewählte Firmware-Version bereitgestellt.");
    offered = true;
    msg.className = "small text-muted mt-2";
    msg.textContent = `Version ${tag} bereitgestellt. Warte auf Download und Neustart des Koffers …`;
    btn.textContent = "Warte auf Koffer …";
    for (let attempt = 0; attempt < 36; attempt++) {
      await new Promise(resolve => setTimeout(resolve, 5000));
      const state = await refreshChargerFw();
      if (state.running === tag) {
        msg.className = "small text-success mt-2";
        msg.textContent = `Erfolgreich: Der Koffer läuft jetzt mit ${tag}.`;
        return;
      }
    }
    const state = await refreshChargerFw();
    msg.className = "small text-warning mt-2";
    msg.textContent = `Noch nicht bestätigt: bereitgestellt ist ${tag}, der Koffer meldet weiterhin ${state.running || "keine Version"}. Bitte Verbindung prüfen und später erneut versuchen.`;
  } catch (e) {
    msg.className = "small text-danger mt-2";
    msg.textContent = offered
      ? `Version ${tag} ist bereitgestellt, der Kofferstatus konnte aber nicht bestätigt werden: ${e.message}`
      : "Fehlgeschlagen: " + e.message;
  } finally {
    btn.disabled = false;
    btn.textContent = originalLabel;
  }
}

async function uploadChargerFw() {
  const input = byId("chargerFwFile"), msg = byId("chargerFwMsg");
  if (!input.files.length) { alert("Bitte zuerst die firmware.bin wählen."); return; }
  const form = new FormData();
  form.append("file", input.files[0]);
  msg.className = "small text-muted"; msg.textContent = "Lade hoch …";
  try {
    const r = await fetch("/api/charger-firmware", { method: "POST", body: form });
    const j = await r.json().catch(() => ({}));
    if (!r.ok || j.ok === false) throw new Error(j.error || ("HTTP " + r.status));
    msg.className = "small text-success";
    msg.textContent = `Version ${j.uploaded.version} bereitgestellt. Der Koffer holt sie beim nächsten Melden.`;
    input.value = "";
    await refreshChargerFw();
  } catch (e) {
    msg.className = "small text-danger"; msg.textContent = "Fehlgeschlagen: " + e.message;
  }
}

// -----------------------------
// Archiv
// -----------------------------
let openArchiveId = null;

async function deleteArchives(items) {
  if (!items.length) return;
  const names = items.map(it => `${it.name || "(ohne Name)"} (ID ${it.id})`).join("\n");
  if (!window.confirm(`${items.length} archivierte Wettkämpfe endgültig löschen?\n\n${names}\n\nErgebnisse, Rohdaten und Vitalverläufe werden gelöscht. Der laufende Wettkampf bleibt erhalten.`)) return;
  const deleted = [];
  const errors = [];
  for (const item of items) {
    try {
      const response = await fetch(`/api/archive/${encodeURIComponent(item.id)}`, { method: "DELETE", headers: { "Accept": "application/json" } });
      if (response.status === 401) {
        location.href = "/login";
        throw new Error("Nicht angemeldet");
      }
      const body = await response.json();
      if (!response.ok || body.ok !== true) throw new Error(body.error || `HTTP ${response.status}`);
      deleted.push(String(item.id));
    } catch (error) {
      errors.push(`${item.name || "(ohne Name)"} (ID ${item.id}): ${error.message}`);
    }
  }
  if (deleted.includes(openArchiveId)) {
    byId("archiveDetail").replaceChildren();
    openArchiveId = null;
  }
  if (vitalsArchive && deleted.includes(String(vitalsArchive.id))) {
    vitalsArchive = null;
    vitalsEnd = null;
    try {
      await refreshVitals();
    } catch (error) {
      errors.push(`Live-Vitaldaten konnten nicht geladen werden: ${error.message}`);
    }
  }
  try {
    await refreshArchive();
  } catch (error) {
    errors.push(`Archivliste konnte nicht aktualisiert werden: ${error.message}`);
  }
  if (errors.length) {
    alert(`${deleted.length} von ${items.length} Löschungen bestätigt. Nicht bestätigte Einträge und Archivliste prüfen:\n${errors.join("\n")}`);
  }
}

async function refreshArchive() {
  const items = (await apiGet("/api/archive")).items || [];
  const box = byId("archiveList");
  if (!items.length) { box.textContent = "Noch kein Wettkampf archiviert."; return; }
  const fmt = ts => ts ? new Date(ts).toLocaleString("de-DE", { dateStyle: "short", timeStyle: "short" }) : "–";
  box.className = "mb-3";
  box.innerHTML = `<button type="button" class="btn btn-sm btn-outline-danger mb-2" id="archiveDeleteSelected" disabled>Ausgewählte löschen</button>
    <div class="table-responsive"><table class="table table-sm align-middle"><thead><tr>
    <th>Auswahl</th><th>Name</th><th>Beendet</th><th>Version</th><th></th></tr></thead><tbody>` +
    items.map(it => `<tr><td><input type="checkbox" class="form-check-input" data-arch-select="${escapeHtml(it.id)}" aria-label="Wettkampf ${escapeHtml(it.name || it.id)} auswählen"></td><td>${escapeHtml(it.name || "")}</td><td>${fmt(it.ended_ts)}</td><td>${escapeHtml(it.app_version || "")}</td>
      <td class="text-end"><button class="btn btn-sm btn-outline-primary" data-arch-open="${escapeHtml(it.id)}">Öffnen</button>
      <button class="btn btn-sm btn-outline-danger" data-arch-del="${escapeHtml(it.id)}">Löschen</button></td></tr>`).join("") +
    "</tbody></table></div>";
  box.querySelectorAll("[data-arch-open]").forEach(b => b.addEventListener("click", () => openArchive(b.dataset.archOpen).catch(e => alert("Öffnen fehlgeschlagen: " + e.message))));
  const controls = [...box.querySelectorAll("button, input")];
  const selectedButton = byId("archiveDeleteSelected");
  const checkboxes = [...box.querySelectorAll("[data-arch-select]")];
  const updateSelection = () => { selectedButton.disabled = !checkboxes.some(box => box.checked); };
  checkboxes.forEach(checkbox => checkbox.addEventListener("change", updateSelection));
  const remove = async selected => {
    controls.forEach(control => { control.disabled = true; });
    try {
      await deleteArchives(selected);
    } finally {
      controls.forEach(control => { control.disabled = false; });
      updateSelection();
    }
  };
  selectedButton.addEventListener("click", () => remove(items.filter(it => checkboxes.some(c => c.checked && c.dataset.archSelect === String(it.id)))));
  box.querySelectorAll("[data-arch-del]").forEach(b => b.addEventListener("click", () => remove(items.filter(it => String(it.id) === b.dataset.archDel))));
}

async function openArchive(id) {
  const a = await apiGet(`/api/archive/${encodeURIComponent(id)}`);
  const enc = encodeURIComponent(id);
  const names = run => {
    const m = {};
    ((a.startcards_per_run || {})[run] || []).forEach(r => { m[String(r["Bahn"])] = r["Name"] || ""; });
    return m;
  };
  const tables = (a.heats || []).map(([run, attempt, times]) => {
    const nm = names(run);
    const lanes = Object.keys(times).sort((x, y) => Number(x) - Number(y));
    const rows = lanes.map(l => `<tr><td>${escapeHtml(l)}</td><td>${escapeHtml(nm[l] || "")}</td><td>${formatMs(times[l])}</td></tr>`).join("");
    return `<div class="mb-3"><strong class="small">Lauf ${escapeHtml(String(run))}, Version ${escapeHtml(String(attempt))}</strong>
      <table class="table table-sm mb-0"><thead><tr><th>Bahn</th><th>Name</th><th>Zeit</th></tr></thead><tbody>${rows}</tbody></table></div>`;
  }).join("") || '<div class="text-muted small">Keine Läufe gespeichert.</div>';
  const box = byId("archiveDetail");
  openArchiveId = String(id);
  box.innerHTML = `<div class="card"><div class="card-body">
    <h3 class="h6">${escapeHtml(a.name || "")}</h3>
    <div class="d-flex flex-wrap gap-2 mb-3">
      <button class="btn btn-sm btn-primary" id="archVitals">Vitaldaten anzeigen</button>
      <a class="btn btn-sm btn-outline-secondary" href="/api/archive/${enc}/heats.xml">XML</a>
      <a class="btn btn-sm btn-outline-secondary" href="/api/archive/${enc}/raw.json">Rohdaten</a>
    </div>${tables}</div></div>`;
  byId("archVitals").addEventListener("click", () => {
    buildArchiveVitals(a);
    bootstrap.Tab.getOrCreateInstance(byId("vitals-tab")).show();
    refreshVitals().catch(() => {});
  });
}

function chargerStatusHtml() {
  if (!chargerData || !chargerData.known) return "";
  const s = chargerData.status, slots = {};
  s.slots.forEach(x => { slots[x.n] = x; });
  const num = (v, dec, unit) => (v === null || v === undefined) ? "–" : `${Number(v).toFixed(dec)} ${unit}`;
  const since = x => (x && x.since_s !== null && x.since_s !== undefined) ? ` title="seit ${Math.round(x.since_s / 60)} Min."` : "";
  const cell = x => !x ? "–"
    : x.fault ? '<span class="badge text-bg-danger">Fehler</span>'
    : x.charging ? `<span class="badge text-bg-warning"${since(x)}>lädt</span>`
    : `<span class="badge text-bg-light text-dark"${since(x)}>lädt nicht</span>`;
  const nums = Array.from({ length: 10 }, (_, i) => i + 1);
  const head = nums.map(n => `<th class="text-center">${n}</th>`).join("");
  const rows = [["Zustand", x => cell(x)], ["Spannung", x => x ? num(x.vbat, 2, "V") : "–"]];
  const body = rows.map(([name, f]) => `<tr><th class="text-nowrap fw-normal">${name}</th>${
    nums.map(n => `<td class="text-center text-nowrap">${f(slots[n])}</td>`).join("")}</tr>`).join("");
  const [cls, label] = CHARGER_STATE[chargerData.state] || CHARGER_STATE.offline;
  const msgs = chargerData.messages.map(m => `<div class="small text-${CHARGER_LEVEL[m.level]}">${escapeHtml(m.text)}</div>`).join("");
  const lim = LIMITS.charger;
  const colored = (v, dec, unit, rule) => levelHtml(num(v, dec, unit), limitLevel(v, rule));
  const info = `Temperatur ${colored(s.temp, 1, "°C", lim.temp)} · Luftfeuchte ${colored(s.humidity, 0, "%", lim.humidity)} · WLAN ${colored(s.rssi, 0, "dBm", lim.rssi)} · Firmware ${escapeHtml(s.fw || "–")}`;
  const current = !chargerData.online ? "nicht verfügbar (Ladekoffer offline)"
    : s.current_saturated ? "Messbereichsende – Strom unbekannt"
    : s.current_ok === true && s.current_a !== null ? num(s.current_a, 3, "A") : "nicht verfügbar";
  return `<div class="mt-3"><strong class="small">Ladekoffer</strong> <span class="badge ${cls}">${label.replace("Ladekoffer: ", "")}</span>
    <div class="table-responsive mt-1"><table class="table table-sm align-middle mb-0"><thead><tr><th>Platz</th>${head}</tr></thead><tbody>${body}</tbody></table></div>
    <div class="small text-muted mt-1">${info}</div>
    <div class="small mt-1">Gesamtstrom: <strong>${current}</strong> · R002 (ab Koffer-Firmware v0.7.26): Messbereich etwa ±40,96 A. Keine Überstromabschaltung oder Überwachung von 8,5/9,5 A.</div>
    <a class="btn btn-sm btn-outline-secondary mt-2" href="/api/device-logs/charger" download>Logs herunterladen</a>
    ${msgs}${chargerCurrentChartHtml()}</div>`;
}

function chargerCurrentChartHtml() {
  return chargerCurrentSeries.length
    ? '<div class="mt-3"><strong class="small">Gesamtstrom Ladekoffer (A)</strong><canvas id="vc-charger-current" style="width:100%;height:180px"></canvas></div>'
    : "";
}

function drawVitals() {
  const box = byId("vitalsCharts");
  const s = vitalsData.series;
  const legend = x => `<span class="me-3 vitals-legend" role="button" data-series="${escapeHtml(x.label)}" title="Klicken zum Ein-/Ausblenden" style="cursor:pointer;user-select:none;${hiddenSeries.has(x.label) ? "opacity:.4;text-decoration:line-through;" : ""}"><span style="display:inline-block;width:12px;height:12px;border-radius:2px;background:${x.color};vertical-align:-1px"></span> ${escapeHtml(x.label)}</span>`;
  const info = byId("vitalsInfo");
  if (!info.dataset.bound) {
    info.dataset.bound = "1";
    info.addEventListener("click", e => {
      const el = e.target.closest("[data-series]");
      if (el) toggleSeries(el.dataset.series);
    });
  }
  info.innerHTML = (s.length ? s.map(legend).join("") : "Noch kein Taster angemeldet.")
    + (vitalsData.piSeries.length ? ' <span class="text-muted me-2">|</span>' + vitalsData.piSeries.map(legend).join("") : "")
    + (chargerSeries.length ? ' <span class="text-muted me-2">|</span>' + chargerSeries.map(legend).join("") : "");
  if (!box.children.length) {
    box.innerHTML = VITAL_CHARTS.concat(PI_CHARTS).map(c => `<div class="col-lg-6"><div class="card"><div class="card-body p-2">
    <strong class="small">${c.title} (${c.unit})</strong>
    <canvas id="vc-${c.id || c.idx}" style="width:100%;height:180px"></canvas></div></div></div>`).join("") +
    `<div class="col-12"><div class="card h-100"><div class="card-body p-2">
    <strong class="small">Zustand der Taster und Pis</strong><div id="vitalsStatus" class="mt-1"></div></div></div></div>`;
  }
  byId("vitalsStatus").innerHTML = vitalsData.archive
    ? '<span class="text-muted small">Archivierter Wettkampf – der aktuelle Zustand wird nicht angezeigt.</span>' + chargerCurrentChartHtml()
    : vitalsStatusHtml() + piStatusHtml() + chargerStatusHtml();
  if (chargerCurrentSeries.length) {
    drawVitalChart(CHARGER_CURRENT_CHART, chargerCurrentSeries);
  }
  VITAL_CHARTS.forEach(c => drawVitalChart(c, s));
  PI_CHARTS.forEach(c => drawVitalChart(c, vitalsData.piSeries));
}

function vitalChartBounds(c, values) {
  let lo = c.min ?? Math.min(...values);
  let hi = c.max ?? Math.max(...values);
  if (c.expandRange) {
    lo = Math.min(lo, ...values);
    hi = Math.max(hi, ...values);
  }
  if (hi - lo < 1e-6) { lo -= 1; hi += 1; }
  if (c.min === undefined) { const pad = (hi - lo) * 0.1; lo -= pad; hi += pad; }
  return [lo, hi];
}

function drawVitalChart(c, series, options = {}) {
  const cv = byId(options.canvasId || "vc-" + (c.id || c.idx));
  const dpr = window.devicePixelRatio || 1;
  const w = cv.clientWidth, h = cv.clientHeight;
  if (!w) return;
  cv.width = w * dpr; cv.height = h * dpr;
  const g = cv.getContext("2d");
  g.scale(dpr, dpr);
  g.clearRect(0, 0, w, h);
  const cols = c.idx2 ? [[c.idx, false], [c.idx2, true]] : [[c.idx, false]];
  const t1 = options.t1 ?? vitalsData.t1 ?? Date.now();
  const t0 = options.t0 ?? t1 - vitalsData.hours * 3600 * 1000;
  const shown = list => list.filter(s => !hiddenSeries.has(s.label));
  const lines = cols.flatMap(([ci, dash]) => shown(!options.longterm && (ci === 3 || ci === 4) ? series.concat(chargerSeries) : series).map(s => ({
    dash, color: s.color,
    data: s.points.filter(p => (options.longterm ? p[ci] !== null && p[ci] !== undefined : c.id === "charger-current" || p[ci] !== null)
      && p[0] >= t0 && p[0] <= t1).map(p => [p[0], p[ci] ?? null]),
  })));
  const all = lines.flatMap(l => l.data.map(d => d[1]).filter(v => v !== null));
  if (!all.length) {
    g.fillStyle = "#888"; g.font = "12px sans-serif";
    g.fillText(c.emptyText || "keine Daten", 10, 20);
    return;
  }
  const dec = c.decimals ?? 0;
  const [lo, hi] = vitalChartBounds(c, all);
  const L = 42, R = 8, T = 8, B = 20;
  const x = t => L + (t - t0) / (t1 - t0) * (w - L - R);
  const y = v => T + (1 - (v - lo) / (hi - lo)) * (h - T - B);
  // Grenzbereiche ganz zart als Hintergrund: gelb = Warnbereich, rot = kritischer Bereich
  (c.limits || []).forEach(([group, key]) => {
    const rule = LIMITS[group] && LIMITS[group][key];
    if (!rule) return;
    const band = (from, to, color) => {
      const a = Math.max(lo, Math.min(from, to)), b = Math.min(hi, Math.max(from, to));
      if (b <= a) return;
      g.fillStyle = color;
      g.fillRect(L, y(b), w - L - R, y(a) - y(b));
    };
    const yellow = "rgba(255, 193, 7, 0.09)", red = "rgba(220, 53, 69, 0.07)";
    if (rule.low) { band(rule.low[1], rule.low[0], yellow); band(-Infinity, rule.low[1], red); }
    if (rule.high) { band(rule.high[0], rule.high[1], yellow); band(rule.high[1], Infinity, red); }
  });
  g.font = "11px sans-serif"; g.strokeStyle = "#e5e5e5"; g.fillStyle = "#666"; g.lineWidth = 1;
  for (let i = 0; i <= 4; i++) {
    const v = lo + (hi - lo) * i / 4, yy = y(v);
    g.beginPath(); g.moveTo(L, yy); g.lineTo(w - R, yy); g.stroke();
    g.textAlign = "right"; g.fillText(v.toFixed(dec), L - 4, yy + 4);
  }
  if (c.zeroLine && lo < 0 && hi > 0) {
    g.beginPath(); g.strokeStyle = "#555"; g.setLineDash([3, 3]);
    g.moveTo(L, y(0)); g.lineTo(w - R, y(0)); g.stroke(); g.setLineDash([]);
  }
  g.textAlign = "center";
  for (let i = 0; i <= 3; i++) {
    const t = t0 + (t1 - t0) * i / 3;
    const dateOptions = options.longterm && t1 - t0 > 86400000
      ? { day: "2-digit", month: "2-digit", hour: "2-digit", minute: "2-digit" }
      : { hour: "2-digit", minute: "2-digit" };
    g.fillText(new Date(t).toLocaleString([], dateOptions), x(t), h - 5);
  }
  // Laufstarts als senkrechte gestrichelte Linien mit Beschriftung (Lauf-Nr.)
  g.save();
  g.setLineDash([4, 3]); g.strokeStyle = "#444"; g.fillStyle = "#444"; g.lineWidth = 1; g.textAlign = "left";
  (options.longterm ? [] : vitalsData.starts || []).forEach(([t, key]) => {
    if (t < t0 || t > t1) return;
    const xx = x(t);
    g.beginPath(); g.moveTo(xx, T); g.lineTo(xx, h - B); g.stroke();
    g.fillText("L" + key, xx + 2, T + 9);
  });
  g.restore();
  g.lineWidth = 1.6;
  lines.forEach(l => {
    g.strokeStyle = l.color; g.setLineDash(l.dash ? [5, 3] : []); g.beginPath();
    let prev = null;
    l.data.forEach(([t, v]) => {
      if (v === null) { prev = null; return; }
      // Langzeitkurven verbinden fehlende Minuten; Live-Kurven bleiben bei längeren Ausfällen unterbrochen.
      const gap = prev === null || (!options.longterm && t - prev > 120000);
      if (gap) g.moveTo(x(t), y(v)); else g.lineTo(x(t), y(v));
      prev = t;
    });
    g.stroke();
  });
}

// -----------------------------
// Backend calls
// -----------------------------
async function apiGet(path) {
  const r = await fetch(path, { headers: { "Accept": "application/json" } });
  if (r.status === 401) { location.href = "/login"; throw new Error("Nicht angemeldet"); }
  if (!r.ok) throw new Error("HTTP " + r.status);
  return await r.json();
}

async function apiPost(path, body) {
  const r = await fetch(path, {
    method: "POST",
    headers: { "Content-Type": "application/json", "Accept": "application/json" },
    body: JSON.stringify(body || {})
  });
  if (r.status === 401 && !path.startsWith("/api/auth/")) { location.href = "/login"; throw new Error("Nicht angemeldet"); }
  const j = await r.json().catch(() => ({}));
  if (!r.ok || (j && j.ok === false)) {
    const msg = (j && j.error) ? j.error : ("HTTP " + r.status);
    throw new Error(msg);
  }
  return j;
}

async function waitForChargerWake(requestId, timeoutMs) {
  const deadline = Date.now() + timeoutMs + 5000;
  while (Date.now() < deadline) {
    await new Promise(resolve => setTimeout(resolve, 1000));
    const result = await apiGet(`/api/charger/wake/${encodeURIComponent(requestId)}`);
    if (result.status !== "queued") return result;
  }
  throw new Error("Keine Bestätigung vom Ladekoffer innerhalb der Wartezeit.");
}

async function handleManualWake(event) {
  const button = event.target.closest("[data-wake-slot], [data-wake-all]");
  if (!button || button.disabled) return;
  const all = button.hasAttribute("data-wake-all");
  const slot = all ? null : Number(button.dataset.wakeSlot);
  const label = all ? "Alle Plätze" : `Platz ${slot}`;
  const buttons = [...byId("manualWakeButtons").querySelectorAll("button")];
  const status = byId("manualWakeStatus");
  buttons.forEach(item => { item.disabled = true; });
  status.className = "small text-muted mt-2";
  status.textContent = `${label}: Weckbefehl wird an den Ladekoffer gesendet …`;
  try {
    const request = await apiPost("/api/charger/wake", all ? { all: true } : { slot });
    const result = await waitForChargerWake(request.id, request.timeout_ms);
    if (result.status === "completed") {
      status.className = "small text-success mt-2";
      status.textContent = `${label}: Wecksequenz abgeschlossen.`;
    } else {
      throw new Error("Der Weckbefehl ist abgelaufen.");
    }
  } catch (error) {
    status.className = "small text-danger mt-2";
    status.textContent = `${label}: ${error.message}`;
  } finally {
    buttons.forEach(item => { item.disabled = false; });
  }
}

// -----------------------------
// Zugang und WLAN-Netze
// -----------------------------
let wifiInfo = null;
let wifiFilled = false;
let namesInfo = null;
let namesFilled = false;

function showError(id, text) {
  const el = byId(id);
  el.textContent = text || "";
  el.classList.toggle("d-none", !text);
}

async function refreshAccount() {
  const s = await apiGet("/api/auth/status");
  byId("accountUser").textContent = s.user || "–";
}

async function saveAccount() {
  showError("accountError", "");
  try {
    await apiPost("/api/auth/change", {
      current: byId("accCurrent").value,
      user: byId("accUser").value.trim(),
      password: byId("accPassword").value
    });
  } catch (e) {
    showError("accountError", e.message);
    return;
  }
  for (const id of ["accCurrent", "accUser", "accPassword"]) byId(id).value = "";
  await refreshAccount().catch(() => {});
  alert("Zugang geändert.");
}

async function logout() {
  await apiPost("/api/auth/logout").catch(() => {});
  location.href = "/login";
}

async function refreshWifi() {
  wifiInfo = await apiGet("/api/wifi-config");
  const i = wifiInfo;
  // Felder nur beim ersten Laden befuellen, damit Eingaben nicht ueberschrieben werden
  if (!wifiFilled && i.configured) {
    byId("wifiSsid1").value = i.ssid1;
    byId("wifiSsid2").value = i.ssid2;
    wifiFilled = true;
  }
  const lines = [];
  let waiting = false;
  if (i.configured) {
    const t = i.tasters;
    lines.push(`Taster: ${t.acked.length} von ${t.online.length} online haben die neuen Daten bestätigt` +
      (t.missing.length ? ` (es fehlen: ${t.missing.map(escapeHtml).join(", ")})` : ""));
    for (const p of i.pis) {
      const done = p.applied_ver >= i.version;
      if (!done) waiting = true;
      lines.push(`Pi ${escapeHtml(p.hostname || "")}${p.kind ? " (" + escapeHtml(p.kind) + ")" : ""}: ` +
        (done ? "umgestellt" : (i.force || (t.online.length && !t.missing.length) ? "wird umgestellt …" : "wartet auf die Taster")));
    }
  } else {
    lines.push("Noch keine Daten hinterlegt. Die Taster nutzen die Werte aus ihrer Firmware.");
  }
  byId("wifiStatus").innerHTML = lines.join("<br>");
  byId("btnWifiForce").classList.toggle("d-none", !(i.configured && waiting && !i.force));
}

async function saveWifi() {
  showError("wifiError", "");
  const body = {
    ssid1: byId("wifiSsid1").value.trim(), psk1: byId("wifiPsk1").value,
    ssid2: byId("wifiSsid2").value.trim(), psk2: byId("wifiPsk2").value
  };
  if (!window.confirm("WLAN-Daten ändern? Erst übernehmen die Taster sie, danach stellen die Pis ihr WLAN um. Die Verbindung zur Oberfläche kann kurz abbrechen.")) return;
  try {
    try {
      await apiPost("/api/wifi-config", body);
    } catch (e) {
      if (e.message !== "locked") throw e;
      const typed = window.prompt(
        `ACHTUNG: Der Wettkampf läuft bereits. Zur Bestätigung ${wifiInfo.confirm_text} eintippen:`);
      if (typed !== wifiInfo.confirm_text) return;
      await apiPost("/api/wifi-config", { ...body, confirm: typed });
    }
  } catch (e) {
    showError("wifiError", e.message);
    return;
  }
  byId("wifiPsk1").value = "";
  byId("wifiPsk2").value = "";
  await refreshWifi().catch(() => {});
}

async function refreshNames() {
  const i = await apiGet("/api/node-names");
  byId("namesSection").classList.toggle("d-none", !i.two_pi);
  if (!i.two_pi) return;
  namesInfo = i;
  // Felder nur beim ersten Laden befuellen, damit Eingaben nicht ueberschrieben werden
  if (!namesFilled) {
    byId("nameKoffer").value = i.names.koffer;
    byId("nameBad").value = i.names.bad;
    byId("nameShared").value = i.names.shared;
    namesFilled = true;
  }
  const lines = i.configured
    ? i.pis.map(p => `Pi ${escapeHtml(p.hostname || "")}: ${p.applied_ver >= i.version ? "umgestellt" : "wird umgestellt …"}`)
    : ["Noch keine eigenen Namen gespeichert (Standardnamen)."];
  byId("namesStatus").innerHTML = lines.join("<br>");
}

async function saveNames() {
  showError("namesError", "");
  const body = {
    koffer: byId("nameKoffer").value.trim(),
    bad: byId("nameBad").value.trim(),
    shared: byId("nameShared").value.trim()
  };
  const own = namesInfo && namesInfo.own_kind;
  const renamesOwn = own && namesInfo.names[own] !== body[own].toLowerCase();
  const hint = renamesOwn
    ? "Dieser Pi bekommt einen neuen Namen. Danach musst du diese Seite mit dem neuen Namen öffnen. "
    : "";
  if (!window.confirm(hint + "Namen ändern? Die Pis stellen sich innerhalb weniger Sekunden um.")) return;
  try {
    await apiPost("/api/node-names", body);
  } catch (e) {
    showError("namesError", e.message);
    return;
  }
  await refreshNames().catch(() => {});
}

function fillNameDefaults() {
  const d = namesInfo ? namesInfo.defaults : { koffer: "stoppuhr-koffer", bad: "stoppuhr-bad", shared: "stoppuhr" };
  byId("nameKoffer").value = d.koffer;
  byId("nameBad").value = d.bad;
  byId("nameShared").value = d.shared;
}

async function forceWifi() {
  if (!window.confirm("Die Pis jetzt umstellen? Taster, die noch nicht bestätigt haben, finden das Netz danach evtl. nicht mehr.")) return;
  try {
    await apiPost("/api/wifi-config/force");
  } catch (e) {
    showError("wifiError", e.message);
    return;
  }
  await refreshWifi().catch(() => {});
}

// -----------------------------
// Taster-Firmware
// -----------------------------
let fwInfo = null;

async function refreshFirmware() {
  fwInfo = await apiGet("/api/firmware/releases");
  const sel = byId("fwSelect");
  const previous = sel.value;
  sel.replaceChildren(...fwInfo.releases.map(r => {
    const o = document.createElement("option");
    o.value = r.tag;
    o.textContent = r.tag + (r.cached ? " (auf dem Pi gespeichert)" : "");
    return o;
  }));
  if (previous && [...sel.options].some(o => o.value === previous)) sel.value = previous;
  const err = byId("fwError");
  err.textContent = fwInfo.error || "";
  err.classList.toggle("d-none", !fwInfo.error);
  byId("fwLocked").classList.toggle("d-none", !fwInfo.competition_started);
  const target = fwInfo.target;
  const tbody = byId("fwTasters");
  tbody.replaceChildren(...fwInfo.tasters.map(t => {
    const tr = document.createElement("tr");
    let status = "–";
    if (target && target.macs.includes(t.mac)) {
      const st = (target.status || {})[t.mac];
      if (t.fw === target.tag) status = "fertig";
      else if (st && st.state === "failed") status = "fehlgeschlagen (" + (st.msg || "") + ")";
      else status = "wartet / lädt " + target.tag;
    }
    for (const text of [`${t.letter || ""} ${t.name || ""}`.trim(), t.online ? "ja" : "nein", t.fw || "?", status]) {
      const td = document.createElement("td");
      td.textContent = text;
      tr.appendChild(td);
    }
    return tr;
  }));
}

async function deployFirmware() {
  const tag = byId("fwSelect").value;
  if (!tag) return;
  const online = (fwInfo?.tasters || []).filter(t => t.online && t.fw !== tag).length;
  if (!window.confirm(`Firmware ${tag} auf ${online} online Taster laden?`)) return;
  let confirmText = "";
  if (fwInfo?.competition_started) {
    const typed = window.prompt(
      "ACHTUNG: Der Wettkampf läuft bereits. Ein Update kann Läufe stören.\n\n" +
      `Zur Bestätigung ${fwInfo.confirm_text} eintippen:`
    );
    if (typed !== fwInfo.confirm_text) return;
    confirmText = typed;
  }
  const btn = byId("btnFwDeploy");
  btn.disabled = true;
  try {
    await apiPost("/api/firmware/deploy", { tag, confirm: confirmText });
    await refreshFirmware();
  } catch (e) {
    alert("Update nicht gestartet: " + e.message);
  } finally {
    btn.disabled = false;
  }
}

// -----------------------------
// Pi-Software
// -----------------------------
let piInfo = null;
let clusterInfo = null;

function piKindName(kind) {
  return kind === "bad" ? "Bad-Pi" : kind === "koffer" ? "Koffer-Pi" : "Pi";
}

function updatePiTargets() {
  const c = clusterInfo;
  const ownKind = c?.self?.kind || "";
  const peerKind = c?.peer?.kind || (ownKind === "bad" ? "koffer" : ownKind === "koffer" ? "bad" : "");
  const twoPi = Boolean(c?.two_pi);
  byId("piTitle_self").textContent = c?.two_pi ? `${piKindName(ownKind)} (dieser Pi)` : "Dieser Pi";
  byId("piTitle_peer").textContent = `${piKindName(peerKind)} (Partner)${c?.peer?.reachable === false ? " – nicht erreichbar" : ""}`;
  byId("piCol_peer").classList.toggle("d-none", !twoPi);
  for (const id of ["piCol_self", "chargerFwCard", "piCol_peer"]) {
    const col = byId(id);
    col.classList.toggle("col-md-6", !twoPi);
    col.classList.toggle("col-md-4", twoPi);
    col.classList.toggle("col-xl-6", !twoPi);
    col.classList.toggle("col-xl-4", twoPi);
  }
}

const PI_SIDES = ["self", "peer"];
let piInfos = { self: null, peer: null };

function versionParts(v) {
  const m = /^v?(\d+)\.(\d+)\.(\d+)/.exec(String(v || ""));
  return m ? [Number(m[1]), Number(m[2]), Number(m[3])] : null;
}

function isNewer(a, b) {
  const x = versionParts(a), y = versionParts(b);
  if (!x || !y) return false;
  for (let i = 0; i < 3; i++) if (x[i] !== y[i]) return x[i] > y[i];
  return false;
}

function newestVersion(list) {
  return (list || []).reduce((best, v) => (!best || isNewer(v, best) ? v : best), null);
}

function renderPiSide(side, info, runningVersion) {
  piInfos[side] = info;
  const cur = info.current || {};
  const where = cur.tag || (cur.branch ? cur.branch + " @ " : "") + (cur.commit || "");
  const ver = runningVersion ? `v${runningVersion}` : "";
  byId("piCurrent_" + side).textContent = ver + (where && where !== ver ? (ver ? ` (${where})` : where) : "") || "–";
  const sel = byId("piSelect_" + side);
  const previous = sel.value;
  const running = cur.tag || ver;
  sel.replaceChildren(...info.tags.map(tag => {
    const o = document.createElement("option");
    o.value = tag;
    o.textContent = tag + (tag === running ? " (läuft)" : "");
    return o;
  }));
  if (previous && [...sel.options].some(o => o.value === previous)) sel.value = previous;
  else if ([...sel.options].some(o => o.value === running)) sel.value = running;
  const err = byId("piError_" + side);
  err.textContent = info.error || "";
  err.classList.toggle("d-none", !info.error);
  byId("btnPiDeploy_" + side).disabled = !info.supported;
  const newest = newestVersion(info.tags);
  const badge = byId("piNew_" + side);
  const hasNew = Boolean(newest && running && isNewer(newest, running));
  badge.textContent = hasNew ? `Update ${newest}` : "";
  badge.classList.toggle("d-none", !hasNew);
}

const hintCache = { ts: 0, fw: null, charger: null };

async function updateHintsRefresh() {
  if (Date.now() - hintCache.ts > 120000) {
    hintCache.ts = Date.now();
    hintCache.fw = await apiGet("/api/firmware/releases").catch(() => null);
    hintCache.charger = await apiGet("/api/charger-firmware").catch(() => null);
  }
  const hints = [];
  for (const side of PI_SIDES) {
    const info = piInfos[side];
    if (!info || byId("piCol_" + side).classList.contains("d-none")) continue;
    const badge = byId("piNew_" + side);
    if (!badge.classList.contains("d-none")) hints.push(`${byId("piTitle_" + side).textContent.replace(/ – nicht erreichbar$/, "")}: ${badge.textContent}`);
  }
  const fw = hintCache.fw;
  const newestFw = newestVersion((fw?.releases || []).map(r => r.tag));
  if (newestFw) {
    const old = (fw.tasters || []).filter(t => isNewer(newestFw, t.fw));
    if (old.length) hints.push(`Taster-Firmware ${newestFw}: ${old.length} Taster haben eine ältere Version`);
  }
  const ch = hintCache.charger;
  const newestCh = newestVersion((ch?.releases || []).map(r => r.tag));
  if (newestCh && ch.running && isNewer(newestCh, ch.running)) hints.push(`Ladekoffer-Firmware ${newestCh} (läuft: ${ch.running})`);
  const box = byId("updateHints");
  box.replaceChildren();
  if (hints.length) {
    const title = document.createElement("strong");
    title.textContent = "Updates verfügbar:";
    const list = document.createElement("ul");
    list.className = "mb-0";
    for (const h of hints) {
      const li = document.createElement("li");
      li.textContent = h;
      list.appendChild(li);
    }
    box.append(title, list);
  }
  box.classList.toggle("d-none", !hints.length);
  byId("updateBadge").classList.toggle("d-none", !hints.length);
  const summaryText = hints.length === 1 ? "1 Update verfügbar" : `${hints.length} Updates verfügbar`;
  for (const el of [byId("updateSummaryBadge"), ...document.querySelectorAll(".update-badge")]) {
    el.classList.toggle("d-none", !hints.length);
    el.textContent = summaryText;
  }
}

async function refreshPiUpdate() {
  const sides = clusterInfo?.two_pi ? PI_SIDES : ["self"];
  const results = await Promise.allSettled(sides.map(s => apiGet("/api/pi-update/releases" + (s === "peer" ? "?target=peer" : ""))));
  const own = results[0];
  if (own.status === "rejected") throw own.reason;
  piInfo = own.value;
  renderPiSide("self", own.value, own.value.version);
  if (sides.length > 1) {
    const peerRes = results[1];
    const info = peerRes.status === "fulfilled"
      ? peerRes.value
      : { tags: [], supported: false, current: {}, error: "Partner-Pi nicht erreichbar: " + peerRes.reason.message };
    renderPiSide("peer", info, clusterInfo?.peer?.app_version);
  }
  byId("piLocked").classList.toggle("d-none", !own.value.competition_started);
  updateHintsRefresh().catch(() => {});
}

function formatSdBackupSize(bytes) {
  const size = Number(bytes);
  return Number.isFinite(size) && size >= 0
    ? `${(size / (1024 ** 3)).toLocaleString("de-DE", { maximumFractionDigits: 1 })} GiB`
    : "unbekannt";
}

function updateSdBackupButton(side) {
  const data = sdBackupData[side] || {};
  const job = data.job || {};
  const busy = job.state === "running" || Boolean(data.update_in_progress);
  const selected = (data.targets || []).some(
    target => target.id === byId("sdBackupTarget_" + side).value && target.eligible
  );
  byId("btnSdBackup_" + side).disabled = busy || !selected;
}

function renderSdBackup(side, data) {
  sdBackupData[side] = data;
  const select = byId("sdBackupTarget_" + side);
  const button = byId("btnSdBackup_" + side);
  const status = byId("sdBackupStatus_" + side);
  const source = byId("sdBackupSource_" + side);
  const progress = byId("sdBackupProgress_" + side);
  const progressBar = byId("sdBackupProgressBar_" + side);
  const errorBox = byId("sdBackupError_" + side);
  const job = data.job || {};
  const targets = Array.isArray(data.targets) ? data.targets : [];
  const running = job.state === "running";
  const updating = Boolean(data.update_in_progress);
  const previous = select.value;
  const eligible = targets.filter(target => target.eligible);

  source.textContent = data.source
    ? `${data.source.device} (${formatSdBackupSize(data.source.size_bytes)})`
    : (updating ? "Pi-Update läuft" : "nicht verfügbar");
  select.textContent = "";
  select.add(new Option(
    updating ? "Während des Pi-Updates nicht verfügbar" :
      (targets.length ? "Zielkarte auswählen" : "Keine USB-Zielkarte erkannt"),
    ""
  ));
  for (const target of targets) {
    const reason = target.reason ? ` – ${target.reason}` : "";
    const mounted = target.mounted ? " · wird ausgehängt" : "";
    const label = `${target.model || "USB-Datenträger"} · ${target.device} · ${formatSdBackupSize(target.size_bytes)}${mounted}${reason}`;
    const option = new Option(label, target.id);
    option.disabled = !target.eligible;
    select.add(option);
  }
  if ([...select.options].some(option => option.value === previous && !option.disabled)) {
    select.value = previous;
  } else {
    select.value = "";
  }

  const percent = Math.max(0, Math.min(100, Number(job.progress_percent) || 0));
  progress.classList.toggle("d-none", !running);
  progress.setAttribute("aria-valuenow", String(percent));
  progressBar.style.width = `${percent}%`;
  progressBar.textContent = `${percent}%`;

  if (running) {
    status.textContent = `Klon wird erstellt: ${formatSdBackupSize(job.bytes_copied)} von ${formatSdBackupSize(job.total_bytes)} kopiert.`;
    button.textContent = "Klon läuft …";
  } else if (updating) {
    status.textContent = "Ein Pi-Update läuft. Das Backup ist vorübergehend gesperrt.";
    button.textContent = "Klon erstellen";
  } else if (job.state === "completed") {
    status.textContent = `Letzter Klon abgeschlossen (${formatSdBackupSize(job.bytes_copied)} kopiert).`;
    button.textContent = "Klon erneut erstellen";
  } else if (job.state === "failed") {
    status.textContent = "Letzter Klon fehlgeschlagen.";
    button.textContent = "Erneut versuchen";
  } else {
    status.textContent = eligible.length
      ? `${eligible.length} geeignete USB-Zielkarte${eligible.length === 1 ? "" : "n"} erkannt.`
      : "Keine geeignete USB-Zielkarte erkannt.";
    button.textContent = "Klon erstellen";
  }

  const error = data.error || (job.state === "failed" ? job.error : "");
  errorBox.textContent = error ? `Fehler: ${error}` : "";
  errorBox.classList.toggle("d-none", !error);
  select.disabled = running || updating || !targets.length;
  updateSdBackupButton(side);
}

async function getSdBackupStatus(path) {
  const response = await fetch(path, { headers: { "Accept": "application/json" } });
  if (response.status === 401) {
    location.href = "/login";
    throw new Error("Nicht angemeldet");
  }
  const data = await response.json().catch(() => ({}));
  if (!response.ok) throw new Error(data.error || data.message || `HTTP ${response.status}`);
  return data;
}

async function refreshSdBackup(side) {
  if (sdBackupRefreshPending.has(side)) return;
  sdBackupRefreshPending.add(side);
  try {
    const query = side === "peer" ? "?target=peer" : "";
    renderSdBackup(side, await getSdBackupStatus("/api/sd-backup/status" + query));
  } catch (e) {
    sdBackupData[side] = null;
    const errorBox = byId("sdBackupError_" + side);
    errorBox.textContent = "Status nicht verfügbar: " + e.message;
    errorBox.classList.remove("d-none");
    byId("sdBackupStatus_" + side).textContent = "Datenträgerstatus konnte nicht geladen werden.";
    byId("sdBackupSource_" + side).textContent = "nicht verfügbar";
    byId("sdBackupTarget_" + side).disabled = true;
    byId("btnSdBackup_" + side).disabled = true;
  } finally {
    sdBackupRefreshPending.delete(side);
  }
}

function refreshSdBackups() {
  const sides = clusterInfo?.two_pi ? PI_SIDES : ["self"];
  byId("sdBackupCol_peer").classList.toggle("d-none", !clusterInfo?.two_pi);
  return Promise.all(sides.map(refreshSdBackup));
}

async function startSdBackup(side) {
  const targetId = byId("sdBackupTarget_" + side).value;
  const target = (sdBackupData[side]?.targets || []).find(item => item.id === targetId);
  if (!target || !target.eligible) return;
  const piName = side === "peer" ? "Partner-Pi" : "dieser Pi";
  const unmountWarning = target.mounted ? "Eingebundene Partitionen werden vorher ausgehängt. " : "";
  if (!window.confirm(
    `Startfähigen Klon für ${piName} erstellen?\n\n` +
    `${unmountWarning}${target.device} (${target.model}) wird vollständig überschrieben. ` +
    "Der Pi läuft weiter; Änderungen am System während des Kopierens können den Klon inkonsistent machen."
  )) return;

  const button = byId("btnSdBackup_" + side);
  button.disabled = true;
  try {
    const query = side === "peer" ? "?target=peer" : "";
    await apiPost("/api/sd-backup/start" + query, {
      target_id: targetId,
      confirmation: targetId
    });
    await refreshSdBackup(side);
  } catch (e) {
    await refreshSdBackup(side);
    const errorBox = byId("sdBackupError_" + side);
    errorBox.textContent = "Backup konnte nicht gestartet werden: " + e.message;
    errorBox.classList.remove("d-none");
  }
}

async function deployPi(side) {
  const peer = side === "peer";
  const tag = byId("piSelect_" + side).value;
  if (!tag) return;
  const who = byId("piTitle_" + side).textContent.replace(/ – nicht erreichbar$/, "");
  if (!window.confirm(`Software von ${who} auf ${tag} wechseln? Der Dienst startet dort neu.`)) return;
  let confirmText = "";
  if (piInfo?.competition_started) {
    const typed = window.prompt(
      "ACHTUNG: Der Wettkampf läuft bereits. Der Neustart unterbricht den Server kurz.\n\n" +
      `Zur Bestätigung ${piInfo.confirm_text} eintippen:`
    );
    if (typed !== piInfo.confirm_text) return;
    confirmText = typed;
  }
  const btn = byId("btnPiDeploy_" + side);
  btn.disabled = true;
  const label = btn.textContent;
  if (peer) btn.textContent = "Wird installiert …";
  try {
    await apiPost("/api/pi-update/deploy", { tag, confirm: confirmText, target: peer ? "peer" : "self" });
  } catch (e) {
    alert("Wechsel nicht möglich: " + e.message);
    btn.disabled = false;
    btn.textContent = label;
    return;
  }
  if (peer) {
    btn.disabled = false;
    btn.textContent = label;
    alert(`${who}: Software auf ${tag} gewechselt, der Dienst startet dort neu.`);
    setTimeout(() => { refreshCluster().then(refreshPiUpdate).catch(() => {}); }, 8000);
    return;
  }
  btn.textContent = "Startet neu …";
  // Warten, bis der Dienst wieder antwortet, dann Seite neu laden
  for (let i = 0; i < 60; i++) {
    await new Promise(r => setTimeout(r, 1000));
    try {
      await apiGet("/api/version");
      if (i >= 2) break;
    } catch (_) { /* noch nicht erreichbar */ }
  }
  location.reload();
}

// -----------------------------
// Settings / Startcards
// -----------------------------
let clientIp = "";
let startcardsProtocol = "http:";

async function loadClientIp() {
  const result = await apiGet("/api/client-ip");
  clientIp = result.ip || "";
  byId("clientIpValue").textContent = clientIp || "nicht ermittelbar";
  if (!clientIp) throw new Error("Der Server hat keine Client-IP gemeldet.");
}

function showClientIpError(message) {
  const error = byId("clientIpError");
  error.textContent = message;
  error.classList.toggle("d-none", !message);
}

function setStartcardsAddress(value) {
  const input = byId("baseUrlInputSettings");
  const portInput = byId("startcardsPortInput");
  input.value = "";
  portInput.value = "";
  startcardsProtocol = "http:";
  if (!value) return;

  try {
    const url = new URL(value.includes("://") ? value : `http://${value}`);
    startcardsProtocol = url.protocol === "https:" ? "https:" : "http:";
    input.value = url.hostname;
    portInput.value = url.port;
  } catch {
    input.value = value;
  }
}

function getStartcardsBaseUrl() {
  const host = byId("baseUrlInputSettings").value.trim();
  const port = byId("startcardsPortInput").value.trim();
  if (!host && !port) return "";
  if (!host || !port) throw new Error("Bitte IP-Adresse und HTTP-Port des JAuswertung-Servers eintragen.");
  if (!/^\d+$/.test(port) || Number(port) < 1 || Number(port) > 65535) {
    throw new Error("Der HTTP-Port muss eine Zahl zwischen 1 und 65535 sein.");
  }

  const formattedHost = host.includes(":") && !(host.startsWith("[") && host.endsWith("]"))
    ? `[${host}]`
    : host;
  const baseUrl = `${startcardsProtocol}//${formattedHost}:${port}`;
  try {
    new URL(baseUrl);
  } catch {
    throw new Error("Bitte eine gültige IP-Adresse oder einen gültigen Hostnamen eintragen.");
  }
  return baseUrl;
}

function batterySettingsPayload() {
  const zeroInput = byId("batteryZeroInput"), fullInput = byId("batteryFullInput");
  const shutdownInput = byId("batteryShutdownInput");
  if (!zeroInput.value || !fullInput.value ||
      !zeroInput.checkValidity() || !fullInput.checkValidity()) {
    throw new Error("Bitte gültige Akkugrenzen in 0,01-V-Schritten eingeben.");
  }
  if (!shutdownInput.value || !shutdownInput.checkValidity()) {
    throw new Error("Bitte eine gültige Abschaltspannung in 0,01-V-Schritten eingeben.");
  }
  const zero = Math.round(Number(zeroInput.value) * 1000), full = Math.round(Number(fullInput.value) * 1000);
  const shutdown = Math.round(Number(shutdownInput.value) * 1000);
  if (full - zero < 100) throw new Error("Die Akkugrenzen müssen mindestens 0,10 V auseinanderliegen.");
  if (shutdown !== 0 && (shutdown < 3000 || shutdown > 4200)) {
    throw new Error("Die Abschaltspannung muss 0 (aus) oder zwischen 3,00 und 4,20 V liegen.");
  }
  return { battery_zero_mv: zero, battery_full_mv: full, battery_shutdown_mv: shutdown };
}

async function loadSettingsIntoUI() {
  const s = await apiGet("/api/settings");
  setStartcardsAddress(s.startcards_base_url || "");
  byId("suffixInput").value = s.startcards_suffix || "/export/CSV/Startkarten.csv";
  byId("autoNextInput").value = s.auto_next_run_s ?? "10";
  byId("stopLockoutInput").value = s.stop_lockout_s ?? "5";
  byId("shutdownGraceInput").value = s.shutdown_grace_s ?? "10";
  byId("starterIsFinishInput").checked = s.starter_is_finish === "1";
  byId("starterIsFinishQuick").checked = s.starter_is_finish === "1";
  byId("lowBatteryPctInput").value = s.low_battery_pct ?? "10";
  byId("batteryShutdownInput").value = (Number(s.battery_shutdown_mv ?? 3300) / 1000).toFixed(2);
  byId("batteryZeroInput").value = (Number(s.battery_zero_mv ?? 3300) / 1000).toFixed(2);
  byId("batteryFullInput").value = (Number(s.battery_full_mv ?? 4000) / 1000).toFixed(2);
  byId("tasterSoundsInput").checked = (s.taster_sounds ?? "1") === "1";
  byId("alertBeepYellow").checked = (s.alert_beep_yellow ?? "1") === "1";
  byId("alertBeepRed").checked = (s.alert_beep_red ?? "1") === "1";
  byId("alertRedLenInput").value = s.alert_red_len_s ?? "2";
  byId("alertRedEveryInput").value = s.alert_red_every_s ?? "10";
  byId("chargerWakePinsInput").value = s.charger_wake_pins ?? "8,9,10,11,12,13,14,15,0,1";
  byId("chargerWakeOrderInput").value = s.charger_wake_order ?? "1,2,3,4,5,6,7,8,9,10";
  byId("chargerWakeMsInput").value = s.charger_wake_ms ?? "3000";
  byId("chargerWakeGapInput").value = s.charger_wake_gap_ms ?? "1000";
    byId("chargerOtaHoldInput").value = s.charger_ota_hold_s ?? "300";
    const rangeOn = s.range_test_on === "1";
  if (document.activeElement !== byId("rangeTestLetter")) byId("rangeTestLetter").value = s.range_test_letter || "";
  byId("btnRangeTest").textContent = rangeOn ? "Funktest beenden" : "Funktest starten";
  byId("btnRangeTest").classList.toggle("btn-danger", rangeOn);
  byId("btnRangeTest").classList.toggle("btn-outline-primary", !rangeOn);
  byId("rangeTestState").textContent = rangeOn ? `Läuft für Taster ${s.range_test_letter}` : "";
}

async function refreshTasterSounds() {
  const revision = tasterSoundsRevision;
  const s = await apiGet("/api/settings");
  if (revision !== tasterSoundsRevision || byId("tasterSoundsInput").disabled) return;
  byId("tasterSoundsInput").checked = (s.taster_sounds ?? "1") === "1";
  byId("tasterSoundsStatus").textContent = "";
}

async function updateTasterSounds(input) {
  tasterSoundsRevision++;
  input.disabled = true;
  try {
    await apiPost("/api/settings", { taster_sounds: input.checked });
    byId("tasterSoundsStatus").textContent = "Gespeichert.";
  } catch (e) {
    byId("tasterSoundsStatus").textContent = "Speicherstatus unklar: " + e.message;
    alert("Tasterton konnte nicht bestätigt werden: " + e.message);
  } finally {
    input.disabled = false;
    refreshTasterSounds().catch(e => {
      byId("tasterSoundsStatus").textContent = "Aktueller Tasterton-Status nicht verfügbar: " + e.message;
    });
  }
}

function applyStartcards(sc) {
  startcards = sc;
  maxLane = Number(sc.max_lane || 0);
  if (sc.synthetic) maxLane = 10;
  else if (!maxLane || maxLane < 1) maxLane = 10;
  byId("maxLaneLabel").textContent = sc.synthetic
    ? `${sc.synthetic_lanes?.length || 0} mit Taster`
    : String(maxLane);
  updateRunSelect(sc.runs || []);
  renderLanesTable();
  updateStartcardsStatusLine();
  updateSetupPlacement();
}

async function loadStartcardsFromBackend() {
  applyStartcards(await apiGet("/api/startcards"));
}

// Solange kein Lauf geladen ist, stehen die Einrichtungsschritte vorne auf der Stoppuhr-Seite.
// Nach erfolgreichem Laden der Startkarten entfällt Schritt 1; Schritt 2 bleibt noch 10 s stehen.
let setupDismissed = false;
let setupHideTimer = null;

function setupShownInFront() {
  return byId("setupSteps").parentElement === byId("setupHomeSlot");
}

function dismissSetupFront() {
  clearTimeout(setupHideTimer);
  setupHideTimer = null;
  setupDismissed = true;
  updateSetupPlacement();
}

function updateSetupPlacement() {
  const hasRuns = (startcards.runs || []).length > 0;
  const front = !setupDismissed && (!hasRuns || setupShownInFront());
  const target = byId(front ? "setupHomeSlot" : "setupSettingsSlot");
  const steps = byId("setupSteps");
  if (steps.parentElement !== target) target.appendChild(steps);
  byId("setupFrontHint").classList.toggle("d-none", !front || hasRuns);
  byId("setupStep1").classList.toggle("d-none", front && hasRuns);
  if (front && hasRuns && !setupHideTimer) {
    setupHideTimer = setTimeout(dismissSetupFront, 10000);
  }
}

function resetSetupPlacement() {
  clearTimeout(setupHideTimer);
  setupHideTimer = null;
  setupDismissed = false;
  updateSetupPlacement();
}

function updateStartcardsStatusLine() {
  const el = byId("startcardsStatus");
  const ts = startcards.last_fetch_ts ? formatTime(startcards.last_fetch_ts) : "–";
  const src = startcards.source_url ? startcards.source_url : "–";
  if (startcards.synthetic) {
    const laneCount = startcards.synthetic_lanes?.length || 0;
    if (!laneCount) {
      el.textContent = "Demo: Noch keine Bahntaster zugewiesen.";
      el.classList.remove("text-danger");
      el.classList.add("text-muted");
      return;
    }
    const runCount = startcards.runs?.length || 0;
    const runLabel = runCount === 1 ? "Lauf" : "Läufen";
    el.textContent = `Demo-Daten: ${startcards.rows?.length || 0} fiktive Zeilen in ${runCount} ${runLabel}.`;
    el.classList.remove("text-danger");
    el.classList.add("text-muted");
  } else if (startcards.error) {
    el.textContent = `Status: Fehler (${startcards.error}). Letzter Versuch: ${ts}. URL: ${src}`;
    el.classList.remove("text-muted");
    el.classList.add("text-danger");
  } else {
    el.textContent = `Status: ${startcards.rows?.length || 0} Zeilen. Letztes Laden: ${ts}. URL: ${src}`;
    el.classList.remove("text-danger");
    el.classList.add("text-muted");
  }
}

function updateRunSelect(runs) {
  const sel = byId("laufSelect");
  sel.innerHTML = "";
  const r = (runs || []).map(String);
  r.sort((a,b) => (parseInt(a,10)||0) - (parseInt(b,10)||0));
  r.forEach(run => {
    const opt = document.createElement("option");
    opt.value = run;
    opt.textContent = run;
    sel.appendChild(opt);
  });
  // default
  if (!currentRun) currentRun = r[0] || null;
  if (currentRun && r.includes(String(currentRun))) {
    sel.value = String(currentRun);
  } else if (r.length) {
    currentRun = r[0];
    sel.value = r[0];
  }
  updateActiveRunOption();
}

function updateActiveRunOption() {
  const activeRun = String(runStatus.current_run ?? "");
  [...byId("laufSelect").options].forEach(option => {
    option.style.fontWeight = option.value === activeRun ? "bold" : "";
  });
}

// -----------------------------
// Taster / Drag&Drop assignments
// -----------------------------
function resetAssignments() {
  laneAssignments = {};
  for (let b = 1; b <= maxLane; b++) laneAssignments[b] = { active: null, pending: null };
}

function getSlotForButton(btnId) {
  for (const b of laneNumbersForTable()) {
    if (laneAssignments[b].active === btnId) return { slot: `BAHN ${b}`, role: "bahn-active" };
    if (laneAssignments[b].pending === btnId) return { slot: `BAHN ${b}`, role: "bahn-pending" };
  }
  return { slot: null, role: null };
}

function findButtonById(id) { return buttons.find(b => b.id === id) || null; }

let sleepPick = null;

function renderSleepButtons() {
  const box = byId("sleepButtons");
  if (!box) return;
  const list = buttons.filter(b => b.letter && b.letter !== "?")
    .sort((a, b) => a.letter.localeCompare(b.letter));
  box.innerHTML = list.length
    ? list.map(b => `<button class="btn btn-outline-secondary" type="button" data-sleep-letter="${escapeHtml(b.letter)}"${b.online ? "" : " disabled"}>Taster ${escapeHtml(b.letter)}</button>`).join("")
    : '<span class="text-muted small">Noch kein Taster angemeldet.</span>';
  if (sleepPick && !list.some(b => b.letter === sleepPick && b.online)) cancelSleep();
}

function cancelSleep() {
  bootstrap.Modal.getOrCreateInstance(byId("sleepConfirmModal")).hide();
}

function resetSleepConfirmation() {
  sleepPick = null;
  byId("sleepConfirmInput").value = "";
  byId("btnSleepConfirm").disabled = true;
  byId("sleepModalStatus").textContent = "";
}

function initSleepControls() {
  const modalElement = byId("sleepConfirmModal");
  const modal = bootstrap.Modal.getOrCreateInstance(modalElement);
  byId("sleepButtons").addEventListener("click", ev => {
    const b = ev.target.closest("[data-sleep-letter]");
    if (!b || b.disabled) return;
    sleepPick = b.dataset.sleepLetter;
    byId("sleepConfirmLetter").textContent = sleepPick;
    byId("sleepConfirmInput").value = "";
    byId("btnSleepConfirm").disabled = true;
    byId("sleepStatus").textContent = "";
    byId("sleepModalStatus").textContent = "";
    modal.show();
  });
  modalElement.addEventListener("shown.bs.modal", () => byId("sleepConfirmInput").focus());
  modalElement.addEventListener("hidden.bs.modal", resetSleepConfirmation);
  byId("sleepConfirmInput").addEventListener("input", ev => {
    byId("btnSleepConfirm").disabled = !sleepPick || ev.target.value.trim().toUpperCase() !== sleepPick.toUpperCase();
  });
  byId("btnSleepConfirm").addEventListener("click", async () => {
    const letter = sleepPick, status = byId("sleepStatus");
    if (!letter) return;
    byId("btnSleepConfirm").disabled = true;
    try {
      await apiPost("/api/taster/sleep", { letter, confirm: byId("sleepConfirmInput").value });
      status.className = "small text-success mt-2";
      status.textContent = `Taster ${letter} wird ausgeschaltet.`;
      modal.hide();
    } catch (e) {
      byId("sleepModalStatus").textContent = `Taster ${letter}: ${e.message}`;
      byId("btnSleepConfirm").disabled = byId("sleepConfirmInput").value.trim().toUpperCase() !== letter.toUpperCase();
    }
  });
}

async function loadButtons() {
  const data = await apiGet("/api/mapping");
  if (startcards.synthetic) {
    applyStartcards(await apiGet("/api/startcards"));
  }
  const entries = [];
  if (data.starter) entries.push({ t: data.starter, role: "starter", lane: null });
  if (data.finish) entries.push({ t: data.finish, role: "finish", lane: null });
  if (data.info) entries.push({ t: data.info, role: "info", lane: null });
  Object.keys(data.mapping || {}).forEach(lane => {
    if (data.mapping[lane]) entries.push({ t: data.mapping[lane], role: "bahn", lane });
  });
  (data.unmapped_taster || []).forEach(t => entries.push({ t, role: "none", lane: null }));
  buttons = entries.map(({ t, role, lane }) => ({
    id: t.mac,
    mac: t.mac || "",
    letter: t.letter || "?",
    name: t.name || "",
    role,
    lane,
    last_seen_ms: t.last_seen_ts || null,
    last_event_type: null,
    battery_percent: t.online ? (t.battery ?? null) : null,
    battery_raw: t.online ? (t.battery_raw ?? t.battery ?? null) : null,
    rssi_dbm: t.online ? (t.rssi ?? null) : null,
    vbat: t.online ? (t.vbat ?? null) : null,
    temp: t.online ? (t.temp ?? null) : null,
    humidity: t.online ? (t.humidity ?? null) : null,
    ssid: t.online ? (t.ssid ?? null) : null,
    pending_lane: t.pending_lane || null,
    online: !!t.online
  }));

  resetAssignments();
  renderSleepButtons();

  // initial assignment from backend fields (role/lane)
  buttons.forEach(btn => {
    if (btn.role === "bahn" && btn.lane != null) {
      const ln = Number(btn.lane);
      if (!isNaN(ln) && ln >= 1 && ln <= maxLane) {
        if (!laneAssignments[ln].active) laneAssignments[ln].active = btn.id;
        else if (laneAssignments[ln].active !== btn.id) laneAssignments[ln].pending = btn.id;
      }
    } else if (btn.role === "none" && btn.pending_lane && btn.pending_lane !== "starter") {
      // Bereitschaft: Tausch wartet auf den ersten Druck dieses Tasters
      const ln = Number(btn.pending_lane);
      if (ln >= 1 && ln <= maxLane) laneAssignments[ln].pending = btn.id;
    }
  });

  renderButtonList();
  renderStarter();
  renderFinishBox();
  renderInfoBox();
  renderLanesTable();
  renderTestButtons();

  byId("tasterLastRefresh").textContent = "Letzte Aktualisierung: " + new Date().toLocaleTimeString();
}

async function unassignLane(lane) {
  try {
    await apiPost("/api/unassign", { lane: String(lane) });
    await loadButtons();
  } catch (e) {
    alert("Entfernen fehlgeschlagen: " + e.message);
  }
}

function vitalsText(btn) {
  if (!btn || !btn.online) return "offline";
  const parts = [];
  if (btn.battery_percent != null) parts.push(btn.battery_percent + "%" + (btn.vbat != null ? " (" + Number(btn.vbat).toFixed(2) + " V)" : ""));
  if (btn.rssi_dbm != null) parts.push(btn.rssi_dbm + " dBm");
  if (btn.ssid) parts.push(btn.ssid);
  if (btn.temp != null) parts.push(Number(btn.temp).toFixed(1) + " °C");
  if (btn.humidity != null) parts.push(Number(btn.humidity).toFixed(0) + " % rF");
  return parts.join(" · ");
}

// Wie vitalsText, aber Werte über/unter den Grenzwerten sind gelb oder rot
function vitalsHtml(btn) {
  if (!btn || !btn.online) return "offline";
  const lim = LIMITS.taster, parts = [];
  if (btn.battery_percent != null) {
    const bat = [limitLevel(btn.battery_raw ?? btn.battery_percent, lim.battery), limitLevel(btn.vbat, lim.vbat)];
    const level = bat.includes("danger") ? "danger" : bat.includes("warning") ? "warning" : null;
    parts.push(levelHtml(escapeHtml(btn.battery_percent + "%" + (btn.vbat != null ? " (" + Number(btn.vbat).toFixed(2) + " V)" : "")), level));
  }
  if (btn.rssi_dbm != null) parts.push(levelHtml(escapeHtml(btn.rssi_dbm + " dBm"), limitLevel(btn.rssi_dbm, lim.rssi)));
  if (btn.temp != null) parts.push(levelHtml(escapeHtml(Number(btn.temp).toFixed(1) + " °C"), limitLevel(btn.temp, lim.temp)));
  if (btn.humidity != null) parts.push(levelHtml(escapeHtml(Number(btn.humidity).toFixed(0) + " % rF"), limitLevel(btn.humidity, lim.humidity)));
  return parts.join(" · ");
}

function vitalWarningsHtml(btn) {
  if (!btn || !btn.online) return "offline";
  const lim = LIMITS.taster, parts = [];
  const add = (value, rule, label, decimals, unit) => {
    const level = limitLevel(value, rule);
    if (level) parts.push(levelHtml(`${label}: ${Number(value).toFixed(decimals)} ${unit}`, level));
  };
  add(btn.battery_raw ?? btn.battery_percent, lim.battery, "Akku (Warnwert)", 0, "%");
  add(btn.vbat, lim.vbat, "Spannung", 2, "V");
  add(btn.rssi_dbm, lim.rssi, "WLAN", 0, "dBm");
  add(btn.temp, lim.temp, "Temperatur", 1, "°C");
  add(btn.humidity, lim.humidity, "Luftfeuchte", 0, "% rF");
  return parts.join(" · ");
}

// Schlechtester Zustand eines Tasters: danger (rot), warning (gelb) oder "" (in Ordnung).
// Offline ist nur bei einem Taster mit Rolle (Starter oder Bahn) ein Problem.
function tasterLevel(btn, hasRole) {
  if (!btn) return "";
  if (!btn.online) return hasRole ? "danger" : "";
  const lim = LIMITS.taster;
  const levels = [limitLevel(btn.battery_raw ?? btn.battery_percent, lim.battery), limitLevel(btn.vbat, lim.vbat),
    limitLevel(btn.temp, lim.temp), limitLevel(btn.humidity, lim.humidity), limitLevel(btn.rssi_dbm, lim.rssi)];
  return levels.includes("danger") ? "danger" : levels.includes("warning") ? "warning" : "";
}

// Bahnnummer als Zahl, Rollen (starter, ziel) als Text
function laneArg(lane) {
  return /^\d+$/.test(String(lane)) ? Number(lane) : String(lane);
}

function mobileTasterChoice(lane, desktopHint, active = null, pending = null) {
  const available = buttons.filter(btn => btn.mac && btn.role === "none" && !btn.pending_lane);
  const label = lane === "starter" ? "Starter" : lane === "ziel" ? "Zieleinlauf"
    : lane === "info" ? "Info" : `Bahn ${lane}`;
  const options = available.map(btn =>
    `<option value="${escapeHtml(btn.id)}">Taster ${escapeHtml(btn.letter || "?")}${btn.online ? "" : " (offline)"}</option>`
  ).join("");
  const prompt = active ? (lane === "info" ? "Taster direkt wechseln" : "Taster wechseln") : "Taster auswählen";
  return (desktopHint ? `<span class="desktop-assignment-hint text-muted small">${escapeHtml(desktopHint)}</span>` : "") +
    `<select class="mobile-taster-select form-select form-select-sm" data-lane="${escapeHtml(String(lane))}" data-active-mac="${escapeHtml(active?.mac || "")}" data-pending-mac="${escapeHtml(pending?.mac || "")}" aria-label="Taster für ${escapeHtml(label)} auswählen"${available.length ? "" : " disabled"}>` +
    `<option value="">${available.length ? prompt : "Kein freier Taster"}</option>${options}</select>`;
}

let mobileAssignmentInFlight = false;
async function assignMobileTaster(select) {
  const btn = findButtonById(select.value);
  if (!btn || !btn.mac || mobileAssignmentInFlight) {
    select.value = "";
    alert("Taster nicht verfügbar oder eine Zuordnung läuft bereits.");
    return;
  }
  mobileAssignmentInFlight = true;
  select.disabled = true;
  try {
    await apiPost("/api/assign", {
      mac: btn.mac, lane: laneArg(select.dataset.lane), only_if_free: true,
      expected_assignment: { active: select.dataset.activeMac || null, pending: select.dataset.pendingMac || null },
    });
    await loadButtons();
  } catch (e) {
    alert("Zuordnung speichern fehlgeschlagen: " + e.message);
  } finally {
    select.value = "";
    select.disabled = false;
    mobileAssignmentInFlight = false;
  }
}

document.addEventListener("change", ev => {
  const select = ev.target.closest(".mobile-taster-select");
  if (select && select.value) assignMobileTaster(select);
});

async function swapNow(lane, mac) {
  try {
    await apiPost("/api/assign", { mac, lane: laneArg(lane), immediate: true });
    await loadButtons();
  } catch (e) {
    alert("Tausch fehlgeschlagen: " + e.message);
  }
}

function pendingActionsHtml(lane, mac) {
  return `<div class="mt-1"><button class="btn btn-sm btn-outline-primary btn-swap-now" data-lane="${escapeHtml(String(lane))}" data-mac="${escapeHtml(mac)}">Sofort tauschen</button>
    <button class="btn btn-sm btn-outline-secondary btn-cancel-pending" data-lane="${escapeHtml(String(lane))}">Abbrechen</button></div>`;
}

document.addEventListener("click", ev => {
  const swap = ev.target.closest(".btn-swap-now");
  if (swap) { swapNow(swap.dataset.lane, swap.dataset.mac); return; }
  const cancel = ev.target.closest(".btn-cancel-pending");
  if (cancel) {
    apiPost("/api/cancel-pending", { lane: cancel.dataset.lane }).then(() => loadButtons())
      .catch(e => alert("Abbrechen fehlgeschlagen: " + e.message));
  }
});

function renderStarter() {
  const box = byId("starterDrop");
  const s = buttons.find(b => b.role === "starter");
  const p = buttons.find(b => b.role === "none" && b.pending_lane === "starter");
  const pendingHtml = p
    ? `<div class="small text-warning">Bereitschaft: Taster ${escapeHtml(p.letter || "?")} wird beim ersten Druck Starter</div>${pendingActionsHtml("starter", p.mac)}`
    : "";
  const lvl = tasterLevel(s, true);
  box.classList.remove("lvl-danger", "lvl-warning");
  if (lvl) box.classList.add("lvl-" + lvl);
  const warnings = s ? vitalWarningsHtml(s) : "";
  box.innerHTML = (s
    ? `<strong>Taster ${escapeHtml(s.letter || "?")}</strong>${s.name ? ` <span class="small text-muted">${escapeHtml(s.name)}</span>` : ""}${warnings ? ` <span class="small">${warnings}</span>` : ""}`
    : p ? `<span class="text-muted small">kein Starter – Taster hierher ziehen</span>`
      : mobileTasterChoice("starter", "kein Starter – Taster hierher ziehen")) + pendingHtml
    + (s ? mobileTasterChoice("starter", "", s, p) : "");
}

function renderFinishBox() {
  const box = byId("finishDrop");
  const f = buttons.find(b => b.role === "finish");
  const p = buttons.find(b => b.role === "none" && b.pending_lane === "ziel");
  const pendingHtml = p
    ? `<div class="small text-warning">Bereitschaft: Taster ${escapeHtml(p.letter || "?")} wird beim ersten Druck Zieleinlauf</div>${pendingActionsHtml("ziel", p.mac)}`
    : "";
  const lvl = tasterLevel(f, true);
  box.classList.remove("lvl-danger", "lvl-warning");
  if (lvl) box.classList.add("lvl-" + lvl);
  const warnings = f ? vitalWarningsHtml(f) : "";
  box.innerHTML = (f
    ? `<strong>Taster ${escapeHtml(f.letter || "?")}</strong>${f.name ? ` <span class="small text-muted">${escapeHtml(f.name)}</span>` : ""}${warnings ? ` <span class="small">${warnings}</span>` : ""}`
    : p ? `<span class="text-muted small">kein Zieleinlauf – Taster hierher ziehen (optional)</span>`
      : mobileTasterChoice("ziel", "kein Zieleinlauf – Taster hierher ziehen (optional)")) + pendingHtml
    + (f ? mobileTasterChoice("ziel", "", f, p) : "");
}

function renderInfoBox() {
  const box = byId("infoDrop");
  if (!box || !box.classList) return;
  const info = buttons.find(b => b.role === "info");
  const level = tasterLevel(info, true);
  box.classList.remove("lvl-danger", "lvl-warning");
  if (level) box.classList.add("lvl-" + level);
  const warnings = info ? vitalWarningsHtml(info) : "";
  box.innerHTML = info
    ? `<strong>Taster ${escapeHtml(info.letter || "?")}</strong>${info.name ? ` <span class="small text-muted">${escapeHtml(info.name)}</span>` : ""}${warnings ? ` <span class="small">${warnings}</span>` : ""}${mobileTasterChoice("info", "", info)}`
    : mobileTasterChoice("info", "kein Info-Taster – Taster hierher ziehen");
}

// Messergebnisse des Servers (Zeiten je Lauf und Bahn)
let runStatus = { current_run: null, current_attempt: 1, current_key: null, runs: {} };
let serverOffsetMs = 0; // Serverzeit minus Browserzeit
let lastServerKey = null;
let runStatusPollTimer = null;
let runStatusPollFailed = false;
let runStatusPollInFlight = false;
let runStatusPollingEnabled = false;
let clockUpdateTimer = null;
let lastUnresolvedFinish = null;
let lastUnresolvedLane = null;
let lastParkedPresses = null;
let laneReviewInputs = new Map();
let finishReviewInputs = new Map();

function reviewRole(role) {
  if (role == null || role === "") return "unbekannt";
  if (/^\d+$/.test(String(role))) return `Bahn ${role}`;
  if (role === "starter") return "Starter";
  if (role === "ziel") return "Zieleinlauf";
  return `Rolle ${role}`;
}

function reviewTimestamp(ts) {
  const date = new Date(ts);
  return `${date.toLocaleString("de-DE")}.${String(date.getMilliseconds()).padStart(3, "0")}`;
}

function reviewStartContext(press) {
  const context = press.start_context;
  if (!context) return "Startzeiten für diesen Hinweis nicht verfügbar.";
  const lines = [];
  for (const [direction, wording] of [["before", "Vorheriger Start"], ["after", "Nächster Start"]]) {
    const starts = context[direction] || [];
    if (!starts.length) continue;
    const names = starts.map(start => `Lauf ${start.run_key}`).join(", ");
    const delta = Math.abs(press.ts - starts[0].ts);
    lines.push(`${wording}: ${names} um ${reviewTimestamp(starts[0].ts)}, ${formatMs(delta)} ${direction === "before" ? "vor" : "nach"} dem Druck.`);
  }
  return lines.length ? lines.join("\n") : "Keine aufgezeichneten Startzeiten zum Vergleich vorhanden.";
}

function laneReviewReason(reason) {
  const reasons = {
    before_current_start: "Druck liegt mehr als 3 Sekunden vor dem bei der Verarbeitung aktuellen Start.",
    lane_not_in_run: "Bahn war im bei der Verarbeitung aktuellen Lauf nicht in den Startkarten.",
    role_changed: "Die Tasterrolle hat sich seit der Vormerkung geändert.",
    deferred_manual_review: "Vorgemerkter Druck wurde ausdrücklich zur manuellen Prüfung übernommen.",
  };
  if (reasons[reason]) return reasons[reason];
  if (/^replay_http_\d+$/.test(reason || "")) return `Vorgemerkter Druck konnte nicht verarbeitet werden (${reason}).`;
  return `Grund: ${reason || "unbekannt"}.`;
}

function reviewHistory(press) {
  return (press.review_history || []).map(entry =>
    `Zuvor unbewertet dokumentiert: ${entry.note || "ohne Begründung"}.`
  ).join("\n");
}

function renderUnresolvedLanes(presses) {
  const signature = JSON.stringify(presses);
  if (signature === lastUnresolvedLane) return;
  lastUnresolvedLane = signature;
  const box = byId("unresolvedLaneAlerts");
  const drafts = new Map([...laneReviewInputs].map(([id, fields]) => [
    id, { choice: fields.select.value, note: fields.note.value },
  ]));
  laneReviewInputs = new Map();
  box.replaceChildren();
  box.classList.toggle("d-none", presses.length === 0);
  if (!presses.length) return;
  const title = document.createElement("strong");
  title.textContent = "Achtung: Tastendrücke müssen manuell geklärt werden!";
  const help = document.createElement("p");
  help.textContent = "Rolle, Lauf und Zeit anhand der Wettkampfunterlagen prüfen. Bereits belegte Bahnen können nicht überschrieben werden. Manuelle Klärungen werden im Archiv gespeichert.";
  box.append(title, help);
  presses.forEach(press => {
    const row = document.createElement("div");
    row.className = "border-top pt-2 mb-2";
    const label = document.createElement("p");
    label.style.whiteSpace = "pre-line";
    label.textContent = [
      `Taster ${press.mac}, Druckzeit ${reviewTimestamp(press.ts)}, bisherige Zuordnung: ${reviewRole(press.original_lane)}.`,
      laneReviewReason(press.reason),
      reviewHistory(press),
      press.review_run_key ? `Bei der Prüfung aktuell: Lauf ${press.review_run_key} (nicht automatisch der zugehörige Lauf).` : "Lauf bei der Prüfung: für diesen älteren Fall nicht gespeichert.",
      reviewStartContext(press),
      "Startzeiten sind nur Orientierung; die tatsächliche Zuordnung muss geprüft werden.",
    ].filter(Boolean).join("\n");
    const select = document.createElement("select");
    select.className = "form-select form-select-sm mb-2";
    const empty = document.createElement("option");
    empty.value = "";
    empty.textContent = "Lauf und Rolle ausdrücklich wählen";
    select.append(empty);
    press.candidates.forEach(candidate => {
      candidate.lanes.forEach(lane => {
        const option = document.createElement("option");
        option.value = JSON.stringify({ action: "assign", run_key: candidate.run_key, lane });
        option.textContent = `Lauf ${candidate.run_key}, Bahn ${lane}: ${formatMs(candidate.time_ms)}`;
        select.append(option);
      });
      const finish = document.createElement("option");
      finish.value = JSON.stringify({ action: "finish", run_key: candidate.run_key, lane: null });
      finish.textContent = `Lauf ${candidate.run_key}, Zieleinlauf: ${formatMs(candidate.time_ms)}`;
      select.append(finish);
    });
    const note = document.createElement("input");
    note.className = "form-control form-control-sm mb-2";
    note.maxLength = 500;
    note.placeholder = "Begründung (für Zuordnung erforderlich, sonst optional)";
    const draft = drafts.get(press.id);
    if (draft) {
      note.value = draft.note;
      if ([...select.children].some(option => option.value === draft.choice)) select.value = draft.choice;
    }
    laneReviewInputs.set(press.id, { select, note });
    const assign = document.createElement("button");
    const park = document.createElement("button");
    assign.type = park.type = "button";
    assign.className = "btn btn-danger btn-sm me-2";
    park.className = "btn btn-outline-danger btn-sm";
    assign.textContent = "Ausgewählt zuordnen";
    park.textContent = "Unbewertet dokumentieren";
    const resolve = async (choice) => {
      if (!choice) { alert("Bitte einen Lauf und eine Rolle wählen."); return; }
      if (choice.action !== "park" && !note.value.trim()) { alert("Bitte eine Begründung angeben."); return; }
      const description = choice.action === "park" ? "unbewertet dokumentieren" : select.selectedOptions[0].textContent + " zuordnen";
      if (!confirm(`Diesen Druck wirklich ${description}?`)) return;
      assign.disabled = park.disabled = true;
      try {
        await apiPost("/api/lane-review/resolve", { id: press.id, ...choice, note: note.value });
        await loadRunStatus();
      } catch (error) {
        alert("Klärung fehlgeschlagen: " + error.message);
      } finally {
        assign.disabled = park.disabled = false;
      }
    };
    assign.addEventListener("click", () => resolve(select.value ? JSON.parse(select.value) : null));
    park.addEventListener("click", () => resolve({ action: "park", run_key: null, lane: null }));
    row.append(label, select, note, assign, park);
    box.append(row);
  });
}

function renderUnresolvedFinish(presses) {
  const signature = JSON.stringify(presses);
  if (signature === lastUnresolvedFinish) return;
  lastUnresolvedFinish = signature;
  const box = byId("unresolvedFinishAlerts");
  const drafts = new Map([...finishReviewInputs].map(([id, fields]) => [
    id, { choice: fields.select.value, note: fields.note.value },
  ]));
  finishReviewInputs = new Map();
  box.replaceChildren();
  box.classList.toggle("d-none", presses.length === 0);
  if (!presses.length) return;
  const title = document.createElement("strong");
  title.textContent = "Achtung: Verspätete Zieleinlaufdrücke müssen manuell geprüft werden!";
  box.append(title);
  const explanation = document.createElement("p");
  explanation.textContent = "Lauf und Zeit anhand der Wettkampfunterlagen prüfen. Die Zuordnung wird nicht automatisch vorgenommen.";
  box.append(explanation);
  presses.forEach(press => {
    const row = document.createElement("div");
    row.className = "d-flex flex-wrap align-items-center gap-2 mb-2";
    const label = document.createElement("span");
    label.style.whiteSpace = "pre-line";
    label.textContent = [
      `Taster ${press.mac}, Zieleinlauf, Druckzeit ${reviewTimestamp(press.ts)}`,
      reviewHistory(press),
      reviewStartContext(press),
      "Startzeiten sind nur Orientierung; die tatsächliche Zuordnung muss geprüft werden.",
    ].filter(Boolean).join("\n");
    const select = document.createElement("select");
    select.className = "form-select form-select-sm";
    select.style.width = "auto";
    const empty = document.createElement("option");
    empty.value = "";
    empty.textContent = "Lauf ausdrücklich wählen";
    select.append(empty);
    press.candidates.forEach(candidate => {
      const option = document.createElement("option");
      option.value = candidate.run_key;
      option.textContent = `Lauf ${candidate.run_key}: ${formatMs(candidate.time_ms)}`;
      select.append(option);
    });
    const note = document.createElement("input");
    note.className = "form-control form-control-sm";
    note.maxLength = 500;
    note.placeholder = "Begründung für unbewertete Dokumentation (optional)";
    const button = document.createElement("button");
    const duplicateButton = document.createElement("button");
    const parkButton = document.createElement("button");
    button.type = duplicateButton.type = parkButton.type = "button";
    button.className = duplicateButton.className = parkButton.className = "btn btn-danger btn-sm";
    button.textContent = "Als zusätzliche Zeit zuordnen";
    duplicateButton.textContent = "Als Duplikat bestätigen";
    parkButton.textContent = "Unbewertet dokumentieren";
    const draft = drafts.get(press.id);
    if (draft) {
      note.value = draft.note;
      if ([...select.children].some(option => option.value === draft.choice)) select.value = draft.choice;
    }
    finishReviewInputs.set(press.id, { select, note });
    duplicateButton.disabled = !press.candidates.some(c => c.run_key === select.value && c.duplicate);
    select.addEventListener("change", () => {
      duplicateButton.disabled = !press.candidates.some(c => c.run_key === select.value && c.duplicate);
    });
    const resolve = async (action) => {
      const option = select.selectedOptions[0];
      if (!select.value) {
        alert("Bitte zuerst einen Lauf wählen.");
        return;
      }
      const question = action === "duplicate"
        ? `Diesen Druck wirklich als bereits vorhandenes Duplikat in ${option.textContent} bestätigen?`
        : `Diesen Druck wirklich als zusätzliche Zeit in ${option.textContent} eintragen?`;
      if (!confirm(question)) return;
      button.disabled = duplicateButton.disabled = true;
      try {
        await apiPost("/api/finish/resolve", { id: press.id, run_key: select.value, action });
        await loadRunStatus();
      } catch (error) {
        alert("Zuordnung fehlgeschlagen: " + error.message);
      } finally {
        button.disabled = false;
        duplicateButton.disabled = !press.candidates.some(c => c.run_key === select.value && c.duplicate);
      }
    };
    button.addEventListener("click", () => resolve("assign"));
    duplicateButton.addEventListener("click", () => resolve("duplicate"));
    parkButton.addEventListener("click", async () => {
      if (!confirm("Diesen Zieleinlaufdruck wirklich unbewertet dokumentieren?")) return;
      parkButton.disabled = true;
      try {
        await apiPost("/api/finish/resolve", { id: press.id, action: "park", run_key: null, note: note.value });
        await loadRunStatus();
      } catch (error) {
        alert("Klärung fehlgeschlagen: " + error.message);
      } finally {
        parkButton.disabled = false;
      }
    });
    row.append(label, select, note, button, duplicateButton, parkButton);
    box.append(row);
  });
}

function renderParkedPresses(lanes, finishes) {
  const signature = JSON.stringify([lanes, finishes]);
  if (signature === lastParkedPresses) return;
  lastParkedPresses = signature;
  const section = byId("parkedPressSection");
  const list = byId("parkedPresses");
  const entries = [
    ...lanes.map(press => ({ kind: "lane", press })),
    ...finishes.map(press => ({ kind: "finish", press })),
  ];
  section.classList.toggle("d-none", entries.length === 0);
  byId("parkedPressSummary").textContent = `Unbewertet dokumentiert (${entries.length})`;
  list.replaceChildren();
  for (const { kind, press } of entries) {
    const row = document.createElement("div");
    row.className = "border-top pt-2 mb-2";
    const label = document.createElement("p");
    const role = kind === "finish" ? "Zieleinlauf" : reviewRole(press.original_lane);
    label.textContent = `Taster ${press.mac}, ${role}, Druckzeit ${reviewTimestamp(press.ts)}. Begründung: ${press.note || "keine"}.`;
    const button = document.createElement("button");
    button.type = "button";
    button.className = "btn btn-sm btn-outline-secondary";
    button.textContent = "Erneut prüfen";
    button.addEventListener("click", async () => {
      if (!confirm("Diesen Druck erneut zur manuellen Prüfung öffnen? Er wird dabei nicht gewertet.")) return;
      button.disabled = true;
      try {
        await apiPost("/api/press-review/reopen", {
          kind, id: press.id, park_token: press.park_token ?? null,
        });
        await loadRunStatus();
      } catch (error) {
        alert("Erneutes Öffnen fehlgeschlagen: " + error.message);
        button.disabled = false;
      }
    });
    row.append(label, button);
    list.append(row);
  }
}

function renderRejectedTasters(rejected) {
  const rejectedAlert = byId("rejectedTasterAlert");
  rejectedAlert.classList.toggle("d-none", !rejected.length);
  rejectedAlert.textContent = rejected.length
    ? "Taster meldeten seit ihrem letzten Neustart einen abgelehnten Druck. Zeiten und Taster-Logs prüfen: " +
      rejected.map(t => `${t.letter || t.mac || "unbekannt"} (${!t.online ? "offline – letzter Stand" : t.pending ? "Druck noch im Puffer" : "Zustellung nicht mehr blockiert"})`).join(", ")
    : "";
}

function renderOperatingMode(status) {
  const demo = status.operating_mode === "demo";
  const devices = status.mode_tasters || [];
  const activeRun = status.runs?.[status.current_key];
  const runState = activeRun?.running
    ? "LAUF AKTIV"
    : status.next_run_in_s != null
      ? "LAUF ABGESCHLOSSEN"
      : "LAUF BEREIT";
  const card = byId("operatingModeCard");
  card.classList.toggle("border-warning", demo);
  card.classList.toggle("border-danger", !demo);
  byId("operatingModeTitle").textContent = demo
    ? `DEMOMODUS · Demolauf ${status.current_label?.replace(/^Demo\s+/i, "") || "1"}`
    : `WETTKAMPF FREIGEGEBEN · ${runState}`;
  byId("operatingModeDescription").textContent = demo
    ? "Für einen Demolauf zuerst den Starter drücken; danach zeigen Starter und Bahntaster die Zeiten. Demo-Läufe werden nicht gewertet und beim Freigeben verworfen."
    : runState === "LAUF AKTIV"
      ? "Die offizielle Zeitmessung läuft. Nicht erreichbare oder nicht bestätigende Taster sind unten aufgeführt."
      : runState === "LAUF ABGESCHLOSSEN"
        ? "Der Lauf ist abgeschlossen; der nächste Lauf wird automatisch vorbereitet."
        : "Der nächste offizielle Lauf ist vorbereitet. Nicht erreichbare oder nicht bestätigende Taster sind unten aufgeführt.";
  byId("btnReleaseCompetition").classList.toggle("d-none", !demo);
  byId("endCompetitionCard").classList.toggle("d-none", demo);
  byId("modeTasterStatus").innerHTML = demo
    ? `<span class="text-warning-emphasis">Demo ist aktiv. ${devices.filter(device => device.online).length} Taster online.</span>`
    : devices.length
      ? `<ul class="mb-0 ps-3">${devices.map(device => {
          const label = device.letter || device.mac || "Taster";
          const state = device.acknowledged
            ? "Freigabe bestätigt"
            : device.online
              ? "Bestätigung ausstehend"
              : "offline – übernimmt den Zustand bei Wiederverbindung";
          const firmware = device.mode_supported
            ? ""
            : " · Firmware ohne Moduskennzeichnung; Zeiten dieses Tasters werden nicht übernommen";
          return `<li>${escapeHtml(label)}: ${state}${firmware ? escapeHtml(firmware) : ""}</li>`;
        }).join("")}</ul>`
      : "Noch keine Taster angemeldet.";
}

function renderPressReviewOverview(laneCount, finishCount) {
  const total = laneCount + finishCount;
  const badge = byId("pressReviewBadge");
  badge.classList.toggle("d-none", total === 0);
  badge.textContent = total ? String(total) : "";
  byId("pressReviewSummary").textContent = total
    ? `Tastendrücke prüfen: ${total} ungeklärt`
    : "Keine ungeklärten Tastendrücke.";
}

async function loadRunStatus() {
  const t0 = Date.now();
  runStatus = await apiGet("/api/run-status");
  renderOperatingMode(runStatus);
  renderUnresolvedFinish(runStatus.unresolved_finish_presses || []);
  renderUnresolvedLanes(runStatus.unresolved_lane_presses || []);
  renderParkedPresses(runStatus.parked_lane_presses || [], runStatus.parked_finish_presses || []);
  renderRejectedTasters(runStatus.rejected_tasters || []);
  renderPressReviewOverview(
    (runStatus.unresolved_lane_presses || []).length,
    (runStatus.unresolved_finish_presses || []).length
  );
  const clockSync = runStatus.clock_sync || {};
  const clockSyncNotice = byId("clockSyncNotice");
  clockSyncNotice.classList.toggle("alert-success", !!clockSync.ready);
  clockSyncNotice.classList.toggle("alert-warning", !clockSync.ready);
  clockSyncNotice.textContent = clockSync.message || "Zeitabgleich konnte nicht geprüft werden.";
  if (runStatus.server_now) serverOffsetMs = runStatus.server_now - (t0 + Date.now()) / 2;
  let label = "Server-Lauf: " + (runStatus.current_label ?? "–");
  if (runStatus.start_lockout_remaining_s > 0) {
    label += ` · Start gesperrt: ${Math.ceil(runStatus.start_lockout_remaining_s)} s`;
  }
  if (runStatus.next_run_in_s != null) label += ` · nächster Lauf in ${Math.ceil(runStatus.next_run_in_s)} s`;
  byId("serverRunLabel").textContent = label;
  // Anzeige folgt dem Lauf des Servers, wenn dieser wechselt
  const serverRun = String(runStatus.current_run ?? "");
  const serverKey = String(runStatus.current_key ?? "");
  updateActiveRunOption();
  if (lastServerKey !== null && serverKey !== lastServerKey && serverRun) {
    const sel = byId("laufSelect");
    if ([...sel.options].some(o => o.value === serverRun)) {
      sel.value = serverRun;
      currentRun = serverRun;
      renderLanesTable();
    }
  }
  lastServerKey = serverKey;
  updateClocks();
  syncClockUpdateTimer();
}

function formatMs(ms) {
  if (ms == null) return "–";
  const total = Math.max(0, ms) / 1000;
  if (total < 60) return total.toFixed(2) + " s";
  const m = Math.floor(total / 60);
  return m + ":" + (total - m * 60).toFixed(2).padStart(5, "0");
}

// Zeitspalte: gestoppte Zeit fest anzeigen, sonst laeuft die Uhr seit dem Start mit
function updateClocks() {
  const runKey = String(currentRun) === String(runStatus.current_run)
    ? runStatus.current_key
    : latestAttemptKeyForRun(currentRun);
  const run = runStatus.runs[runKey] || {};
  const now = Date.now() + serverOffsetMs;
  document.querySelectorAll(".lane-time").forEach(td => {
    const lane = td.dataset.lane;
    const stopped = (run.times_ms || {})[lane];
    let text = "–";
    let cls = "lane-time";
    if (stopped != null) {
      text = formatMs(stopped);
      cls += " fw-bold";
    } else if (run.running && td.dataset.active === "1") {
      text = formatMs(now - run.starter_ts);
      cls += " text-primary";
    }
    if (td.textContent !== text) td.textContent = text;
    td.className = cls;
  });
  updateFinishUi(runKey, run);
}

function displayedRunIsActive() {
  if (!currentRun) return false;
  const runKey = String(currentRun) === String(runStatus.current_run)
    ? runStatus.current_key
    : latestAttemptKeyForRun(currentRun);
  return !!runStatus.runs?.[runKey]?.running;
}

function syncClockUpdateTimer() {
  const shouldUpdate = pageIsVisible() && displayedRunIsActive();
  if (shouldUpdate && clockUpdateTimer === null) {
    clockUpdateTimer = setInterval(updateClocks, 50);
  } else if (!shouldUpdate && clockUpdateTimer !== null) {
    clearInterval(clockUpdateTimer);
    clockUpdateTimer = null;
  }
}

function runStatusPollDelay() {
  const serverRunKey = String(runStatus.current_key ?? "");
  const serverRunIsActive = !!runStatus.runs?.[serverRunKey]?.running;
  return displayedRunIsActive() || serverRunIsActive ? 250 : 1000;
}

function scheduleRunStatusPoll(delayMs = 250) {
  if (!pageIsVisible() || runStatusPollInFlight) return;
  clearTimeout(runStatusPollTimer);
  runStatusPollTimer = setTimeout(async () => {
    runStatusPollTimer = null;
    if (!pageIsVisible()) return;
    runStatusPollInFlight = true;
    try {
      await loadRunStatus();
      runStatusPollFailed = false;
    } catch (error) {
      if (!runStatusPollFailed) console.error("Laufstatus konnte nicht aktualisiert werden:", error);
      runStatusPollFailed = true;
    } finally {
      runStatusPollInFlight = false;
      if (pageIsVisible()) scheduleRunStatusPoll(runStatusPollDelay());
    }
  }, delayMs);
}

function setHtmlIfChanged(el, html) {
  if (el._html === html) return;
  el._html = html;
  el.innerHTML = html;
}

// Zieleinlauf: Zuordnung je Bahn, nicht zugeordnete Zeiten, Übertragen-Button und Hinweis bei Abbruch durch den Starter
function updateFinishUi(runKey, run) {
  const fin = run.finish;
  document.querySelectorAll(".finish-cell").forEach(td => {
    const lane = td.dataset.lane;
    const m = fin && fin.matches[lane];
    let html = "";
    if (m) {
      const d = m.delta_ms;
      const diff = d == null ? "ohne Bahnzeit" : (d >= 0 ? "+" : "−") + (Math.abs(d) / 1000).toFixed(2) + " s";
      const level = d == null ? null : limitLevel(Math.abs(d) / 1000, LIMITS.finish.diff);
      const cls = d == null ? "text-primary" : level === "danger" ? "val-danger" : level === "warning" ? "val-warning" : "text-muted";
      html = `<span class="finish-chip" draggable="true" data-index="${m.index}" data-run-key="${escapeHtml(runKey || "")}">${formatMs(fin.times_ms[m.index])}</span> <span class="small ${cls}">(${diff})</span>`
        + ` <button type="button" class="btn btn-sm btn-link p-0 btn-finish-clear" data-lane="${escapeHtml(lane)}" title="Zeit parken">✕</button>`;
    }
    td.dataset.runKey = runKey || "";
    setHtmlIfChanged(td, html);
  });

  const pool = byId("finishPool");
  pool.dataset.runKey = runKey || "";
  const free = fin ? fin.unassigned : [];
  setHtmlIfChanged(pool, fin
    ? `<div class="small text-muted mb-1">Geparkte Zieleinlauf-Zeiten – per Drag &amp; Drop auf die Spalte „Zieleinlauf“ einer Bahn ziehen. Zugeordnete Zeiten lassen sich auf andere Bahnen oder hierher zurückziehen.</div>`
      + free.map(i => `<span class="finish-chip" draggable="true" data-index="${i}" data-run-key="${escapeHtml(runKey || "")}">${formatMs(fin.times_ms[i])}</span>`).join("")
      + (free.length ? "" : `<span class="small text-muted">keine</span>`)
    : "");

  // Übertragen: jedes Mal eine neue Laufversion (z. B. 5/2, 5/3); nicht zugeordnete Bahnen behalten ihre gestoppte Zeit
  const matches = fin ? Object.entries(fin.matches) : [];
  const versions = run.adopted || [];
  let transfer = "";
  if (matches.length || versions.length) {
    transfer = `<button type="button" class="btn btn-sm btn-primary btn-finish-transfer"${matches.length ? "" : " disabled"}>`
      + `Als neue Laufversion übertragen</button>`
      + (versions.length ? ` <button type="button" class="btn btn-sm btn-outline-secondary btn-finish-undo">Letzte Version zurücknehmen</button>` : "")
      + `<span class="small text-muted ms-2">${matches.length} Bahn(en) zugeordnet, übrige mit gestoppter Zeit`
      + (versions.length ? ` · übertragen: ${versions.map(v => escapeHtml(v.label)).join(", ")}` : "") + `</span>`;
  }
  const box = byId("finishTransfer");
  box.dataset.runKey = runKey || "";
  setHtmlIfChanged(box, transfer);

  let notice = "";
  if (run.stopped_by_starter) {
    const missing = [...document.querySelectorAll('.lane-time[data-active="1"]')]
      .filter(td => (run.times_ms || {})[td.dataset.lane] == null).map(td => td.dataset.lane);
    notice = `<div class="alert alert-warning py-1 px-2 small mb-2">Lauf ${escapeHtml(String(runKey))} wurde durch erneutes Drücken des Starters beendet.`
      + (missing.length ? ` Keine Zeit: Bahn ${missing.join(", ")}.` : "") + `</div>`;
  }
  setHtmlIfChanged(byId("runNotice"), notice);

  // Startabweichung: Bahntaster, die rund um den Start gedrueckt wurden (negativ = vor dem Start)
  const dev = Object.entries(run.start_deviation || {}).sort((a, b) => Number(a[0]) - Number(b[0]));
  const devBadge = byId("startDeviationCount");
  devBadge.textContent = dev.length ? String(dev.length) : "";
  devBadge.classList.toggle("d-none", !dev.length);
  setHtmlIfChanged(byId("startDeviationBody"), dev.length
    ? `<table class="table table-sm mb-0"><thead><tr><th>Bahn</th><th>Abweichung zum Start</th></tr></thead><tbody>`
      + dev.map(([lane, ms]) => `<tr><td>${escapeHtml(lane)}</td><td>${ms > 0 ? "+" : ms < 0 ? "−" : ""}${(Math.abs(ms) / 1000).toFixed(3)} s `
        + `<span class="text-muted small">(${ms < 0 ? "vor" : "nach"} dem Starter)</span></td></tr>`).join("")
      + `</tbody></table>`
    : `<span class="text-muted small">Keine Abweichung in diesem Lauf.</span>`);
}

document.addEventListener("dragstart", ev => {
  const chip = ev.target.closest && ev.target.closest(".finish-chip");
  if (!chip) return;
  ev.dataTransfer.setData("application/x-finish", JSON.stringify({ runKey: chip.dataset.runKey, index: Number(chip.dataset.index) }));
});

// Der Bereich der geparkten Zeiten nimmt Zeiten zurück
(function () {
  const pool = byId("finishPool");
  pool.addEventListener("dragover", ev => {
    if (!ev.dataTransfer.types.includes("application/x-finish")) return;
    ev.preventDefault();
    pool.classList.add("drop-hover");
  });
  pool.addEventListener("dragleave", () => pool.classList.remove("drop-hover"));
  pool.addEventListener("drop", ev => {
    ev.preventDefault();
    pool.classList.remove("drop-hover");
    let data;
    try { data = JSON.parse(ev.dataTransfer.getData("application/x-finish")); } catch (e) { return; }
    if (data && data.runKey) assignFinish(data.runKey, "park", data.index);
  });
})();

async function assignFinish(runKey, lane, index) {
  try {
    await apiPost("/api/finish/assign", { run_key: runKey, lane: String(lane), index });
    await loadRunStatus();
  } catch (e) {
    alert("Zuordnung fehlgeschlagen: " + e.message);
  }
}

async function transferFinish(runKey, undo) {
  try {
    await apiPost("/api/finish/transfer", { run_key: runKey, undo: !!undo });
    await loadRunStatus();
  } catch (e) {
    alert("Übertragen fehlgeschlagen: " + e.message);
  }
}

document.addEventListener("click", ev => {
  const clear = ev.target.closest(".btn-finish-clear");
  if (clear) assignFinish(clear.closest(".finish-cell").dataset.runKey, clear.dataset.lane, null);
  const box = byId("finishTransfer");
  if (ev.target.closest(".btn-finish-transfer")) transferFinish(box.dataset.runKey, false);
  if (ev.target.closest(".btn-finish-undo")) transferFinish(box.dataset.runKey, true);
});

function latestAttemptKeyForRun(run) {
  const runStr = String(run);
  const latestAttempt = attemptNumberForRun(run);
  return latestAttempt > 1 ? `${runStr}/${latestAttempt}` : runStr;
}

function attemptNumberForRun(run) {
  const runStr = String(run);
  let latestAttempt = 0;
  Object.keys(runStatus.runs || {}).forEach(key => {
    const [baseRun, attemptText] = key.split("/");
    if (baseRun !== runStr) return;
    const attempt = attemptText ? Number(attemptText) : 1;
    if (attempt > latestAttempt) latestAttempt = attempt;
  });
  return latestAttempt;
}

// TESTBEREICH: Tastendruck ohne echten Taster ausloesen (spaeter entfernen)
function renderTestButtons() {
  const box = byId("testButtons");
  box.innerHTML = "";
  const mk = (label, cls, handler) => {
    const b = document.createElement("button");
    b.className = "btn btn-sm " + cls;
    b.textContent = label;
    b.addEventListener("click", handler);
    box.appendChild(b);
  };
  const press = async (lane) => {
    const msg = byId("testMessage");
    try {
      await apiPost("/api/triggers", { test_lane: lane });
      msg.textContent = `Bahn/Starter „${lane}“ gedrückt.`;
      msg.className = "small mt-2 text-success";
    } catch (e) {
      msg.textContent = `„${lane}“: ${e.message}`;
      msg.className = "small mt-2 text-danger";
    }
    loadRunStatus().catch(() => {});
  };
  mk("Start", "btn-success", () => press("starter"));
  const testLanes = startcards.synthetic
    ? startcards.synthetic_lanes || []
    : Array.from({ length: maxLane }, (_, index) => index + 1);
  for (const lane of testLanes) {
    mk("Bahn " + lane, "btn-outline-primary", () => press(String(lane)));
  }
  mk("Messung zurücksetzen", "btn-outline-danger", async () => {
    await apiPost("/api/test/reset-run", {}).catch(() => {});
    byId("testMessage").textContent = "Messung des Server-Laufs zurückgesetzt.";
    byId("testMessage").className = "small mt-2 text-muted";
    loadRunStatus().catch(() => {});
  });
}

function renderButtonList() {
  const container = byId("tasterList");
  container.innerHTML = "";

  buttons.forEach(btn => {
    const div = document.createElement("div");
    div.className = "taster-card";
    div.draggable = true;
    div.dataset.buttonId = btn.id;

    const slotInfo = getSlotForButton(btn.id);
    let slotLabel = "–";
    if (slotInfo.slot) {
      slotLabel = slotInfo.slot + (slotInfo.role.endsWith("pending") ? " (Bereitschaft)" : " (aktiv)");
    } else if (btn.role === "starter") {
      slotLabel = "STARTER (aktiv)";
    } else if (btn.role === "finish") {
      slotLabel = "ZIELEINLAUF (aktiv)";
    } else if (btn.role === "info") {
      slotLabel = "INFO (aktiv)";
    } else if (btn.pending_lane === "starter") {
      slotLabel = "STARTER (Bereitschaft)";
    } else if (btn.pending_lane === "ziel") {
      slotLabel = "ZIELEINLAUF (Bereitschaft)";
    }

    const letter = btn.letter || "?";
    const assigned = btn.role === "starter" || btn.role === "finish" || btn.role === "info" ||
      (btn.role === "bahn" && btn.lane != null);
    const inUse = assigned || !!btn.pending_lane || !!slotInfo.slot;
    if (inUse) div.classList.add("in-use");
    const lvl = tasterLevel(btn, assigned);
    if (lvl) div.classList.add("lvl-" + lvl);
    const unassignHtml = assigned
      ? `<button class="btn btn-sm btn-outline-secondary btn-unassign" data-lane="${btn.role === "starter" ? "starter" : btn.role === "finish" ? "ziel" : btn.role === "info" ? "info" : escapeHtml(String(btn.lane))}">Entfernen</button>`
      : "";
    div.innerHTML = `
      <div class="taster-header">
        <span>Taster ${escapeHtml(letter)}</span>
        ${unassignHtml}
        <span class="taster-badge">${escapeHtml(slotLabel)}</span>
      </div>
      <div class="taster-mac">${escapeHtml(btn.name ? btn.name + " · " + btn.mac : btn.mac)}${btn.ssid ? ` · WLAN: ${escapeHtml(btn.ssid)}` : ""}</div>
      <div class="small mt-1 text-muted">
        ${vitalsHtml(btn)}
      </div>
    `;
    div.addEventListener("dragstart", ev => {
      div.classList.add("dragging");
      ev.dataTransfer.setData("text/plain", btn.id);
    });
    div.addEventListener("dragend", () => div.classList.remove("dragging"));

    container.appendChild(div);
  });
}

function attachDropTargets() {
  const targets = document.querySelectorAll(".drop-target");
  targets.forEach(target => {
    if (target._hasDropHandlers) return;
    target._hasDropHandlers = true;

    target.addEventListener("dragover", ev => { ev.preventDefault(); target.classList.add("drop-hover"); });
    target.addEventListener("dragleave", () => target.classList.remove("drop-hover"));
    target.addEventListener("drop", ev => {
      ev.preventDefault();
      target.classList.remove("drop-hover");
      const btnId = ev.dataTransfer.getData("text/plain");
      const lane = target.getAttribute("data-lane");
      if (!lane) return;
      // Zuordnung auf dem Server speichern, danach Serverstand neu laden
      const btn = findButtonById(btnId);
      if (btn && btn.mac) {
        apiPost("/api/assign", { mac: btn.mac, lane: laneArg(lane) })
          .then(() => loadButtons())
          .catch(e => alert("Zuordnung speichern fehlgeschlagen: " + e.message));
      } else {
        assignButtonToLane(btnId, Number(lane));
      }
    });
  });
}

function assignButtonToLane(buttonId, lane) {
  if (!laneAssignments[lane]) return;

  // remove from all lanes
  for (let b = 1; b <= maxLane; b++) {
    if (laneAssignments[b].active === buttonId) laneAssignments[b].active = null;
    if (laneAssignments[b].pending === buttonId) laneAssignments[b].pending = null;
  }

  const a = laneAssignments[lane];
  if (!a.active) a.active = buttonId;
  else if (a.active !== buttonId) a.pending = buttonId;

  renderButtonList();
  renderLanesTable();
}

// -----------------------------
// Lanes Table
// -----------------------------
function rowsForCurrentRun() {
  if (!currentRun) return [];
  const runStr = String(currentRun);
  return (startcards.rows || []).filter(r => String(r["Lauf"] ?? r["lauf"] ?? "").trim() === runStr);
}

function laneNumbersForTable() {
  if (!startcards.synthetic) {
    return Array.from({ length: maxLane }, (_, index) => index + 1);
  }

  const lanes = new Set(
    (startcards.synthetic_lanes || [])
      .map(Number)
      .filter(lane => Number.isInteger(lane) && lane >= 1 && lane <= maxLane)
  );
  for (let lane = 1; lane <= maxLane; lane++) {
    const assignment = laneAssignments[lane] || {};
    if (assignment.active || assignment.pending) lanes.add(lane);
  }
  for (let lane = 1; lane <= maxLane; lane++) {
    if (!lanes.has(lane)) {
      lanes.add(lane);
      break;
    }
  }
  return [...lanes].sort((a, b) => a - b);
}

function renderLanesTable() {
  const tbody = byId("bahnenTableBody");
  tbody.innerHTML = "";

  const runRows = rowsForCurrentRun();

  // map lane->row (one per lane)
  const byLane = {};
  runRows.forEach(r => {
    const laneVal = (r["Bahn"] ?? r["bahn"] ?? "").toString().trim();
    const ln = parseInt(laneVal, 10);
    if (!isNaN(ln) && ln >= 1) byLane[ln] = r;
  });

  for (let b = 1; b <= maxLane; b++) {
    const r = byLane[b];
    const tr = document.createElement("tr");
    if (!r) tr.classList.add("lane-inactive");

    const name = r ? displayPersonName(r["Name"] ?? r["name"] ?? "–") : "–";
    const startnr = r ? (r["Startnummer"] ?? r["startnummer"] ?? "–") : "–";
    const disz = r ? (r["Disziplin"] ?? r["disziplin"] ?? "–") : "–";

    const assign = laneAssignments[b] || { active: null, pending: null };
    const activeBtn = assign.active ? findButtonById(assign.active) : null;
    const pendingBtn = assign.pending ? findButtonById(assign.pending) : null;

    let tasterHtml = mobileTasterChoice(b, "kein Taster");
    let laneLevel = "";
    if (activeBtn || pendingBtn) {
      let main = activeBtn ? (activeBtn.letter || "?") : (pendingBtn.letter || "?");
      let extra = "";
      if (activeBtn && pendingBtn && pendingBtn.id !== activeBtn.id) {
        extra = ` <span class="text-warning">(Bereitschaft: ${escapeHtml(pendingBtn.letter || "?")})</span>${pendingActionsHtml(b, pendingBtn.mac)}`;
      }
      const shown = activeBtn || pendingBtn;
      laneLevel = tasterLevel(shown, true);
      const warnings = vitalWarningsHtml(shown);
      tasterHtml = `<div class="taster-assigned"><strong>Taster ${escapeHtml(main)}</strong>${extra}${warnings ? `<div class="small">${warnings}</div>` : ""}</div>`;
      if (activeBtn) tasterHtml += mobileTasterChoice(b, "", activeBtn, pendingBtn);
    }

    tr.innerHTML = `
      <td>${b}</td>
      <td>${escapeHtml(name)}</td>
      <td>${escapeHtml(startnr)}</td>
      <td>${escapeHtml(disz)}</td>
      <td><div class="drop-target${laneLevel ? " lvl-" + laneLevel : ""}" data-lane="${b}">${tasterHtml}</div></td>
      <td class="lane-time" data-lane="${b}" data-active="${r ? 1 : 0}">–</td>
      <td class="finish-cell small" data-lane="${b}"></td>
    `;
    const finishCell = tr.querySelector(".finish-cell");
    finishCell.addEventListener("dragover", ev => {
      if (!ev.dataTransfer.types.includes("application/x-finish")) return;
      ev.preventDefault();
      finishCell.classList.add("drop-hover");
    });
    finishCell.addEventListener("dragleave", () => finishCell.classList.remove("drop-hover"));
    finishCell.addEventListener("drop", ev => {
      ev.preventDefault();
      finishCell.classList.remove("drop-hover");
      let data;
      try { data = JSON.parse(ev.dataTransfer.getData("application/x-finish")); } catch (e) { return; }
      if (data && data.runKey) assignFinish(data.runKey, b, data.index);
    });
    tbody.appendChild(tr);
  }

  const selectedRunKey = String(currentRun) === String(runStatus.current_run)
    ? runStatus.current_key
    : latestAttemptKeyForRun(currentRun);
  if (!currentRun) {
    byId("bahnenFooter").textContent = "Keine Laufdaten geladen.";
  } else if (startcards.synthetic) {
    const laneCount = startcards.synthetic_lanes?.length || 0;
    const laneLabel = laneCount === 1 ? "Bahn" : "Bahnen";
    byId("bahnenFooter").textContent =
      `Demolauf ${selectedRunKey || currentRun}: ${laneCount} fiktive ${laneLabel} mit Tastern.`;
  } else {
    byId("bahnenFooter").textContent =
      `Lauf ${selectedRunKey || currentRun}: ${runRows.length} Startkarten-Zeilen (nicht belegte Bahnen sind inaktiv).`;
  }

  attachDropTargets();
  updateClocks();
  syncClockUpdateTimer();
}

// -----------------------------
// System status
// -----------------------------
async function refreshSystemStatus() {
  const s = await apiGet("/api/system-status");
  byId("sysHostname").textContent = s.hostname || "–";
  byId("sysUptime").textContent = s.uptime || "–";
  byId("sysLoad").textContent = (s.load_avg && s.load_avg.length >= 3)
    ? `${s.load_avg[0].toFixed(2)} / ${s.load_avg[1].toFixed(2)} / ${s.load_avg[2].toFixed(2)}`
    : "–";
  byId("sysCpu").textContent = (s.cpu_percent != null) ? s.cpu_percent.toFixed(1) + " %" : "–";
  if (s.mem) byId("sysMem").textContent = `${(s.mem.used/1024/1024).toFixed(1)} / ${(s.mem.total/1024/1024).toFixed(1)} MiB (${s.mem.percent.toFixed(1)} %)`;
  else byId("sysMem").textContent = "–";
  if (s.disk) byId("sysDisk").textContent = `${(s.disk.used/1024/1024/1024).toFixed(1)} / ${(s.disk.total/1024/1024/1024).toFixed(1)} GiB (${s.disk.percent.toFixed(1)} %)`;
  else byId("sysDisk").textContent = "–";
  byId("svcStatus").textContent = (s.services && s.services.stoppuhr) ? s.services.stoppuhr : "–";

  byId("statusLastRefresh").textContent = "Letzte Aktualisierung: " + new Date().toLocaleTimeString();
  await refreshCluster().catch(() => {});
}

function fmtDuration(s) {
  if (s == null) return "–";
  const d = Math.floor(s / 86400), h = Math.floor(s % 86400 / 3600), m = Math.floor(s % 3600 / 60);
  return (d ? d + " d " : "") + h + " h " + m + " min";
}

function nodeCardHtml(n, label) {
  if (!n.reachable) {
    return `<div class="col-md-6"><div class="border border-danger rounded p-2">
      <strong>${escapeHtml(label)}</strong> <span class="badge text-bg-danger">nicht erreichbar</span>
      <div class="small text-muted">${escapeHtml(n.peer_ip || "")}</div></div></div>`;
  }
  const ips = Object.entries(n.ips || {}).map(([i, a]) => `${escapeHtml(i)}: ${escapeHtml(a)}`).join(", ") || "–";
  const rd = n.redis || {};
  const redisText = rd.role === "master" ? `Hauptbestand (Kopien: ${rd.replicas})`
    : rd.role === "slave" ? `Kopie (${rd.link === "up" ? "synchron" : "NICHT synchron"})` : "nicht erreichbar";
  const work = n.has_vip ? `<span class="badge text-bg-success">arbeitet</span>` : `<span class="badge text-bg-secondary">Bereitschaft</span>`;
  const rc = n.last_role_change ? `${escapeHtml(n.last_role_change.state)} um ${new Date(n.last_role_change.ts).toLocaleTimeString()}` : "–";
  const hot = n.cpu_temp != null && n.cpu_temp >= 70 ? ' class="text-danger fw-bold"' : "";
  return `<div class="col-md-6"><div class="border rounded p-2">
    <strong>${escapeHtml(label)}</strong> ${work}
    <div class="small">Hostname: ${escapeHtml(n.hostname)}</div>
    <div class="small">WLAN: ${escapeHtml(n.wifi_ssid || "–")}</div>
    <div class="small">IP: ${ips}</div>
    <div class="small">Server-Adresse (VIP): ${n.has_vip ? escapeHtml(n.vip) : "nicht hier"}</div>
    <div class="small">Stoppuhr-Dienst: ${n.stoppuhr_active ? "läuft" : "gestoppt"}</div>
    <div class="small">Daten: ${redisText}</div>
    <div class="small">Letzter Wechsel: ${rc}</div>
    <div class="small"${hot}>CPU ${n.cpu_percent.toFixed(0)} % · ${n.cpu_temp != null ? n.cpu_temp + " °C" : "– °C"} · RAM ${n.mem_percent.toFixed(0)} % · Disk ${n.disk_percent.toFixed(0)} %</div>
    <div class="small">Laufzeit: ${fmtDuration(n.uptime_s)}</div></div></div>`;
}

async function refreshCluster() {
  const c = await apiGet("/api/cluster-status");
  clusterInfo = c;
  updatePiTargets();
  // Antwortet plötzlich ein anderer Pi unter derselben Adresse (Übernahme oder Rückwechsel), Seite neu laden
  if ((c.self?.kind || "") !== (document.body.dataset.node || "")) { location.reload(); return; }
  const takeover = byId("takeoverText");
  if (takeover && document.body.dataset.node === "bad") {
    takeover.textContent = c.peer?.reachable
      ? "Der Koffer-Pi ist wieder erreichbar. Diese Seite wechselt gleich automatisch zurück."
      : "Der Koffer-Pi ist nicht erreichbar. Diese Seite wechselt automatisch zurück, sobald er wieder online ist.";
  }
  const badge = byId("activePiBadge");
  const card = byId("clusterCard");
  if (!c.two_pi) { badge.classList.add("d-none"); card.classList.add("d-none"); return; }
  const label = n => `${n.kind === "bad" ? "Bad-Pi" : n.kind === "koffer" ? "Koffer-Pi" : "Pi"} (${n.hostname || n.peer_ip || "?"})`;
  const warn = !c.peer.reachable || (c.peer.redis && c.peer.redis.role === "slave" && c.peer.redis.link !== "up");
  badge.textContent = c.active_hostname
    ? "Aktiv: " + (c.active_kind === "bad" ? "Bad-Pi" : c.active_kind === "koffer" ? "Koffer-Pi" : c.active_hostname)
    : "Aktiver Pi unbekannt";
  badge.className = "badge " + (!c.active_hostname ? "text-bg-danger" : warn ? "text-bg-warning" : "text-bg-success");
  card.classList.remove("d-none");
  byId("clusterSummary").innerHTML = !c.peer.reachable
    ? `<span class="text-danger">Partner-Pi nicht erreichbar – keine Sicherung, bitte prüfen.</span>`
    : warn ? `<span class="text-warning">Kopie noch nicht synchron.</span>` : `<span class="text-success">Beide Pis erreichbar, Daten synchron.</span>`;
  byId("clusterNodes").innerHTML = nodeCardHtml(c.self, label(c.self) + " – dieser Server") + nodeCardHtml(c.peer, label(c.peer));
  const w = Object.entries(c.tasters_per_wifi || {}).map(([s, n]) => `${s}: ${n}`).join(" · ");
  byId("clusterWifi").textContent = w ? "Taster online je WLAN: " + w : "Keine Taster online.";
}

// -----------------------------
// Init
// -----------------------------
async function init() {
  document.addEventListener("visibilitychange", () => {
    if (pageIsVisible()) {
      if (runStatusPollingEnabled) scheduleRunStatusPoll(0);
    } else {
      clearTimeout(runStatusPollTimer);
      runStatusPollTimer = null;
    }
    syncClockUpdateTimer();
  });

  const versionLoad = apiGet("/api/version").then(v => {
    byId("appVersion").textContent = v.version || "–";
  }).catch(() => {});
  const startcardsLoad = loadStartcardsFromBackend().catch(() => {
    updateStartcardsStatusLine();
    updateSetupPlacement();
  });
  await Promise.all([versionLoad, loadSettingsIntoUI(), startcardsLoad]);
  loadClientIp().catch(e => showClientIpError(e.message));

  byId("laufSelect").addEventListener("change", (e) => {
    currentRun = e.target.value;
    renderLanesTable();
  });

  byId("btnSetRun").addEventListener("click", async () => {
    const run = byId("laufSelect").value;
    if (!run) return;
    const nextAttempt = attemptNumberForRun(run) + 1;
    const attemptLabel = nextAttempt === 1 ? String(run) : `${run}/${nextAttempt}`;
    if (!confirm(`Lauf ${run} als neue Version ${attemptLabel} vorbereiten?\nBisherige Zeiten bleiben erhalten. Der Start ist erst nach Ablauf der Stopp-Sperre möglich.`)) return;
    try {
      await apiPost("/api/current-run", { run: Number(run) });
      currentRun = run;
      await loadRunStatus();
      renderLanesTable();
      alert(`Lauf ${runStatus.current_key} vorbereitet. Start in ${Math.ceil(runStatus.start_lockout_remaining_s || 0)} Sekunden möglich.`);
    } catch (e) {
      alert("Vorbereiten fehlgeschlagen: " + e.message);
    }
  });

  byId("btnReloadStartcards").addEventListener("click", async () => {
    byId("startcardsStatus").textContent = "Status: lade Startkarten…";
    byId("startcardsStatus").classList.remove("text-danger");
    try {
      const baseUrl = getStartcardsBaseUrl();
      const suffix = byId("suffixInput").value.trim();
      await apiPost("/api/startcards/reload", { base_url: baseUrl, suffix: suffix });
      await loadSettingsIntoUI();
      await loadStartcardsFromBackend();
    } catch (e) {
      byId("startcardsStatus").textContent = "Status: Fehler: " + e.message;
      byId("startcardsStatus").classList.add("text-danger");
    }
  });

  byId("btnSaveStartcardsSettings").addEventListener("click", async () => {
    try {
      await apiPost("/api/settings", {
        startcards_base_url: getStartcardsBaseUrl(),
        startcards_suffix: byId("suffixInput").value.trim()
      });
      byId("startcardsStatus").textContent = "Startkarten-Adresse gespeichert.";
      byId("startcardsStatus").classList.remove("text-danger");
    } catch (e) {
      byId("startcardsStatus").textContent = "Speichern fehlgeschlagen: " + e.message;
      byId("startcardsStatus").classList.add("text-danger");
    }
  });

  initSleepControls();

  byId("manualWakeButtons").addEventListener("click", handleManualWake);

  byId("btnUseClientIp").addEventListener("click", () => {
    if (!clientIp) {
      showClientIpError("Die IP-Adresse ist noch nicht verfügbar.");
      return;
    }
    byId("baseUrlInputSettings").value = clientIp;
    showClientIpError("");
  });

  byId("starterIsFinishQuick").addEventListener("change", async ev => {
    try {
      await apiPost("/api/settings", { starter_is_finish: ev.target.checked });
      await loadSettingsIntoUI();
    } catch (e) {
      alert("Speichern fehlgeschlagen: " + e.message);
      await loadSettingsIntoUI();
    }
  });

  byId("btnRangeTest").addEventListener("click", async () => {
    const on = byId("btnRangeTest").textContent.includes("starten");
    try {
      await apiPost("/api/settings", { range_test_letter: byId("rangeTestLetter").value, range_test_on: on });
    } catch (e) {
      alert("Funktest: " + e.message);
    }
    await loadSettingsIntoUI();
  });

  byId("tasterSoundsInput").addEventListener("change", event => updateTasterSounds(event.currentTarget));

  byId("btnSaveSettings").addEventListener("click", async () => {
    try {
      const baseUrl = getStartcardsBaseUrl();
      const suffix = byId("suffixInput").value.trim();
      await apiPost("/api/settings", {
        startcards_base_url: baseUrl,
        startcards_suffix: suffix,
        auto_next_run_s: byId("autoNextInput").value,
        stop_lockout_s: byId("stopLockoutInput").value,
        shutdown_grace_s: byId("shutdownGraceInput").value,
        starter_is_finish: byId("starterIsFinishInput").checked,
        low_battery_pct: byId("lowBatteryPctInput").value,
        ...batterySettingsPayload(),
        alert_beep_yellow: byId("alertBeepYellow").checked,
        alert_beep_red: byId("alertBeepRed").checked,
        alert_red_len_s: byId("alertRedLenInput").value,
        alert_red_every_s: byId("alertRedEveryInput").value,
        charger_wake_pins: byId("chargerWakePinsInput").value,
        charger_wake_order: byId("chargerWakeOrderInput").value,
        charger_wake_ms: byId("chargerWakeMsInput").value,
        charger_wake_gap_ms: byId("chargerWakeGapInput").value,
        charger_ota_hold_s: byId("chargerOtaHoldInput").value
      });
      // mirror to main tab
      await loadSettingsIntoUI();
      const msg = byId("settingsSavedMsg");
      msg.classList.remove("d-none");
      setTimeout(() => msg.classList.add("d-none"), 1500);
    } catch (e) {
      alert("Speichern fehlgeschlagen: " + e.message);
    }
  });

  const endCompetition = async event => {
    const shutdownTasters = event.currentTarget.id === "btnEndCompetition";
    const confirmed = window.confirm(
      "Wettkampf wirklich beenden?\n\n" +
      "Startkarten, Laufzeiten und Ergebnisse werden gelöscht. " +
      (shutdownTasters
        ? "Taster-Zuordnungen werden gelöscht und erreichbare Taster schalten sich aus."
        : "Taster, Buchstaben und Zuordnungen bleiben erhalten.")
    );
    if (!confirmed) return;

    const defaultName = "Wettkampf " + new Date().toLocaleDateString("de-DE");
    const nameInput = window.prompt(
      "Unter welchem Namen soll der Wettkampf im Archiv gespeichert werden?\n" +
      "(Leer lassen = ohne Archivierung beenden; bei offenen oder bereits geklärten Drücken wird automatisch archiviert. Abbrechen = nicht beenden.)",
      defaultName
    );
    if (nameInput === null) return;

    const buttons = [byId("btnEndCompetition"), byId("btnEndCompetitionKeepTasters")];
    buttons.forEach(button => { button.disabled = true; });
    try {
      const result = await apiPost("/api/competition/end", {
        name: nameInput.trim(),
        shutdown_tasters: shutdownTasters
      });
      tasterSoundsRevision++;
      byId("tasterSoundsInput").checked = true;
      startcards = { rows: [], max_lane: 0, runs: [], source_url: null, last_fetch_ts: null, error: null };
      currentRun = null;
      maxLane = 10;
      byId("maxLaneLabel").textContent = String(maxLane);
      updateRunSelect([]);
      updateStartcardsStatusLine();
      resetSetupPlacement();
      await Promise.all([loadButtons(), loadRunStatus()]);
      alert(
        `Wettkampf beendet${result.archive_id ? ` und im Archiv gespeichert${result.automatic_archive ? ` als „${result.archive_name}“` : ""}` : ""}. ` +
        (result.shutdown_tasters
          ? `Der Abschaltbefehl ist ${result.shutdown_grace_s} Sekunden aktiv.`
          : "Taster, Buchstaben und Zuordnungen bleiben erhalten.")
      );
    } catch (e) {
      alert("Wettkampf konnte nicht beendet werden: " + e.message);
    } finally {
      buttons.forEach(button => { button.disabled = false; });
    }
  };
  byId("btnEndCompetition").addEventListener("click", endCompetition);
  byId("btnEndCompetitionKeepTasters").addEventListener("click", endCompetition);

  byId("btnReleaseCompetition").addEventListener("click", async event => {
    if (runStatus.operating_mode !== "demo") return;
    const confirmed = window.confirm(
      "Wettkampf wirklich freigeben?\n\n" +
      "Der aktuelle Demolauf und alle Demodaten werden verworfen. " +
      "Ab jetzt werden Tastendrücke als offizielle Wettkampfzeiten erfasst."
    );
    if (!confirmed) return;

    const button = event.currentTarget;
    button.disabled = true;
    try {
      const requestId = globalThis.crypto?.randomUUID
        ? globalThis.crypto.randomUUID()
        : `${Date.now()}-${Math.random().toString(16).slice(2)}`;
      const result = await apiPost("/api/mode/release", {
        request_id: requestId,
        expected_session_id: runStatus.mode_session_id
      });
      await loadRunStatus();
      const warnings = [];
      if (result.offline_tasters?.length) {
        warnings.push(`${result.offline_tasters.length} Taster sind offline.`);
      }
      if (result.unsupported_tasters?.length) {
        warnings.push(`${result.unsupported_tasters.length} Taster benötigen eine Firmware mit Moduskennzeichnung.`);
      }
      alert(
        "Wettkampf freigegeben. Der erste offizielle Lauf ist vorbereitet." +
        (warnings.length ? `\n\nAchtung: ${warnings.join(" ")}` : "")
      );
    } catch (error) {
      alert("Wettkampf konnte nicht freigegeben werden: " + error.message);
    } finally {
      button.disabled = false;
    }
  });

  byId("btnClearStarter").addEventListener("click", () => unassignLane("starter"));
  byId("btnClearFinish").addEventListener("click", () => unassignLane("ziel"));
  byId("btnFwDeploy").addEventListener("click", deployFirmware);
  byId("btnPiDeploy_self").addEventListener("click", () => deployPi("self"));
  byId("btnPiDeploy_peer").addEventListener("click", () => deployPi("peer"));
  byId("btnSdBackup_self").addEventListener("click", () => startSdBackup("self"));
  byId("btnSdBackup_peer").addEventListener("click", () => startSdBackup("peer"));
  byId("sdBackupTarget_self").addEventListener("change", () => updateSdBackupButton("self"));
  byId("sdBackupTarget_peer").addEventListener("change", () => updateSdBackupButton("peer"));
  byId("btnPiReload").addEventListener("click", () => refreshPiUpdate().catch(e => alert("Versionen laden fehlgeschlagen: " + e.message)));
  byId("btnFwReload").addEventListener("click", () => refreshFirmware().catch(e => alert("Firmware laden fehlgeschlagen: " + e.message)));
  byId("btnFwCancel").addEventListener("click", async () => {
    await apiPost("/api/firmware/cancel").catch(() => {});
    await refreshFirmware().catch(() => {});
  });
  byId("settings-tab").addEventListener("shown.bs.tab", () => {
    refreshFirmware().catch(() => {});
    refreshPiUpdate().catch(e => {
      const err = byId("piError_self");
      err.textContent = "Versionen konnten nicht geladen werden: " + e.message;
      err.classList.remove("d-none");
    });
    refreshSdBackups();
    refreshWifi().catch(() => {});
    refreshNames().catch(() => {});
    refreshAccount().catch(() => {});
    refreshChargerFw().catch(() => {});
  });
  byId("btnWifiSave").addEventListener("click", saveWifi);
  byId("btnNamesSave").addEventListener("click", saveNames);
  byId("btnNamesDefaults").addEventListener("click", fillNameDefaults);
  byId("btnChargerFwUpload").addEventListener("click", uploadChargerFw);
  byId("btnChargerFwDeploy").addEventListener("click", deployChargerFw);
  byId("btnChargerFwReload").addEventListener("click", () => refreshChargerFw().catch(e => alert("Versionen laden fehlgeschlagen: " + e.message)));
  byId("btnChargerFwClear").addEventListener("click", async () => {
    await fetch("/api/charger-firmware", { method: "DELETE" }).catch(() => {});
    refreshChargerFw().catch(() => {});
  });
  byId("btnWifiForce").addEventListener("click", forceWifi);
  byId("btnAccountSave").addEventListener("click", saveAccount);
  byId("btnLogout").addEventListener("click", logout);
  byId("vitals-tab").addEventListener("shown.bs.tab", () => {
    refreshVitals()
      .catch(() => {})
      .finally(() => refreshLongtermVitals().catch(() => {}));
  });
  byId("sensorAlerts").addEventListener("click", muteAlert);
  byId("chargerAlerts").addEventListener("click", muteAlert);
  byId("vitals-tab").addEventListener("shown.bs.tab", () => refreshSystemStatus().catch(() => {}));
  byId("vitalsHours").addEventListener("change", () => {
    if (vitalsEnd !== null) {
      const [lo, hi] = vitalsEndBounds();
      vitalsEnd = Math.max(lo, Math.min(hi, vitalsEnd));
    }
    refreshVitals().catch(() => {});
  });
  byId("vitalsEarlier").addEventListener("click", () => panVitals(-1));
  byId("vitalsLater").addEventListener("click", () => panVitals(1));
  byId("vitalsNow").addEventListener("click", () => { vitalsEnd = null; refreshVitals().catch(() => {}); });
  byId("vitalsLive").addEventListener("click", () => { vitalsArchive = null; vitalsEnd = null; refreshVitals().catch(() => {}); });
  const longtermEnd = new Date(), longtermStart = new Date(longtermEnd);
  longtermStart.setDate(longtermStart.getDate() - 6);
  byId("longtermFrom").value = localDateValue(longtermStart);
  byId("longtermTo").value = localDateValue(longtermEnd);
  byId("longtermMac").addEventListener("change", updateLongtermDownload);
  byId("longtermShow").addEventListener("click", showLongtermVitals);
  byId("archive-tab").addEventListener("shown.bs.tab", () => refreshArchive().catch(e => { byId("archiveList").textContent = "Fehler: " + e.message; }));
  window.addEventListener("resize", () => { if (vitalsData) drawVitals(); drawLongtermVitals(); });
  setInterval(() => {
    if (pageIsVisible() && byId("vitals").classList.contains("active")) refreshVitals().catch(() => {});
  }, 10000);
  setInterval(() => {
    if (!pageIsVisible()) return;
    if (byId("settings").classList.contains("active")) {
      refreshFirmware().catch(() => {});
      refreshWifi().catch(() => {});
      refreshNames().catch(() => {});
    }
  }, 5000);
  setInterval(() => {
    if (!pageIsVisible()) return;
    if (byId("settings").classList.contains("active")) {
      refreshTasterSounds().catch(e => {
        byId("tasterSoundsStatus").textContent = "Aktueller Tasterton-Status nicht verfügbar: " + e.message;
      });
    }
  }, 30000);
  setInterval(() => {
    if (pageIsVisible() && byId("settings").classList.contains("active")) refreshSdBackups();
  }, 10000);
  byId("tasterList").addEventListener("click", ev => {
    const b = ev.target.closest(".btn-unassign");
    if (b) unassignLane(b.dataset.lane);
  });

  byId("btnRefreshTaster").addEventListener("click", () => loadButtons().catch(e => alert("Taster laden fehlgeschlagen: " + e.message)));
  byId("btnRefreshStatus").addEventListener("click", () => refreshSystemStatus().catch(e => alert("Status laden fehlgeschlagen: " + e.message)));

  // initial loads
  refreshSystemStatus().catch(() => {});
  setInterval(() => {
    if (pageIsVisible()) refreshCluster().catch(() => {});
  }, 5000);
  // Update-Hinweise auch ohne geöffnete Einstellungen aktuell halten
  setTimeout(() => {
    if (pageIsVisible()) refreshCluster().then(refreshPiUpdate).catch(() => {});
  }, 3000);
  setInterval(() => {
    if (pageIsVisible()) refreshPiUpdate().catch(() => {});
  }, 600000);
  // Grenzwerte zuerst laden, damit Farben und Balken von Anfang an stimmen
  renderLimitsForm();
  await loadLimits().catch(() => {});
  await Promise.all([
    loadButtons().catch(() => {}),
    loadRunStatus().catch(() => {}),
  ]);
  byId("btnSaveLimits").addEventListener("click", () => saveLimits(false));
  byId("btnResetLimits").addEventListener("click", () => {
    if (window.confirm("Alle Grenzwerte auf die Standardwerte zurücksetzen?")) saveLimits(true);
  });
  refreshAllAlerts();
  setInterval(() => {
    if (pageIsVisible()) refreshAllAlerts();
  }, 10000);
  renderTestButtons();
  // Beim Start den Lauf anzeigen, der auf dem Server aktuell ist
  const serverRun = String(runStatus.current_run ?? "");
  if (serverRun && [...byId("laufSelect").options].some(o => o.value === serverRun)) {
    byId("laufSelect").value = serverRun;
    currentRun = serverRun;
    renderLanesTable();
  }
  runStatusPollingEnabled = true;
  setInterval(() => {
    if (pageIsVisible() && setupShownInFront()) loadStartcardsFromBackend().catch(() => {});
  }, 3000);
  scheduleRunStatusPoll(runStatusPollDelay());
  // Taster-Liste regelmaessig aktualisieren (nicht waehrend Drag&Drop)
  setInterval(() => {
    if (!pageIsVisible()) return;
    if (document.querySelector(".taster-card.dragging")) return;
    if (mobileAssignmentInFlight || document.activeElement?.classList.contains("mobile-taster-select")) return;
    loadButtons().catch(() => {});
  }, 5000);
  // Live-Ansicht des Exports (/legacy/heats.xml), wie ihn JAuswertung abholt
  let exportTimer = null;
  const fmtMs = ms => {
    const cs = Math.floor(ms / 10);
    const pad = (n, l = 2) => String(n).padStart(l, "0");
    return `${pad(Math.floor(cs / 6000))}:${pad(Math.floor(cs / 100) % 60)},${pad(cs % 100)}`;
  };
  async function refreshExport() {
    if (!pageIsVisible()) return;
    try {
      const res = await fetch("/legacy/heats.xml", { cache: "no-store" });
      const text = await res.text();
      byId("exportRaw").textContent = text;
      const doc = new DOMParser().parseFromString(text, "application/xml");
      if (doc.querySelector("parsererror")) throw new Error("XML nicht lesbar");
      const rows = [];
      doc.querySelectorAll("AlphaServer\\.Heat").forEach(h => {
        const ev = h.querySelector(":scope > event")?.textContent;
        const heat = h.querySelector(":scope > heat")?.textContent;
        h.querySelectorAll(":scope > lanes > entry").forEach(e => {
          const idx = Number(e.querySelector("laneindex")?.textContent);
          const ms = Number(e.querySelector("times > long")?.textContent);
          rows.push(`<tr><td>${ev}</td><td>${heat}</td><td>${idx + 1}</td><td>${fmtMs(ms)}</td><td>${ms}</td></tr>`);
        });
      });
      byId("exportRows").innerHTML = rows.join("") || `<tr><td colspan="5" class="text-muted">Noch keine Zeiten im Export.</td></tr>`;
      const heats = doc.querySelectorAll("AlphaServer\\.Heat").length;
      byId("exportInfo").textContent = `${heats} Lauf/Läufe, aktualisiert ${new Date().toLocaleTimeString()} (Bahn = Anzeige 1-basiert, im XML ab 0)`;
    } catch (e) {
      byId("exportInfo").textContent = `Fehler: ${e.message}`;
    }
  }
  byId("btnToggleExport").addEventListener("click", () => {
    const view = byId("exportView");
    const open = view.classList.toggle("d-none") === false;
    byId("btnToggleExport").textContent = open ? "Live-Ansicht schließen" : "Live-Ansicht öffnen";
    clearInterval(exportTimer);
    if (open) {
      refreshExport();
      exportTimer = setInterval(refreshExport, 2000);
    }
  });

  // JAuswertung haengt Port 1999 und /legacy/heats.xml selbst an: eingetragen wird nur die IP
  byId("alphaServerValue").value = location.hostname;
  byId("alphaServerUrl").textContent = `http://${location.hostname}:1999/legacy/heats.xml`;
  byId("btnCopyAlpha").addEventListener("click", async () => {
    const input = byId("alphaServerValue");
    try { await navigator.clipboard.writeText(input.value); }
    catch { input.select(); document.execCommand("copy"); }
    const msg = byId("alphaCopiedMsg");
    msg.classList.remove("d-none");
    setTimeout(() => msg.classList.add("d-none"), 2000);
    dismissSetupFront();
  });
}

document.addEventListener("DOMContentLoaded", () => { init(); });
