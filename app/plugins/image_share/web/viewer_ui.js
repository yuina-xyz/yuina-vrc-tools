// 画像共有の画面 2/3: 選択とプレビュー・拡大表示・切り抜き・画像調整・キー操作
// ---- 選択とプレビュー ----
function select(p) {
  sel = p;
  // 履歴から選んだら、共有したときの回転・反転で表示・共有する(切り抜き・画像調整は履歴に残さないので外す)
  if (p && view === "history" && p.rotation !== undefined) {
    edits[p.path] = {...blankEdit(), rot: p.rotation, fh: !!p.flip_h, fv: !!p.flip_v};
  }
  for (const b of document.querySelectorAll(".tile")) b.classList.toggle("selected", !!p && b.dataset.path === p.path);
  renderPreview();
}
const usable = () => !!sel && sel.exists !== false;
// 印は2つとも作っておき、当てはまるものだけ出す(毎回作り直さない)
let badgeCrop = null, badgeAdj = null;
function renderBadges(showCrop, showAdj) {
  if (!badgeCrop) {
    badgeCrop = el("span");
    badgeAdj = el("span");
    $("preview-badges").replaceChildren(badgeCrop, badgeAdj);
  }
  setHidden(badgeCrop, !showCrop);
  setText(badgeCrop, showCrop ? t("state.badge_crop") : "");
  setHidden(badgeAdj, !showAdj);
  setText(badgeAdj, showAdj ? t("state.badge_adjust") : "");
}

function renderPreview() {
  const has = !!sel, ok = usable();
  setHidden($("preview"), !ok);
  setHidden($("preview-empty"), ok);
  setText($("preview-empty"), has ? t("state.missing") : t("empty.preview"));
  setAttr($("preview-box"), "title", has ? sel.path : "");
  $("preview-box").classList.toggle("can-open", ok);
  setHidden($("preview-zoom"), !ok);
  const e = has ? editOf(sel.path) : blankEdit();
  renderBadges(ok && !!e.crop, ok && !!e.adj);
  for (const id of ["rotate-left", "rotate-right", "share-image"]) setDisabled($(id), !ok);
  setDisabled($("share-video"), !ok || !ffmpegReady());
  // 取り込んだ画像はキャッシュの一時ファイルなので、お気に入りには登録しない(押せなくする)
  setDisabled($("fav-photo"), !has || view === "extras");
  setDisabled($("v-fav"), !has || view === "extras");
  setDisabled($("clip-clear"), !clipRow);
  renderFav($("fav-photo"));
  const row = historyRowOf(sel);
  setDisabled($("history-copy"), !(view === "history" && row && row.url));
  setDisabled($("history-remove"), !(has && view === "history" && row));
  setDisabled($("history-undo"), removedHistory.length === 0);
  setDisabled($("history-clear"), historyRows.length === 0);
  if (ok && !viewerOpen) setAttr($("preview"), "src", previewUrl(sel, "p"));   // 拡大表示の間は隠れているので、閉じたときに作る
  renderViewer();
}
const ffmpegReady = () => !state || state.ffmpeg;
function renderFav(button) {
  const on = !!sel && sel.favorite;
  button.classList.toggle("is-fav", on);
  setLabel(button, t(on ? "button.photo_unfavorite" : "button.photo_favorite"));
}
$("preview-box").onclick = () => openViewer();

