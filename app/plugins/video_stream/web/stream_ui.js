// 動画配信の画面。設定は `data-cfg="video.width"` の対応だけで読み書きする(欄を増やしても JS を増やさない)。
// 変更した時点で保存する(plugin/09_webview_ui/views.md §1.1)。定期更新は変わった値だけを書く(rendering.md §1.2)。
//
// プレビューと配信の操作は「配信」のいちばん上の枠にまとめてある(index.html)。
// 状態・理由・注記は「動作状況」に集め、出している間だけ書き換える。

let strings = {}, lang = null, cfg = null, caps = {}, devices = {}, presets = {};
let view = "stream", lastLive = {};
let browserRunning = false;                        // 配信用ブラウザが開いているか(ボタンの役割が変わる)
let browserOpening = false;                        // 開いている途中か(そのあいだボタンを押せなくする)
let pending = {};
let embedBusy = false, embedMessage = "";         // 表示役の窓をはめ込む枠の位置の知らせ
let seeking = false;                              // 再生位置のつまみを触っている間

const PREVIEW_VIEW = "stream";                     // プレビューと配信の操作を出すビュー
// 動作状況の別窓(ui_status.md §5)。同じページを動作状況だけにして Edge のアプリ窓で開く
const POPUP = new URLSearchParams(location.search).get("popup") === "status";
// 音ミュートを切り替えられない理由 -> 添える説明
const MUTE_LOCK = {stream_muted: "hint.audio_mute_stream", source_standby: "hint.audio_mute_standby",
                   audio_silent: "hint.audio_mute_silent"};
const LEVEL_SLOTS = 10;                            // 1秒ぶんのピークの数(api/live が返す)
const LOUD = 0.92;                                 // これを超えたら色を変える

const $ = (id) => document.getElementById(id);
const t = (k, p = {}) => (strings[k] || k).replace(/\{(\w+)\}/g, (_, n) => (n in p ? p[n] : "{" + n + "}"));
const post = async (url, body) => (await fetch(url, {method: "POST", body: JSON.stringify(body || {})})).json();
const get = async (url) => (await fetch(url)).json();

// ---- 設定の読み書き ----
function dig(obj, path) {
  return path.split(".").reduce((o, k) => (o == null ? o : o[k]), obj);
}

function into(obj, path, value) {
  const keys = path.split(".");
  let node = obj;
  for (const k of keys.slice(0, -1)) node = node[k] = node[k] || {};
  node[keys[keys.length - 1]] = value;
  return obj;
}

function readEl(el) {
  if (el.type === "checkbox") return el.checked;
  if (el.dataset.type === "number" || el.type === "number") {
    const v = parseFloat(el.value);
    return Number.isNaN(v) ? 0 : v;
  }
  return el.value;
}

const saver = autoSaver(async () => {
  const patch = pending;
  pending = {};
  if (!Object.keys(patch).length) return;
  const r = await post("/api/save", {config: patch});
  if (r.config) {
    adoptConfig(r.config);
    applyConfig();
    flashSaved($("saved"), r.ok ? t("saved") : t("save_failed"));
    // 配信元や、その中の対象を変えると配信ミュートが入る。次の定期更新を待たずに出す
    if (["source", "screen", "window", "camera", "file"].some((k) => k in patch)) poll();
  }
});

function queue(path, value, immediate) {
  into(pending, path, value);
  into(cfg, path, value);                       // 押した結果を先に画面へ出す
  applyEnabled();
  immediate ? saver.now() : saver.later();
}

function bindInputs() {
  for (const [attr, send] of [["cfg", queue], ["prof", queueProfile]]) {
    for (const el of document.querySelectorAll("[data-" + attr + "]")) {
      const path = el.dataset[attr];
      const immediate = el.tagName === "SELECT" || el.type === "checkbox";
      el.addEventListener("change", () => send(path, readEl(el), true));
      // プロファイルの文字・数値の欄は、欄から離れたときだけ保存する(入力中に保存で組み直さない・ui_profile.md §2)
      if (!immediate && attr === "cfg") el.addEventListener("input", () => send(path, readEl(el), false));
      if (!immediate && attr === "prof") el.addEventListener("blur", () => commitProfileInput(el));
    }
  }
  for (const b of document.querySelectorAll("button[data-for]")) {
    b.onclick = () => {
      const input = $(b.dataset.for);
      const step = parseFloat(b.dataset.step);
      const min = parseFloat(input.min), max = parseFloat(input.max);
      const digits = (String(step).split(".")[1] || "").length;
      let v = (parseFloat(input.value) || 0) + step;
      v = Math.min(max, Math.max(min, Number(v.toFixed(digits))));
      input.value = String(v);
      if (input.dataset.prof) queueProfile(input.dataset.prof, v, true);
      else queue(input.dataset.cfg, v, true);
    };
  }
}

// 届いた設定に差し替える。編集中のプロファイルへまだ送っていない変更は、差し替えたあとに重ね直す
function adoptConfig(next) {
  cfg = next;
  const p = editingProfile();
  if (p) for (const [path, value] of Object.entries(profPending)) into(p, path, value);
}

function applyConfig() {
  if (!cfg) return;
  const focused = document.activeElement;
  for (const el of document.querySelectorAll("[data-cfg]")) {
    if (el === focused) continue;               // 入力中の欄は組み直さない
    const value = dig(cfg, el.dataset.cfg);
    if (value === undefined) continue;
    if (el.type === "checkbox") setChecked(el, !!value);
    else setValue(el, String(value));
  }
  for (const b of document.querySelectorAll("#source-buttons button")) {
    setClass(b, b.dataset.source === cfg.source ? "on" : "");
    setAttr(b, "aria-pressed", String(b.dataset.source === cfg.source));
  }
  for (const name of ["screen", "window", "camera", "file", "web", "standby"]) {
    setHidden($("opt-" + name), cfg.source !== name);        // 選んだ配信元の欄だけを出す
  }
  webSizeOptions();
  favouriteRows();
  applyPlayModes();
  applyEnabled();
  profileRows();
  applyProfileEditor();
  applyCopyButton();
}

// キーフレーム間隔は3つの選択肢とカスタム。カスタムのときだけ単位と値の欄を出し、
// 秒でもフレーム数でも指せる。どれでも、もう一方の単位での値を横に出す。
const KEYFRAME_SECONDS = {low_latency: 0.5, standard: 1, quality: 2};
function applyKeyframe(v) {
  const custom = v.keyframe_mode === "custom";
  setHidden($("key-custom-label"), !custom);
  setHidden($("key-custom"), !custom);
  const frames = custom && v.keyframe_unit === "frames";
  setHidden($("key-seconds"), frames);
  setHidden($("key-frames"), !frames);
  const seconds = custom ? v.keyframe_s : (KEYFRAME_SECONDS[v.keyframe_mode] || 2);
  const gop = frames ? v.keyframe_frames : Math.max(1, Math.round(v.fps * seconds));
  setText($("keyframe-note"), frames
    ? t("keyframe.as_seconds", {s: (gop / Math.max(1, v.fps)).toFixed(2)})
    : t("keyframe.as_frames", {n: gop}));
}

function applyEnabled() {
  if (!cfg) return;
  // 「カスタム」の中身は、ウィンドウでは「カスタム」を選んでいるときだけ出す。全画面・カメラはいつも出す(ui_source.md §1)
  const custom = cfg.window.audio === "custom";
  for (const el of $("opt-window").querySelectorAll(".audio-custom")) setHidden(el, !custom);
  // デバイスは、チェックを入れているほうだけ選べる
  for (const el of document.querySelectorAll(".sel-audio-pc")) setDisabled(el, !cfg.audio.pc);
  for (const el of document.querySelectorAll(".sel-audio-input")) setDisabled(el, !cfg.audio.input);
}

// ---- プロファイル(ui_profile.md) ----
// 一覧は名前のボタン(押すと選ぶ)と[編集]の2つ。編集は一覧の下に出し、**変更した時点で保存する。**
// 選択・チェック・[-][+] はすぐ、文字・数値の欄は欄から離れたとき。閉じるときも、欄に残った値を保存する。
// 送る前の変更は `profPending`(欄の道筋 -> 値)に持つ。
// **配信中は選び直せず、配信に使っているプロファイルは編集できない**(`streaming`・behaviour_profile.md §1)。
let editingId = "", profPending = {}, profSaving = Promise.resolve(), streaming = false;

