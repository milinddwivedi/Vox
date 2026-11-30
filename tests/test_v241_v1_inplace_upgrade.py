"""Tests verifying seamless v1.x -> v2.4.1 direct in-place upgrades and Windows uninstaller cleanup."""

from __future__ import annotations

import importlib.util
from pathlib import Path
import sqlite3
import sys
import tarfile
from unittest.mock import patch

from voxlocal.core.data_migration import migrate_legacy_install_data

ROOT_DIR = Path(__file__).resolve().parent.parent


def _load_installer_mod():
    spec = importlib.util.spec_from_file_location(
        "vox_setup_installer_v241_test",
        ROOT_DIR / "packaging" / "vox_setup_installer.py",
    )
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_v1_install_with_exe_and_src_migrates_safely_while_repo_workspace_refused(tmp_path: Path) -> None:
    # 1. Simulate real v1.x install directory containing VoxLocal.exe + uncompiled src/voxlocal + data/
    v1_dir = tmp_path / "ProgramsVOX_v1"
    (v1_dir / "src" / "voxlocal").mkdir(parents=True)
    (v1_dir / "src" / "voxlocal" / "__init__.py").write_text('__version__ = "1.0.13"\n', encoding="utf-8")
    (v1_dir / "VoxLocal.exe").write_bytes(b"MZ_FAKE_V1_EXE")
    legacy_data = v1_dir / "data"
    legacy_data.mkdir(parents=True)
    db_file = legacy_data / "voxlocal.db"
    conn = sqlite3.connect(str(db_file))
    conn.execute("CREATE TABLE meetings (id INTEGER PRIMARY KEY, title TEXT)")
    conn.execute("INSERT INTO meetings (title) VALUES ('Team Sync v1')")
    conn.commit()
    conn.close()

    target_root = tmp_path / "UserVOX"
    res = migrate_legacy_install_data(v1_dir, target_root)
    assert res["migrated"] is True, res
    assert not legacy_data.exists()
    migrated_db = target_root / "data" / "voxlocal.db"
    assert migrated_db.is_file()
    chk = sqlite3.connect(str(migrated_db))
    rows = chk.execute("SELECT title FROM meetings").fetchall()
    chk.close()
    assert rows == [("Team Sync v1",)]

    # 2. Dev workspace (no VoxLocal.exe, or main.py present) must STILL be refused
    dev_dir = tmp_path / "DevRepo"
    (dev_dir / "src" / "voxlocal").mkdir(parents=True)
    (dev_dir / "main.py").write_text("# dev\n", encoding="utf-8")
    (dev_dir / "data").mkdir(parents=True)
    (dev_dir / "data" / "voxlocal.db").write_bytes(b"DEV_DB")
    res_dev = migrate_legacy_install_data(dev_dir, tmp_path / "OtherUserVOX")
    assert res_dev["migrated"] is False
    assert res_dev["reason"] == "refused_source_workspace"
    assert (dev_dir / "data" / "voxlocal.db").read_bytes() == b"DEV_DB"


def test_v1_internal_stale_files_cleared_and_restorable_on_rollback(tmp_path: Path) -> None:
    installer_mod = _load_installer_mod()

    install_dir = tmp_path / "ProgramsVOX"
    (install_dir / "src" / "voxlocal").mkdir(parents=True)
    (install_dir / "src" / "voxlocal" / "__init__.py").write_text('__version__ = "1.0.13"\n', encoding="utf-8")
    (install_dir / "_internal").mkdir(parents=True)
    (install_dir / "_internal" / "stale_v1_only.pyd").write_bytes(b"STALE_V1")
    (install_dir / "_internal" / "shared.dll").write_bytes(b"OLD_DLL")
    (install_dir / "VoxLocal.exe").write_bytes(b"OLD_EXE")

    # Build a synthetic v2.4.1 payload archive
    payload_stage = tmp_path / "stage"
    (payload_stage / "_internal").mkdir(parents=True)
    (payload_stage / "_internal" / "shared.dll").write_bytes(b"NEW_DLL_241")
    (payload_stage / "_internal" / "new_v241.pyd").write_bytes(b"NEW_PYD_241")
    (payload_stage / "VoxLocal.exe").write_bytes(b"NEW_EXE_241")

    fake_base = tmp_path / "meipass"
    (fake_base / "bundled_payload").mkdir(parents=True)
    tar_path = fake_base / "bundled_payload" / "app_payload.tar.xz"
    with tarfile.open(tar_path, mode="w:xz") as tf:
        for p in sorted(payload_stage.rglob("*")):
            if p.is_file():
                tf.add(p, arcname=str(p.relative_to(payload_stage)).replace("\\", "/"))

    backup_dir = install_dir / ".update_backup"
    with patch.object(sys, "_MEIPASS", str(fake_base), create=True):
        info = installer_mod.install_bundled_components(install_dir, backup_dir=backup_dir)

    assert info["installed_any"] is True
    assert not (install_dir / "src").exists()
    assert not (install_dir / "_internal" / "stale_v1_only.pyd").exists()
    assert (install_dir / "_internal" / "new_v241.pyd").read_bytes() == b"NEW_PYD_241"
    assert (install_dir / "_internal" / "shared.dll").read_bytes() == b"NEW_DLL_241"
    assert (install_dir / "VoxLocal.exe").read_bytes() == b"NEW_EXE_241"

    # Verify rollback cleanly restores exact pre-upgrade _internal and removes new v2.4.1 file
    ok_rb = installer_mod._restore_from_backup(install_dir, backup_dir, info["created_rel"])
    assert ok_rb is True
    assert not (install_dir / "_internal" / "new_v241.pyd").exists()
    assert (install_dir / "_internal" / "stale_v1_only.pyd").read_bytes() == b"STALE_V1"
    assert (install_dir / "_internal" / "shared.dll").read_bytes() == b"OLD_DLL"
    assert (install_dir / "VoxLocal.exe").read_bytes() == b"OLD_EXE"


def test_setup_spec_bundles_data_migration_module() -> None:
    spec_text = (ROOT_DIR / "VoxLocal-Setup.spec").read_text(encoding="utf-8")
    assert "src/voxlocal/core/data_migration.py" in spec_text
    assert "'voxlocal.core.data_migration'" in spec_text
