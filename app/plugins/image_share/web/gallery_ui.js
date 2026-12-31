// 画像共有の画面 1/3: 共通の部品と状態・月とフォルダの選択・写真の一覧・追加機能。3つはこの順に読み込み、名前を共有する
const PAGE = 60;
const PHOTO_VIEWS = ["basic", "favorites", "history", "extras"];
let strings = {}, lang = null, state = null, view = "basic", list = null, month = "", shown = PAGE, form = null;
let sel = null;                          // 選んでいる写真 {path, name, exists, favorite}
let clipRow = null;                      // 追加機能で取り込んだ画像(クリップボード・画面取り込み。ページを開いている間だけ覚える)
let countLong = false;                   // 「カウント」ボタン: false は短い秒数、true は長い秒数(設定で変えられる)
let favRows = [], historyRows = [];
// 写真ごとの編集(パスごと。共有するファイルとプレビューにだけ使う。元の写真は変えない。ページを開いている間だけ覚える)
// rot: 時計回りの角度 / fh・fv: 左右・上下反転 / crop: 回転・反転した後の画像に対する割合 / adj: 画像調整
const edits = {};
const blankEdit = () => ({rot: 0, fh: false, fv: false, crop: null, adj: null});
const editOf = (path) => edits[path] || blankEdit();
const setEdit = (path, patch) => { edits[path] = {...editOf(path), ...patch}; };
const $ = (id) => document.getElementById(id);
const t = (k, p = {}) => (strings[k] || k).replace(/\{(\w+)\}/g, (_, n) => (n in p ? p[n] : `{${n}}`));
const post = async (url, body) => (await fetch(url, {method: "POST", body: JSON.stringify(body || {})})).json();
const get = async (url, params = {}) => (await fetch(url + "?" + new URLSearchParams(params).toString())).json();
const el = (tag, cls = "", text = "") => { const e = document.createElement(tag); if (cls) e.className = cls; if (text !== "") e.textContent = text; return e; };
const clone = (x) => JSON.parse(JSON.stringify(x));
const q = (o) => new URLSearchParams(o).toString();
const clamp = (v, lo, hi) => Math.min(hi, Math.max(lo, v));
const samePath = (a, b) => String(a).toLowerCase() === String(b).toLowerCase();   // Windows のパスの比較
const r4 = (v) => Math.round(v * 10000) / 10000;
// size: p(上段のプレビュー)/ v(拡大表示)/ a(画像調整)
const previewUrl = (p, size, edit = editOf(p.path)) => "/api/preview?" + q({path: p.path, size, edit: JSON.stringify(edit), v: p.taken || ""});

// ボタンの文言。class="ico" のボタンは1行目(記号)を大きく、2行目以降を小さく出す。
// 中の欄は最初の1回だけ作り、以後は文字だけ書き換える(../../doc_v2/plugin/09_webview_ui/rendering.md §1)
function setLabel(e, text) {
  if (!e.classList.contains("ico")) { setText(e, text); return; }
  if (!e._big) {
    e._big = el("span", "big");
    e._sub = el("span", "sub");
    e.replaceChildren(e._big, e._sub);
  }
  const [head, ...rest] = text.split("\n");
  setText(e._big, head);
  setHidden(e._sub, rest.length === 0);
  setText(e._sub, rest.join("\n"));
  setAttr(e, "aria-label", text.replace(/\n/g, " "));
}

function showView(name) {
  view = name;
  for (const b of document.querySelectorAll(".views button")) b.setAttribute("aria-selected", b.dataset.view === name);
  for (const s of document.querySelectorAll("section")) s.hidden = s.id !== "view-" + name;
  $("work").hidden = !PHOTO_VIEWS.includes(name);
  // 上段の置き場所: 基本・お気に入り・履歴は main の先頭に置いて上に残し、追加機能はその画面の中(スクロールする)
  const work = $("work"), main = document.querySelector("main");
  if (name === "extras") { if (work.parentElement !== $("extras-work")) $("extras-work").appendChild(work); }
  else if (work.parentElement !== main) main.prepend(work);
  work.classList.toggle("stick", name !== "extras");
  // 1段目: 基本は月と場所、履歴は URL のコピーと履歴の削除、追加機能は取り込み、お気に入りは空ける
  // (2段目の位置を4つの画面でそろえる)
  $("upper-basic").hidden = name === "history" || name === "extras";
  $("upper-basic").classList.toggle("blank", name === "favorites");
  $("upper-history").hidden = name !== "history";
  $("upper-extras").hidden = name !== "extras";
  // 2段目の左端: 追加機能では、お気に入り(押せない)の代わりに「取り込みを取り消す」を置く
  setHidden($("fav-photo"), name === "extras");
  setHidden($("clip-clear"), name !== "extras");
  for (const c of document.querySelectorAll("#messages > .confirm")) c.remove();   // 開いたままの確認を閉じる
  $("ask").hidden = true;
  closeMonthList();
  select(name === "extras" ? clipRow : null);                    // 追加機能は取り込んだ画像を選んだまま戻る
  if (name === "settings" && state) { form = clone(state.config); buildSettings(); renderServers(); }
  if (name === "basic" && list) loadPhotos(month, true);         // お気に入り・履歴で付け外しした結果を★に反映する
  if (name === "favorites") loadFavorites();
  if (name === "history") loadHistory();
  renderWarn();
}
for (const b of document.querySelectorAll(".views button")) b.onclick = () => showView(b.dataset.view);

