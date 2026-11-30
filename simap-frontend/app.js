/* =====================================================================
   SIMAP v2.0 — Dashboard Executivo (Vanilla JS + Leaflet + Chart.js)
   API: https://simap-backend.onrender.com  (sobrescreva com ?api=http://localhost:8000)
   ===================================================================== */
const URL_API = (new URLSearchParams(location.search).get("api") || "https://simap-backend.onrender.com").replace(/\/$/, "");
const INTERVALO_S = 15;

const STATUS_LABEL = { PENDENTE: "Pendente", EM_ATENDIMENTO: "Em atendimento", CONCLUIDO: "Concluído" };
const SEV_LABEL = { BAIXO: "Baixo", MEDIO: "Médio", ALTO: "Alto", CRITICO: "Crítico" };
const EQ_LABEL = { DISPONIVEL: "Disponível", EM_MISSAO: "Em missão" };
const CRIT_LABEL = { critico: "Crítico", moderado: "Moderado", fraco: "Anomalia fraca", ruido_urbano: "Ruído urbano" };
const PREF_CRITICOS = "simap.apenas_criticos";

const state = {
  // apenas_criticos: "true" filtra na API; "" = registros brutos do INPE. Ligado por padrão.
  filtros: { id_bioma: "", status: "", horas: "", busca: "", apenas_criticos: localStorage.getItem(PREF_CRITICOS) === "0" ? "" : "true" },
  gran: "hora",
  live: true,
  countdown: INTERVALO_S,
  busy: false,
  primeiraCarga: true,
  tab: "monitor",
  alertas: new Map(),      // id -> alerta
  marcadores: new Map(),   // id -> L.marker
  selecionado: null,
  kpis: {},
  biomas: [],
  orgaos: [],
  equipes: [],
  ocorrencias: [],
  inspecoes: [],
  ocFiltro: "ABERTAS",
};

/* ---------------------------------------------------------------------
   Utilitários
   --------------------------------------------------------------------- */
