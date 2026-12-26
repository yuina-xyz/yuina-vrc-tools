# 全プラグイン共通のファイル(ここが原本)

標準プラグインは、下のファイルを**全プラグインが同じ内容で同梱**している。
プラグインは1つずつ配布・削除できる独立したフォルダでなければならないので、
共通の置き場所を参照させず、実体をコピーしている。

| ファイル | 内容 | 仕様 |
|---|---|---|
| `web\common.js` | `setText()` / `pollWhileVisible()` / `initToolSettings()` などの共通部品 | `doc_v2/plugin/09_webview_ui/views.md` §1・`rendering.md` §1 |
| `web\common.css` | 画面の共通スタイル | `doc_v2/plugin/09_webview_ui/README.md` §3・§4、`views.md` §2 |
| `web\tokens.css` | 配色・寸法のトークン | `doc_v2/core/14_design_tokens.md` |
| `launcher_client.py` | 本体との接続(コントロールチャネル・リンクチャネル) | `doc_v2/plugin/02_startup_contract.md`・`03_control_channel/` |
| `xsoverlay.py` | XSOverlay への通知。**使うプラグインだけが持つ**(いまは `hmd_battery` / `image_share`)。新しく使うときは1回だけ手でコピーする | — |

## 直し方

**ここだけを直して、配り直す。** 各プラグインの中のコピーを直接書き換えないこと。

```powershell
python prototype\app\tools\sync_shared.py          # 全プラグインへ配り直す
python prototype\app\tools\sync_shared.py --check  # ずれていないか確かめるだけ(直さない)
```

`python -m pytest prototype\app\tests\test_shared_files.py` がずれを検出する。

このフォルダは `_` で始まるので、本体のプラグイン走査からも標準プラグインの配置からも外れる。