async function loadStrings() {
  const r = await (await fetch("/api/strings")).json();
  strings = r.strings; lang = r.lang;
  document.documentElement.lang = lang;
  for (const e of document.querySelectorAll("[data-t]")) setLabel(e, t(e.dataset.t));
  renderUsage($("usage"), strings);
  renderChanges($("changes"), strings);
  $("qr").setAttribute("aria-label", t("phone.qr_label"));
  buildAdjuster();
  if (form) buildSettings();
  if (list) { renderList(false); renderMonths(); }
  renderPreview();
}

// ---- エラーの表示(画面を覆い、「閉じる」を押すまで残す) ----
function showError(title, detail, name = "") {
  $("overlay").hidden = false;
  $("overlay").classList.add("error");
  $("overlay-title").textContent = title;
  $("overlay-text").textContent = name;
  $("overlay-text").hidden = !name;
  $("overlay-detail").textContent = detail;
  $("overlay-detail").hidden = !detail;
  $("cancel").hidden = true;
  $("overlay-close").hidden = false;
  $("overlay-close").focus();
}
$("overlay-close").onclick = () => { $("overlay").hidden = true; };

// ---- ポップアップ(3秒か、押すと消える) ----
let toastTimer = 0;
function showToast(text, kind = "") {
  $("toast").textContent = text;
  $("toast").className = "toast " + kind;
  $("toast").hidden = false;
  clearTimeout(toastTimer);
  toastTimer = setTimeout(hideToast, 3000);
}
function hideToast() { clearTimeout(toastTimer); $("toast").hidden = true; }
$("toast").onclick = hideToast;