const $ = (s, el = document) => el.querySelector(s);
const $$ = (s, el = document) => [...el.querySelectorAll(s)];
const esc = (v) => String(v ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
const nf = new Intl.NumberFormat("pt-BR");
const nf2 = new Intl.NumberFormat("pt-BR", { minimumFractionDigits: 0, maximumFractionDigits: 2 });
const icons = () => window.lucide && lucide.createIcons();

function parseData(iso) {
  if (!iso) return null;
  const s = /[zZ]|[+-]\d\d:?\d\d$/.test(iso) ? iso : iso.replace(" ", "T") + "Z";
  const d = new Date(s);
  return isNaN(d) ? null : d;
}
function fmtData(iso, comAno = false) {
  const d = parseData(iso);
  if (!d) return "—";
  return d.toLocaleString("pt-BR", { day: "2-digit", month: "2-digit", ...(comAno ? { year: "numeric" } : {}), hour: "2-digit", minute: "2-digit" });
}
function relativo(iso) {
  const d = parseData(iso);
  if (!d) return "";
  const s = Math.round((Date.now() - d.getTime()) / 1000);
  if (s < 60) return "agora";
  if (s < 3600) return `há ${Math.floor(s / 60)} min`;
  if (s < 86400) return `há ${Math.floor(s / 3600)} h`;
  return `há ${Math.floor(s / 86400)} d`;
}
const coord = (lat, lon) => `${Number(lat).toFixed(4)}, ${Number(lon).toFixed(4)}`;
const badge = (v, label) => `<span class="badge b-${esc(v)}">${esc(label ?? v)}</span>`;
const critBadge = (c) => (c ? badge(`crit-${c}`, CRIT_LABEL[c] || c) : "");
const local = (a) => [a.municipio, a.estado].filter(Boolean).map((x) => esc(x)).join(" / ");

async function api(caminho, opts = {}) {
  const ctrl = new AbortController();
  const t = setTimeout(() => ctrl.abort(), opts.timeout ?? 70000); // Render free pode levar ~1 min para acordar
  try {
    const res = await fetch(URL_API + caminho, {
      method: opts.method || "GET",
      headers: opts.body ? { "Content-Type": "application/json" } : undefined,
      body: opts.body ? JSON.stringify(opts.body) : undefined,
      signal: ctrl.signal,
    });
    const txt = await res.text();
    const dados = txt ? JSON.parse(txt) : null;
    if (!res.ok) {
      let det = dados?.detail;
      if (Array.isArray(det)) det = det.map((d) => `${d.loc?.slice(-1)[0]}: ${d.msg}`).join("; ");
      throw new Error(det || `HTTP ${res.status}`);
    }
    return dados;
  } catch (e) {
    if (e.name === "AbortError") throw new Error("Tempo de resposta esgotado.");
    throw e;
  } finally {
    clearTimeout(t);
  }
}

function toast(tipo, titulo, msg = "") {
  const icon = { ok: "circle-check", err: "circle-x", info: "info" }[tipo] || "info";
  const el = document.createElement("div");
  el.className = `toast ${tipo}`;
  el.innerHTML = `<i data-lucide="${icon}"></i><div><b>${esc(titulo)}</b>${msg ? `<span>${esc(msg)}</span>` : ""}</div>`;
  $("#toasts").appendChild(el);
  icons();
  setTimeout(() => { el.classList.add("out"); setTimeout(() => el.remove(), 320); }, tipo === "err" ? 7000 : 4200);
}

function setConn(tipo, txt) {
  const el = $("#conn");
  el.className = `conn ${tipo}`;
  $("#conn-txt").textContent = txt;
}

function animarNumero(el, alvo, fmt = (v) => nf.format(Math.round(v))) {
  const anterior = Number(el.dataset.v ?? NaN);
  el.dataset.v = alvo;
  if (isNaN(anterior) || anterior === alvo) { el.textContent = fmt(alvo); return; }
  const ini = performance.now(), dur = 700;
  const passo = (t) => {
    const p = Math.min(1, (t - ini) / dur);
    const e = 1 - Math.pow(1 - p, 3);
    el.textContent = fmt(anterior + (alvo - anterior) * e);
    if (p < 1) requestAnimationFrame(passo);
  };
  requestAnimationFrame(passo);
  el.classList.remove("bump"); void el.offsetWidth; el.classList.add("bump");
}

/* ---------------------------------------------------------------------
   Mapa
   --------------------------------------------------------------------- */
// O CartoDB Dark Matter passou a exigir chave de API (tiles vêm com marca d'água "API KEY REQUIRED").
// Padrão: Esri Dark Gray Canvas (gratuito, sem chave). Para usar o CartoDB, preencha CARTO_API_KEY.
const CARTO_API_KEY = "";
const camadaEscura = L.layerGroup([
  L.tileLayer("https://server.arcgisonline.com/ArcGIS/rest/services/Canvas/World_Dark_Gray_Base/MapServer/tile/{z}/{y}/{x}", {
    attribution: "Base &copy; Esri, HERE, Garmin, OpenStreetMap", maxZoom: 16,
  }),
  L.tileLayer("https://server.arcgisonline.com/ArcGIS/rest/services/Canvas/World_Dark_Gray_Reference/MapServer/tile/{z}/{y}/{x}", { maxZoom: 16 }),
]);
const camadaCarto = CARTO_API_KEY
  ? L.tileLayer(`https://{s}.basemaps.cartocdn.com/dark_all/{z}/{x}/{y}{r}.png?api_key=${CARTO_API_KEY}`, {
      attribution: '&copy; <a href="https://www.openstreetmap.org/copyright">OSM</a> &copy; <a href="https://carto.com/">CARTO</a>',
      subdomains: "abcd", maxZoom: 19,
    })
  : null;
const camadaSatelite = L.layerGroup([
  L.tileLayer("https://server.arcgisonline.com/ArcGIS/rest/services/World_Imagery/MapServer/tile/{z}/{y}/{x}", {
    attribution: "Imagens &copy; Esri, Maxar, Earthstar Geographics", maxZoom: 19,
  }),
  L.tileLayer("https://server.arcgisonline.com/ArcGIS/rest/services/Reference/World_Boundaries_and_Places/MapServer/tile/{z}/{y}/{x}", { maxZoom: 19 }),
]);

const mapa = L.map("mapa", { zoomControl: true, worldCopyJump: true, layers: [camadaEscura] }).setView([-14.235, -51.9253], 4);
L.control.layers({
  "Mapa Escuro (Esri Dark Gray)": camadaEscura,
  ...(camadaCarto ? { "Mapa Escuro (CartoDB Dark Matter)": camadaCarto } : {}),
  "Satélite (Esri World Imagery)": camadaSatelite,
}, null, { position: "topright" }).addTo(mapa);
L.control.scale({ imperial: false }).addTo(mapa);
const grupoMarcadores = L.layerGroup().addTo(mapa);

function iconeAlerta(a, novo = false) {
  const sev = a.nivel_severidade && a.status_alerta !== "CONCLUIDO" ? ` sev-${a.nivel_severidade}` : "";
  const sel = state.selecionado === a.id_alerta ? " sel" : "";
  const crit = a.criticidade ? ` crit-${esc(a.criticidade)}` : "";
  return L.divIcon({
    className: "",
    html: `<div class="mk ${esc(a.status_alerta)}${sev}${crit}${novo ? " novo" : ""}${sel}"><span class="core"></span></div>`,
    iconSize: [16, 16], iconAnchor: [8, 8], popupAnchor: [0, -8],
  });
}

function popupHtml(a) {
  const temOcAberta = a.id_ocorrencia && a.status_ocorrencia && a.status_ocorrencia !== "CONCLUIDO";
  const opcoes = Object.entries(STATUS_LABEL)
    .map(([v, l]) => `<option value="${v}" ${v === a.status_alerta ? "selected" : ""}>${l}</option>`).join("");
  return `
    <div class="pop">
      <h4><span>Alerta #${a.id_alerta}</span>${badge(a.status_alerta, STATUS_LABEL[a.status_alerta])}</h4>
      <dl>
        <dt>Relevância</dt><dd>${critBadge(a.criticidade) || "—"}${a.motivo_criticidade ? `<div class="muted pop-motivo">${esc(a.motivo_criticidade)}</div>` : ""}</dd>
        <dt>Bioma</dt><dd>${esc(a.nome_bioma)}</dd>
        ${a.municipio || a.estado ? `<dt>Local</dt><dd>${local(a)}</dd>` : ""}
        <dt>Incidente</dt><dd>${esc(a.tipo_incidente)}</dd>
        ${a.frp != null ? `<dt>Intensidade</dt><dd>${nf2.format(a.frp)} MW (FRP)${a.risco_fogo != null ? ` · risco ${nf2.format(a.risco_fogo)}` : ""}</dd>` : ""}
        <dt>Coordenadas</dt><dd class="mono">${coord(a.latitude, a.longitude)}</dd>
        <dt>Detecção</dt><dd>${fmtData(a.data_hora_deteccao, true)} <span class="muted">(${relativo(a.data_hora_deteccao)})</span></dd>
        ${a.id_ocorrencia ? `<dt>Ocorrência</dt><dd>#${a.id_ocorrencia} · ${esc(a.orgao_sigla || "")} ${badge(a.nivel_severidade, SEV_LABEL[a.nivel_severidade])}</dd>` : ""}
      </dl>
      <div class="pop-actions">
        ${temOcAberta
          ? `<button class="btn btn-primary btn-sm" data-action="inspecao" data-oc="${a.id_ocorrencia}"><i data-lucide="clipboard-pen"></i>Registrar inspeção</button>`
          : `<button class="btn btn-primary btn-sm" data-action="despachar" data-id="${a.id_alerta}"><i data-lucide="send"></i>Abrir Ocorrência / Despachar Equipe</button>`}
        <label class="pop-status">Status: <select data-action="status" data-id="${a.id_alerta}">${opcoes}</select></label>
      </div>
    </div>`;
}

mapa.on("popupopen", () => icons());

function selecionarAlerta(id, voar = true) {
  const anterior = state.selecionado;
  state.selecionado = id;
  [anterior, id].forEach((x) => {
    const m = state.marcadores.get(x), a = state.alertas.get(x);
    if (m && a) m.setIcon(iconeAlerta(a));
  });
  $$("#feed li").forEach((li) => li.classList.toggle("selected", Number(li.dataset.id) === id));
  const a = state.alertas.get(id), m = state.marcadores.get(id);
  if (!a) return;
  if (voar) {
    mapa.flyTo([Number(a.latitude), Number(a.longitude)], Math.max(mapa.getZoom(), 9), { duration: 1.2 });
    mapa.once("moveend", () => m && m.openPopup());
  } else if (m) m.openPopup();
}

/* ---------------------------------------------------------------------
   Gráficos (Chart.js)
   --------------------------------------------------------------------- */
Chart.defaults.color = "#9aa8bc";
Chart.defaults.font.family = "Inter, system-ui, sans-serif";
Chart.defaults.font.size = 11;
Chart.defaults.borderColor = "rgba(148,163,184,0.10)";
const tooltipBase = {
  backgroundColor: "#111926", borderColor: "rgba(148,163,184,0.28)", borderWidth: 1,
  titleColor: "#e6edf6", bodyColor: "#c9d4e3", padding: 10, cornerRadius: 8, displayColors: false,
};

const chartBioma = new Chart($("#chart-bioma"), {
  type: "bar",
  data: { labels: [], datasets: [{ label: "Focos", data: [], pendentes: [], backgroundColor: "#e76624", hoverBackgroundColor: "#f59a5c", borderRadius: 4, borderSkipped: "start", barThickness: 18 }] },
  options: {
    indexAxis: "y", responsive: true, maintainAspectRatio: false,
    animation: { duration: 600 },
    plugins: {
      legend: { display: false },
      tooltip: { ...tooltipBase, callbacks: {
        label: (c) => `${nf.format(c.raw)} focos`,
        afterLabel: (c) => `${nf.format(c.dataset.pendentes[c.dataIndex] || 0)} pendentes`,
      } },
    },
    scales: {
      x: { beginAtZero: true, ticks: { precision: 0 }, grid: { color: "rgba(148,163,184,0.08)" } },
      y: { grid: { display: false }, ticks: { color: "#c9d4e3" } },
    },
    onClick: (_e, els) => {
      if (!els.length) return;
      const b = state.biomas.find((x) => x.nome_bioma === chartBioma.data.labels[els[0].index]);
      if (b) { $("#f-bioma").value = String(b.id_bioma); aplicarFiltros(); }
    },
    onHover: (e, els) => { e.native.target.style.cursor = els.length ? "pointer" : "default"; },
  },
});

const chartSerie = new Chart($("#chart-serie"), {
  type: "line",
  data: { labels: [], datasets: [{
    label: "Detecções", data: [], borderColor: "#e76624", borderWidth: 2, cubicInterpolationMode: "monotone",
    pointRadius: 0, pointHoverRadius: 5, pointHoverBackgroundColor: "#e76624", pointHoverBorderColor: "#111926", pointHoverBorderWidth: 2,
    fill: true,
    backgroundColor: (ctx) => {
      const { chart } = ctx; const { ctx: c, chartArea } = chart;
      if (!chartArea) return "rgba(231,102,36,0.15)";
      const g = c.createLinearGradient(0, chartArea.top, 0, chartArea.bottom);
      g.addColorStop(0, "rgba(231,102,36,0.32)"); g.addColorStop(1, "rgba(231,102,36,0)");
      return g;
    },
  }] },
  options: {
    responsive: true, maintainAspectRatio: false, animation: { duration: 600 },
    interaction: { mode: "index", intersect: false },
    plugins: {
      legend: { display: false },
      tooltip: { ...tooltipBase, callbacks: { label: (c) => `${nf.format(c.raw)} detecções` } },
    },
    scales: {
      x: { grid: { display: false }, ticks: { maxRotation: 0, autoSkip: true, maxTicksLimit: 8 } },
      y: { beginAtZero: true, ticks: { precision: 0 }, grid: { color: "rgba(148,163,184,0.08)" } },
    },
  },
  plugins: [{
    id: "crosshair",
    afterDraw(chart) {
      const act = chart.tooltip?.getActiveElements?.();
      if (!act?.length) return;
      const x = act[0].element.x, { top, bottom } = chart.chartArea, c = chart.ctx;
      c.save(); c.strokeStyle = "rgba(148,163,184,0.35)"; c.lineWidth = 1; c.setLineDash([3, 3]);
      c.beginPath(); c.moveTo(x, top); c.lineTo(x, bottom); c.stroke(); c.restore();
    },
  }],
});

/* ---------------------------------------------------------------------
   Renderização
   --------------------------------------------------------------------- */
function renderResumo(r) {
  const k = r.kpis;
  state.kpis = k;
  animarNumero($("#k-ativos"), k.focos_ativos);
  const pc = r.por_criticidade || {};
  const ocultos = (pc.fraco || 0) + (pc.ruido_urbano || 0);
  $("#k-ativos-sub").textContent = state.filtros.apenas_criticos
    ? `${nf.format(k.total_alertas)} relevantes · ${nf.format(ocultos)} ruído(s) ocultado(s)`
    : `${nf.format(k.total_alertas)} detecções brutas · ${nf.format(pc.critico || 0)} críticas`;
  animarNumero($("#k-pendentes"), k.alertas_pendentes);
  animarNumero($("#k-ocorrencias"), k.ocorrencias_abertas);
  $("#k-oc-sub").textContent = `${nf.format(k.ocorrencias_concluidas)} concluídas`;
  animarNumero($("#k-equipes"), k.equipes_em_campo);
  $("#k-eq-sub").textContent = `${nf.format(k.equipes_disponiveis)} de ${nf.format(k.equipes_total)} disponíveis`;
  animarNumero($("#k-area"), k.area_total_afetada_ha, (v) => nf2.format(v));
  $("#badge-oc").textContent = k.ocorrencias_abertas;

  chartBioma.data.labels = r.por_bioma.map((b) => b.nome_bioma);
  chartBioma.data.datasets[0].data = r.por_bioma.map((b) => b.total);
  chartBioma.data.datasets[0].pendentes = r.por_bioma.map((b) => b.pendentes);
  chartBioma.update();

  const pts = r.serie_temporal.pontos;
  chartSerie.data.labels = pts.map((p) => {
    const d = parseData(p.periodo);
    return r.serie_temporal.granularidade === "hora"
      ? d.toLocaleString("pt-BR", { day: "2-digit", month: "2-digit", hour: "2-digit" }) + "h"
      : d.toLocaleDateString("pt-BR", { day: "2-digit", month: "2-digit", timeZone: "UTC" });
  });
  chartSerie.data.datasets[0].data = pts.map((p) => p.total);
  chartSerie.update();
}

function renderAlertas(dados) {
  const lista = dados.alertas || [];
  const idsNovos = new Set();
  const vistos = new Set();

  lista.forEach((a) => {
    const id = a.id_alerta;
    vistos.add(id);
    const anterior = state.alertas.get(id);
    const lat = Number(a.latitude), lon = Number(a.longitude);
    if (Number.isNaN(lat) || Number.isNaN(lon)) return;
    state.alertas.set(id, a);
    const m = state.marcadores.get(id);
    if (!m) {
      const novo = !state.primeiraCarga;
      if (novo) idsNovos.add(id);
      const mk = L.marker([lat, lon], { icon: iconeAlerta(a, novo), riseOnHover: true })
        .bindPopup(() => popupHtml(state.alertas.get(id)), { maxWidth: 320 })
        .on("click", () => selecionarAlerta(id, false));
      mk.addTo(grupoMarcadores);
      state.marcadores.set(id, mk);
    } else if (anterior && (anterior.status_alerta !== a.status_alerta || anterior.nivel_severidade !== a.nivel_severidade || anterior.criticidade !== a.criticidade)) {
      m.setIcon(iconeAlerta(a, true));
      if (m.isPopupOpen()) m.setPopupContent(popupHtml(a));
    }
  });

  // Remove o que saiu do filtro
  for (const [id, m] of state.marcadores) {
    if (!vistos.has(id)) { grupoMarcadores.removeLayer(m); state.marcadores.delete(id); state.alertas.delete(id); }
  }

  // Feed
  const feed = $("#feed");
  $("#feed-count").textContent = `${nf.format(lista.length)} de ${nf.format(dados.total)} exibidos`;
  if (!lista.length) {
    feed.innerHTML = `<li class="empty">Nenhum alerta para os filtros atuais.</li>`;
  } else {
    feed.innerHTML = lista.slice(0, 200).map((a) => `
      <li data-id="${a.id_alerta}" class="${idsNovos.has(a.id_alerta) ? "novo" : ""} ${state.selecionado === a.id_alerta ? "selected" : ""}">
        <i class="dot ${a.status_alerta === "PENDENTE" ? "dot-pendente" : a.status_alerta === "EM_ATENDIMENTO" ? "dot-atendimento" : "dot-concluido"}"></i>
        <div>
          <div class="f-title">${esc(a.nome_bioma)} <span class="muted mono">#${a.id_alerta}</span> ${critBadge(a.criticidade)}</div>
          <div class="f-sub">${a.municipio ? `${local(a)} · ` : ""}${esc(a.satelite || a.tipo_incidente)}${a.frp != null ? ` · ${nf2.format(a.frp)} MW` : ""} · <span class="mono">${coord(a.latitude, a.longitude)}</span></div>
        </div>
        <div class="f-time">${badge(a.status_alerta, STATUS_LABEL[a.status_alerta])}<div style="margin-top:4px">${relativo(a.data_hora_deteccao)}</div></div>
      </li>`).join("");
  }

  if (idsNovos.size) toast("info", `${idsNovos.size} novo(s) alerta(s) recebido(s)`, "Marcadores destacados no mapa.");
  if (state.primeiraCarga && lista.length && !state.filtros.busca) {
    const b = L.latLngBounds(lista.map((a) => [Number(a.latitude), Number(a.longitude)]));
    if (b.isValid()) mapa.fitBounds(b.pad(0.15), { maxZoom: 6 });
  }
}

function renderOrgaosEquipes() {
  const sels = $$(".sel-orgaos");
  sels.forEach((sel) => {
    const v = sel.value;
    sel.innerHTML = `<option value="">Selecione o órgão…</option>` +
      state.orgaos.map((o) => `<option value="${o.id_orgao}">${esc(o.sigla)} — ${esc(o.nome_orgao)}</option>`).join("");
    if (v) sel.value = v;
  });

  $("#lista-orgaos").innerHTML = state.orgaos.length ? state.orgaos.map((o) => `
    <li>
      <div><div class="l-title">${esc(o.sigla)} <span class="muted" style="font-weight:400">· ${esc(o.esfera_atuacao || "")}</span></div>
      <div class="l-sub">${esc(o.nome_orgao)}${o.telefone_contato ? ` · ${esc(o.telefone_contato)}` : ""}</div></div>
      <span class="badge b-neutral">${o.equipes_disponiveis}/${o.total_equipes} equipes livres</span>
    </li>`).join("") : `<li class="empty">Nenhum órgão cadastrado.</li>`;

  $("#lista-equipes").innerHTML = state.equipes.length ? state.equipes.map((e) => `
    <li>
      <div><div class="l-title">${esc(e.nome_equipe)}</div>
      <div class="l-sub">${esc(e.orgao_sigla)} · Líder: ${esc(e.lider_responsavel || "—")}</div></div>
      <span class="badge b-${esc(e.status_disponibilidade)}" data-action="toggle-equipe" data-id="${e.id_equipe}"
        data-st="${esc(e.status_disponibilidade)}" title="Clique para alternar">${EQ_LABEL[e.status_disponibilidade] || esc(e.status_disponibilidade)}</span>
    </li>`).join("") : `<li class="empty">Nenhuma equipe cadastrada.</li>`;

  preencherEquipesModal();
  preencherFormInspecao();
}

function renderOcorrencias() {
  const lista = state.ocFiltro === "ABERTAS"
    ? state.ocorrencias.filter((o) => o.status_ocorrencia !== "CONCLUIDO")
    : state.ocorrencias;
  $("#tb-oc").innerHTML = lista.length ? lista.map((o) => {
    const aberta = o.status_ocorrencia !== "CONCLUIDO";
    return `<tr>
      <td class="mono">#${o.id_ocorrencia}</td>
      <td>${esc(o.nome_bioma)}</td>
      <td class="mono">${coord(o.latitude, o.longitude)}</td>
      <td title="${esc(o.nome_orgao)}">${esc(o.orgao_sigla)}</td>
      <td>${badge(o.nivel_severidade, SEV_LABEL[o.nivel_severidade])}</td>
      <td>${badge(o.status_ocorrencia, STATUS_LABEL[o.status_ocorrencia])}</td>
      <td>${fmtData(o.data_abertura)}</td>
      <td class="num">${o.total_inspecoes ? nf2.format(o.area_afetada_ha) : "—"}</td>
      <td><div class="actions">
        <button class="btn btn-ghost btn-sm" data-action="localizar" data-id="${o.id_alerta}" data-lat="${o.latitude}" data-lon="${o.longitude}" title="Ver no mapa"><i data-lucide="locate-fixed"></i></button>
        ${aberta ? `<button class="btn btn-primary btn-sm" data-action="inspecao" data-oc="${o.id_ocorrencia}"><i data-lucide="clipboard-pen"></i>Inspeção</button>` : ""}
      </div></td>
    </tr>`;
  }).join("") : `<tr><td colspan="9" class="empty">Nenhuma ocorrência ${state.ocFiltro === "ABERTAS" ? "aberta" : "registrada"}.</td></tr>`;
  preencherFormInspecao();
}

function renderInspecoes() {
  $("#tb-insp").innerHTML = state.inspecoes.length ? state.inspecoes.map((i) => `
    <tr>
      <td class="mono">#${i.id_inspecao}</td>
      <td>${fmtData(i.data_inspecao)}</td>
      <td class="mono">#${i.id_ocorrencia} ${badge(i.nivel_severidade, SEV_LABEL[i.nivel_severidade])}</td>
      <td>${esc(i.nome_bioma)}</td>
      <td>${esc(i.nome_equipe)} <span class="muted">(${esc(i.orgao_sigla)})</span></td>
      <td class="num">${nf2.format(i.area_afetada_ha || 0)}</td>
      <td class="rel" title="${esc(i.relatorio_campo)}">${esc(i.relatorio_campo)}</td>
    </tr>`).join("") : `<tr><td colspan="7" class="empty">Nenhuma inspeção registrada ainda.</td></tr>`;
}

/* ---------------------------------------------------------------------
   Ciclo de atualização (polling inteligente)
   --------------------------------------------------------------------- */
function qsFiltros(extra = {}) {
  const p = new URLSearchParams();
  Object.entries({ ...state.filtros, ...extra }).forEach(([k, v]) => { if (v !== "" && v != null) p.set(k, v); });
  return p.toString();
}

async function atualizar({ silencioso = false } = {}) {
  if (state.busy) return;
  state.busy = true;
  $("#live-count").textContent = "…";
  const lento = setTimeout(() => state.primeiraCarga && setConn("", "Acordando servidor (até 1 min)…"), 4000);

  const precisaOps = state.primeiraCarga || state.tab !== "monitor";
  const tarefas = {
    resumo: api(`/dashboard/resumo?${qsFiltros({ granularidade: state.gran })}`),
    alertas: api(`/alertas?${qsFiltros({ limite: 500 })}`),
    ocorrencias: api(`/ocorrencias?limite=300`),
    equipes: api(`/equipes`),
    ...(precisaOps ? { orgaos: api(`/orgaos`) } : {}),
    ...(precisaOps || state.tab === "inspecoes" ? { inspecoes: api(`/inspecoes`) } : {}),
  };
  const chaves = Object.keys(tarefas);
  const res = await Promise.allSettled(Object.values(tarefas));
  clearTimeout(lento);
  const r = Object.fromEntries(chaves.map((k, i) => [k, res[i]]));
  const falhas = res.filter((x) => x.status === "rejected");

  try {
    if (r.resumo.status === "fulfilled") renderResumo(r.resumo.value);
    if (r.alertas.status === "fulfilled") renderAlertas(r.alertas.value);
    if (r.orgaos?.status === "fulfilled") state.orgaos = r.orgaos.value;
    if (r.equipes.status === "fulfilled") state.equipes = r.equipes.value;
    if (r.ocorrencias.status === "fulfilled") { state.ocorrencias = r.ocorrencias.value; renderOcorrencias(); }
    if (r.inspecoes?.status === "fulfilled") { state.inspecoes = r.inspecoes.value; renderInspecoes(); }
    renderOrgaosEquipes();
    icons();
  } catch (e) {
    console.error(e);
  }

  if (falhas.length === res.length) {
    setConn("err", "Offline");
    if (!silencioso) toast("err", "Falha ao atualizar o painel", falhas[0].reason?.message);
  } else {
    setConn("ok", falhas.length ? "Online (parcial)" : "Online");
    $("#last-update").textContent = new Date().toLocaleTimeString("pt-BR");
    state.primeiraCarga = false;
  }
  state.busy = false;
  state.countdown = INTERVALO_S;
  tick(true);
}

function tick(somenteRender = false) {
  if (!somenteRender && state.live && !document.hidden && !state.busy) {
    state.countdown -= 1;
    if (state.countdown <= 0) { atualizar({ silencioso: true }); return; }
  }
  if (!state.busy) $("#live-count").textContent = state.live ? state.countdown : "—";
  $("#live-progress").style.width = state.live ? `${(state.countdown / INTERVALO_S) * 100}%` : "0%";
}
setInterval(tick, 1000);
document.addEventListener("visibilitychange", () => { if (!document.hidden && state.live && state.countdown < INTERVALO_S - 5) atualizar({ silencioso: true }); });

$("#btn-live").addEventListener("click", () => {
  state.live = !state.live;
  const b = $("#btn-live");
  b.classList.toggle("on", state.live);
  b.setAttribute("aria-pressed", state.live);
  $("#live-txt").textContent = state.live ? "ATIVO" : "PAUSADO";
  state.countdown = INTERVALO_S;
  tick(true);
  toast("info", state.live ? "Tempo real ativado" : "Tempo real pausado", state.live ? `Atualização a cada ${INTERVALO_S}s.` : "");
});

$("#btn-sync").addEventListener("click", async () => {
  const btn = $("#btn-sync");
  btn.disabled = true; btn.classList.add("loading");
  btn.querySelector("span").textContent = "Sincronizando…";
  try {
    const r = await api(`/sincronizar-inpe?limite=30`, { method: "POST", timeout: 90000 });
    const n = r.novos_alertas_inseridos ?? 0;
    const ci = r.criticidade_inseridos || {};
    const resumoCrit = r.criticidade_inseridos
      ? ` · ${ci.critico || 0} crítico(s), ${ci.moderado || 0} moderado(s), ${(ci.fraco || 0) + (ci.ruido_urbano || 0)} ruído/fraco`
      : "";
    toast("ok", `Sincronização concluída · ${n} novo(s) alerta(s)`, `Fonte: ${r.fonte}${r.focos_no_arquivo ? ` · ${nf.format(r.focos_no_arquivo)} focos no arquivo do dia` : ""}${resumoCrit}`);
    await atualizar();
  } catch (e) {
    toast("err", "Falha na sincronização", e.message);
  } finally {
    btn.disabled = false; btn.classList.remove("loading");
    btn.querySelector("span").textContent = "Sincronizar Agora";
  }
});

/* ---------------------------------------------------------------------
   Filtros
   --------------------------------------------------------------------- */
function aplicarFiltros() {
  state.filtros.id_bioma = $("#f-bioma").value;
  state.filtros.horas = $("#f-periodo").value;
  state.filtros.busca = $("#f-busca").value.trim();
  state.filtros.status = $("#f-status .active")?.dataset.v || "";
  atualizar();
}
function ligarSegmented(sel, fn) {
  $(sel).addEventListener("click", (e) => {
    const b = e.target.closest("button"); if (!b) return;
    $$(`${sel} button`).forEach((x) => x.classList.toggle("active", x === b));
    fn(b.dataset.v);
  });
}
ligarSegmented("#f-status", () => aplicarFiltros());
ligarSegmented("#f-gran", (v) => { state.gran = v; atualizar(); });
ligarSegmented("#f-oc", (v) => { state.ocFiltro = v; renderOcorrencias(); icons(); });
ligarSegmented("#m-sev", () => {});
$("#f-bioma").addEventListener("change", aplicarFiltros);
$("#f-periodo").addEventListener("change", aplicarFiltros);
let debounce;
$("#f-busca").addEventListener("input", () => { clearTimeout(debounce); debounce = setTimeout(aplicarFiltros, 450); });
$("#btn-limpar").addEventListener("click", () => {
  $("#f-bioma").value = ""; $("#f-periodo").value = ""; $("#f-busca").value = "";
  $$("#f-status button").forEach((b, i) => b.classList.toggle("active", i === 0));
  aplicarFiltros();
});

function sincronizarToggleCriticos() {
  const on = !!state.filtros.apenas_criticos;
  const b = $("#f-criticos");
  b.classList.toggle("on", on);
  b.setAttribute("aria-checked", String(on));
  $("#legenda-ruido").hidden = on;
}
$("#f-criticos").addEventListener("click", () => {
  state.filtros.apenas_criticos = state.filtros.apenas_criticos ? "" : "true";
  localStorage.setItem(PREF_CRITICOS, state.filtros.apenas_criticos ? "1" : "0");
  sincronizarToggleCriticos();
  toast("info", state.filtros.apenas_criticos ? "Filtro ambiental ativado" : "Exibindo todos os registros brutos do INPE",
    state.filtros.apenas_criticos ? "Ruído urbano/industrial e anomalias fracas ocultados." : "Inclui ruído urbano e anomalias térmicas fracas.");
  atualizar();
});
sincronizarToggleCriticos();

$("#feed").addEventListener("click", (e) => {
  const li = e.target.closest("li[data-id]");
  if (li) selecionarAlerta(Number(li.dataset.id));
});

/* ---------------------------------------------------------------------
   Abas
   --------------------------------------------------------------------- */
function irParaAba(tab) {
  state.tab = tab;
  $$(".tab").forEach((t) => t.classList.toggle("active", t.dataset.tab === tab));
  $$(".panel").forEach((p) => p.classList.toggle("active", p.id === `tab-${tab}`));
  if (tab === "monitor") setTimeout(() => mapa.invalidateSize(), 50);
  if (tab === "inspecoes" && !state.inspecoes.length) api("/inspecoes").then((d) => { state.inspecoes = d; renderInspecoes(); }).catch(() => {});
}
$$(".tab").forEach((t) => t.addEventListener("click", () => {
  irParaAba(t.dataset.tab);
  history.replaceState(null, "", t.dataset.tab === "monitor" ? location.pathname + location.search : `#${t.dataset.tab}`);
}));
/* ---------------------------------------------------------------------
   Apresentações (Base Teórica e Apresentação): Anterior/Próximo, pontos e teclado
   --------------------------------------------------------------------- */
