// ミキサーの画面。アナログとデジタルは同じ部品で描き、上部のタブで切り替える。
// 編集は即時に保存・反映する(操作しながら調整するため)。入力が不正な間は保存せず、理由を表示する。

const MIXERS = {
  analog: {targetPrefix: "axis.in.", policies: ["priority", "latest", "max", "min", "sum", "average"]},
  digital: {targetPrefix: "button.in.", policies: ["or", "and", "priority", "latest"]},
};
let strings = {}, lang = null, catalog = [], kind = "analog", view = "analog";
const S = {analog: {saved: null, draft: null, selected: 0, live: {}, timer: null},
           digital: {saved: null, draft: null, selected: 0, live: {}, timer: null}};
const $ = (id) => document.getElementById(id);
const t = (k, p = {}) => (strings[k] || k).replace(/\{(\w+)\}/g, (_, n) => (n in p ? p[n] : `{${n}}`));
const post = async (url, body) => (await fetch(url, {method: "POST", body: JSON.stringify(body || {})})).json();
const clone = (x) => JSON.parse(JSON.stringify(x));
const cur = () => S[kind];
const analog = () => kind === "analog";

function el(tag, cls = "", text = "") {
  const e = document.createElement(tag);
  if (cls) e.className = cls;
  if (text !== "") e.textContent = text;
  return e;
}

function button(text, onclick, cls = "", label = "") {
  const b = el("button", cls, text);
  b.onclick = onclick;
  if (label) { b.setAttribute("aria-label", label); b.title = label; }
  return b;
}

// ---- カタログ ----
function portOf(topic, direction) { return catalog.find((p) => p.topic === topic && p.direction === direction); }
function portText(p, topic) {
  if (!p) return topic ? `${topic} ${t("not_found")}` : t("choose");
  return `${p.plugin_name} / ${p.label}` + (p.running ? "" : " " + t("stopped"));
}
function sourceChoices() {
  return catalog.filter((p) => p.direction === "publish" && !p.topic.endsWith("*") &&
    (p.topic.startsWith("axis.out.") || p.topic.startsWith("button.out.")));
}
function targetChoices() {
  return catalog.filter((p) => p.direction === "subscribe" && !p.topic.endsWith("*") && p.topic.startsWith(MIXERS[kind].targetPrefix));
}
function rangeOf(topic, direction) {
  const r = (portOf(topic, direction) || {}).range;
  return Array.isArray(r) && r.length === 2 && r[1] > r[0] ? r : [0, 1];
}

function topicSelect(value, choices, onchange) {
  const s = el("select");
  s.style.flex = "1";
  const add = (v, text, title) => { const o = el("option", "", text); o.value = v; o.title = title || v; s.appendChild(o); };
  if (!value || !choices.some((p) => p.topic === value)) add(value, portText(null, value));
  for (const p of choices) add(p.topic, portText(p), p.topic);
  s.value = value;
  s.onchange = () => onchange(s.value);
  return s;
}

// ---- 数値入力: [-] 値 [+] ----
function stepper(value, {step, min, max, digits = 2}, onchange) {
  const wrap = el("span", "stepper");
  const input = el("input");
  input.type = "number"; input.step = step; input.min = min; input.max = max;
  input.value = Number(value).toFixed(digits);
  const set = (v) => {
    v = Math.min(max, Math.max(min, Math.round(v / step) * step));
    input.value = v.toFixed(digits);
    onchange(v);
  };
  input.onchange = () => { const v = parseFloat(input.value); if (!Number.isNaN(v)) set(v); };
  wrap.append(button("-", () => set(parseFloat(input.value) - step), "", t("button.decrease")), input,
              button("+", () => set(parseFloat(input.value) + step), "", t("button.increase")));
  return wrap;
}

function field(labelKey, control) {
  const f = el("label", "field");
  f.append(el("span", "small", t(labelKey)), control);
  return f;
}

function check(labelKey, value, onchange) {
  const l = el("label", "check");
  const c = el("input");
  c.type = "checkbox"; c.checked = value;
  c.onchange = () => onchange(c.checked);
  l.append(c, el("span", "", t(labelKey)));
  return l;
}