// 回転・反転は「見えている画像」に対して行う。切り抜きの範囲も一緒に回す・反転する。
// 反転が片方だけのときは、見た目の右回転が内部の角度では左回転になる(反転と回転の順が 回転 → 反転 のため)
function rotateSel(deg) {
  if (!usable()) return;
  const e = editOf(sel.path);
  const d = e.fh !== e.fv ? -deg : deg;
  let c = e.crop;
  if (c) c = deg > 0 ? {x: r4(1 - c.y - c.h), y: c.x, w: c.h, h: c.w} : {x: c.y, y: r4(1 - c.x - c.w), w: c.h, h: c.w};
  setEdit(sel.path, {rot: (e.rot + d + 360) % 360, crop: c});
  renderPreview();
}
function flipSel(axis) {
  if (!usable()) return;
  const e = editOf(sel.path);
  let c = e.crop;
  if (axis === "h") {
    if (c) c = {...c, x: r4(1 - c.x - c.w)};
    setEdit(sel.path, {fh: !e.fh, crop: c});
  } else {
    if (c) c = {...c, y: r4(1 - c.y - c.h)};
    setEdit(sel.path, {fv: !e.fv, crop: c});
  }
  renderPreview();
}
$("rotate-left").onclick = () => rotateSel(-90);
$("rotate-right").onclick = () => rotateSel(90);
async function toggleFavorite() {
  if (!sel) return;
  const r = await post("/api/photo_favorite", {path: sel.path, on: !sel.favorite});
  if (!r.ok) { showError(t("error.title_favorite"), r.error, sel.name); return; }
  sel = {...sel, favorite: !sel.favorite};
  // 一覧の行にも反映する(拡大表示で前後へ移ったときに正しく出すため)
  for (const rows of [list ? list.photos : [], favRows, historyRows]) for (const p of rows) if (p.path === sel.path) p.favorite = sel.favorite;
  renderPreview();
  // 一覧を読み直す。お気に入りの一覧で外した写真は一覧から消えるが、選んだまま残す(間違えて外したときに付け直せるように)
  if (view === "basic") await loadPhotos(month, true);
  else if (view === "history") await loadHistory();
  else if (!viewerOpen) await loadFavorites();
}
$("fav-photo").onclick = toggleFavorite;