const decks = {};
function criarDeck(tab) {
  const sec = $(`#tab-${tab}`);
  const slides = $$(".slide", sec), dots = $(".deck-dots", sec);
  const deck = { atual: 0, total: slides.length };
  dots.innerHTML = slides.map((s, i) =>
    `<button type="button" role="tab" data-i="${i}" title="${esc(s.dataset.titulo)}" aria-label="Slide ${i + 1}: ${esc(s.dataset.titulo)}"></button>`).join("");
  deck.ir = (i) => {
    deck.atual = Math.max(0, Math.min(slides.length - 1, i));
    slides.forEach((s, j) => { s.classList.toggle("active", j === deck.atual); s.setAttribute("aria-hidden", String(j !== deck.atual)); });
    $$("button", dots).forEach((b, j) => { b.classList.toggle("active", j === deck.atual); b.setAttribute("aria-selected", String(j === deck.atual)); });
    $(".deck-count", sec).textContent = `${deck.atual + 1} / ${slides.length}`;
    $('[data-ir="ant"]', sec).disabled = deck.atual === 0;
    $('[data-ir="prox"]', sec).disabled = deck.atual === slides.length - 1;
  };
  $('[data-ir="ant"]', sec).addEventListener("click", () => deck.ir(deck.atual - 1));
  $('[data-ir="prox"]', sec).addEventListener("click", () => deck.ir(deck.atual + 1));
  dots.addEventListener("click", (e) => { const b = e.target.closest("button"); if (b) deck.ir(Number(b.dataset.i)); });
  deck.ir(0);
  decks[tab] = deck;
}
["teoria", "apresentacao"].forEach(criarDeck);
document.addEventListener("keydown", (e) => {
  const deck = decks[state.tab];
  if (!deck || !$("#modal-oc").hidden || e.altKey || e.ctrlKey || e.metaKey) return;
  if (e.target.closest("input, textarea, select, [contenteditable]")) return;
  const destino = { ArrowRight: deck.atual + 1, PageDown: deck.atual + 1, ArrowLeft: deck.atual - 1, PageUp: deck.atual - 1,
                    Home: 0, End: deck.total - 1 }[e.key];
  if (destino === undefined) return;
  e.preventDefault();
  deck.ir(destino);
});