const editingProfile = () => (cfg && cfg.profiles.find((p) => p.id === editingId)) || null;
const selectedProfile = () => (cfg && cfg.profiles.find((p) => p.id === cfg.profile)) || null;

async function saveProfile() {
  const changed = profPending;
  profPending = {};
  const p = editingProfile();
  if (!p || !Object.keys(changed).length) return;
  const patch = {};
  for (const [path, value] of Object.entries(changed)) {
    if (path.startsWith("play_urls.")) patch.play_urls = p.play_urls.slice();   // 並びは丸ごと送る
    else into(patch, path, value);
  }
  const r = await post("/api/profile", {op: "update", id: p.id, patch});
  if (r.config) {
    adoptConfig(r.config);
    fillChoices();
    applyConfig();
    setClass($("profile-saved"), r.ok ? "small msg-ok" : "small msg-error");
    flashSaved($("profile-saved"), r.ok ? t("saved") : t("save_failed"));
  }
}
// 送るのは1つずつ順に行う(前の保存が済んでから次の差分を送る)
function saveProfileNow() { profSaving = profSaving.then(saveProfile); return profSaving; }

function queueProfile(path, value) {
  const p = editingProfile();
  if (!p) return;
  into(p, path, value);                          // 押した結果を先に画面へ出す
  profPending[path] = value;
  applyProfileEditor();
  saveProfileNow();
}

// 欄に残っている値(欄から離れる前のもの)も拾って保存し終えるまで待つ。閉じる・別のものを開く前に呼ぶ
async function flushProfile() {
  for (const el of document.querySelectorAll("#profile-editor input[data-prof]")) commitProfileInput(el);
  await saveProfileNow();
}

// 文字・数値の欄の値が、編集中のプロファイルと違っていれば保存へ回す(`change` が来ない離れ方の受け皿)
function commitProfileInput(el) {
  const p = editingProfile();
  if (!p || el.type === "checkbox" || el.readOnly) return;
  const value = readEl(el);
  if (String(value) !== String(dig(p, el.dataset.prof))) queueProfile(el.dataset.prof, value);
}

async function profileOp(body) {
  const r = await post("/api/profile", body);
  if (r.config) { adoptConfig(r.config); fillChoices(); applyConfig(); }
  return r;
}

// 編集を開く・閉じる(id が空なら閉じる)。どちらも画面は動かさない(ui_profile.md §2)
async function openEditor(id) {
  await flushProfile();
  editingId = id;
  profPending = {};
  fillChoices();
  applyConfig();
}

function profileRows() {
  syncRows($("profile-rows"), cfg.profiles, () => {
    const row = document.createElement("div");
    row.className = "row";
    row._name = document.createElement("button");
    row._edit = document.createElement("button");
    row._name.onclick = () => selectProfile(row.dataset.id);
    // もう一度押すと閉じる。配信に使っているものは、配信中は押せない
    row._edit.onclick = () => openEditor(editingId === row.dataset.id ? "" : row.dataset.id);
    row.append(row._name, row._edit);
    return row;
  }, (row, p) => {
    setData(row, "id", p.id);
    setClass(row, p.id === editingId ? "row editing" : "row");
    setText(row._name, p.name);
    setAttr(row._name, "title", p.name);
    setClass(row._name, p.id === cfg.profile ? "on" : "");
    setAttr(row._name, "aria-pressed", String(p.id === cfg.profile));
    setDisabled(row._name, streaming);
    setText(row._edit, t("button.profile_edit"));
    setDisabled(row._edit, streaming && p.id === cfg.profile);
    setAttr(row._edit, "aria-pressed", String(p.id === editingId));
  });
  setHidden($("profile-empty"), cfg.profiles.length > 0);
}

// 配信中は選び直せない(本体も断る・behaviour_profile.md §1)
async function selectProfile(id) {
  if (!cfg || cfg.profile === id || streaming) return;
  await profileOp({op: "select", id});
  poll();
}

function setReadOnly(el, on) { if (el && el.readOnly !== on) el.readOnly = on; }

function applyProfileEditor() {
  const p = editingProfile();
  if (!p) { editingId = ""; profPending = {}; }  // 消えたものの編集は閉じる
  setHidden($("profile-editor"), !p);
  if (!p) return;
  // 上の並び: 複製・削除・▲・▼・閉じる。端では、その向きの矢印を押せなくする
  const index = cfg.profiles.indexOf(p);
  setText($("profile-editing"), t("profile.editing", {name: p.name}));
  setDisabled($("profile-up"), index <= 0);
  setDisabled($("profile-down"), index >= cfg.profiles.length - 1);
  const focused = document.activeElement;
  for (const el of document.querySelectorAll("[data-prof]")) {
    if (el === focused) continue;               // 入力中の欄は組み直さない
    const value = dig(p, el.dataset.prof);
    if (value === undefined) continue;
    if (el.type === "checkbox") setChecked(el, !!value);
    else setValue(el, String(value));
  }
  setValue($("sel-size"), p.video.width + "x" + p.video.height);
  // プリセットで出す欄を変える。YouTube / TopazChat は配信アドレスが固定で、出し先は RTMP だけ
  const custom = p.preset === "custom", file = custom && p.output.kind === "file";
  for (const id of ["prof-kind-label", "prof-kind"]) setHidden($(id), !custom);
  for (const id of ["prof-url-label", "prof-url", "prof-key-label", "prof-key", "prof-play0-label", "prof-play0"]) {
    setHidden($(id), file);
  }
  for (const id of ["prof-play1-label", "prof-play1"]) setHidden($(id), !custom || file);
  for (const id of ["prof-file-label", "prof-file"]) setHidden($(id), !file);
  // YouTube はチャンネルIDの欄と、チャンネルごとに変わらない再生用URLの案内を出す
  for (const id of ["prof-channel-label", "prof-channel", "youtube-hint-pad", "youtube-hint"]) {
    setHidden($(id), p.preset !== "youtube");
  }
  setHidden($("play-hint"), file);
  setReadOnly($("prof-url"), !custom);
  setReadOnly($("prof-play0"), p.preset !== "custom");   // TopazChat はストリームキー、YouTube はチャンネルIDから作る
  setAttr($("prof-key"), "type", p.preset === "topaz" ? "text" : "password");
  setText($("preset-hint"), t("hint.preset_" + p.preset));
  // 動画ビットレートの上限(TopazChat は 2000 kbps)
  const max = ((presets.destinations || {})[p.preset] || {}).max_video_kbps || 0;
  setAttr($("v-bitrate"), "max", String(max || 80000));
  setText($("bitrate-max"), max ? t("hint.bitrate_max", {n: max}) : "");
  const warn = p.output.kind === "rtmp" && p.video.codec !== "h264";
  setHidden($("codec-warn"), !warn);
  setText($("codec-warn"), warn ? t("warn.rtmp_codec") : "");
  applyKeyframe(p.video);
}

// 選んでいるプロファイルの再生用URLのうち、入っているもの(ui.md §1.4)
const playUrls = () => ((selectedProfile() || {}).play_urls || []).filter((u) => u);

// 「URLコピー」は、写せる再生用URLが無ければ押せなくし、理由をツールチップに出す
function applyCopyButton() {
  const none = !playUrls().length;
  setDisabled($("btn-copy-url"), none);
  setAttr($("btn-copy-url"), "title", t(none ? "hint.copy_url_none" : "hint.copy_url"));
}

// ---- 選択肢 ----
function opts(select, items, keep) {
  if (!select) return;
  const list = items.slice();
  if (keep !== undefined && keep !== "" && !list.some((i) => String(i.value) === String(keep))) {
    list.unshift({value: keep, text: keep + " " + t("not_found")});
  }
  syncRows(select, list,
           () => document.createElement("option"),
           (option, item) => {
             setAttr(option, "value", String(item.value));
             setText(option, item.text);
             setAttr(option, "title", item.title || item.text);
           });
  if (keep !== undefined) setValue(select, String(keep));
}

// ---- ウィンドウの一覧(ui_source.md §1.1) ----
// 窓ごとに1枚取った絵と題名を横3つずつ並べる。取り直すのは[ウィンドウ]と[再取得]を押したときだけにする。
// 絵を読み込むたびに描画プロセスのメモリを使い、戻らない(rendering.md §1.4)。選んだら一覧を消す。
const windowPick = {open: false, busy: false, gen: -1, windows: [], reason: ""};

