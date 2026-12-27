"""Yuina VRC tools 本体(Core)。"""
from pathlib import Path

# 開発用のアプリか(doc_v2/build/05_distribution.md §3.1)。コードは通常版と同じで、
# 開発用のインストーラーがインストール先に置く目印だけで見分ける(app\ と base\ の外なので、更新で消えない)
DEV_MARK = "dev-edition.txt"
DEV = (Path(__file__).resolve().parents[2] / DEV_MARK).exists()
APP_NAMES = ("Yuina VRC tools", "Yuina VRC tools (Dev)")      # 通常版、開発用。installer\setup.iss の Name と同じにする
APP_NAME = APP_NAMES[DEV]