function abrirAbaDoHash() {
  const h = location.hash.slice(1);
  if (["ocorrencias", "inspecoes", "teoria", "apresentacao"].includes(h)) irParaAba(h);
  else if (!h && state.tab !== "monitor") irParaAba("monitor");
}
window.addEventListener("hashchange", abrirAbaDoHash);
abrirAbaDoHash();

/* ---------------------------------------------------------------------
   Modal: abrir ocorrência / despachar equipe
   --------------------------------------------------------------------- */
const modal = $("#modal-oc");
let alertasModal = [];

function infoAlerta(a) {
  return a ? `<span>${badge(a.status_alerta, STATUS_LABEL[a.status_alerta])}</span>
    <span>Bioma: <b>${esc(a.nome_bioma)}</b></span>
    <span>Coord.: <b class="mono">${coord(a.latitude, a.longitude)}</b></span>
    <span>Detecção: <b>${fmtData(a.data_hora_deteccao)}</b></span>` : "";
}

function preencherEquipesModal() {
  const sel = $("#m-equipe"); if (!sel) return;
  const idOrgao = Number($("#m-orgao").value);
  const v = sel.value;
  const livres = state.equipes.filter((e) => e.id_orgao === idOrgao && e.status_disponibilidade === "DISPONIVEL");
  sel.innerHTML = `<option value="">— Não despachar equipe agora —</option>` +
    livres.map((e) => `<option value="${e.id_equipe}">${esc(e.nome_equipe)} · ${esc(e.lider_responsavel || "")}</option>`).join("");
  if (v && livres.some((e) => String(e.id_equipe) === v)) sel.value = v;
  else if (livres.length && !sel.dataset.touched) sel.value = String(livres[0].id_equipe);
}

