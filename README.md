# Yuina VRC tools

VRChat 向けの小さなツールを、1つの窓口からまとめて使うための Windows 用アプリです。ツールどうしの連携もできます。

- **ダウンロード**: <https://yuina-xyz.github.io/yuina-vrc-tools/>
- **不具合・要望**: このリポジトリの [Issues](https://github.com/yuina-xyz/yuina-vrc-tools/issues)
- **変更点**: [CHANGELOG.md](./CHANGELOG.md)

VRChat Inc. とは関係のない、個人が作った非公式のアプリです。

## ソースから動かす

Windows と Python 3.14 が必要です。

```powershell
python -m pip install -r requirements-dev.txt
python app\core\main.py
```

| やりたいこと | コマンド |
|---|---|
| テスト | `python -m pytest app\tests` |
| インストーラーを作る | `.\build.ps1`(`dist\` にできます) |

コードの中にある `doc_v2` は、公開していない設計メモを指しています。

## ライセンス

[GPL-3.0](./LICENSE)。同梱しているほかの人のソフトウェアは、それぞれのライセンスに従います(インストール先の `app\LICENSE\` に全文があります)。

`app\plugins\_shared\` のファイルをコピーして作ったツールを配るときは、そのツールも GPL-3.0 になります。

---

## In English

A Windows app that brings small VRChat tools together in one place and lets them work with each other. It is an unofficial personal project and is not affiliated with VRChat Inc.

Download it from <https://yuina-xyz.github.io/yuina-vrc-tools/>, and report problems in [Issues](https://github.com/yuina-xyz/yuina-vrc-tools/issues). To run it from source, use the commands above. Licensed under the [GPL-3.0](./LICENSE).
