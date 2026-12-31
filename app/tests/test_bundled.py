import shutil

from core.applog import AppLog
from core.bundled import OLD_RECORD, RECORD, deploy_bundled, redeploy, tree_hash


def _plugin(root, pid, version, body="v1"):
    d = root / pid
    d.mkdir(parents=True, exist_ok=True)
    (d / "plugin.toml").write_text(f'[plugin]\nid = "{pid}"\nname = "x"\nversion = "{version}"\n', encoding="utf-8")
    (d / "main.py").write_text(body, encoding="utf-8")
    return d


def test_deploy_updates_unmodified_and_keeps_modified(tmp_path):
    bundled, plugins = tmp_path / "bundled", tmp_path / "plugins"
    log = AppLog(None)
    _plugin(bundled, "a", "1.0.0")
    _plugin(bundled, "b", "1.0.0")
    assert deploy_bundled(log, bundled, plugins) == 2
    assert deploy_bundled(log, bundled, plugins) == 0            # 同梱版が変わっていなければ何もしない

    _plugin(bundled, "a", "1.0.0", body="v2")
    assert deploy_bundled(log, bundled, plugins, by_content=False) == 0      # 版が同じなら、中身が違っても置き換えない
    assert deploy_bundled(log, bundled, plugins, by_content=True) == 1       # 開発環境では、版を上げなくても試せる
    _plugin(bundled, "a", "1.0.1", body="v2")
    _plugin(bundled, "b", "1.0.1", body="v2")
    (plugins / "b" / "main.py").write_text("edited by user", encoding="utf-8")
    assert deploy_bundled(log, bundled, plugins, by_content=False) == 1
    assert (plugins / "a" / "main.py").read_text(encoding="utf-8") == "v2"
    assert (plugins / "b" / "main.py").read_text(encoding="utf-8") == "edited by user"
    assert any("'b' was not updated" in e["text"] for e in log.ring)

    redeploy("b", bundled, plugins)                              # 「標準プラグインを再配置」は置き換える
    assert (plugins / "b" / "main.py").read_text(encoding="utf-8") == "v2"


def test_deleted_standard_plugins_stay_deleted(tmp_path):
    bundled, plugins = tmp_path / "bundled", tmp_path / "plugins"
    log = AppLog(None)
    _plugin(bundled, "a", "1.0.0")
    _plugin(bundled, "b", "1.0.0")
    _plugin(plugins, "b", "1.0.0")                               # 記録を始める前から入っているもの
    assert deploy_bundled(log, bundled, plugins) == 1
    for pid in ("a", "b"):
        shutil.rmtree(plugins / pid)
    _plugin(bundled, "a", "1.1.0")
    _plugin(bundled, "c", "1.0.0")                               # 新しく標準になったものは配置する
    assert deploy_bundled(log, bundled, plugins) == 1
    assert not (plugins / "a").exists() and not (plugins / "b").exists() and (plugins / "c").exists()
    redeploy("a", bundled, plugins)                              # 「標準プラグインを再配置」では戻る
    assert (plugins / "a").exists()


def test_retired_plugins_are_removed_unless_modified(tmp_path):
    bundled, plugins = tmp_path / "bundled", tmp_path / "plugins"
    log = AppLog(None)
    _plugin(bundled, "mixer", "2.0.0")
    _plugin(bundled, "analog_mixer", "1.0.0")
    _plugin(bundled, "digital_mixer", "1.0.0")
    deploy_bundled(log, bundled, plugins)
    shutil.rmtree(bundled / "analog_mixer")
    shutil.rmtree(bundled / "digital_mixer")
    (plugins / "digital_mixer" / "main.py").write_text("edited by user", encoding="utf-8")
    deploy_bundled(log, bundled, plugins)
    assert not (plugins / "analog_mixer").exists()
    assert (plugins / "digital_mixer").exists()                        # 手を加えたものは残す
    assert (plugins / "mixer").exists()


def test_deploy_without_marker_uses_version(tmp_path):
    bundled, plugins = tmp_path / "bundled", tmp_path / "plugins"
    log = AppLog(None)
    _plugin(plugins, "old", "0.1.0", body="old")                        # 記録を始める前に配置されたもの
    _plugin(plugins, "same", "1.0.0", body="mine")
    _plugin(bundled, "old", "1.0.0", body="new")
    _plugin(bundled, "same", "1.0.0", body="new")
    assert deploy_bundled(log, bundled, plugins) == 1
    assert (plugins / "old" / "main.py").read_text(encoding="utf-8") == "new"
    assert (plugins / "old" / RECORD).exists()
    assert (plugins / "same" / "main.py").read_text(encoding="utf-8") == "mine"


def test_runtime_data_and_build_leftovers_are_not_deployed(tmp_path):
    """開発中のフォルダに残る実行時のデータ・ビルドの中間物は、コピーにもハッシュにも含めない。"""
    bundled, plugins = tmp_path / "bundled", tmp_path / "plugins"
    log = AppLog(None)
    src = _plugin(bundled, "a", "1.0.0")
    (src / "native").mkdir()
    (src / "native" / "x.dll").write_text("dll", encoding="utf-8")
    assert deploy_bundled(log, bundled, plugins) == 1
    for rel in ("_data/crash.log", "native/build/x.obj"):
        (src / rel).parent.mkdir(parents=True)
        (src / rel).write_text("leftover", encoding="utf-8")
    assert deploy_bundled(log, bundled, plugins) == 0            # 増えても「中身が変わった」と数えない
    redeploy("a", bundled, plugins)
    assert (plugins / "a" / "native" / "x.dll").exists()
    assert not (plugins / "a" / "_data").exists()
    assert not (plugins / "a" / "native" / "build").exists()


def test_deploy_accepts_marker_that_counted_everything(tmp_path):
    """配らないものまで数えていた頃の記録でも、手を加えていなければ更新する。"""
    bundled, plugins = tmp_path / "bundled", tmp_path / "plugins"
    log = AppLog(None)
    _plugin(bundled, "a", "1.0.0", body="v2")
    dst = _plugin(plugins, "a", "1.0.0", body="v1")
    (dst / "_data").mkdir()
    (dst / "_data" / "crash.log").write_text("old", encoding="utf-8")
    (dst / OLD_RECORD).write_text(tree_hash(dst, everything=True), encoding="ascii")
    assert deploy_bundled(log, bundled, plugins) == 1
    assert (dst / "main.py").read_text(encoding="utf-8") == "v2"
    assert not (dst / "_data").exists()