function makeWindowCard() {
  const b = document.createElement("button");
  b._img = document.createElement("img");
  b._img.className = "thumb";
  b._img.alt = "";
  b._none = document.createElement("span");
  b._none.className = "thumb-none";
  b._title = document.createElement("span");
  b._title.className = "title";
  b.append(b._img, b._none, b._title);
  // 行は使い回すので、押した時点の値を dataset から読む(rendering.md §1)
  b.onclick = () => pickWindow(Number(b.dataset.hwnd), b.dataset.title);
  return b;
}

function fillWindowCard(b, w) {
  setData(b, "hwnd", String(w.hwnd));
  setData(b, "title", w.title);
  setAttr(b, "title", w.title);
  setClass(b, String(w.hwnd) === String(cfg.window.hwnd || "") ? "on" : "");
  setHidden(b._img, !w.thumb);
  if (w.thumb) setAttr(b._img, "src", "/api/thumb?hwnd=" + w.hwnd + "&gen=" + windowPick.gen);
  setHidden(b._none, !!w.thumb);
  setText(b._none, w.minimized ? t("window.minimized") : "");
  setText(b._title, w.title);
}

function fillWindowPick() {
  setHidden($("window-list"), !windowPick.open);
  setDisabled($("btn-window-refresh"), windowPick.busy);
  syncRows($("window-grid"), windowPick.windows, makeWindowCard, fillWindowCard);
  setText($("window-pick-note"), windowPick.busy ? t("window.loading")
    : windowPick.windows.length ? "" : (windowPick.reason || t("window.none")));
}

async function refreshWindows() {
  if (windowPick.busy) return;
  windowPick.busy = true;
  fillWindowPick();
  try {
    const r = await post("/api/action", {op: "windows"});
    if (r.windows) Object.assign(windowPick, {gen: r.gen, windows: r.windows, reason: r.reason || ""});
  } finally {
    windowPick.busy = false;
    fillWindowPick();
  }
}

function openWindowPick() {
  windowPick.open = true;
  refreshWindows();
}

function closeWindowPick() {
  windowPick.open = false;
  fillWindowPick();
}

function pickWindow(hwnd, title) {
  into(pending, "window.hwnd", hwnd);
  into(pending, "window.title", title);            // 題名は全文を覚える(behaviour_capture.md §10)
  into(cfg, "window.hwnd", hwnd);
  into(cfg, "window.title", title);
  saver.now();
  closeWindowPick();
}

// ---- フォルダの一覧と再生方法(ui_source.md §2) ----
// 一覧を取り直すのは、ビューを出したとき・[動画ファイル]を押したとき・ファイルかフォルダを開いたとき・
// サーバー側でフォルダが変わったとき(ページへ落とした)だけ。出している間に自分で取り直さない。行は使い回す(rendering.md §1)
const FOLDER_MODES = ["order", "random", "shuffle"];
const folderPick = {folder: null, files: [], more: false, max: 0, error: "", busy: false};
let browsing = false;                              // ファイル・フォルダを開くダイアログを出している間

async function refreshFolder() {
  if (folderPick.busy) return;
  folderPick.busy = true;
  try {
    const r = await post("/api/action", {op: "folder"});
    if (r.ok) Object.assign(folderPick, {folder: r.folder, files: r.files, more: r.more, max: r.max, error: r.error});
  } finally {
    folderPick.busy = false;
    fillFolder();
  }
}

function makeFolderRow() {
  const b = document.createElement("button");
  // 行は使い回すので、押した時点の値を dataset から読む(rendering.md §1)
  b.onclick = () => queue("file.path", b.dataset.path, true);
  return b;
}

// 流しているファイル。フォルダの再生で次へ移ったのは定期更新で分かる
const currentFile = () => (lastLive.play || {}).path || (cfg && cfg.file.path) || "";

function fillFolder() {
  if (!cfg) return;
  const current = currentFile().toLowerCase();
  syncRows($("folder-files"), folderPick.files, makeFolderRow, (b, f) => {
    setData(b, "path", f.path);
    setText(b, f.name);
    setAttr(b, "title", f.name);
    setClass(b, f.path.toLowerCase() === current ? "on" : "");
  });
  const folder = folderPick.folder || "";
  setText($("folder-path-text"), folder || "-");
  setAttr($("folder-path"), "title", folder);
  setText($("folder-note"), folderPick.error || (!folder ? t("folder.none")
    : !folderPick.files.length ? t("folder.empty")
    : folderPick.more ? t("folder.more", {n: folderPick.max}) : ""));
  applyPlayModes();
}

// 再生方法の5つ。フォルダの一覧が空なら、フォルダの3つを押せなくする(選んでいれば塗ったまま)
function applyPlayModes() {
  if (!cfg) return;
  const empty = !folderPick.files.length;
  for (const b of document.querySelectorAll("#play-modes button")) {
    const on = cfg.file.mode === b.dataset.mode;
    setClass(b, on ? "on" : "");
    setAttr(b, "aria-pressed", String(on));
    setDisabled(b, empty && FOLDER_MODES.includes(b.dataset.mode));
  }
  setDisabled($("btn-open-file"), browsing);
  setDisabled($("btn-open-folder"), browsing);
}

// ダイアログは閉じるまで応答が返らない。その間は2つとも押せなくする
async function browse(what) {
  if (browsing) return;
  browsing = true;
  applyPlayModes();
  try {
    const r = await post("/api/action", {op: "browse", what});
    if (r.config) { adoptConfig(r.config); applyConfig(); }
    if (r.ok && r.path) { refreshFolder(); poll(); }
  } finally {
    browsing = false;
    applyPlayModes();
  }
}

// カメラ・画面の一覧は、ビューを出したときと配信元のボタンを押したときに取り直す(ui.md §2)
async function refreshDevices() {
  const r = await post("/api/action", {op: "devices"});
  if (!r.cameras) return;
  devices.cameras = r.cameras;
  devices.monitors = r.monitors || devices.monitors;
  fillChoices();
}

// ウィンドウは、まだ選んでいないときだけ一覧を自分で出す
function refreshListsIfShown() {
  if (!cfg || view !== PREVIEW_VIEW) return;
  if (cfg.source === "window") {
    if (!windowPick.open && !cfg.window.hwnd && !cfg.window.title) openWindowPick();
  } else if (cfg.source === "camera" || cfg.source === "screen") refreshDevices();
  else if (cfg.source === "file") refreshFolder();
}

function fillChoices() {
  const mons = (devices.monitors || []).map((m) => ({
    value: m.index, text: t("monitor.item", {n: m.index + 1, w: m.width, h: m.height}) +
      (m.primary ? " " + t("monitor.primary") : ""),
  }));
  opts($("sel-monitor"), mons, cfg.screen.monitor);
  opts($("sel-camera"), (devices.cameras || []).map((c) => ({value: c, text: c})), cfg.camera.name);
  fillProfileChoices();
  // 「カスタム」のデバイス。全画面・ウィンドウ・カメラの欄に同じものが1つずつある
  for (const [cls, list, keep] of [["sel-audio-pc", devices.loopback, cfg.audio.pc_device],
                                   ["sel-audio-input", devices.input, cfg.audio.input_device]]) {
    const items = [{value: "", text: t("audio.default")}, ...(list || []).map((d) => ({value: d, text: d}))];
    for (const el of document.querySelectorAll("." + cls)) opts(el, items, keep);
  }
  setText($("ffmpeg-info"), caps.ffmpeg
    ? t("info.ffmpeg", {version: caps.ffmpeg,
                        capture: (caps.capture || {}).ok
                          ? ((caps.capture.adapter || t("word.yes")))
                          : t("word.no"),
                        camera: t(caps.camera ? "word.yes" : "word.no")})
    : t("info.no_ffmpeg"));
  // アプリの音の出力先。振り分けられない環境では選べなくし、理由を出す
  const outs = [{value: "", text: t("output_device.default")},
                ...(devices.outputs || []).map((d) => ({value: d.id, text: d.name}))];
  opts($("sel-window-output"), outs, cfg.window.audio_device);
  opts($("sel-web-output"), outs, cfg.web.audio_device);
  opts($("sel-file-output"), outs, cfg.file.audio_device);
  const routeError = caps.route || "";
  for (const id of ["sel-window-output", "sel-web-output", "sel-file-output"]) setDisabled($(id), !!routeError);
  for (const id of ["window-output-note", "web-output-note", "file-output-note"]) {
    setText($(id), routeError ? t("error." + routeError) : "");   // 理由が無いときは何も出さない
  }
  // 配信用ブラウザの作り方。WebView2 が使えないときは選べなくして理由を出す
  const webview2 = caps.webview2 || "";
  setDisabled($("sel-web-engine").querySelector('option[value="webview2"]'), !!webview2);
  setText($("web-engine-note"), webview2 ? t("error." + webview2)
    : (cfg.web.engine === "webview2" ? "WebView2 " + (caps.webview2_version || "") : ""));
}