// ---- 値のバー ----
function bar(range, tall = false) {
  const b = el("div", "bar" + (tall ? " tall" : ""));
  b.dataset.lo = range[0]; b.dataset.hi = range[1];
  b.appendChild(el("div", "fill"));
  return b;
}
function pos(b, v) { const lo = +b.dataset.lo, hi = +b.dataset.hi; return Math.max(0, Math.min(1, (v - lo) / (hi - lo))) * 100; }
function setBar(b, v) {
  const f = b.querySelector(".fill");
  if (v == null) { setStyle(f, "width", "0"); return; }
  const lo = +b.dataset.lo, hi = +b.dataset.hi;
  const zero = lo < 0 && hi > 0 ? pos(b, 0) : 0;
  const p = pos(b, v);
  setStyle(f, "left", Math.min(zero, p) + "%");
  setStyle(f, "width", Math.abs(p - zero) + "%");
}
function setMarks(b, point, onAt, offAt) {
  let band = b.querySelector(".band"), mark = b.querySelector(".mark");
  if (!band) { band = el("div", "band"); mark = el("div", "mark"); b.append(band, mark); }
  band.style.left = pos(b, offAt) + "%"; band.style.width = (pos(b, onAt) - pos(b, offAt)) + "%";
  mark.style.left = pos(b, point) + "%";
}
function thresholds(point, h, lo, hi) {
  h = Math.min(0.2, Math.max(0.05, h));
  const p = Math.min(hi - h / 2, Math.max(lo + h / 2, point));
  return [p, p + h / 2, p - h / 2];
}
const fmt = (v, signed) => v == null ? "-" : (signed && v >= 0 ? "+" : "") + Number(v).toFixed(3);

// ---- 編集 ----
function changed(rebuild = false) {
  if (rebuild) render();
  renderStatus(t("saving"), "muted");
  const k = kind, st = cur();
  clearTimeout(st.timer);
  st.timer = setTimeout(() => save(k), 400);
}

async function save(k) {
  const st = S[k];
  const r = await post("/api/save", {kind: k, channels: st.draft});
  if (k !== kind) return;
  if (r.ok) { st.saved = r.config.channels; renderStatus(t("saved"), "muted"); }
  else renderStatus(t("unsaved", {error: r.error}), "msg-error");
  renderList();
}

function renderStatus(text, cls) { setText($("status"), text); setClass($("status"), "small " + cls); }

// チャンネルの ID は内部の識別用で、画面には出さない
function newChannel() {
  const draft = cur().draft;
  const used = new Set(draft.map((c) => c.id));
  let n = draft.length + 1;
  while (used.has("ch" + n)) n++;
  const c = {id: "ch" + n, enabled: true, target: "", policy: MIXERS[kind].policies[0], sources: []};
  if (analog()) Object.assign(c, {neutral: null});
  return c;
}

function newSource() {
  return analog()
    ? {topic: "", invert: false, normalize: true, scale: 1, offset: 0, deadzone: 0.02, idle_timeout_ms: 0,
       on_value: 1, off_value: 0, ramp_up_ms: 0, ramp_down_ms: 0}
    : {topic: "", invert: false, point: 0.5, hysteresis: 0.1, debounce_ms: 30, idle_timeout_ms: 0};
}

// ---- 描画 ----
function moveChannel(i, delta) {
  const st = cur(), j = i + delta;
  if (j < 0 || j >= st.draft.length) return;
  st.draft.splice(j, 0, st.draft.splice(i, 1)[0]);
  if (st.selected === i) st.selected = j;
  else if (st.selected === j) st.selected = i;
  changed(true);
}

// 一覧の名前: 結線元が1つなら「結線元 -> 結線先」、複数なら「結線元 N件 -> 結線先」
function channelName(c) {
  const target = portText(portOf(c.target, "subscribe"), c.target);
  const n = c.sources.length;
  let source = t("sources_none");
  if (n === 1) source = c.sources[0].topic ? portText(portOf(c.sources[0].topic, "publish"), c.sources[0].topic) : t("choose");
  else if (n > 1) source = t("sources_count", {count: n});
  return `${source}  ->  ${target}`;
}

