// SPDX-License-Identifier: GPL-3.0-only
// Copyright (C) 2026 yuina
// 標準プラグイン共通の小さな部品(全プラグインで同じファイルを同梱する)。

// 値が変わったときだけ書く(plugin/09_webview_ui/rendering.md §1.2)。
//
// 同じ値でも書けば、そのたびに描画プロセスのメモリを使い、それは戻らない(1回あたり約2KB)。
// 定期的に呼ばれる描画では、**必ずこれを通して書く**。直に代入しない。
// 「変わっていないことがほとんど」の欄ほど効く。
function setText(el, text) { if (el && el.textContent !== text) el.textContent = text; }
function setClass(el, cls) { if (el && el.className !== cls) el.className = cls; }
function setValue(el, value) { if (el && el.value !== value) el.value = value; }
function setAttr(el, name, value) {
  if (el && el.getAttribute(name) !== value) el.setAttribute(name, value);
}
function setStyle(el, prop, value) { if (el && el.style[prop] !== value) el.style[prop] = value; }
function setData(el, key, value) { if (el && el.dataset[key] !== value) el.dataset[key] = value; }
function setHidden(el, hidden) { if (el && el.hidden !== hidden) el.hidden = hidden; }
function setChecked(el, on) { if (el && el.checked !== on) el.checked = on; }
function setDisabled(el, off) { if (el && el.disabled !== off) el.disabled = off; }

// 一覧・表の行を使い回す(plugin/09_webview_ui/rendering.md §1)。
//
// 更新のたびに行を作り直すと、作り直した要素が描画プロセスに溜まり続け、すぐには解放されない。
// 足りない行だけ足し、余った行を消し、中身は書き換える。
//
//   syncRows(tbody, devices,
//            () => { const tr = document.createElement("tr"); ...組み立てる...; return tr; },
//            (tr, d, i) => { setText(tr._name, d.name); ... });
//
// make() は行を1つ作って返す。よく書き換える子要素は `tr._name` のように行へ持たせておくと、
// fill() で毎回 querySelector しなくて済む。
// **押したときの値を closure に閉じ込めないこと。** 行は別のデータに使い回されるので、
// fill() で `tr.dataset.i = i` のように今の値を持たせ、押した時点で読む。
// tail: 末尾に置いたまま動かさない要素の数(「1件もありません」の文など)。
function syncRows(parent, rows, make, fill, tail = 0) {
  const n = () => parent.children.length - tail;
  while (n() > rows.length) parent.children[n() - 1].remove();
  while (n() < rows.length) parent.insertBefore(make(), parent.children[n()] || null);
  rows.forEach((item, i) => fill(parent.children[i], item, i));
}

// 「1件もありません」の文を末尾に持つ一覧。行は syncRows と同じく使い回す。
// 文の要素は最初の1回だけ作って持ち続けるので、空と非空を行き来しても要素は増えない。
function syncList(parent, items, emptyText, make, fill) {
  let empty = parent._empty;
  if (!empty) {
    empty = parent._empty = document.createElement("span");
    empty.className = "small muted";
    parent.appendChild(empty);
  }
  setHidden(empty, items.length > 0);
  setText(empty, items.length ? "" : emptyText);
  syncRows(parent, items, make, fill, 1);
}

// 画面が見えている間だけ定期的に呼ぶ(plugin/09_webview_ui/rendering.md §1.1)。
//
// 本体は選んでいないツールの画面を出さないが、**ページはそれだけでは止まらない**。
// Chromium は見えていないページのタイマーを遅くするだけなので、放っておくと
// 選ばれていないツールも裏で取得し続け、取得1回ごとに描画プロセスのメモリが増える。
// 定期的な取得は必ずこれを通す。`setInterval` を直に使わない。
//
//   const timer = pollWhileVisible(poll, 1000);
//   timer.every(500);   // 間隔を変える(その場で1回呼んでから)
//   timer.stop();       // 止める
//
// 見えるようになった時点では、止めていた間の変化を反映するために1回すぐ呼ぶ。
function pollWhileVisible(fn, ms) {
  let timer = null;
  const stop = () => {
    if (timer !== null) { clearInterval(timer); timer = null; }
  };
  const sync = (callNow) => {
    stop();
    if (document.hidden) return;        // 見えていない間は動かさない
    if (callNow) fn();
    timer = setInterval(fn, ms);
  };
  document.addEventListener("visibilitychange", () => sync(true));
  sync(false);                          // 最初の1回は呼び出し側が済ませている前提
  return {
    stop,
    every(next) { ms = next; sync(true); },
  };
}