// プロファイルの編集の選択肢。圧縮方法は動画形式ごとに使えるものが違う
function fillProfileChoices() {
  const p = editingProfile();
  if (!p) return;
  const v = p.video;
  opts($("sel-codec"), Object.keys(caps.encoders || {}).map((c) => ({value: c, text: t("codec." + c)})), v.codec);
  const kinds = ["auto", ...((caps.encoders || {})[v.codec] || [])];
  opts($("sel-encoder"), kinds.map((k) => ({value: k, text: t("encoder." + k)})), v.encoder);
  // 配信サイズ・フレーム率・音声ビットレートは決まった選択肢だけ。並びは本体が持つ
  opts($("sel-size"), (presets.sizes || []).map((s) => ({value: s.size, text: t("size." + s.key) + "  " + s.size})),
       v.width + "x" + v.height);
  opts($("sel-fps"), (presets.fps || []).map((n) => ({value: n, text: t("fps." + n)})), v.fps);
  opts($("sel-audio-bitrate"), (presets.audio_bitrates || []).map((n) => ({value: n, text: t("abitrate." + n)})),
       p.audio_bitrate_kbps);
}

// ---- 定期更新 ----
function fmtTime(seconds) {
  const s = Math.floor(Math.max(0, seconds) % 60), m = Math.floor(Math.max(0, seconds) / 60) % 60;
  const h = Math.floor(Math.max(0, seconds) / 3600);
  const pad = (n) => String(n).padStart(2, "0");
  return (h ? h + ":" : "") + pad(m) + ":" + pad(s);
}

// 残り時間は 時:分:秒。秒は切り上げで届く(stop_timer.py)。毎秒の描き直しは承知で出す(ui.md §1.3)
function timerText(seconds) {
  const total = Math.max(0, Math.ceil(seconds));
  const pad = (n) => String(n).padStart(2, "0");
  return t("timer.remaining", {time: Math.floor(total / 3600) + ":" + pad(Math.floor(total / 60) % 60) + ":" + pad(total % 60)});
}

function applyLive(r) {
  // 開始と停止は1つのボタン。配信中(入り直している間も含む)は停止になり、残り時間を添える(ui.md §1)
  const timer = r.timer || {};
  setData($("btn-live"), "state", r.streaming ? "stop" : "start");
  setText($("live-timer"), r.streaming && timer.running ? timerText(timer.remaining_s) : "");
  setDisabled($("btn-extend"), !r.streaming);
  applyStreaming(!!r.streaming);
  setClass($("btn-mute"), r.muted ? "on" : "");      // 赤い太枠と斜線で示す(ui.md §1.1)
  setAttr($("btn-mute"), "aria-pressed", String(!!r.muted));
  // 待機中はどちらのミュートも効かないので、2つのボタンを見せない(場所は空けたまま)
  setData($("live-buttons"), "standby", r.source === "standby" ? "1" : "0");
  // 配信ミュート中は音ミュートが効かないので、音ミュートのボタンを見せない(場所は空けたまま)
  setData($("live-buttons"), "muted", r.muted ? "1" : "0");
  applyAudioMute(r.audio || {});
  applyLevel(r.audio || {});
  if (view === PREVIEW_VIEW) {
    applyRouteError(r.audio || {});
    applyAudioNote(r.audio || {});
  }
  if (view === "status") applyStatus(r);          // 出していないビューの文字は書き換えない
  // (変わる文字を描くたびに描画プロセスのメモリを使う)
  if (view === PREVIEW_VIEW && cfg && cfg.source === "file") applyPlay(r.play || {});

  if (cfg && r.source && r.source !== cfg.source) {
    cfg.source = r.source;                       // 写せなくなって配信元が待機中へ移った
    applyConfig();
  }
  const moved = (r.standby || {}).reason;        // そうなった理由
  setHidden($("standby-moved"), !moved || !cfg || cfg.source !== "standby");
  setText($("standby-moved"), moved ? t("standby.moved", {reason: moved}) : "");

  applyBrowser(r.browser || {});
  applyPreview(r);
}

// 配信が始まった・止まったときだけ一覧を出し直す。配信に使っているプロファイルを編集していたら、
// 欄に残った値を保存してから閉じる(ui_profile.md §1)
function applyStreaming(on) {
  if (on === streaming) return;
  streaming = on;
  if (on && cfg && editingId === cfg.profile) openEditor("");
  else if (cfg) profileRows();
}

// ---- 音のレベルゲージ(ui.md §1.2) ----
// 1秒ごとの取得に乗ってくる10個のピークを、100msずつ幅に直して流す。**取得は増やさない。**
// 書き換えるのは幅と色だけなので、描画プロセスのメモリを使わない(rendering.md §1.3)。
let levelQueue = [], levelTimer = null, levelOff = true, levelMuted = false;

function levelClass(value) {
  if (levelOff) return "off";
  if (levelMuted) return "muted";
  return value >= LOUD ? "loud" : "";
}

function pumpLevel(step) {
  levelTimer = null;
  if (!levelQueue.length) return;                  // 次の取得が来るまで、いまの幅のままにする
  const value = levelQueue.shift();
  setStyle($("level-fill"), "width", Math.round(Math.min(1, value) * 100) + "%");
  setClass($("level"), levelClass(value));
  levelTimer = setTimeout(() => pumpLevel(step), step);
}

function applyLevel(a) {
  levelOff = !a.metered || !(a.levels || []).length;
  levelMuted = !!a.muted;
  setAttr($("level"), "title", t(levelOff ? "hint.level_off" : (levelMuted ? "hint.level_muted" : "hint.level")));
  if (levelOff || view !== PREVIEW_VIEW) {
    levelQueue = [];
    if (levelTimer) { clearTimeout(levelTimer); levelTimer = null; }
    setStyle($("level-fill"), "width", "0%");
    setClass($("level"), levelOff ? "off" : "");
    return;
  }
  levelQueue = (a.levels || []).slice(-LEVEL_SLOTS);
  if (!levelTimer) pumpLevel(Math.max(60, Math.round(1000 / (levelQueue.length || LEVEL_SLOTS))));
}

function applyRouteError(a) {
  // 出力先を変えられなかったときは、欄の下の説明をその理由に差し替える
  const routeError = caps.route || a.route_error || "";
  for (const id of ["window-output-note", "web-output-note", "file-output-note"]) {
    setText($(id), routeError ? t("error." + routeError) : "");
  }
}

// 音を取り込めない理由。配信元の欄の音の下に出し、無ければ何も出さない(ui_source.md)
function applyAudioNote(a) {
  const reason = a.error ? t("error." + a.error)
    : (a.kind === "custom" && !caps.soundcard ? t("audio.no_soundcard") : "");
  for (const el of document.querySelectorAll(".audio-note")) setText(el, reason);
}

// 音ミュート。配信ミュート中・配信元が待機中・音が無音のときは切り替えられないので、
// 塗ったまま押せなくし、理由を添える(ui.md §1)。
function applyAudioMute(a) {
  const button = $("btn-mute-audio");
  setClass(button, a.muted ? "on" : "");
  setAttr(button, "aria-pressed", String(!!a.muted));
  setDisabled(button, !!a.mute_locked);
  setAttr(button, "title", a.mute_locked ? t(MUTE_LOCK[a.mute_locked] || a.mute_locked) : t("button.mute_audio"));
}

// ---- 動作状況の先頭(状態・理由・注記) ----
function applyStatus(r) {
  const running = r.state === "running", retrying = r.state === "retrying";
  setClass($("dot"), "dot" + (running ? " ok" : (retrying ? " warn" : (r.state === "error" ? " error" : ""))));
  setText($("state-text"), t("state." + r.state));
  const reason = r.reason || r.capture_reason || "";
  setHidden($("reason"), !reason);
  setText($("reason"), reason);
  // プレビューの様子。このビュー(と別窓)には枠が無いので「プレビュー: …」の形で出す
  const pv = r.preview || {}, pvTrouble = pv.error || embedMessage;
  setText($("preview-state"), t("preview.status", {state: pvTrouble || t(pv.shown ? "preview.shown" : "preview.waiting")}));

  syncList($("notes"), r.notes || [], "", () => {
    const span = document.createElement("span");
    span.className = "note";
    return span;
  }, (span, note) => setText(span, t("note." + note)));

  applyStats(r);
}