// ---- 表示する場所と月(基本) ----
let loadSeq = 0;
async function loadPhotos(m, keepSelection = false) {
  const my = ++loadSeq;
  const r = await get("/api/photos", {month: m || ""});
  if (my !== loadSeq) return;                                   // 後から始めた読み込みがあるので、この結果は捨てる
  const changed = !list || list.month !== r.month || list.root !== r.root;
  const same = list && !changed && JSON.stringify([list.photos, list.dirs, list.folder_favorite]) === JSON.stringify([r.photos, r.dirs, r.folder_favorite]);
  list = r; month = r.month;
  if (changed) { shown = PAGE; if (!keepSelection && view === "basic") select(null); }
  if (!same) renderList(changed);
  renderMonths();
}
function renderMonths() {
  $("src-vrchat").classList.toggle("on", list.source === "vrchat" && $("picker").hidden);
  $("pick-folder").classList.toggle("on", list.source === "folder" || !$("picker").hidden);
  $("root").textContent = (list.exists ? list.root : t("warn.no_folder", {path: list.root})) + (month ? `\\${month}` : "");
  $("folder-up").hidden = list.source !== "folder" || !list.parent;
  $("fav-folder").hidden = list.source !== "folder" || !list.exists;
  $("fav-folder").textContent = t(list.folder_favorite ? "button.folder_unfavorite" : "button.folder_favorite");
  // 月のフォルダが無いフォルダはそのまま表示する。月の操作は位置を変えないよう、隠さずに押せなくする
  // ボタンの幅が狭いので、年と月を2行に分ける(2026 / -09)
  const s = $("month");
  const [yr, mo] = month ? month.split("-") : ["—", ""];
  const moLine = el("span", "mo", mo ? "-" + mo : "");
  moLine.append(el("span", "caret", "▾"));
  s.replaceChildren(el("span", "yr", yr), moLine);
  s.setAttribute("aria-label", month || "—");
  s.disabled = list.months.length === 0;
  if (s.disabled) closeMonthList();
  if (!$("month-list").hidden) renderMonthList();
  const i = list.months.indexOf(month);
  $("prev").disabled = i < 0 || i >= list.months.length - 1;    // 一覧は新しい順
  $("next").disabled = i <= 0;
  $("count").textContent = t("state.count", {count: list.photos.length});
}
// 月の一覧(自前のリスト)。項目を押すとその月を表示する。一覧の外を押すか Esc で閉じる
function renderMonthList() {
  $("month-list").replaceChildren(...list.months.map((m) => {
    const b = el("button", "", m);
    b.setAttribute("role", "option");
    b.setAttribute("aria-selected", m === month);
    b.onclick = () => { closeMonthList(); loadPhotos(m); };
    return b;
  }));
}
// 一覧の高さはウィンドウの下端(の余白 --pad)まで使う
function fitMonthList() {
  const box = $("month-list");
  if (box.hidden) return;
  const pad = parseFloat(getComputedStyle(document.documentElement).fontSize) * 0.75;
  box.style.maxHeight = Math.max(120, window.innerHeight - box.getBoundingClientRect().top - pad) + "px";
}
window.addEventListener("resize", fitMonthList);
function openMonthList() {
  renderMonthList();
  $("month-list").hidden = false;
  fitMonthList();
  $("month").setAttribute("aria-expanded", "true");
  const cur = $("month-list").querySelector('[aria-selected="true"]');
  if (cur) { cur.scrollIntoView({block: "nearest"}); cur.focus(); }
}
function closeMonthList() {
  $("month-list").hidden = true;
  $("month").setAttribute("aria-expanded", "false");
}
$("month").onclick = () => ($("month-list").hidden ? openMonthList() : closeMonthList());
document.addEventListener("pointerdown", (e) => { if (!e.target.closest("#month, #month-list")) closeMonthList(); });
$("prev").onclick = () => loadPhotos(list.months[list.months.indexOf(month) + 1]);
$("next").onclick = () => loadPhotos(list.months[list.months.indexOf(month) - 1]);
// 「VRChatの写真」: 選んだフォルダからは VRChat の写真へ戻る。どちらの場合も表示できる最新の月を表示する
// (写真の無い月・フォルダの無い月は選ばない。以前の「今月」ボタンを兼ねる)
$("src-vrchat").onclick = async () => {
  if (!list || list.source !== "vrchat") await post("/api/source", {source: "vrchat"});
  closePicker();
  await loadPhotos("");
};
async function openFolder(path) {
  const r = await post("/api/source", {source: "folder", folder: path});
  if (!r.ok) { showError(t("error.title_folder"), r.error); return; }
  closePicker(); await loadPhotos("");
}
$("folder-up").onclick = () => openFolder(list.parent);
$("fav-folder").onclick = async () => { await post("/api/folder_favorite", {path: list.root, on: !list.folder_favorite}); await loadPhotos(month, true); };

// ---- フォルダ選択: よく使う場所 → お気に入りのフォルダ → 最近共有したフォルダ。押すとそのフォルダを表示する ----
const ltr = (text) => "‎" + text + "‎";                // rtl で省略するとき、区切り文字の並びが崩れないようにする
function folderItem(row, sideText, onSide, sideCls = "") {
  const item = el("div", "folder-item");
  const b = el("button", "path-btn" + (row.exists ? "" : " missing"));
  const name = row.path.replace(/[\\/]+$/, "").split(/[\\/]/).pop() || row.path;
  const txt = el("span", "txt");
  txt.append(el("span", "nm", name), el("span", "full", ltr(row.path)));
  b.append(el("span", "ic", "📁"), txt, el("span", "go", "›"));
  b.title = row.path;
  b.onclick = () => openFolder(row.path);                        // VRChat の写真フォルダでも普通のフォルダとして開く
  const side = el("button", "side " + sideCls, sideText); side.onclick = onSide;
  item.append(b, side);
  return item;
}
async function openPicker() {
  const r = await get("/api/places");
  closeMonthList();
  $("picker").hidden = false;
  $("listing").hidden = true;                                   // 選んでいる間はサムネイルを出さない
  $("places").replaceChildren(...r.places.map((p) => {
    const b = el("button", "", p.key === "drive" ? p.path : t("place." + p.key)); b.title = p.path;
    b.onclick = () => (p.key === "vrchat" ? $("src-vrchat").onclick() : openFolder(p.path)); return b;
  }));
  $("folder-favorites").replaceChildren(...(r.favorites.length ? r.favorites.map((f) => folderItem(f, t("button.unfavorite"),
    async () => { await post("/api/folder_favorite", {path: f.path, on: false}); openPicker(); })) : [el("span", "small muted", t("empty.folder_favorites"))]));
  $("folder-recent").replaceChildren(...(r.recent.length ? r.recent.map((f) => folderItem(f, t("button.remove"),
    async () => { await post("/api/folder_history", {path: f.path}); openPicker(); }, "danger")) : [el("span", "small muted", t("empty.folder_recent"))]));
  $("clear-recent").disabled = !r.recent.length;
  if (list) renderMonths();
}
function closePicker() { $("picker").hidden = true; $("listing").hidden = false; if (list) renderMonths(); }
$("pick-folder").onclick = () => ($("picker").hidden ? openPicker() : closePicker());
$("picker-close").onclick = closePicker;
$("clear-recent").onclick = () => confirmInline($("clear-recent"), t("confirm.clear_recent"), t("button.confirm_clear"), t("button.cancel"),
  async () => { await post("/api/folder_history", {all: true}); openPicker(); });