// 取り消せない操作(「既定値に戻す」など)の確認。ダイアログは使わず、押したボタンの直後に確認の行を出す。
// 確認の行が出ている間は元のボタンを押せない。「キャンセル」で閉じる。
function confirmInline(button, text, okText, cancelText, onOk) {
  if (button.nextElementSibling && button.nextElementSibling.classList.contains("confirm")) return;
  const box = document.createElement("span");
  box.className = "confirm";
  box.setAttribute("role", "alertdialog");
  const msg = document.createElement("span");
  msg.textContent = text;
  const ok = document.createElement("button");
  ok.className = "danger";
  ok.textContent = okText;
  const cancel = document.createElement("button");
  cancel.textContent = cancelText;
  const close = () => { box.remove(); button.disabled = false; };
  ok.onclick = async () => { close(); await onOk(); };
  cancel.onclick = close;
  box.append(msg, ok, cancel);
  button.disabled = true;
  button.after(box);
  cancel.focus();
}

// 一覧の行を消すときなど、確認の行をその場に収められない場所の確認。画面全体を覆って中央に出す。
// 行の中へ `confirmInline()` を差し込むと、その行の桁割りが崩れて読めなくなる。
// 背景を押す・Esc・「キャンセル」のいずれでも閉じる。閉じたときに要素ごと捨てる。
function confirmOverlay(text, okText, cancelText, onOk) {
  const back = document.createElement("div");
  back.className = "overlay";
  const box = document.createElement("div");
  box.className = "overlay-box";
  box.setAttribute("role", "alertdialog");
  box.setAttribute("aria-modal", "true");
  const msg = document.createElement("p");
  msg.textContent = text;
  const row = document.createElement("div");
  row.className = "row";
  const ok = document.createElement("button");
  ok.className = "danger";
  ok.textContent = okText;
  const cancel = document.createElement("button");
  cancel.textContent = cancelText;
  const close = () => { document.removeEventListener("keydown", onKey); back.remove(); };
  const onKey = (e) => { if (e.key === "Escape") close(); };
  ok.onclick = async () => { close(); await onOk(); };
  cancel.onclick = close;
  back.onclick = (e) => { if (e.target === back) close(); };
  document.addEventListener("keydown", onKey);
  row.append(ok, cancel);
  box.append(msg, row);
  back.append(box);
  document.body.appendChild(back);
  cancel.focus();
}

// 「使い方」ビューを言語ファイルから組み立てる。
// usage.<番号>.title / usage.<番号>.body を番号順に、見出し付きのカードとして並べる。
// 本文は1行1段落。「・」で始まる行は箇条書き、「> 」で始まる行は等幅(設定例・トピック名)で出す。
function renderUsage(container, strings) {
  const text = (k) => (strings[k] || "");
  const nums = [...new Set(Object.keys(strings)
    .map((k) => (k.match(/^usage\.(\d+)\.title$/) || [])[1])
    .filter(Boolean))].map(Number).sort((a, b) => a - b);
  container.replaceChildren(...nums.map((n) => {
    const card = document.createElement("div");
    card.className = "card prose usage";
    const h = document.createElement("h3");
    h.textContent = text(`usage.${n}.title`);
    card.appendChild(h);
    appendProse(card, text(`usage.${n}.body`));
    return card;
  }));
}

// 文章を段落・箇条書き・等幅に分けて足す(書き方は renderUsage の説明のとおり)。
function appendProse(parent, body) {
  let list = null, code = null;
  for (const line of body.split("\n")) {
    if (line.startsWith("・")) {
      code = null;
      if (!list) { list = document.createElement("ul"); parent.appendChild(list); }
      const li = document.createElement("li");
      li.textContent = line.slice(1).trim();
      list.appendChild(li);
    } else if (line.startsWith("> ")) {
      list = null;
      if (!code) { code = document.createElement("pre"); code.className = "mono"; parent.appendChild(code); }
      code.textContent += (code.textContent ? "\n" : "") + line.slice(2);
    } else {
      list = null; code = null;
      const p = document.createElement("p");
      p.textContent = line;
      parent.appendChild(p);
    }
  }
}

// 更新履歴(plugin/09_webview_ui/views.md §2.1.1)。バージョン情報の下に、新しい順に数版だけ出す。
// 残りは「すべて表示」を押したときに出す。中身は changes.json から来る。文言を読み込んだときだけ呼ぶ。
const CHANGES_SHOWN = 5;