// ---- 動作状況(そのビューを出している間だけ) ----
// 区分ごとの表に、1行に値を1つだけ書く(ui_status.md §1)。数えていないものは「-」
const countText = (v) => (v === undefined || v === null ? "-" : String(Math.round(v)));
const sizeText = (w, h) => (w ? w + "x" + h : "-");
const msText = (v, digits) => (v === undefined || v === null ? "-" : t("stat.ms_value", {n: v.toFixed(digits)}));
// 10秒平均(ui_status.md §4)。10秒たつまでは null で届く
const rateText = (v) => (v === undefined || v === null ? "-" : v.toFixed(2));
// 枚数・回数は「10秒平均 /秒(累計)」の1行にする。累計を数えていなければ「-」
const countRate = (rates, key, total) => (total === undefined || total === null ? "-"
  : t("stat.rate_value", {rate: rateText((rates || {})[key]), total: Math.round(total)}));

function applyStats(r) {
  const running = r.state === "running";
  const s = r.stats || {}, want = r.want || {}, used = r.used || {};
  setText($("st-encoder-state"), t("state." + (r.encoder_state || "idle")) +
    (r.attempt ? " / " + t("stat.attempt_value", {n: r.attempt}) : ""));
  setText($("st-uptime"), running ? fmtTime(r.uptime_s) : "-");
  setText($("st-encoder"), used.encoder ? used.encoder + (used.kind ? " (" + t("encoder." + used.kind) + ")" : "") : "-");
  setText($("st-size"), sizeText(want.width, want.height));
  setText($("st-fps"), t("stat.vs_want", {now: rateText(s.fps), want: want.fps || "-"}));
  setText($("st-bitrate"), t("stat.vs_want", {now: s.bitrate_kbps === null || s.bitrate_kbps === undefined
    ? "-" : Math.round(s.bitrate_kbps), want: (want.bitrate_kbps || "-") + " kbps"}));
  setText($("st-speed"), s.speed === null || s.speed === undefined ? "-" : s.speed.toFixed(2) + "x");
  setText($("st-lag"), s.lag_s === null || s.lag_s === undefined ? "-" : t("stat.seconds_value", {n: s.lag_s.toFixed(1)}));
  setText($("st-frames"), running ? countRate(s.rates, "frame", s.frame) : "-");
  setText($("st-dropped"), running ? countRate(s.rates, "drop_frames", s.drop_frames) : "-");
  setText($("st-dup"), running ? countRate(s.rates, "dup_frames", s.dup_frames) : "-");
  const sent = s.sent_bytes ? (s.sent_bytes / 1048576).toFixed(1) : "";
  setText($("st-sent"), !sent ? "-" : (s.sent_window_bytes === null || s.sent_window_bytes === undefined
    ? sent + " MB" : t("stat.sent_value", {total: sent, window: (s.sent_window_bytes / 1048576).toFixed(2)})));
  setText($("st-dest"), r.destination || "-");

  // カメラ・動画を描く窓(behaviour_source.md §1)。mpv がいない配信元では「-」
  const m = r.mpv || {}, mpvOn = m.state !== undefined;
  setText($("st-mpv-state"), mpvOn ? t("mpv_state." + m.state) : "-");
  setText($("st-mpv-video"), mpvOn ? sizeText((m.video || [])[0], (m.video || [])[1]) : "-");
  setText($("st-mpv-window"), mpvOn ? sizeText((m.window || [])[0], (m.window || [])[1]) : "-");
  setText($("st-mpv-hwdec"), !mpvOn ? "-" : t("stat.vs_want", {
    now: !m.hwdec ? "-" : (m.hwdec === "no" ? t("capture.cpu") : m.hwdec), want: t("capture." + m.hwdec_want)}));

  // 取り込みの土台(behaviour_capture.md §13)
  const target = r.target || {}, cap = r.capture || {};
  const wgc = cap.arrived !== undefined;
  setText($("st-capture"), target.kind
    ? t("source." + target.kind) + (target.title ? " (" + target.title + ")" : "") : "-");
  setText($("st-src-size"), sizeText(cap.src_width, cap.src_height));
  setText($("st-capture-adapter"), cap.adapter || "-");
  setText($("st-cap-ceiling"), wgc ? t("stat.cap_ceiling_value", {
    n: Math.round(cap.max_fps), how: t("cap_ceiling." + (cap.min_update ? "session" : "self"))}) : "-");
  setText($("st-cap-arrived"), wgc ? countRate(cap.rates, "arrived", cap.arrived) : "-");
  setText($("st-cap-rendered"), wgc ? countRate(cap.rates, "rendered", cap.rendered) : "-");
  setText($("st-cap-capped"), wgc ? countRate(cap.rates, "capped", cap.capped) : "-");

  // 間隔調整(取り込みの土台の中・behaviour_pacing.md §5)。取り込みの土台がいる間だけ
  const pc = r.pacing || {};
  const pacing = pc.sent !== undefined;
  const f = r.feed || {};
  setText($("st-pace-state"), !pacing ? "-"
    : t("pace_state." + (pc.asking ? "asking" : (f.image ? "image" : "idle"))));
  setText($("st-pace-sent"), pacing ? countRate(pc.rates, "sent", pc.sent) : "-");
  setText($("st-pace-repeats"), pacing ? countRate(pc.rates, "repeats", pc.repeats) : "-");
  setText($("st-pace-skipped"), pacing ? countRate(pc.rates, "skipped", pc.skipped) : "-");
  setText($("st-pace-forced"), pacing ? countRate(pc.rates, "forced", pc.forced) : "-");
  setText($("st-pace-delay"), pacing ? msText(pc.delay_ms, 1) : "-");
  setText($("st-pace-latency"), pacing && pc.lat_ms
    ? t("stat.ms_range_value", {lo: pc.lat_ms[0].toFixed(1), hi: pc.lat_ms[1].toFixed(1)}) : "-");
  setText($("st-pace-moves"), pacing ? t("stat.pace_moves_value", {free: countText(pc.moves), jump: countText(pc.jumps)}) : "-");
  setText($("st-pace-restamped"), pacing ? countRate(pc.rates, "restamped", pc.restamped) : "-");
  setText($("st-pace-smoothed"), !pacing ? "-" : countRate(pc.rates, "smoothed", pc.smoothed) + " / "
    + (pc.step_ms ? t("stat.pace_step_value", {ms: pc.step_ms.toFixed(2), fps: (1000 / pc.step_ms).toFixed(3)}) : t("stat.pace_step_none")));
  setText($("st-pace-readback"), pacing ? t("stat.cap_readback_value", {
    waits: countRate(pc.rates, "readback_waits", pc.readback_waits), failed: countText(pc.readback_failed)}) : "-");
  setText($("st-pace-read"), pacing ? msText(pc.read_max_ms, 1) : "-");

  // 画像(behaviour_image.md)。配信に置いているもの・プレビューに渡しているもの・役割ごとの画像
  const im = r.image || {};
  const imageName = (name) => t("image_role." + (name || "none"));
  const imageFile = (d) => (!d || d.file === undefined ? "-"
    : (d.file || t("image_file.flat")) + (d.error ? " (" + t("note." + d.error) + ")" : ""));
  setText($("st-img-stream"), im.stream === undefined ? "-" : imageName(im.stream));
  setText($("st-img-file"), im.stream ? imageFile(im.stream_image) : "-");
  setText($("st-img-preview"), im.preview === undefined ? "-" : imageName(im.preview));
  const roles = im.roles || {};
  setText($("st-img-role-standby"), imageFile(roles.standby) + (im.missing ? " (" + t("note.standby_image_missing") + ")" : ""));
  setText($("st-img-role-mute"), imageFile(roles.mute));
  setText($("st-img-role-switching"), imageFile(roles.switching));

  // 渡し役(behaviour_encode.md §2)
  const feeding = f.written !== undefined;
  setText($("st-feed-source"), f.source ? t("feed_source." + f.source) : "-");
  setText($("st-feed-format"), feeding ? sizeText(f.width, f.height) + " / " + f.fps + " fps" : "-");
  setText($("st-feed-arrived"), feeding ? countRate(f.rates, "arrived", f.arrived) : "-");
  setText($("st-feed-written"), feeding ? countRate(f.rates, "written", f.written) : "-");
  setText($("st-feed-dup"), feeding ? countRate(f.rates, "duplicated", f.duplicated) : "-");
  setText($("st-feed-behind"), feeding ? countRate(f.rates, "behind", f.behind) : "-");
  setText($("st-feed-unread"), feeding && f.unread_frames >= 0
    ? t("stat.frames_value", {n: f.unread_frames.toFixed(1)}) : "-");

  applyPreviewStats(r.preview || {});

  // 音声
  const a = r.audio || {}, flow = a.flow || {};
  setText($("st-audio"), t("audio_kind." + (a.kind || "none")) + (a.device ? " (" + a.device + ")" : ""));
  setText($("st-audio-state"), a.error ? t("error." + a.error)
    : (a.muted ? t("word.muted") : (a.metered ? t("stat.audio_capturing") : "-")));
  const peak = (a.levels || []).reduce((m, v) => Math.max(m, v), 0);
  setText($("st-audio-peak"), !a.metered || !(a.levels || []).length ? "-"
    : (peak > 0 ? t("stat.dbfs_value", {n: Math.round(20 * Math.log10(peak))}) : t("stat.silent")));
  setText($("st-audio-encoder"), used.audio
    ? used.audio + (want.audio_bitrate_kbps ? " / " + want.audio_bitrate_kbps + " kbps" : "") : "-");
  const flowing = flow.written !== undefined;
  setText($("st-audio-written"), flowing ? countRate(flow.rates, "written", flow.written) : "-");
  setText($("st-audio-filled"), flowing ? countRate(flow.rates, "filled", flow.filled) : "-");
  setText($("st-audio-dropped"), flowing ? countRate(flow.rates, "dropped", flow.dropped) : "-");
  setText($("st-audio-unread"), flowing ? t("stat.ms_value", {n: flow.unread_ms}) : "-");

  setText($("command"), r.command || "");

  syncList($("log"), r.log || [], t("log.empty"), () => {
    const line = document.createElement("div");
    line.className = "line";
    line._at = document.createElement("span");
    line._at.className = "at";
    line._text = document.createElement("span");
    line._text.className = "text";
    line.append(line._at, line._text);
    return line;
  }, (line, item) => {
    setText(line._at, new Date(item.at * 1000).toTimeString().slice(0, 8));
    setText(line._text, item.text);
    setClass(line._text, "text" + (item.level === "error" ? " msg-error" : ""));
  });
}