// ---- 拡大表示(§8.5) ----
let viewerOpen = false;
// 編集の操作: null / "crop"(切り抜き)/ "adjust"(画像調整)。画像の右の欄(◀▶・回転・反転の場所)に、その操作を出す。
// 操作の結果はその場で写真の編集に入れるので、操作を閉じなくても、その内容で共有できる
let mode = null;
let crop = null;                         // 切り抜きの操作中: {step: 0(1点目待ち)/1(2点目待ち)/2(範囲あり), p1, hover, rect, drag}
const MIN_CROP = 0.02;
function viewerRows() {
  const rows = view === "basic" ? (list ? list.photos : []) : view === "favorites" ? favRows
             : view === "extras" ? (clipRow ? [clipRow] : []) : historyRows;
  return rows.filter((p) => p.exists !== false);
}
// VRChat の写真は月をまたいで切り替える(基本で、VRChat の写真を月ごとに表示しているときだけ)
const byMonth = () => view === "basic" && list && list.source === "vrchat" && list.months.length > 0 && !!month;
function openViewer() {
  if (!usable()) return;
  closeMonthList();
  viewerOpen = true;
  $("viewer").hidden = false;
  fitViewer();
  renderViewer();
  $("v-close").focus();
}
function closeViewer() {
  setMode(null);
  if (!$("qrscan").hidden) closeQr();
  viewerOpen = false;
  $("viewer").hidden = true;
  renderPreview();                                              // 拡大表示の間に変えた編集を上段のプレビューへ
  const tileEl = sel && [...document.querySelectorAll(".tile")].find((b) => b.dataset.path === sel.path);
  if (tileEl) tileEl.scrollIntoView({block: "nearest"});
  if (view === "favorites") loadFavorites();                    // 拡大表示の中で外したお気に入りを一覧から消す
}
function renderViewer() {
  if (!viewerOpen || !sel) return;                             // 月をまたぐ間は一時的に選択が外れる
  if (sel.exists === false) { closeViewer(); return; }
  const rows = viewerRows();
  const i = rows.findIndex((p) => p.path === sel.path);
  const mi = byMonth() ? list.months.indexOf(month) : -1;
  // ◀ は1枚古い写真(一覧では次)、▶ は1枚新しい写真(一覧では前)。月の ◀ 前の月・▶ 次の月と向きをそろえる
  const older = (i >= 0 && i < rows.length - 1) || (mi >= 0 && mi < list.months.length - 1);
  const newer = i > 0 || mi > 0;
  setDisabled($("v-prev"), !older);
  setDisabled($("v-next"), !newer);
  setText($("v-pos"), (i >= 0 ? `${i + 1} / ${rows.length}` : "") + (byMonth() ? `  ${month}` : ""));
  // 画像の右の欄: 通常は写真の切り替え・回転・反転、編集の操作中はその操作
  setHidden($("v-side"), !!mode);
  setHidden($("crop-panel"), mode !== "crop");
  setHidden($("adjust-panel"), mode !== "adjust");
  const e = editOf(sel.path);
  // 編集のボタン(上の5個の右2つ): 編集が入っていれば塗りつぶし、操作を開いている間は黄色の枠と「…を閉じる」
  setLabel($("v-crop"), t(mode === "crop" ? "button.crop_close" : "button.crop"));
  $("v-crop").classList.toggle("on", !!e.crop);
  $("v-crop").classList.toggle("open", mode === "crop");
  setLabel($("v-adjust"), t(mode === "adjust" ? "button.adjust_close" : "button.adjust"));
  $("v-adjust").classList.toggle("on", !!e.adj);
  $("v-adjust").classList.toggle("open", mode === "adjust");
  renderFav($("v-fav"));
  setDisabled($("v-share-video"), !ffmpegReady());
  // 切り抜き中は切り抜く前の画像を出す。画像調整中は作り直しが速いよう小さめ(a)の画像にする
  const src = mode === "crop" ? previewUrl(sel, "v", {...e, crop: null}) : previewUrl(sel, mode === "adjust" ? "a" : "v", e);
  if ($("v-img").dataset.src !== src) { $("v-img").dataset.src = src; $("v-img").src = src; }
  renderCrop();
}
// 編集の操作を切り替える。同じボタンをもう一度押すと閉じる。閉じても編集はそのまま残る
function setMode(next) {
  if (mode === "adjust") { clearTimeout(adjTimer); draft = null; }
  crop = null;
  mode = next && usable() ? next : null;
  if (mode === "crop") {
    const c = editOf(sel.path).crop;                           // 切り抜いてある写真では、その範囲から微調整できる
    crop = c ? {step: 2, p1: null, hover: null, rect: {...c}, drag: null} : {step: 0, p1: null, hover: null, rect: null, drag: null};
  }
  if (mode === "adjust") {
    draft = {...blankAdj(), ...(editOf(sel.path).adj || {})};
    renderAdjuster();
  }
  renderPreview();
}
async function stepPhoto(dir) {                 // dir: +1 = 1枚古い写真、-1 = 1枚新しい写真
  if (mode) return;
  const rows = viewerRows();
  const i = rows.findIndex((p) => p.path === sel.path);
  const j = i + dir;
  if (i >= 0 && j >= 0 && j < rows.length) { selectInViewer(rows[j]); return; }
  if (!byMonth()) return;
  // 月の端なら、写真のある隣の月へ移る(一覧も一緒にその月にする)。months は新しい順なので、古い方は +1
  for (let mi = list.months.indexOf(month) + dir; mi >= 0 && mi < list.months.length; mi += dir) {
    const m = list.months[mi];
    const r = await get("/api/photos", {month: m});
    if (!r.photos.length) continue;
    await loadPhotos(m);
    selectInViewer(dir > 0 ? list.photos[0] : list.photos[list.photos.length - 1]);
    return;
  }
  showToast(t(dir > 0 ? "viewer.no_older" : "viewer.no_newer"), "neutral");
}
function selectInViewer(p) {
  if (view === "basic") {                       // 一覧の「さらに表示」の先の写真なら、そこまで表示する
    const k = list.photos.indexOf(p);
    if (k >= shown) { shown = Math.ceil((k + 1) / PAGE) * PAGE; renderList(false); }
  }
  select(p);
}
$("v-prev").onclick = () => stepPhoto(1);
$("v-next").onclick = () => stepPhoto(-1);
$("v-rot-left").onclick = () => rotateSel(-90);
$("v-rot-right").onclick = () => rotateSel(90);
$("v-flip-h").onclick = () => flipSel("h");
$("v-flip-v").onclick = () => flipSel("v");
$("v-fav").onclick = toggleFavorite;
$("v-qr").onclick = () => readQr();
$("v-share-image").onclick = () => share("image");
$("v-share-video").onclick = () => share("video");
$("v-close").onclick = closeViewer;
$("v-crop").onclick = () => setMode(mode === "crop" ? null : "crop");
$("v-adjust").onclick = () => setMode(mode === "adjust" ? null : "adjust");

// 画像の枠を、表示できる範囲に収まる大きさ(縦横比はそのまま)にする。切り抜きの座標を画像に合わせるため
function fitFrame() {
  const img = $("v-img"), stage = $("v-stage");
  if (!img.naturalWidth) return;
  const k = Math.min(stage.clientWidth / img.naturalWidth, stage.clientHeight / img.naturalHeight);
  $("v-frame").style.width = Math.floor(img.naturalWidth * k) + "px";
  $("v-frame").style.height = Math.floor(img.naturalHeight * k) + "px";
}
$("v-img").onload = fitFrame;
new ResizeObserver(fitFrame).observe($("v-stage"));

