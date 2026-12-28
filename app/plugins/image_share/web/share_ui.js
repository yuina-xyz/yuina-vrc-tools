// 画像共有の画面 3/3: 共有・QRコード・設定・定期更新。最後に画面を動かし始める
// ---- 共有(共有中は画面の操作を止める) ----
async function share(kind) {
  if (!usable()) return;
  const target = sel;
  hideToast();
  showProgress({phase: "converting", kind, name: target.name});
  const r = await post("/api/send", {kind, path: target.path, edit: editOf(target.path)});
  if (!r.ok) { showError(t("error.title_share"), r.error, target.name); return; }
  pollJob();
}
$("share-image").onclick = () => share("image");
$("share-video").onclick = () => share("video");
$("cancel").onclick = async () => { await post("/api/cancel"); $("overlay").hidden = true; showToast(t("state.cancelled"), "neutral"); };

function showProgress(job) {
  $("overlay").hidden = false;
  $("overlay").classList.remove("error");
  $("overlay-title").textContent = t("phase." + job.phase + (job.kind === "video" && job.phase === "converting" ? "_video" : ""));
  $("overlay-text").textContent = job.name;
  $("overlay-text").hidden = false;
  $("overlay-detail").hidden = true;
  $("cancel").hidden = false;
  $("overlay-close").hidden = true;
  $("cancel").focus();
}

async function pollJob() {
  const s = await (await fetch("/api/state")).json();
  state = s;
  const job = s.job;
  if (!job) { $("overlay").hidden = true; return; }
  if (job.phase === "done") {
    $("overlay").hidden = true;
    showToast(t("state.copied", {url: job.url}));
    if (!viewerOpen) reloadCurrent();
    else if (view === "history") loadHistory();
    return;
  }
  if (job.phase === "error") { showError(t("error.title_share"), job.error, job.name); renderWarn(); return; }
  if (job.phase === "cancelled") { $("overlay").hidden = true; return; }
  showProgress(job);
  setTimeout(pollJob, 300);
}

// ---- QRコードの読み取り(ui_viewer.md §4)。元の写真の全体を読み、見つかったものをすべて並べる ----
let qrSeq = 0;
async function readQr() {
  if (!usable()) return;
  const target = sel, seq = ++qrSeq;
  hideToast();
  setText($("qrscan-title"), t("qr.reading"));
  setHidden($("qrscan-list"), true);
  setHidden($("qrscan-note"), true);
  setHidden($("qrscan"), false);
  $("qrscan-close").focus();
  let r;
  try { r = await post("/api/qr", {path: target.path}); } catch (e) { r = {ok: false, error: String(e)}; }
  if (seq !== qrSeq || $("qrscan").hidden) return;                   // 読み取りの間に閉じた
  if (!r.ok) { closeQr(); showError(t("error.title_qr"), r.error, target.name); return; }
  if (!r.codes.length) { closeQr(); showToast(t("qr.none"), "neutral"); return; }
  setText($("qrscan-title"), t("head.qr", {count: r.codes.length}));
  syncRows($("qrscan-list"), r.codes, makeQrRow, fillQrRow);
  $("qrscan-list").scrollTop = 0;
  setHidden($("qrscan-list"), false);
  setHidden($("qrscan-note"), !r.codes.some((c) => c.url));
  const first = $("qrscan-list").querySelector(".acts button:not([hidden])");
  if (first) first.focus();
}
// 行は使い回す。押したときの中身は行の dataset から読む(rendering.md §1)
function makeQrRow() {
  const row = el("div", "qrscan-row");
  row._no = el("span", "no");
  const body = el("div");
  row._txt = el("p", "txt");
  row._kind = el("p", "kind", t("qr.not_url"));
  body.append(row._txt, row._kind);
  const acts = el("div", "acts");
  row._open = el("button", "", t("button.qr_open"));
  row._copy = el("button", "", t("button.qr_copy"));
  row._open.onclick = () => openQrUrl(row.dataset.text);
  row._copy.onclick = () => copyQrText(row.dataset.text);
  acts.append(row._open, row._copy);
  row.append(row._no, body, acts);
  return row;
}
function fillQrRow(row, code, i) {
  setData(row, "text", code.text);
  setText(row._no, String(i + 1));
  setText(row._txt, code.text);
  row._txt.classList.toggle("url", code.url);
  setHidden(row._kind, code.url);
  setHidden(row._open, !code.url);
}
async function openQrUrl(url) {
  const r = await post("/api/open_url", {url});
  if (r.ok) showToast(t("state.qr_opened", {url}), "neutral");
  else showError(t("error.qr_open"), "", url);                   // エラーは QRコードの画面の上に重ねる(閉じると戻る)
}
async function copyQrText(text) {
  const r = await post("/api/copy_text", {text});
  if (r.ok) showToast(t("state.qr_copied", {text: text.length > 200 ? text.slice(0, 200) + "…" : text}));
  else showError(t("error.qr_copy"), "", text);
}
function closeQr() { qrSeq++; setHidden($("qrscan"), true); if (viewerOpen) $("v-qr").focus(); }
$("qrscan-close").onclick = closeQr;