// ---- 写真のタイル(基本・お気に入り・履歴で共通) ----
const timeText = (sec) => new Date(sec * 1000).toLocaleString(lang, {month: "numeric", day: "numeric", hour: "2-digit", minute: "2-digit"});
// タイルは 3秒ごとに描き直される。**作り直さず使い回し、変わったところだけ書く**
// (作り直すと画面を開いている間ずっと描画プロセスのメモリが増え、サムネイルも取り直しになる。
//  ../../doc_v2/plugin/09_webview_ui/rendering.md §1)。
// フォルダのタイルと写真のタイルは同じ形の要素で、要らない部分を隠して使い分ける。
function makeTile() {
  const b = el("button", "tile");
  b._icon = el("div", "icon", "📁");
  b._gone = el("div", "gone");
  b._img = el("img"); b._img.loading = "lazy";
  b._cap = el("span", "cap");
  b._star = el("span", "star", "★");
  b.append(b._icon, b._gone, b._img, b._cap, b._star);
  // 押したときの値は closure に閉じ込めない(タイルは別の写真に使い回される)
  b.onclick = () => (b._dir ? openFolder(b._dir) : select(b._photo));
  b.ondblclick = () => { if (!b._dir) { select(b._photo); share("image"); } };
  return b;
}

function fillTile(b, item) {
  b._dir = item.dir || null;
  b._photo = item.photo || null;
  if (item.dir) {
    setClass(b, "tile folder");
    setData(b, "path", "");
    setAttr(b, "title", item.name);
    setHidden(b._icon, false);
    setHidden(b._gone, true);
    setHidden(b._img, true);
    setHidden(b._star, true);
    setText(b._cap, item.name);
    return;
  }
  const p = item.photo, look = item.look;
  setClass(b, "tile" + (sel && p.path === sel.path ? " selected" : ""));
  setData(b, "path", p.path);
  setAttr(b, "title", p.path);
  setHidden(b._icon, true);
  const gone = p.exists === false;
  setHidden(b._gone, !gone);
  setText(b._gone, gone ? t("state.missing") : "");
  setHidden(b._img, gone);
  if (!gone) {
    setAttr(b._img, "alt", p.name);
    // 同じ URL なら書かない。書き直すとサムネイルを取り直してしまう
    setAttr(b._img, "src", "/api/thumb?" + q({path: p.path, rot: look ? look.rot : 0,
      fh: look && look.fh ? 1 : 0, fv: look && look.fv ? 1 : 0, v: p.taken || ""}));
  }
  setText(b._cap, item.caption);
  setHidden(b._star, !p.favorite);
  setAttr(b._star, "aria-label", t("state.favorite"));
}

const syncTiles = (box, items) => syncRows(box, items, makeTile, fillTile);

function renderList(scrollTop) {
  const photos = list.photos.slice(0, shown);
  setText($("photos-empty"), list.photos.length || list.dirs.length ? "" : t("empty.photos"));
  setHidden($("more"), list.photos.length <= shown);
  // 選んだフォルダでは、中のフォルダ(月のフォルダを含む)も先頭に並べる(押すとそのフォルダを表示する)
  const root = list.root.replace(/[\\/]+$/, "");
  const items = [...list.dirs.map((d) => ({dir: root + "\\" + d, name: d})),
                 ...photos.map((p) => ({photo: p, caption: timeText(p.taken)}))];
  syncTiles($("photos"), items);
  if (scrollTop) document.querySelector("main").scrollTop = 0;
  if (view === "basic" && sel && !list.photos.some((p) => p.path === sel.path)) select(null);
}
$("more").onclick = () => { shown += PAGE; renderList(false); };