// ---- 動画再生 ----
// 位置はサーバー側が「ffmpeg の開始位置 + 出力時刻」で出す。つまみは触っている間だけ書き換えない。
function applyPlay(p) {
  const bar = $("seek"), duration = p.duration_s || 0, position = p.position_s || 0;
  const movable = !!p.path && !p.still;
  setDisabled(bar, !movable || !duration);
  if (duration) setAttr(bar, "max", String(Math.max(1, Math.round(duration))));
  if (!seeking && document.activeElement !== bar) setValue(bar, String(Math.round(position)));
  setText($("play-time"), p.path
    ? fmtTime(position) + (duration ? " / " + fmtTime(duration) : "")
    : "-");
  setText($("btn-play"), t(p.playing ? "button.pause" : "button.play"));
  setText($("play-state"), t(!p.path ? "play.no_file"
    : (p.still ? "play.still" : (p.playing ? "play.playing" : (p.paused ? "play.paused" : "play.stopped")))));
  for (const b of document.querySelectorAll("#play-buttons button[data-seek]")) setDisabled(b, !movable);
  setDisabled($("btn-home"), !movable);
  setDisabled($("btn-play"), !p.path);
  // フォルダがサーバー側で変わったとき(ページへ落とした)だけ一覧を取り直す。塗り分けは毎回合わせる
  if (!folderPick.busy && p.folder !== undefined && p.folder !== folderPick.folder) refreshFolder();
  else fillFolder();
}

const seekTo = async (body) => { await post("/api/action", {op: "seek", ...body}); poll(); };

// ---- プレビュー ----
// 動く絵は webview の中に出さない(描画プロセスのメモリが1枚ごとに増えて戻らない)。
// プラグイン側が自前の窓をこの枠にはめ込むので、ここは枠の位置を知らせるだけにする。
// webview が画面上のどこにあるかは本体が直接プラグインへ知らせるので、ページは関わらない。
// **ポップアップを出している間も「見えていない」と知らせる。** はめ込んだ窓はページより手前にあり、
// ポップアップが窓の裏に隠れてしまう(ui.md §1)。
function embedReport() {
  const f = $("preview-frame").getBoundingClientRect();
  const m = document.querySelector("main").getBoundingClientRect();
  const visible = !document.hidden && view === PREVIEW_VIEW && !overlayShown();
  return {visible, dpr: devicePixelRatio,
          rect: {left: f.left, top: f.top, width: f.width, height: f.height},
          clip: {left: m.left, top: m.top, right: m.right, bottom: m.bottom}};
}

let embedAgain = false;                            // 送っている間に知らせ直しが来た
async function sendEmbed() {
  if (POPUP) return;                               // 別窓は枠を持たない(はめ込みは元の画面だけが知らせる)
  if (!cfg) return;
  if (embedBusy) { embedAgain = true; return; }    // 捨てずに、いま送っているものの後で送り直す
  embedBusy = true;
  try {
    const res = await post("/api/embed", embedReport());
    embedMessage = res.error || "";
  } catch (e) { /* 停止処理中は応答しない */ } finally {
    embedBusy = false;
  }
  if (embedAgain) { embedAgain = false; sendEmbed(); }
}

let embedQueued = false;
function sendEmbedSoon() {                         // スクロール中は描くたびに1回だけ
  if (embedQueued) return;
  embedQueued = true;
  requestAnimationFrame(() => { embedQueued = false; sendEmbed(); });
}

// 動作状況の「プレビュー」。**表示役が数える値をすべて出す**(behaviour_preview.md §3・ui_status.md §2.7)
const PREVIEW_ROWS = ["st-pv-path", "st-pv-adapter", "st-pv-mode", "st-pv-frame", "st-pv-window", "st-pv-gpu",
                      "st-pv-cpu", "st-pv-presents", "st-pv-fresh",
                      "st-pv-stale", "st-pv-limit", "st-pv-drop-busy", "st-pv-timeouts", "st-pv-wait", "st-pv-present",
                      "st-pv-overlay", "st-pv-resets"];

function applyPreviewStats(pv) {
  if (pv.presents === undefined) {                   // 表示役がいない
    for (const id of PREVIEW_ROWS) setText($(id), "-");
    return;
  }
  let path = t("preview_path." + (pv.path || "none"));
  // 取り込みを共有テクスチャで渡せないときは、その理由を添える(取り込みはプレビューに出ない)
  if (pv.mode === "none" && pv.refused) path += " (" + t("preview_refused." + pv.refused) + ")";
  const pair = (v) => (v && v[0] ? v[0] + "x" + v[1] : "-");
  const ms = (v) => t("stat.ms_value", {n: v.toFixed(2)});
  setText($("st-pv-path"), path);
  setText($("st-pv-adapter"), pv.adapter || "-");
  setText($("st-pv-mode"), pv.mode ? t("preview_mode." + pv.mode) : "-");   // 土台が共有テクスチャを作れたか
  setText($("st-pv-frame"), pair(pv.frame));
  setText($("st-pv-window"), pair(pv.window));
  setText($("st-pv-gpu"), countRate(pv.rates, "gpu_frames", pv.gpu_frames));
  setText($("st-pv-cpu"), countRate(pv.rates, "cpu_frames", pv.cpu_frames));
  setText($("st-pv-presents"), countRate(pv.rates, "presents", pv.presents));
  setText($("st-pv-fresh"), countRate(pv.rates, "presents_new", pv.presents_new));
  setText($("st-pv-stale"), countRate(pv.rates, "drop_stale", pv.drop_stale));
  setText($("st-pv-limit"), countRate(pv.rates, "drop_limit", pv.drop_limit));
  setText($("st-pv-drop-busy"), countRate(pv.rates, "drop_busy", pv.drop_busy));
  setText($("st-pv-timeouts"), countRate(pv.rates, "lock_timeouts", pv.lock_timeouts));
  setText($("st-pv-wait"), ms(pv.lock_wait_avg_ms) + " / " + ms(pv.lock_wait_max_ms));
  setText($("st-pv-present"), ms(pv.present_max_ms));
  setText($("st-pv-overlay"), t("stat.pv_overlay_value", {
    on: t("preview_overlay." + (pv.overlay_on ? "on" : "off")), n: pv.overlay_uploads}));
  setText($("st-pv-resets"), countText(pv.device_resets) + " / " + countText(pv.frame_resets));
}