// ---- スマホ(アイデアのみ。読み取れないダミーの二次元コードを描く) ----
function drawDummyQr() {
  const n = 29, finder = (x, y) => [[0, 0], [n - 7, 0], [0, n - 7]].some(([fx, fy]) => x >= fx && x < fx + 7 && y >= fy && y < fy + 7);
  let seed = 20260915, cells = "";
  const rand = () => (seed = (seed * 1103515245 + 12345) % 2147483648) / 2147483648;
  for (let y = 0; y < n; y++) for (let x = 0; x < n; x++) {
    let on;
    if (finder(x, y)) {
      const fx = x < 7 ? x : x - (n - 7), fy = y < 7 ? y : y - (n - 7);
      const d = Math.max(Math.abs(fx - 3), Math.abs(fy - 3));
      on = d !== 2;
    } else on = rand() < 0.45;
    if (on) cells += `M${x} ${y}h1v1h-1z`;
  }
  $("qr").innerHTML = `<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 ${n} ${n}" shape-rendering="crispEdges"><path d="${cells}" fill="#000"/></svg>`;
}

// ---- 設定 ----
// 設定は変更した時点で保存する(plugin/09_webview_ui/views.md §1.1)。入力中に欄を組み直さないよう、保存だけを行う
const saver = autoSaver(async () => {
  const r = await post("/api/config", {config: form});
  flashSaved($("save-msg"), r.ok ? t("saved") : "");
  if (r.ok) { await refresh(); await loadPhotos(month, true); }
});
function textInput(obj, key, placeholder = "") {
  const i = el("input"); i.type = "text"; i.value = obj[key]; i.placeholder = placeholder;
  i.oninput = () => { obj[key] = i.value; saver.later(); };     // 入力が止まってから保存する
  return i;
}
function numInput(obj, key, step, min, max) {
  const i = el("input"); i.type = "number"; i.step = step; i.min = min; i.max = max; i.value = obj[key]; i.style.width = "7rem";
  i.onchange = () => { const v = parseFloat(i.value); if (!Number.isNaN(v)) { obj[key] = v; saver.now(); } }; return i;
}
function rows(container, pairs) { container.replaceChildren(...pairs.flatMap(([k, c]) => [el("span", "", t(k)), c])); }
function buildSettings() {
  const f = form;
  rows($("folder"), [["label.photo_folder", textInput(f, "photo_folder", state ? state.vrchat_root : "")]]);
  // 主・副・予備サーバーのアドレス
  rows($("server"), [...f.servers.map((_, i) => [`label.server.${i}`, textInput(f.servers, i, state ? state.default_servers[i] : "")]),
                     ["label.maintenance_margin", numInput(f, "maintenance_margin_h", 1, 0, 72)],
                     ["label.upload_timeout", numInput(f, "upload_timeout_s", 1, 5, 120)]]);
  rows($("history-settings"), [["label.history_url_hours", numInput(f, "history_url_hours", 1, 1, 168)]]);
  rows($("capture-settings"), [["label.capture_short", numInput(f, "capture_short_s", 1, 0, 60)],
                               ["label.capture_long", numInput(f, "capture_long_s", 1, 0, 60)]]);
  $("capture-hide").checked = f.capture_hide_window;
  $("capture-hide").onchange = () => { f.capture_hide_window = $("capture-hide").checked; saver.now(); };
  rows($("video"), [["label.video_seconds", numInput(f, "video_seconds", 1, 5, 600)], ["label.video_fps", numInput(f, "video_fps", 1, 1, 30)]]);
  $("xs-enabled").checked = f.xsoverlay.enabled;
  $("xs-enabled").onchange = () => { f.xsoverlay.enabled = $("xs-enabled").checked; saver.now(); };
  rows($("xsoverlay"), [["label.host", textInput(f.xsoverlay, "host")], ["label.port", numInput(f.xsoverlay, "port", 1, 1, 65535)],
                        ["label.volume", numInput(f.xsoverlay, "volume", 0.1, 0, 1)], ["label.timeout", numInput(f.xsoverlay, "timeout_s", 1, 1, 30)]]);
}
const dateText = (sec) => new Date(sec * 1000).toLocaleString(lang, {month: "numeric", day: "numeric", hour: "2-digit", minute: "2-digit"});
// 設定の「サーバーの状態」では、1台ずつの状態(接続できない・メンテナンス)をすべて出す
function makeServerRow() {
  const tr = el("tr");
  const head = el("td");
  tr._name = el("div");
  head.appendChild(tr._name);
  const body = el("td");
  const st = el("span", "state");
  tr._dot = el("span", "dot");
  tr._state = el("span");
  st.append(tr._dot, tr._state);
  tr._url = el("div", "small muted mono");
  tr._error = el("div", "small msg-warn");
  tr._key = el("div", "small msg-warn");
  tr._maint = el("div");                 // メンテナンスの予定(0件以上)をこの中で使い回す
  tr._checked = el("div", "small muted");
  body.append(st, tr._url, tr._error, tr._key, tr._maint, tr._checked);
  tr.append(head, body);
  return tr;
}