function renderList() {
  const st = cur();
  const tbody = $("channels").querySelector("tbody");
  $("channels-empty").hidden = st.draft.length > 0;
  tbody.replaceChildren(...st.draft.map((c, i) => {
    // 行のどこを押しても選択できる。▲▼ は行の選択とは別の操作にする
    const tr = el("tr", "channel" + (i === st.selected ? " selected" : "") + (c.enabled ? "" : " disabled"));
    tr.onclick = () => { if (st.selected !== i) { st.selected = i; render(); } };
    tr.setAttribute("aria-selected", i === st.selected);
    const name = el("td", "name", channelName(c) + (c.enabled ? "" : "  " + t("disabled")));
    name.title = name.textContent;
    const valueCell = el("td", "mono num value");
    const dot = el("span", "dot"); dot.dataset.liveDot = "ch:" + c.id;
    valueCell.append(dot, " ", liveText("ch:" + c.id));
    const move = el("td", "move");
    const up = button("▲", (e) => { e.stopPropagation(); moveChannel(i, -1); }, "", t("button.up"));
    const down = button("▼", (e) => { e.stopPropagation(); moveChannel(i, 1); }, "", t("button.down"));
    up.disabled = i === 0;
    down.disabled = i === st.draft.length - 1;
    move.append(up, down);
    tr.append(name, valueCell, move);
    return tr;
  }));
}

function renderEditor() {
  const st = cur();
  const box = $("editor");
  box.replaceChildren();
  const c = st.draft[st.selected];
  box.hidden = !c;
  if (!c) return;
  const outRange = rangeOf(c.target, "subscribe");

  const head = el("div", "row");
  head.append(el("h3", "", t("head.channel")),
              check("label.enabled", c.enabled, (v) => { c.enabled = v; changed(true); }),
              el("span", "spacer"),
              button(t("button.delete_channel"), () => { st.draft.splice(st.selected, 1); st.selected = Math.max(0, st.selected - 1); changed(true); }, "danger"));
  box.append(head);

  const tgt = el("div", "row");
  tgt.append(field("label.target", topicSelect(c.target, targetChoices(), (v) => { c.target = v; changed(true); })));
  box.append(tgt);

  const pol = el("div", "row");
  const ps = el("select");
  for (const p of MIXERS[kind].policies) { const o = el("option", "", t("policy." + p)); o.value = p; ps.appendChild(o); }
  ps.value = c.policy;
  ps.onchange = () => { c.policy = ps.value; changed(); };
  pol.append(field("label.policy", ps));
  if (analog()) {
    const auto = outRange[0] < 0 && outRange[1] > 0 ? 0 : outRange[0];
    pol.append(field("label.neutral", stepper(c.neutral ?? auto, {step: 0.01, min: outRange[0], max: outRange[1]},
                                              (v) => { c.neutral = v; changed(); })));
  }
  box.append(pol);

  const out = el("div", "row");
  out.append(el("span", "small", t("label.output")));
  if (analog()) {
    const b = bar(outRange, true); b.dataset.live = "ch:" + c.id;
    out.append(b, liveText("ch:" + c.id));
  } else {
    const badge = el("span", "badge"); badge.dataset.liveBadge = "ch:" + c.id;
    out.append(badge);
  }
  box.append(out);

  box.append(el("h3", "", t("head.sources")));
  if (!c.sources.length) box.append(el("p", "small muted", t("empty.sources")));
  c.sources.forEach((s, i) => box.append(renderSource(c, s, i, outRange)));
  box.append(button("+ " + t("button.add_source"), () => { c.sources.push(newSource()); changed(true); }));
}