async function abrirDespacho(idAlerta = null) {
  $("#form-oc").reset();
  $$("#m-sev button").forEach((b) => b.classList.toggle("active", b.dataset.v === "MEDIO"));
  delete $("#m-equipe").dataset.touched;
  const sel = $("#m-alerta");
  sel.innerHTML = `<option value="">Carregando alertas pendentes…</option>`;
  modal.hidden = false;
  icons();

  const atual = idAlerta ? state.alertas.get(idAlerta) : null;
  try {
    const d = await api(`/alertas?status=PENDENTE&limite=300`);
    alertasModal = d.alertas || [];
  } catch { alertasModal = []; }
  if (atual && !alertasModal.some((a) => a.id_alerta === atual.id_alerta)) alertasModal.unshift(atual);

  sel.innerHTML = `<option value="">Selecione um alerta…</option>` + alertasModal.map((a) =>
    `<option value="${a.id_alerta}">#${a.id_alerta} · ${esc(a.nome_bioma)} · ${coord(a.latitude, a.longitude)} · ${fmtData(a.data_hora_deteccao)}</option>`).join("");
  if (idAlerta) sel.value = String(idAlerta);
  $("#m-alerta-info").innerHTML = infoAlerta(alertasModal.find((a) => a.id_alerta === Number(sel.value)));

  if (!$("#m-orgao").value && state.orgaos.length) $("#m-orgao").value = String(state.orgaos[0].id_orgao);
  preencherEquipesModal();
}
function fecharModal() { modal.hidden = true; }