function fillServerRow(tr, s) {
  setText(tr._name, t(`server.name.${s.index}`));
  const kind = s.in_maintenance ? "maintenance" : s.reachable === null ? "unchecked" : s.reachable ? "ok" : "down";
  setClass(tr._dot, "dot" + {ok: " ok", down: " warn", maintenance: "", unchecked: ""}[kind]);
  setText(tr._state, t("server." + kind) + (s.active ? " " + t("server.active") : ""));
  setText(tr._url, s.url);
  const err = kind === "down" && s.error ? s.error : "";
  setHidden(tr._error, !err);
  setText(tr._error, err);
  setHidden(tr._key, s.key !== "expired");
  setText(tr._key, s.key === "expired" ? t("error.key_expired") : "");
  syncRows(tr._maint, s.maintenance, () => el("div", "small"), (line, m) => {
    setClass(line, "small" + (s.avoided ? " msg-warn" : ""));
    setText(line, t(s.avoided ? "server.maintenance_avoided" : "server.maintenance_planned",
      {start: dateText(m.start), end: dateText(m.end), hours: state.config.maintenance_margin_h})
      + (m.message ? ` — ${m.message}` : ""));
  });
  setHidden(tr._checked, !s.checked_at);
  setText(tr._checked, s.checked_at ? t("server.checked", {time: dateText(s.checked_at)}) : "");
}

function renderServers() {
  if (!state) return;
  syncRows($("server-status").querySelector("tbody"), state.servers, makeServerRow, fillServerRow);
}
$("check-servers").onclick = async () => { await post("/api/check_servers"); setTimeout(refresh, 1500); setTimeout(refresh, 6000); };
async function saveConfig(cfg, msgKey) {
  const r = await post("/api/config", {config: cfg});
  if (r.ok) { form = clone(r.config); buildSettings(); await refresh(); await loadPhotos(month, true); }
  $("save-msg").textContent = r.ok ? t(msgKey) : "";
}
$("defaults").onclick = () => confirmInline($("defaults"), t("confirm.defaults"), t("button.confirm_defaults"), t("button.cancel"),
  () => saveConfig(clone(state.defaults), "defaults_restored"));

// ---- 定期更新 ----
// 警告はキーの期限切れと、3台とも使えないときだけ(本体が決める。1〜2台が使えないだけなら設定の「サーバーの状態」で見せる)
function renderWarn() {
  const w = state ? state.warn : "";
  setHidden($("server-warn"), !w || !PHOTO_VIEWS.includes(view));
  setText($("server-warn"), w);
}
// 2秒ごとに呼ばれるので、書き込みはすべて set*() を通す(../../doc_v2/plugin/09_webview_ui/rendering.md §1.2)
async function refresh() {
  try {
    const s = await (await fetch("/api/state")).json();
    if (s.lang !== lang) await loadStrings();
    state = s;
    setData(document.documentElement, "theme", s.theme);
    setText($("version"), s.version);
    setHidden($("no-ffmpeg"), s.ffmpeg);
    renderCount();
    if (usable()) setDisabled($("share-video"), !s.ffmpeg);
    renderWarn();
    if (view === "settings") renderServers();
  } catch (e) {}
}

drawDummyQr();
showView("basic");
initToolSettings();
loadStrings().then(async () => { await refresh(); await loadPhotos(""); renderPreview(); });
pollWhileVisible(refresh, 2000);
watchDrops();
// 履歴を表示している間は、期限を過ぎた URL の「もう一度コピー」を押せなくするため、ときどき読み直す
pollWhileVisible(() => { if (view === "history" && $("overlay").hidden && $("ask").hidden) loadHistory().catch(() => {}); }, 30000);
// 撮影した写真を追加する(基本で、選んだフォルダ、または VRChat の写真の表示できる最新の月を表示している間)。
// 新しい月のフォルダに写真が入ったら、写真を選んでいなければその月へ移る
pollWhileVisible(async () => {
  if (view !== "basic" || !list || !$("overlay").hidden || mode === "crop") return;
  if (list.source === "vrchat" && month !== list.latest) return;
  try {
    await loadPhotos(month, true);
    if (list.source === "vrchat" && list.latest !== month && !sel) await loadPhotos(list.latest);
    if (viewerOpen && !sel) closeViewer();                        // 表示していた写真が消えた
    else renderViewer();                                         // 拡大表示の件数・◀▶ を新しい一覧に合わせる
  } catch (e) {}
}, 3000);