function renderChanges(container, strings) {
  const all = strings["plugin.changes"] || [];
  container.replaceChildren();
  if (!all.length) return;
  const card = document.createElement("div");
  card.className = "card prose usage";
  const h = document.createElement("h3");
  h.textContent = strings["info.changes"] || "";
  card.appendChild(h);
  const rest = document.createElement("div");
  all.forEach((e, i) => {
    const box = i < CHANGES_SHOWN ? card : rest;
    const v = document.createElement("div");
    v.className = "mono muted";
    v.textContent = e.version;
    box.appendChild(v);
    appendProse(box, e.text);
  });
  if (all.length > CHANGES_SHOWN) {
    const more = document.createElement("button");
    more.textContent = (strings["info.changes_all"] || "").replace("{count}", all.length);
    const open = () => { container._all = true; more.replaceWith(rest); };   // 言語を変えて描き直しても開いたまま
    more.onclick = open;
    card.appendChild(more);
    if (container._all) open();
  }
  container.appendChild(card);
}

// ---------------------------------------------------------------------------
// 設定の自動保存(plugin/09_webview_ui/views.md §1.1)。セーブボタンは置かず、変更した時点で保存する。
// ---------------------------------------------------------------------------

// 入力欄は入力が止まってから(later)、チェックボックスや選択はすぐ(now)保存する。
function autoSaver(save, delay = 400) {
  let timer = null;
  return {
    now() { clearTimeout(timer); timer = null; save(); },
    later() { clearTimeout(timer); timer = setTimeout(() => { timer = null; save(); }, delay); },
  };
}

// 自動保存の結果を短く知らせる(数秒で消す)。
function flashSaved(el, text, ms = 3000) {
  if (!el) return;
  el.textContent = text;
  clearTimeout(el._flash);
  el._flash = setTimeout(() => { el.textContent = ""; }, ms);
}

// ---------------------------------------------------------------------------
// 「本体での扱い」(plugin/09_webview_ui/views.md §1.2)。一覧に表示・自動起動を
// どのツールでも同じ形で出す。値と文言は本体から届き(`/api/launcher`)、操作は本体へ要求する。
// 設定ビューの先頭に <div id="launcher-settings"></div> を置くだけで、この関数が中身を組む。
// ---------------------------------------------------------------------------
const TOOL_SETTINGS_HOLD_MS = 1500;   // 押した直後は、本体から値が返るまで押した見た目を保つ

function initToolSettings(poll_ms = 5000) {   // 「一覧に表示」「自動起動」はめったに変わらない
  const box = document.getElementById("launcher-settings");
  if (!box) return;
  const el = (tag, cls, parent) => {
    const e = document.createElement(tag);
    if (cls) e.className = cls;
    parent.appendChild(e);
    return e;
  };
  box.className = "card";
  box.hidden = true;                  // 本体から値が届くまでは出さない(空の文言を見せない)
  const head = el("h3", "", box);
  const row = el("div", "row", box);
  const check = () => {
    const wrap = el("label", "check", row);
    const input = el("input", "", wrap);
    input.type = "checkbox";
    return {wrap, input, text: el("span", "", wrap)};
  };
  const listed = check();
  const autostart = check();

  let shown = null, hold = 0;
  const render = (s) => {                 // 5秒ごとに呼ばれるので、変わったときだけ書く(§9.2)
    shown = s;
    setHidden(box, false);
    const L = s.labels;
    setText(head, L.head);
    setText(listed.text, L.listed);
    setAttr(listed.wrap, "title", L.listed_hint);
    setChecked(listed.input, !!s.listed);
    setText(autostart.text, L.autostart);
    setAttr(autostart.wrap, "title", L.autostart_hint);
    setChecked(autostart.input, !!s.autostart);
  };
  // 本体が反映して送り返すまでに1秒ほどかかるので、押した結果を先に描いてそのまま出しておく
  const request = (patch, body) => {
    hold = Date.now() + TOOL_SETTINGS_HOLD_MS;
    if (shown) render({...shown, ...patch});
    fetch("/api/launcher", {method: "POST", body: JSON.stringify(body)}).catch(() => {});
  };
  listed.input.onchange = () => request({listed: listed.input.checked}, {listed: listed.input.checked});
  autostart.input.onchange = () => request({autostart: autostart.input.checked},
                                           {autostart: autostart.input.checked});

  const refresh = async () => {
    if (Date.now() < hold) return;
    try {
      const s = (await (await fetch("/api/launcher")).json()).settings;
      if (s && s.labels) render(s);
      else setHidden(box, true);
    } catch (e) { /* 停止処理中は応答しない */ }
  };
  refresh();
  pollWhileVisible(refresh, poll_ms);
}