$("#m-alerta").addEventListener("change", (e) => {
  $("#m-alerta-info").innerHTML = infoAlerta(alertasModal.find((a) => a.id_alerta === Number(e.target.value)));
});
$("#m-orgao").addEventListener("change", () => { delete $("#m-equipe").dataset.touched; preencherEquipesModal(); });
$("#m-equipe").addEventListener("change", (e) => { e.target.dataset.touched = "1"; });
modal.addEventListener("click", (e) => { if (e.target === modal || e.target.closest("[data-close]")) fecharModal(); });
document.addEventListener("keydown", (e) => { if (e.key === "Escape" && !modal.hidden) fecharModal(); });
$("#btn-nova-oc").addEventListener("click", () => abrirDespacho());

$("#form-oc").addEventListener("submit", async (e) => {
  e.preventDefault();
  const btn = e.submitter; btn.disabled = true;
  const corpo = {
    id_alerta: Number($("#m-alerta").value),
    id_orgao: Number($("#m-orgao").value),
    nivel_severidade: $("#m-sev .active")?.dataset.v || "MEDIO",
    id_equipe: $("#m-equipe").value ? Number($("#m-equipe").value) : null,
  };
  try {
    const oc = await api("/ocorrencias", { method: "POST", body: corpo });
    const eq = state.equipes.find((x) => x.id_equipe === corpo.id_equipe);
    toast("ok", `Ocorrência #${oc.id_ocorrencia} aberta`, eq ? `Equipe ${eq.nome_equipe} despachada (${oc.orgao_sigla}).` : `Atribuída ao ${oc.orgao_sigla}.`);
    fecharModal();
    mapa.closePopup();
    await atualizar();
  } catch (err) {
    toast("err", "Não foi possível abrir a ocorrência", err.message);
  } finally { btn.disabled = false; }
});