function renderSource(c, s, i, outRange) {
  const card = el("div", "card source");
  const key = `src:${c.id}|${s.topic}`;
  const isAxis = s.topic.startsWith("axis.");
  const top = el("div", "row");
  const up = button("▲", () => { c.sources.splice(i - 1, 0, c.sources.splice(i, 1)[0]); changed(true); }, "", t("button.up"));
  const down = button("▼", () => { c.sources.splice(i + 1, 0, c.sources.splice(i, 1)[0]); changed(true); }, "", t("button.down"));
  up.disabled = i === 0;
  down.disabled = i === c.sources.length - 1;
  top.append(topicSelect(s.topic, sourceChoices(), (v) => { s.topic = v; changed(true); }),
             button(t("button.delete"), () => { c.sources.splice(i, 1); changed(true); }, "danger"), up, down);
  card.append(top);

  const srcRange = rangeOf(s.topic, "publish");
  const liveRow = el("div", "row");
  const state = el("span", "badge"); state.dataset.liveBadge = key;
  const b = analog() ? bar(outRange) : bar(isAxis ? srcRange : [0, 1], true);
  b.dataset.live = key;
  liveRow.append(state, b, liveText(key, true));
  card.append(liveRow);

  const opts = el("div", "row");
  opts.append(check("label.invert", s.invert, (v) => { s.invert = v; changed(); }));
  if (analog() && isAxis) {
    opts.append(check("label.normalize", s.normalize, (v) => { s.normalize = v; changed(); }),
                field("label.scale", stepper(s.scale, {step: 0.05, min: -10, max: 10}, (v) => { s.scale = v; changed(); })),
                field("label.offset", stepper(s.offset, {step: 0.01, min: -1, max: 1}, (v) => { s.offset = v; changed(); })),
                field("label.deadzone", stepper(s.deadzone, {step: 0.01, min: 0, max: 0.5}, (v) => { s.deadzone = v; changed(); })));
  } else if (analog()) {
    opts.append(field("label.on_value", stepper(s.on_value, {step: 0.05, min: outRange[0], max: outRange[1]}, (v) => { s.on_value = v; changed(); })),
                field("label.off_value", stepper(s.off_value, {step: 0.05, min: outRange[0], max: outRange[1]}, (v) => { s.off_value = v; changed(); })),
                field("label.ramp_up", stepper(s.ramp_up_ms, {step: 50, min: 0, max: 5000, digits: 0}, (v) => { s.ramp_up_ms = v; changed(); })),
                field("label.ramp_down", stepper(s.ramp_down_ms, {step: 50, min: 0, max: 5000, digits: 0}, (v) => { s.ramp_down_ms = v; changed(); })));
  } else if (isAxis) {
    const note = el("span", "small muted");
    const redraw = () => {
      const [p, on, off] = thresholds(s.point, s.hysteresis, srcRange[0], srcRange[1]);
      setMarks(liveRow.querySelector(".bar"), p, on, off);
      note.textContent = t("note.threshold", {point: p.toFixed(2), on: on.toFixed(2), off: off.toFixed(2)});
    };
    opts.append(field("label.point", stepper(s.point, {step: 0.01, min: srcRange[0], max: srcRange[1]}, (v) => { s.point = v; redraw(); changed(); })),
                field("label.hysteresis", stepper(s.hysteresis, {step: 0.01, min: 0.05, max: 0.2}, (v) => { s.hysteresis = v; redraw(); changed(); })),
                note);
    setTimeout(redraw);
  }
  if (!analog()) {
    opts.append(field("label.debounce", stepper(s.debounce_ms ?? 30, {step: 10, min: 0, max: 500, digits: 0},
                                                (v) => { s.debounce_ms = Math.round(v); changed(); })));
  }
  opts.append(field("label.idle", stepper(s.idle_timeout_ms / 1000, {step: 0.5, min: 0, max: 600, digits: 1},
                                          (v) => { s.idle_timeout_ms = Math.round(v * 1000); changed(); })));
  card.append(opts);
  return card;
}

function render() {
  if (cur().draft === null) return;
  $("add-channel").textContent = t(analog() ? "button.add_analog" : "button.add_digital");
  $("head-channels").textContent = t(analog() ? "head.analog" : "head.digital");
  $("channels-empty").textContent = t(analog() ? "empty.analog" : "empty.digital");
  renderList();
  renderEditor();
  applyLive();
}

// ---- 現在値(構造を組み直さずに値だけ差し替える) ----
function liveText(key, detail = false) {
  const s = el("span", "mono");
  s.dataset.liveText = key;
  if (detail) s.dataset.detail = "1";
  return s;
}