// 画像の欄(画像と右の4段)の高さを決める(§8.5)。横幅は左 2/3 で決まっているので、縦は
// 「横と同じ(1:1)」を上限、「その 2/3」を下限にして、入る範囲で大きく取る。上限に達したら下に余白を残す。
// 下限でも入らないウィンドウでは画像の欄ごとスクロールする(上の5個は残す)。
// 上の5個の高さは右の4段の1段分に合わせる(高さ h の欄を4等分 = (h − 3×すき間) ÷ 4)。
function fitViewer() {
  if ($("viewer").hidden) return;
  const rem = parseFloat(getComputedStyle(document.documentElement).fontSize);
  const g = rem * 0.5, pad = rem * 0.75, minTop = rem * 2.25 * 1.5;   // --gap / --pad / --hit-min × 1.5
  const total = $("viewer").clientHeight - pad * 2;             // 上の5個 + すき間 + 画像の欄
  // 下の箱はスクロールバーの場所を常に空けている(scrollbar-gutter)ぶん狭いので、上の段もその幅に合わせる。
  // こうしないと上の5個が画像より少しはみ出し、縦の線がそろわない
  const inner = $("v-scroll").clientWidth;
  const w = (inner - g) * 2 / 3;                                // 画像の欄の横幅(左 2/3)
  if (total <= 0 || w <= 0) return;
  $("v-top").style.width = inner + "px";
  // 上の5個を (h − 3g) ÷ 4 にしたときにちょうど収まる高さ: h = (4×total − g) ÷ 5
  const h = clamp((4 * total - g) / 5, w * 2 / 3, w);
  // 収まらないときは上の5個が高くなりすぎないよう、制約が無いときの高さ (total − 4g) ÷ 5 で止める
  const top = clamp((h - 3 * g) / 4, minTop, Math.max(minTop, (total - 4 * g) / 5));
  $("v-top").style.height = top + "px";
  $("v-body").style.height = h + "px";
}
new ResizeObserver(fitViewer).observe($("viewer"));

// ---- 切り抜き: 2点を押して範囲を決め、枠をドラッグで微調整する。範囲はその場で写真の編集に入れる ----
function commitCrop() {
  const r = crop && crop.step === 2 ? crop.rect : null;
  const whole = r && r.x <= 0 && r.y <= 0 && r.w >= 1 && r.h >= 1;
  setEdit(sel.path, {crop: r && !whole ? {x: r4(r.x), y: r4(r.y), w: r4(r.w), h: r4(r.h)} : null});
  renderPreview();
}
// 選び直す: 範囲を外して1点目から
$("crop-retry").onclick = () => { crop = {step: 0, p1: null, hover: null, rect: null, drag: null}; commitCrop(); };
function framePoint(ev) {
  const b = $("v-frame").getBoundingClientRect();
  return {x: clamp((ev.clientX - b.left) / b.width, 0, 1), y: clamp((ev.clientY - b.top) / b.height, 0, 1)};
}
function rectFrom(a, b) {
  const w = Math.max(MIN_CROP, Math.abs(a.x - b.x)), h = Math.max(MIN_CROP, Math.abs(a.y - b.y));
  return {x: clamp(Math.min(a.x, b.x), 0, 1 - w), y: clamp(Math.min(a.y, b.y), 0, 1 - h), w, h};
}
function renderCrop() {
  const layer = $("crop-layer"), box = $("crop-box"), mark = $("crop-mark");
  layer.hidden = !crop;
  if (!crop) return;
  $("crop-hint").textContent = t(`crop.hint${crop.step + 1}`);
  $("crop-retry").disabled = crop.step === 0;
  mark.hidden = crop.step !== 1;
  if (crop.p1) { mark.style.left = crop.p1.x * 100 + "%"; mark.style.top = crop.p1.y * 100 + "%"; }
  const r = crop.step === 2 ? crop.rect : crop.step === 1 && crop.hover ? rectFrom(crop.p1, crop.hover) : null;
  box.hidden = !r;
  box.classList.toggle("ghost", crop.step !== 2);
  if (r) Object.assign(box.style, {left: r.x * 100 + "%", top: r.y * 100 + "%", width: r.w * 100 + "%", height: r.h * 100 + "%"});
}
$("crop-layer").addEventListener("pointerdown", (ev) => {
  if (!crop) return;
  ev.preventDefault();
  const pt = framePoint(ev);
  if (crop.step === 0) { crop.p1 = pt; crop.hover = pt; crop.step = 1; }
  else if (crop.step === 1) { crop.rect = rectFrom(crop.p1, pt); crop.step = 2; commitCrop(); return; }
  else {
    const handle = ev.target.closest(".h");
    if (!handle && !ev.target.closest("#crop-box")) return;
    crop.drag = {mode: handle ? handle.dataset.h : "move", start: pt, rect: {...crop.rect}};
    $("crop-layer").setPointerCapture(ev.pointerId);
  }
  renderCrop();
});
$("crop-layer").addEventListener("pointermove", (ev) => {
  if (!crop) return;
  const pt = framePoint(ev);
  if (crop.step === 1) { crop.hover = pt; renderCrop(); return; }
  if (crop.step !== 2 || !crop.drag) return;
  const {mode: how, start, rect: r0} = crop.drag;
  const dx = pt.x - start.x, dy = pt.y - start.y;
  if (how === "move") {
    crop.rect = {...r0, x: clamp(r0.x + dx, 0, 1 - r0.w), y: clamp(r0.y + dy, 0, 1 - r0.h)};
  } else {
    let left = r0.x, top = r0.y, right = r0.x + r0.w, bottom = r0.y + r0.h;
    if (how.includes("w")) left = clamp(left + dx, 0, right - MIN_CROP);
    if (how.includes("e")) right = clamp(right + dx, left + MIN_CROP, 1);
    if (how.includes("n")) top = clamp(top + dy, 0, bottom - MIN_CROP);
    if (how.includes("s")) bottom = clamp(bottom + dy, top + MIN_CROP, 1);
    crop.rect = {x: left, y: top, w: right - left, h: bottom - top};
  }
  renderCrop();
});
// ドラッグを終えたら、その範囲を写真の編集に入れる
const endDrag = () => { if (crop && crop.drag) { crop.drag = null; commitCrop(); } };
$("crop-layer").addEventListener("pointerup", endDrag);
$("crop-layer").addEventListener("pointercancel", endDrag);