/* ---------------------------------------------------------------------
   Inspeções
   --------------------------------------------------------------------- */
function preencherFormInspecao() {
  const selOc = $("#i-oc"), selEq = $("#i-eq");
  const abertas = state.ocorrencias.filter((o) => o.status_ocorrencia !== "CONCLUIDO");
  const vOc = selOc.value;
  selOc.innerHTML = abertas.length
    ? `<option value="">Selecione a ocorrência…</option>` + abertas.map((o) =>
        `<option value="${o.id_ocorrencia}">#${o.id_ocorrencia} · ${esc(o.nome_bioma)} · ${esc(o.orgao_sigla)} · ${SEV_LABEL[o.nivel_severidade] || esc(o.nivel_severidade)}</option>`).join("")
    : `<option value="">Nenhuma ocorrência em atendimento</option>`;
  if (vOc && abertas.some((o) => String(o.id_ocorrencia) === vOc)) selOc.value = vOc;

  const oc = abertas.find((o) => String(o.id_ocorrencia) === selOc.value);
  $("#i-oc-resumo").innerHTML = oc ? `${badge(oc.nivel_severidade, SEV_LABEL[oc.nivel_severidade])}
    <span>Bioma: <b>${esc(oc.nome_bioma)}</b></span><span>Coord.: <b class="mono">${coord(oc.latitude, oc.longitude)}</b></span>
    <span>Órgão: <b>${esc(oc.orgao_sigla)}</b></span><span>Aberta: <b>${fmtData(oc.data_abertura)}</b></span>` : "";

  const vEq = selEq.value;
  const doOrgao = oc ? state.equipes.filter((e) => e.id_orgao === oc.id_orgao) : [];
  const outras = state.equipes.filter((e) => !doOrgao.includes(e));
  const ordenar = (l) => [...l].sort((a, b) => (a.status_disponibilidade === "EM_MISSAO" ? -1 : 1) - (b.status_disponibilidade === "EM_MISSAO" ? -1 : 1));
  const opt = (e) => `<option value="${e.id_equipe}">${esc(e.nome_equipe)} (${esc(e.orgao_sigla)}) · ${EQ_LABEL[e.status_disponibilidade] || esc(e.status_disponibilidade)}</option>`;
  selEq.innerHTML = `<option value="">Selecione a equipe…</option>` +
    (doOrgao.length ? `<optgroup label="Equipes do ${esc(oc.orgao_sigla)}">${ordenar(doOrgao).map(opt).join("")}</optgroup>` : "") +
    (outras.length ? `<optgroup label="Outras equipes">${ordenar(outras).map(opt).join("")}</optgroup>` : "");
  if (vEq && state.equipes.some((e) => String(e.id_equipe) === vEq)) selEq.value = vEq;
  else if (doOrgao.length && !selEq.dataset.touched) selEq.value = String(ordenar(doOrgao)[0].id_equipe);
}
$("#i-oc").addEventListener("change", () => { delete $("#i-eq").dataset.touched; preencherFormInspecao(); });
$("#i-eq").addEventListener("change", (e) => { e.target.dataset.touched = "1"; });

