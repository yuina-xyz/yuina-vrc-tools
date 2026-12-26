"""標準プラグインのテストが共通で使う部品(モジュールの読み込みと、値・時計の代わり)。"""

import importlib.util
import struct
import sys
from pathlib import Path

PLUGINS = Path(__file__).resolve().parent.parent / "plugins"


def _load(plugin: str, module: str):
    """プラグインのモジュールを1つだけ読み込む。

    プラグインのモジュールどうしは名前だけで import し合う(実行時はプラグインのフォルダが起点に
    なる)ので、読み込む間だけそのフォルダを `sys.path` へ入れる。"""
    folder = PLUGINS / plugin
    spec = importlib.util.spec_from_file_location(f"{plugin}_{module}", folder / f"{module}.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod              # dataclass は自分のモジュールを sys.modules から引く
    sys.path.insert(0, str(folder))
    try:
        spec.loader.exec_module(mod)
    finally:
        sys.path.remove(str(folder))
    return mod


def axis(v):
    return struct.pack("<f", v)


def no_catalog(_topic, _direction):
    return {}


class FakeClock:
    def __init__(self, now=1000.0):
        self.now = now

    def __call__(self):
        return self.now