// 枠の中の文字は、表示役の窓が隠れているときだけ見える。取り込めない理由(ブラウザを開いていない等)は
// ここに出す(ui.md §1)。配信中は、その間も待機画面が流れている。
function applyPreview(r) {
  const p = r.preview || {};
  const trouble = r.capture_reason || p.error || embedMessage || "";
  setHidden($("preview-live"), !r.live);
  setText($("preview-empty"), trouble || t("preview.frame"));
  setClass($("preview-empty"), "placeholder small" + (trouble ? " msg-error" : ""));
}

function applyBrowser(b) {
  setClass($("web-dot"), "dot" + (b.running ? (b.visible ? " ok" : " warn") : ""));
  const known = ["edge_missing", "websocket_missing", "cdp_failed", "browser_exited",
                 "browser_timeout", "frame_failed", "window_missing"];
  setText($("web-state"), b.opening ? t("browser.opening") : b.error
    ? (known.includes(b.error) ? t("browser." + b.error) : b.error)
    : t(b.running ? "browser.running" : "browser.stopped"));
  setText($("web-title"), b.title || "");
  setText($("web-flags"), b.flags || "");
  browserRunning = !!b.running;
  browserOpening = !!b.opening;
  // 開く → 起動中 → 前面に出す。押すものを増やさない。起動中は押せない(ui_source.md §3)
  setData($("web-open"), "state", browserOpening ? "opening" : browserRunning ? "open" : "closed");
  setDisabled($("web-open"), browserOpening);
  setDisabled($("web-close"), !b.running || browserOpening);
  if (cfg && b.zoom) cfg.web.zoom = b.zoom;      // 拡大率はブラウザのツールバーで変える
}

async function poll() {
  try {
    const wants = view === PREVIEW_VIEW;
    const r = await get("/api/live" + (wants ? "?preview=1" : ""));
    if (r.lang !== lang) await loadStrings();
    setData(document.documentElement, "theme", r.theme);
    lastLive = r;
    applyLive(r);
    sendEmbed();                                   // 枠の位置の知らせは、見張りも兼ねて毎回送る
  } catch (e) { /* 停止処理中は応答しない */ }
}

async function loadStrings() {
  const r = await get("/api/strings");
  strings = r.strings;
  lang = r.lang;
  document.documentElement.lang = lang;
  if (POPUP) document.title = t("popup.title");
  for (const e of document.querySelectorAll("[data-t]")) e.textContent = t(e.dataset.t);
  for (const e of document.querySelectorAll("[data-tip]")) e.title = t(e.dataset.tip);
  for (const e of document.querySelectorAll("[data-label]")) e.setAttribute("aria-label", t(e.dataset.label));
  renderUsage($("usage"), strings);
  renderChanges($("changes"), strings);
  if (cfg) { fillChoices(); applyConfig(); }
  if (lastLive.state) applyLive(lastLive);
}

async function loadState() {
  const s = await get("/api/state");
  cfg = s.config;
  caps = s.caps;
  devices = s.devices;
  presets = s.presets;
  setText($("version"), s.version);
  setData(document.documentElement, "theme", s.theme);
  fillChoices();
  applyConfig();
  if (cfg.source === "window") refreshListsIfShown();   // 表示した時点では設定がまだ無かった
}

// ---- 操作 ----
function showView(name) {
  if (view === "profiles" && name !== "profiles" && editingId) openEditor("");   // 保存してから閉じる(ui_profile.md §2)
  view = name;
  for (const b of document.querySelectorAll(".views button")) b.setAttribute("aria-selected", b.dataset.view === name);
  for (const s of document.querySelectorAll("main > section")) s.hidden = s.id !== "view-" + name;
  refreshListsIfShown();
}

for (const b of document.querySelectorAll(".views button")) {
  b.onclick = () => { showView(b.dataset.view); sendEmbed(); if (lastLive.state) applyLive(lastLive); };
}
document.querySelector("main").addEventListener("scroll", sendEmbedSoon, {passive: true});
window.addEventListener("resize", sendEmbedSoon);
document.addEventListener("visibilitychange", sendEmbed);   // 見えなくなったら、はめ込んだ窓を隠してもらう
// [再取得]は、一覧を消したあとでも一覧を出して取り直す
$("btn-window-refresh").onclick = openWindowPick;
// [ウィンドウ]は、選んでいるときに押しても一覧を出して取り直す(ui_source.md §1.1)
for (const b of document.querySelectorAll("#source-buttons button")) {
  b.onclick = () => {
    queue("source", b.dataset.source, true);
    if (b.dataset.source === "window") openWindowPick();
    else { closeWindowPick(); refreshListsIfShown(); }
  };
}

// ---- ポップアップ ----
// 要素は最初から置いておき、出し入れだけをする。背景を押す・Esc・[閉じる] / [キャンセル] で閉じる
const OVERLAYS = {"profile-need": "profile-need-close", "live-confirm": "live-confirm-cancel",
                  "timer-max": "timer-max-close", "url-pick": "url-pick-close"};
const overlayShown = () => Object.keys(OVERLAYS).some((id) => !$(id).hidden);
// 出し入れのたびに枠の知らせを送り直し、プレビューの窓を隠す・戻す(embedReport)
function showOverlay(id, on, focus) {
  setHidden($(id), !on);
  if (on) $(focus || OVERLAYS[id]).focus();
  sendEmbed();
}
for (const [id, close] of Object.entries(OVERLAYS)) {
  $(close).onclick = () => showOverlay(id, false);
  $(id).onclick = (e) => { if (e.target === $(id)) showOverlay(id, false); };
}
document.addEventListener("keydown", (e) => {
  if (e.key !== "Escape") return;
  for (const id of Object.keys(OVERLAYS)) if (!$(id).hidden) showOverlay(id, false);
});

// 数秒で消える知らせ(コピーの結果)
let toastTimer = null;
function toast(text, ok) {
  setText($("toast"), text);
  setClass($("toast"), ok ? "" : "msg-error");
  setHidden($("toast"), false);
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => setHidden($("toast"), true), 2500);
}

// ---- 配信開始・停止(1つのボタン)と停止タイマー ----
// 開始も停止も確認を出してから行う。プロファイルが無いときは始めず、作成を促す案内を出す
// (ボタンはいつも押せる・ui_profile.md §3)
$("btn-live").onclick = () => {
  const stopping = !!lastLive.streaming;
  if (!stopping && cfg && !cfg.profiles.length) { showOverlay("profile-need", true); return; }
  const p = selectedProfile();
  setText($("live-confirm-text"), stopping ? t("dialog.stop_confirm")
                                           : t("dialog.start_confirm", {name: p ? p.name : ""}));
  setText($("live-confirm-ok"), t(stopping ? "button.stop" : "button.start"));
  setClass($("live-confirm-ok"), stopping ? "danger" : "primary");
  setData($("live-confirm-ok"), "op", stopping ? "stop" : "start");
  showOverlay("live-confirm", true, "live-confirm-cancel");
};
$("live-confirm-ok").onclick = async () => {
  showOverlay("live-confirm", false);
  const r = await post("/api/action", {op: $("live-confirm-ok").dataset.op});
  if (r.error === "profile_missing") showOverlay("profile-need", true);
  poll();
};
$("profile-need-go").onclick = () => { showOverlay("profile-need", false); showView("profiles"); };
// 延長は30分ずつ。残りが3時間を超えるときは本体が断り、その旨を出す(ui.md §1.3)
$("btn-extend").onclick = async () => {
  const r = await post("/api/action", {op: "extend"});
  if (r.error === "timer_max") showOverlay("timer-max", true);
  poll();
};