// 毎秒7回ほど呼ばれる。要素は使い回しており、書き込みも set*() を通して
// 「変わったときだけ」にする(plugin/09_webview_ui/rendering.md §1.2)
function applyLive() {
  const live = cur().live;
  for (const e of document.querySelectorAll(".bar[data-live]")) {
    const v = live[e.dataset.live];
    setBar(e, v ? (analog() || v.sources ? v.value : v.raw) : null);
  }
  for (const e of document.querySelectorAll("[data-live-text]")) {
    const v = live[e.dataset.liveText];
    setText(e, v ? fmtValue(v, !!e.dataset.detail) : "-");
  }
  for (const e of document.querySelectorAll("[data-live-dot]")) {
    const v = live[e.dataset.liveDot];
    setClass(e, "dot" + (v && (analog() ? v.active_source != null : v.value) ? " ok" : ""));
  }
  for (const e of document.querySelectorAll("[data-live-badge]")) {
    const v = live[e.dataset.liveBadge];
    let text, cls;
    if (!v) { text = t("state.inactive"); cls = "badge"; }
    else if (v.sources) {                 // チャンネル(デジタルのみ)
      text = t(v.value ? "state.on" : "state.off"); cls = "badge" + (v.value ? " ok" : "");
    } else if (!v.active) {
      text = v.peers === 0 ? t("state.lost") : t("state.inactive"); cls = "badge";
    } else if (analog()) {
      text = v.adopted ? t("state.adopted") : t("state.active"); cls = "badge" + (v.adopted ? " ok" : "");
    } else {
      text = t(v.state ? "state.on" : "state.off"); cls = "badge" + (v.state ? " ok" : "");
    }
    setText(e, text);
    setClass(e, cls);
  }
}

function fmtValue(v, detail = false) {
  if (v.sources) return analog() ? fmt(v.value, v.signed) : (v.value ? "ON" : "OFF");
  if (analog()) return fmt(v.value, v.signed) + (detail && v.raw != null ? `  (${t("label.raw")} ${fmt(v.raw)})` : "");
  return fmt(v.raw);
}

async function pollLive() {
  try {
    const r = await (await fetch("/api/live")).json();
    if (r.lang !== lang) { await loadStrings(); render(); }
    document.documentElement.dataset.theme = r.theme;
    for (const k of Object.keys(S)) {
      const live = {};
      for (const c of r.channels[k] || []) {
        live["ch:" + c.id] = c;
        for (const s of c.sources) live[`src:${c.id}|${s.topic}`] = s;
      }
      S[k].live = live;
    }
    applyLive();
  } catch (e) {}
}

async function loadStrings() {
  const r = await (await fetch("/api/strings")).json();
  strings = r.strings; lang = r.lang;
  document.documentElement.lang = lang;
  for (const e of document.querySelectorAll("[data-t]")) e.textContent = t(e.dataset.t);
  renderUsage($("usage"), strings);
  renderChanges($("changes"), strings);
}

async function loadState() {
  const s = await (await fetch("/api/state")).json();
  setData(document.documentElement, "theme", s.theme);
  const catalogChanged = JSON.stringify(catalog) !== JSON.stringify(s.catalog);
  catalog = s.catalog;
  setText($("version"), s.version);
  let first = false;
  for (const k of Object.keys(S)) {
    if (S[k].saved === null) { S[k].saved = s.config[k].channels; S[k].draft = clone(S[k].saved); first = true; }
  }
  if (first || (catalogChanged && !document.activeElement?.matches("input, select"))) render();
}

function showView(name) {
  view = name;
  for (const b of document.querySelectorAll(".views button")) b.setAttribute("aria-selected", b.dataset.view === name);
  const mixer = name in MIXERS;
  if (mixer && kind !== name) { kind = name; renderStatus("", "muted"); render(); }
  for (const s of document.querySelectorAll("section")) s.hidden = s.id !== "view-" + (mixer ? "mixer" : name);
}
for (const b of document.querySelectorAll(".views button")) b.onclick = () => showView(b.dataset.view);
$("add-channel").onclick = () => { const st = cur(); st.draft.push(newChannel()); st.selected = st.draft.length - 1; changed(true); };

showView("analog");
initToolSettings();
loadStrings().then(loadState).then(pollLive);
pollWhileVisible(pollLive, 150);
pollWhileVisible(loadState, 2000);          // カタログ(結線先・結線元の候補)の変化に追従する