async function loadFavorites() {
  favRows = (await get("/api/favorites")).photos;
  setHidden($("favorites-empty"), favRows.length > 0);
  syncTiles($("favorites"), favRows.map((p) => ({photo: p, caption: p.taken ? timeText(p.taken) : ""})));
}
async function loadHistory() {
  historyRows = (await get("/api/history")).photos;
  setHidden($("history-empty"), historyRows.length > 0);
  syncTiles($("history"), historyRows.map((p) => ({
    photo: p,
    caption: t(p.kind === "video" ? "state.shared_video" : "state.shared_image", {time: timeText(p.at)}),
    look: {rot: p.rotation, fh: p.flip_h, fv: p.flip_v},
  })));
  renderPreview();                                              // 履歴の操作ボタンを押せるか
}
// 履歴の1段目: URL をもう一度コピー・選択中の1件を消す・消したものを戻す・すべて消す(画面を覆う確認)。
// 消した写真は開けなくなるので選択を外す。URL は残す時間(設定)かサーバーの期限を過ぎるとプラグインが消す
const historyRowOf = (p) => (p ? historyRows.find((r) => r.path === p.path) : null);
const removedHistory = [];               // 1件ずつ消した行 {index, row}(新しいものが末尾)。ページを開いている間だけ覚える
$("history-copy").onclick = async () => {
  const row = historyRowOf(sel);
  if (!row || !row.url) return;
  const r = await post("/api/copy", {path: row.path});
  if (r.expired) { showToast(t("error.url_expired"), "neutral"); await loadHistory(); return; }
  showToast(r.ok ? t("state.copied", {url: r.url}) : t("error.clipboard_only"), r.ok ? "" : "neutral");
};
$("history-remove").onclick = async () => {
  if (!sel) return;
  const r = await post("/api/photo_history", {path: sel.path});
  if (r.removed) removedHistory.push(r.removed);
  select(null);
  await loadHistory();
};
// 削除を戻す: 最後に消したものから順に、元の位置へ戻す(戻した写真を選ぶ)
$("history-undo").onclick = async () => {
  const last = removedHistory.pop();
  if (!last) return;
  await post("/api/photo_history", {restore: last.row, index: last.index});
  await loadHistory();
  const row = historyRows.find((r) => r.path.toLowerCase() === last.row.path.toLowerCase());
  if (row) select(row);
  else renderPreview();
};
function openAsk() {
  $("ask").hidden = false;
  $("ask-cancel").focus();
}
const closeAsk = () => { $("ask").hidden = true; };
$("history-clear").onclick = openAsk;
$("ask-cancel").onclick = closeAsk;
$("ask").addEventListener("pointerdown", (e) => { if (e.target === $("ask")) closeAsk(); });   // 枠の外を押しても閉じる
$("ask-ok").onclick = async () => {
  closeAsk();
  await post("/api/photo_history", {all: true});
  removedHistory.length = 0;             // すべて削除は戻せない
  select(null);
  await loadHistory();
};
function reloadCurrent() {
  if (view === "extras") return;                                // 追加機能は写真の一覧を持たない
  if (view === "favorites") return loadFavorites();
  if (view === "history") return loadHistory();
  return loadPhotos(month, true);
}

// ---- 追加機能: クリップボードの画像を取り込む(§5.11) ----
// 取り込んだ画像はプラグインがキャッシュへ PNG で保存し、その後は普通の写真として扱う
// (プレビュー・拡大表示・回転・反転・切り抜き・画像調整・画像で共有・動画で共有・履歴がそのまま使える)
async function pasteClipboard() {
  const r = await post("/api/clipboard");
  if (!r.ok) { showToast(r.error || t("error.no_clipboard_image"), "neutral"); return; }
  clipRow = r.photo;
  delete edits[clipRow.path];                                   // 取り込み直したら編集は付いていない状態にする
  select(clipRow);
  showToast(t("state.clip_pasted"), "neutral");
}
$("clip-paste").onclick = pasteClipboard;