$("profile-new").onclick = async () => {
  await flushProfile();
  const r = await profileOp({op: "create", name: t("profile.new_name", {n: cfg.profiles.length + 1})});
  if (r.id) openEditor(r.id);
};
$("profile-duplicate").onclick = async () => {
  await flushProfile();
  const p = editingProfile();
  if (!p) return;
  const r = await profileOp({op: "duplicate", id: p.id, name: t("profile.copy_name", {name: p.name})});
  if (r.id) openEditor(r.id);
};
$("profile-delete").onclick = () => {
  const p = editingProfile();
  if (!p) return;
  confirmInline($("profile-delete"), t("confirm.profile_delete", {name: p.name}), t("button.profile_delete_ok"),
    t("button.cancel"), async () => {
      await profSaving;
      profPending = {};
      editingId = "";
      await profileOp({op: "delete", id: p.id});
      poll();                                    // 選んでいたものを消すと、配信中なら止まる
    });
};
$("profile-close").onclick = () => openEditor("");
// 並びの移動は、押すたびに保存する
for (const [id, delta] of [["profile-up", -1], ["profile-down", 1]]) {
  $(id).onclick = async () => {
    await flushProfile();
    if (editingId) profileOp({op: "move", id: editingId, delta});
  };
}
$("sel-size").onchange = () => {                  // 幅と高さは組で送る(queueSize と同じ理由)
  const [w, h] = String($("sel-size").value).split("x").map(Number);
  if (!w || !h) return;
  queueProfile("video.width", w, false);
  queueProfile("video.height", h, true);
};

// 再生用URLのコピー。**本体の webview はページからクリップボードに書かせない**ので
// (navigator.clipboard も execCommand("copy") も効かない)、プラグインの側で写す(ui.md §1.4)
async function copyUrl(url) {
  const r = await post("/api/action", {op: "copy", text: url});
  toast(t(r.ok ? "copied" : "copy_failed"), r.ok);
}
// 1つならすぐ写す。2つあるときはポップアップでどちらを写すか選ばせる
$("btn-copy-url").onclick = () => {
  const urls = playUrls();
  if (urls.length === 1) { copyUrl(urls[0]); return; }
  if (!urls.length) return;
  const p = selectedProfile();
  setText($("url-pick-head"), t("dialog.url_pick", {name: p ? p.name : ""}));
  urls.forEach((u, i) => setText($("url-pick-" + i), u));
  showOverlay("url-pick", true);
};
for (const b of document.querySelectorAll("button[data-copy-index]")) {
  b.onclick = () => {                              // 押した時点の URL を読む(行に閉じ込めない)
    const url = playUrls()[Number(b.dataset.copyIndex)];
    showOverlay("url-pick", false);
    if (url) copyUrl(url);
  };
}
$("btn-mute").onclick = async () => {              // 配信元は変えない。渡し役が待機画面へ切り替わる
  await post("/api/action", {op: "mute", on: !lastLive.muted});
  poll();
};
$("btn-mute-audio").onclick = async () => {        // 絵はそのまま。音だけを無音にする
  await post("/api/action", {op: "mute_audio", on: !(lastLive.audio || {}).muted});
  poll();
};
// カウンターのリセット。一括(先頭)と区分ごと(各表の見出しの右)。配信には触らない(ui_status.md §3)
for (const b of document.querySelectorAll("#btn-reset-counts, .reset-counts")) {
  b.onclick = async () => { await post("/api/action", {op: "reset_counters", section: b.dataset.section}); poll(); };
}

$("btn-play").onclick = async () => {
  await post("/api/action", {op: (lastLive.play || {}).playing ? "pause" : "play"});
  poll();
};
$("btn-home").onclick = () => seekTo({to: 0});
$("btn-open-file").onclick = () => browse("file");
$("btn-open-folder").onclick = () => browse("folder");
for (const b of document.querySelectorAll("#play-modes button")) {
  b.onclick = () => queue("file.mode", b.dataset.mode, true);
}
for (const b of document.querySelectorAll("#play-buttons button[data-seek]")) {
  b.onclick = () => seekTo({delta: Number(b.dataset.seek)});
}
$("seek").oninput = () => { seeking = true; };
$("seek").onchange = () => { seeking = false; seekTo({to: Number($("seek").value)}); };

// 幅と高さは組で決まる。**2つを1回で保存する。** 幅だけを先に送ると、本体が「新しい幅 × 古い高さ」を
// いちばん近い大きさへ寄せてしまい、今より大きいものを選べない(config.md §1)
function queueSize(prefix, value) {
  const [w, h] = String(value).split("x").map(Number);
  if (!w || !h) return;
  queue(prefix + ".width", w, false);
  queue(prefix + ".height", h, true);
}
$("btn-reset").onclick = () => confirmInline($("btn-reset"), t("confirm.reset"), t("button.reset_ok"), t("button.cancel"),
  async () => {
    const r = await post("/api/reset", {});
    if (r.config) { adoptConfig(r.config); fillChoices(); applyConfig(); flashSaved($("saved"), t("saved")); }
  });

// ブラウザの枠。4種類から選ぶ。配信サイズと同じものには印を付ける(ui_source.md §3)
function webSizeOptions() {
  const same = cfg.video.width + "x" + cfg.video.height;
  opts($("sel-web-size"), (presets.web_sizes || []).map((size) => ({
    value: size, text: size + (size === same ? "  " + t("note.same_as_video") : ""),
  })), cfg.web.width + "x" + cfg.web.height);
}

// お気に入りの編集(ui_source.md §3)。末尾に空の行を1つ置き、そこへ書くと1件増える
function favouriteRows() {
  const items = [...(cfg.web.favourites || []), {title: "", url: ""}];
  syncRows($("fav-rows"), items, () => {
    const row = document.createElement("div");
    row.className = "row";
    row._title = document.createElement("input");
    row._title.type = "text";
    row._title.className = "wide";
    row._url = document.createElement("input");
    row._url.type = "text";
    row._url.className = "wide";
    row._url.style.flex = "1 1 12rem";
    row._del = document.createElement("button");
    row._del.className = "small";
    row._del.onclick = () => saveFavourites(Number(row.dataset.index), null, null);
    row._title.onchange = () => saveFavourites(Number(row.dataset.index), row._title.value, row._url.value);
    row._url.onchange = () => saveFavourites(Number(row.dataset.index), row._title.value, row._url.value);
    row.append(row._title, row._url, row._del);
    return row;
  }, (row, item, index) => {
    setData(row, "index", String(index));
    if (document.activeElement !== row._title) setValue(row._title, item.title || "");
    if (document.activeElement !== row._url) setValue(row._url, item.url || "");
    setText(row._del, t("button.fav_delete"));
    setHidden(row._del, !item.url);
    setAttr(row._url, "placeholder", item.url ? "" : t("placeholder.fav_url"));
  });
}

function saveFavourites(index, title, url) {
  const items = [...(cfg.web.favourites || [])];
  if (url === null) items.splice(index, 1);
  else if (!String(url || "").trim()) return;
  else items[index] = {title: String(title || "").trim(), url: String(url).trim()};
  queue("web.favourites", items, true);
}

const browserOp = (op, extra) => post("/api/browser", {op, ...(extra || {})}).then(poll);
$("web-open").onclick = () => {
  if (browserOpening) return;
  if (!browserRunning) {                           // 応答を待たずに「起動中」にする(連打で2つ開かない)
    browserOpening = true;
    setData($("web-open"), "state", "opening");
    setDisabled($("web-open"), true);
  }
  browserOp(browserRunning ? "show" : "open");
};
$("web-close").onclick = () => browserOp("close");
$("btn-popup").onclick = async () => {
  const r = await post("/api/popup");
  const error = r.ok ? "" : t(r.error === "edge_missing" ? "browser.edge_missing" : "popup.failed");
  setHidden($("popup-error"), !error);
  setText($("popup-error"), error);
};
$("fav-edit").onclick = () => setHidden($("fav-box"), !$("fav-box").hidden);
$("fav-close").onclick = () => setHidden($("fav-box"), true);
$("sel-web-size").onchange = () => queueSize("web", $("sel-web-size").value);   // 4種類のうちの1つ
$("web-clear").onclick = () => confirmInline($("web-clear"), t("confirm.clear_data"), t("button.clear_ok"),
  t("button.cancel"), () => browserOp("clear_data"));
bindInputs();
if (POPUP) {
  setData(document.documentElement, "popup", "status");
  showView("status");
} else {
  showView("stream");
  initToolSettings();
}
loadStrings().then(loadState).then(poll);
pollWhileVisible(poll, 1000);