function irParaInspecao(idOc) {
  mapa.closePopup();
  irParaAba("inspecoes");
  $("#i-oc").value = String(idOc);
  delete $("#i-eq").dataset.touched;
  preencherFormInspecao();
  $("#i-area").focus();
}

$("#form-inspecao").addEventListener("submit", async (e) => {
  e.preventDefault();
  const f = e.target, btn = e.submitter; btn.disabled = true;
  const corpo = {
    id_ocorrencia: Number(f.id_ocorrencia.value),
    id_equipe: Number(f.id_equipe.value),
    area_afetada_ha: Number(f.area_afetada_ha.value),
    relatorio_campo: f.relatorio_campo.value.trim(),
    encerrar_ocorrencia: f.encerrar_ocorrencia.checked,
  };
  try {
    await api("/inspecoes", { method: "POST", body: corpo });
    toast("ok", `Inspeção registrada na ocorrência #${corpo.id_ocorrencia}`,
      corpo.encerrar_ocorrencia ? "Ocorrência e alerta marcados como CONCLUÍDO." : "Ocorrência segue em atendimento.");
    f.reset(); f.encerrar_ocorrencia.checked = true;
    delete $("#i-eq").dataset.touched;
    state.inspecoes = [];
    await atualizar();
    state.inspecoes = await api("/inspecoes").catch(() => state.inspecoes);
    renderInspecoes();
  } catch (err) {
    toast("err", "Não foi possível registrar a inspeção", err.message);
  } finally { btn.disabled = false; }
});

/* ---------------------------------------------------------------------
   Órgãos e equipes
   --------------------------------------------------------------------- */
$$("[data-toggle]").forEach((b) => b.addEventListener("click", () => { const f = $(`#${b.dataset.toggle}`); f.hidden = !f.hidden; }));

async function enviarForm(e, caminho, titulo, tratar = (x) => x) {
  e.preventDefault();
  const f = e.target, btn = e.submitter; btn.disabled = true;
  try {
    const corpo = tratar(Object.fromEntries(new FormData(f)));
    await api(caminho, { method: "POST", body: corpo });
    toast("ok", titulo);
    f.reset(); f.hidden = true;
    [state.orgaos, state.equipes] = await Promise.all([api("/orgaos"), api("/equipes")]);
    renderOrgaosEquipes(); icons();
  } catch (err) {
    toast("err", "Falha ao salvar", err.message);
  } finally { btn.disabled = false; }
}
$("#form-orgao").addEventListener("submit", (e) => enviarForm(e, "/orgaos", "Órgão cadastrado", (c) => ({ ...c, telefone_contato: c.telefone_contato || null })));
$("#form-equipe").addEventListener("submit", (e) => enviarForm(e, "/equipes", "Equipe cadastrada", (c) => ({ ...c, id_orgao: Number(c.id_orgao) })));

/* ---------------------------------------------------------------------
   Ações delegadas (popups do mapa, tabelas, listas)
   --------------------------------------------------------------------- */
document.addEventListener("click", async (e) => {
  const el = e.target.closest("[data-action]");
  if (!el || el.tagName === "SELECT") return;
  const acao = el.dataset.action;

  if (acao === "despachar") abrirDespacho(Number(el.dataset.id));
  if (acao === "inspecao") irParaInspecao(Number(el.dataset.oc));
  if (acao === "localizar") {
    irParaAba("monitor");
    const id = Number(el.dataset.id);
    if (state.marcadores.has(id)) setTimeout(() => selecionarAlerta(id), 120);
    else {
      setTimeout(() => mapa.flyTo([Number(el.dataset.lat), Number(el.dataset.lon)], 10, { duration: 1.2 }), 120);
      toast("info", `Alerta #${id} fora dos filtros atuais`, "Centralizado no mapa; limpe os filtros para ver o marcador.");
    }
  }
  if (acao === "toggle-equipe") {
    const novo = el.dataset.st === "DISPONIVEL" ? "EM_MISSAO" : "DISPONIVEL";
    try {
      await api(`/equipes/${el.dataset.id}/status`, { method: "PATCH", body: { status_disponibilidade: novo } });
      toast("ok", `Equipe marcada como ${EQ_LABEL[novo]}`);
      atualizar({ silencioso: true });
    } catch (err) { toast("err", "Falha ao alterar equipe", err.message); }
  }
});

document.addEventListener("change", async (e) => {
  const el = e.target.closest('select[data-action="status"]');
  if (!el) return;
  try {
    await api(`/alertas/${el.dataset.id}/status`, { method: "PATCH", body: { status_alerta: el.value } });
    toast("ok", `Alerta #${el.dataset.id} → ${STATUS_LABEL[el.value]}`);
    mapa.closePopup();
    atualizar({ silencioso: true });
  } catch (err) { toast("err", "Falha ao alterar status", err.message); }
});

/* ---------------------------------------------------------------------
   Inicialização
   --------------------------------------------------------------------- */
(async function iniciar() {
  icons();
  tick(true);
  api("/biomas").then((b) => {
    state.biomas = b;
    $("#f-bioma").innerHTML = `<option value="">Todos os biomas</option>` +
      b.map((x) => `<option value="${x.id_bioma}">${esc(x.nome_bioma)}</option>`).join("");
  }).catch(() => {});
  await atualizar();
})();