// ---- 画像調整(§8.6)。[−][＋]で値を変え、その場で写真の編集に入れる。バーは今の値を見るためのもの ----
// 画面に出す項目 [キー, 最小, 最大, [−][＋]の刻み]。どれも 0 が「変えない」。色相だけは画面に出さない
const ADJ = [["brightness", -100, 100, 5], ["contrast", -100, 100, 5], ["saturation", -100, 100, 5],
             ["gamma", -100, 100, 5], ["temperature", -100, 100, 5]];
const blankAdj = () => ({brightness: 0, contrast: 0, saturation: 0, hue: 0, gamma: 0, temperature: 0, effect: "none"});
const ADJ_KEYS = Object.keys(blankAdj()).filter((k) => k !== "effect");
// プリセット: 標準はすべて戻す。他は1つの値だけを付け外しする(もう一度押すと外す)。
// 暖色・寒色は色温度の項目を ±40 にするので、その項目の値とバーも動く
const PRESETS = [["standard", null, null], ["mono", "effect", "mono"], ["sepia", "effect", "sepia"],
                 ["invert", "effect", "invert"], ["warm", "temperature", 40], ["cool", "temperature", -40]];
const OFF = {effect: "none", temperature: 0};
let draft = null, adjTimer = 0;          // draft: 画面の値
const normAdj = (a) => (a.effect === "none" && ADJ_KEYS.every((k) => !a[k]) ? null : {...a});
const adjText = (k, v) => (k === "gamma" ? (2 ** (v / 100)).toFixed(2) : `${v > 0 ? "+" : ""}${v}`);
const presetOn = (key, value) => (key ? draft[key] === value : normAdj(draft) === null);
// [−][＋] は長押しで連続して変える(VR 内では細かく何度も押しにくいため)。
// 0.4秒押したままにすると始まり、0.1秒ごとに繰り返す。指を離す・押したまま画面の外へ出ると止まる
const HOLD_DELAY_MS = 400, HOLD_EVERY_MS = 100;
function holdRepeat(button, step) {
  let wait = 0, timer = 0;
  const stop = () => { clearTimeout(wait); clearInterval(timer); wait = timer = 0; };
  button.addEventListener("pointerdown", (ev) => {
    if (button.disabled || ev.button !== 0) return;
    stop();
    button.setPointerCapture(ev.pointerId);
    step();                                                     // 1回目はすぐに効かせる
    wait = setTimeout(() => { timer = setInterval(() => (button.disabled ? stop() : step()), HOLD_EVERY_MS); }, HOLD_DELAY_MS);
  });
  for (const kind of ["pointerup", "pointercancel", "lostpointercapture"]) button.addEventListener(kind, stop);
  // ポインタで押したときは上で効かせているので、キーボード(Enter・Space。detail が 0)のときだけ効かせる
  button.onclick = (ev) => { if (ev.detail === 0) step(); };
}