// ---- 追加機能: 画面取り込み(§5.11) ----
// カウントはプラグインが数える。本体のウィンドウを最小化している間、ページのタイマーは遅くなるため、
// ページは残りの秒数を聞くだけにする(数え終わると /api/capture の応答が返る)
const countSeconds = () => !state ? 3 : (countLong ? state.config.capture_long_s : state.config.capture_short_s);
function renderCount() {
  setLabel($("capture-count"), t("button.capture_count", {sec: countSeconds()}));
}
$("capture-count").onclick = () => { countLong = !countLong; renderCount(); };
async function startCapture(mode) {
  if (!$("overlay").hidden || !$("count-overlay").hidden) return;
  hideToast();
  setText($("count-title"), t("state.capture_" + mode));
  setText($("count-left"), String(countSeconds()));
  setHidden($("count-overlay"), false);
  $("count-cancel").focus();
  pollCount();
  let r;
  try {
    r = await post("/api/capture", {mode, seconds: countSeconds()});
  } catch (e) {
    r = {ok: false, error: ""};                                 // プラグインが止まっている
  } finally {
    setHidden($("count-overlay"), true);                        // 隠すと pollCount() も止まる
  }
  if (r.cancelled) { showToast(t("state.capture_cancelled"), "neutral"); return; }
  if (!r.ok) { showError(t("error.title_capture"), r.error); return; }
  clipRow = r.photo;
  delete edits[clipRow.path];                                   // 取り込み直したら編集は付いていない状態にする
  select(clipRow);
  showToast(t("state.capture_done"), "neutral");
}
// カウントの間だけ残りの秒数を聞く(1秒に1回しか変わらないので、書き込みは setText() に任せる)
async function pollCount() {
  if ($("count-overlay").hidden) return;
  try {
    const r = await get("/api/capture_state");
    if (r.capture) setText($("count-left"), String(r.capture.remaining));
  } catch (e) {}
  setTimeout(pollCount, 250);
}
$("capture-screen").onclick = () => startCapture("screen");
$("capture-window").onclick = () => startCapture("window");
const cancelCapture = () => post("/api/capture_cancel").catch(() => {});
$("count-cancel").onclick = cancelCapture;

// ---- 追加機能: ドラッグ&ドロップ(§5.11) ----
// ページには OS のパスが届かない(ブラウザの決まり)ので、本体が webview へのドロップを受け取り、
// パスをプラグインへ渡す。画面は /api/dropped に聞き続け、届いたらその場所を開く
// (何も無ければプラグインが数秒待ってから空で返すので、落としてから開くまでが短い)
const sleep = (ms) => new Promise((done) => setTimeout(done, ms));
async function watchDrops() {
  for (;;) {
    if (document.hidden) { await sleep(1000); continue; }
    try {
      const r = await get("/api/dropped");
      if (r.drop) await applyDrop(r.drop);
    } catch (e) { await sleep(2000); }                          // プラグインが止まっている間は聞き続けない
  }
}
// 画像は「基本」でそのフォルダを開いて選び、フォルダは「基本」でそのフォルダを開く
async function applyDrop(drop) {
  if (!$("overlay").hidden || !$("count-overlay").hidden) { showToast(t("drop.busy"), "neutral"); return; }
  if (drop.kind === "none") { showToast(t("drop.unsupported", {name: drop.name}), "neutral"); return; }
  const folder = drop.kind === "folder" ? drop.path : drop.folder;
  const r = await post("/api/source", {source: "folder", folder});
  if (!r.ok) { showError(t("error.title_folder"), r.error); return; }
  if (viewerOpen) closeViewer();
  showView("basic");
  closePicker();
  await loadPhotos("");
  if (drop.kind === "folder") { showToast(t("drop.folder", {name: drop.name})); return; }
  const target = list.photos.find((p) => samePath(p.path, drop.path));
  if (!target) { showToast(t("drop.not_listed", {name: drop.name}), "neutral"); return; }
  const k = list.photos.indexOf(target);
  if (k >= shown) { shown = Math.ceil((k + 1) / PAGE) * PAGE; renderList(false); }   // 「さらに表示」の先なら広げる
  select(target);
  const tileEl = [...document.querySelectorAll(".tile")].find((b) => b.dataset.path === target.path);
  if (tileEl) tileEl.scrollIntoView({block: "nearest"});
  showToast(t("drop.photo", {name: drop.name}));
}
$("clip-clear").onclick = () => { clipRow = null; select(null); };   // 画面から外すだけ(ファイルはキャッシュに残る)