// 値を変えたら写真の編集に入れ、0.15秒待ってから(続けて変えている間は待ち直す)画像を作り直す
function applyDraft() {
  if (!draft || !usable()) return;
  setEdit(sel.path, {adj: normAdj(draft)});
  renderAdjuster();
  clearTimeout(adjTimer);
  adjTimer = setTimeout(renderPreview, 150);
}
function buildAdjuster() {
  $("adj-rows").replaceChildren(...ADJ.map(([k, lo, hi, stepv]) => {
    const row = el("div", "adj-row");
    row.dataset.k = k;
    const minus = el("button", "", "−"), plus = el("button", "", "＋"), reset = el("button", "reset", "↺");
    minus.setAttribute("aria-label", t("adj." + k) + " −");
    plus.setAttribute("aria-label", t("adj." + k) + " ＋");
    reset.title = t("button.adj_reset");
    reset.setAttribute("aria-label", t("adj." + k) + " " + t("button.adj_reset"));
    // 1行目: 名前・アナログバー(見るだけ)・値。バーは押しても値が変わらないので、誤操作で写真が変わらない
    const bar = el("div", "adj-bar");
    bar.append(el("span", "center"), el("span", "fill"), el("span", "knob"));
    const head = el("div", "adj-head");
    head.append(el("span", "name", t("adj." + k)), bar, el("span", "val"));
    const set = (v) => { draft[k] = clamp(Math.round(v), lo, hi); applyDraft(); };
    holdRepeat(minus, () => set(draft[k] - stepv));              // 長押しで連続して変える
    holdRepeat(plus, () => set(draft[k] + stepv));
    reset.onclick = () => set(0);                                // 0 に戻すだけなので繰り返さない
    row.append(head, minus, plus, reset);                       // 2行目: [−][＋][↺] を3等分
    return row;
  }));
  $("presets").replaceChildren(...PRESETS.map(([name, key, value]) => {
    const b = el("button", "", t("preset." + name));
    b.dataset.preset = name;
    b.title = t("preset." + name);
    b.onclick = () => {
      if (!key) draft = blankAdj();
      else draft[key] = presetOn(key, value) ? OFF[key] : value;
      applyDraft();
    };
    return b;
  }));
  if (draft) renderAdjuster();
}
function renderAdjuster() {
  if (!draft) return;
  for (const [k, lo, hi] of ADJ) {
    const row = $("adj-rows").querySelector(`[data-k="${k}"]`);
    const v = draft[k], pos = (v - lo) / (hi - lo) * 100, zero = (0 - lo) / (hi - lo) * 100;
    Object.assign(row.querySelector(".fill").style, {left: Math.min(pos, zero) + "%", width: Math.abs(pos - zero) + "%"});
    row.querySelector(".knob").style.left = pos + "%";
    row.querySelector(".val").textContent = adjText(k, v);
    row.querySelector(".reset").disabled = v === 0;
  }
  // 付けているプリセットを選択中にする(標準は何も変えていないとき)
  for (const [name, key, value] of PRESETS) {
    $("presets").querySelector(`[data-preset="${name}"]`).classList.toggle("on", presetOn(key, value));
  }
}

document.addEventListener("keydown", (e) => {
  if (!$("overlay").hidden) return;
  if (!$("count-overlay").hidden) { if (e.key === "Escape") cancelCapture(); return; }
  if (!$("ask").hidden) { if (e.key === "Escape") closeAsk(); return; }
  if (!$("qrscan").hidden) { if (e.key === "Escape") closeQr(); return; }
  if (viewerOpen) {
    if (e.key === "Escape") { if (mode) setMode(null); else closeViewer(); }
    else if (e.key === "ArrowLeft") stepPhoto(1);
    else if (e.key === "ArrowRight") stepPhoto(-1);
    return;
  }
  if (view === "extras" && (e.ctrlKey || e.metaKey) && e.key.toLowerCase() === "v") { pasteClipboard(); return; }
  if (e.key === "Escape" && !$("month-list").hidden) { closeMonthList(); $("month").focus(); }
});
