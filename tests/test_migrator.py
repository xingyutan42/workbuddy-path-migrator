# -*- coding: utf-8 -*-
"""Isolated end-to-end tests for workbuddy-path-migrator."""
from __future__ import annotations

import json
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

import migrate_workbuddy as mw  # noqa: E402


def _create_mock_env(base: Path) -> tuple[Path, Path, Path, Path]:
    """Create a synthetic WorkBuddy workspace, SQLite DB, JSON configs, and path_map.json."""
    old_root = base / "legacy_wb"
    new_root = base / "clean_wb"
    wb_home = base / "dot_workbuddy"

    # 1. Source directories
    proj_a = old_root / "01_Projects" / "中文项目甲"
    proj_b = old_root / "01_Projects" / "中文项目甲扩展"
    scratch = old_root / "99_Scratch"
    auto_child = old_root / "02_Automations" / "auto-job-1"
    archive = old_root / "90_Archive"

    for d in (proj_a, proj_b, scratch, auto_child, archive):
        d.mkdir(parents=True, exist_ok=True)
        (d / "marker.txt").write_text(f"hello from {d.name}", encoding="utf-8")

    # 2. Mock .workbuddy SQLite DB
    wb_home.mkdir(parents=True, exist_ok=True)
    db_path = wb_home / "workbuddy.db"
    con = sqlite3.connect(str(db_path))
    con.executescript(
        """
        CREATE TABLE spaces (id TEXT PRIMARY KEY, primary_folder_path TEXT, create_folder_path TEXT);
        CREATE TABLE space_folders (path TEXT UNIQUE);
        CREATE TABLE workspaces (path TEXT UNIQUE);
        CREATE TABLE sessions (id TEXT PRIMARY KEY, cwd TEXT, addon_selection TEXT);
        CREATE TABLE automations (id TEXT PRIMARY KEY, cwds TEXT, prompt TEXT);
        CREATE TABLE automation_runs (thread_id TEXT PRIMARY KEY, source_cwd TEXT, runs_json TEXT);
        CREATE TABLE workspace_trust_decisions (workspace_key TEXT UNIQUE);
        """
    )
    pa_str = str(proj_a)
    pb_str = str(proj_b)
    sc_str = str(scratch)
    ac_str = str(auto_child)

    con.execute("INSERT INTO spaces VALUES ('s1', ?, ?)", (pa_str, pb_str))
    con.execute("INSERT INTO space_folders VALUES (?)", (str(old_root / "01_Projects"),))
    con.execute("INSERT INTO space_folders VALUES (?)", (str(old_root / "02_Automations"),))
    con.execute("INSERT INTO workspaces VALUES (?)", (pa_str,))
    con.execute("INSERT INTO workspaces VALUES (?)", (pb_str,))
    con.execute(
        "INSERT INTO sessions VALUES ('sess1', ?, ?)",
        (pa_str.replace("\\", "/"), json.dumps({"cwd": pb_str, "uri": f"file:///{pa_str.replace(chr(92), '/')}"})),
    )
    con.execute(
        "INSERT INTO automations VALUES ('auto1', ?, ?)",
        (json.dumps([ac_str]), f"Run task inside {ac_str}"),
    )
    con.execute(
        "INSERT INTO automation_runs VALUES ('t1', ?, ?)",
        (sc_str, json.dumps({"dir": sc_str})),
    )
    con.execute("INSERT INTO workspace_trust_decisions VALUES (?)", (pa_str,))
    con.commit()
    con.close()

    # 3. Mock .workbuddy active JSONs (including dynamic <uuid>/sidebar-list-snapshot.json)
    (wb_home / "app").mkdir(parents=True, exist_ok=True)
    (wb_home / "app" / "app-config.json").write_text(
        json.dumps({"defaultWorkspacePath": sc_str, "recent": [pa_str, pb_str]}, ensure_ascii=False),
        encoding="utf-8",
    )
    (wb_home / "workspace-display-names.json").write_text(
        json.dumps({"workspaces": {}}, ensure_ascii=False),
        encoding="utf-8",
    )
    (wb_home / "demo-user-0001").mkdir(parents=True, exist_ok=True)
    (wb_home / "demo-user-0001" / "sidebar-list-snapshot.json").write_text(
        json.dumps({"items": [{"path": pa_str}, {"path": pb_str}]}, ensure_ascii=False),
        encoding="utf-8",
    )

    # 4. Mock .workbuddy/projects/ encoded dirs
    drive, tail = mw.split_drive_tail(str(proj_a))
    proj_dir_a = f"{drive}-{tail.replace(chr(92), '-')}"
    (wb_home / "projects" / proj_dir_a).mkdir(parents=True, exist_ok=True)

    # 5. Write path_map.json
    cfg = {
        "version": 1,
        "root": {"old": str(old_root), "new": str(new_root)},
        "options": {
            "create_old_path_junctions": True,
            "preserve_chinese_display_names": True,
            "generate_path_map_md": "PATH_MAP.md",
            "default_workspace_new_rel": "tmp",
        },
        "top_level": [
            {"old_name": "01_Projects", "action": "migrate_children", "new_rel": "pro", "create_junction": True},
            {"old_name": "99_Scratch", "action": "move_dir", "new_rel": "tmp", "display_name": "临时区", "create_junction": True},
            {
                "old_name": "02_Automations",
                "action": "merge_children",
                "new_rel": "pro",
                "create_junction": True,
                "children": [{"old_name": "auto-job-1", "new_name": "auto-job-1", "display_name": "自动任务"}],
            },
            {"old_name": "90_Archive", "action": "skip", "create_junction": False},
        ],
        "level2": {
            "01_Projects": [
                {"old_name": "中文项目甲", "new_name": "proj-a", "display_name": "中文项目甲", "has_git": True},
                {"old_name": "中文项目甲扩展", "new_name": "proj-a-ext", "display_name": "中文项目甲扩展", "has_git": False},
            ]
        },
    }
    map_path = base / "path_map.json"
    map_path.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")
    return old_root, new_root, wb_home, map_path


class TestWorkBuddyPathMigrator(unittest.TestCase):
    def test_longest_prefix_and_style_preservation(self) -> None:
        rules = [
            (r"legacy\01_Projects\中文项目甲扩展", r"clean\pro\proj-a-ext", "ext"),
            (r"legacy\01_Projects\中文项目甲", r"clean\pro\proj-a", "base"),
        ]
        rw = mw.PathRewriter(rules, "D")
        # Longest prefix must match first
        self.assertEqual(
            rw.rewrite_str(r"D:\legacy\01_Projects\中文项目甲扩展\src"),
            r"D:\clean\pro\proj-a-ext\src",
        )
        # Preserve lowercase drive & forward slashes
        self.assertEqual(
            rw.rewrite_str("d:/legacy/01_Projects/中文项目甲/README.md"),
            "d:/clean/pro/proj-a/README.md",
        )

    def test_dry_run_apply_verify_and_remove_junctions(self) -> None:
        with tempfile.TemporaryDirectory(prefix="wb-mig-test-") as td:
            base = Path(td)
            old_root, new_root, wb_home, map_path = _create_mock_env(base)
            backup_parent = base / "backups"
            backup_parent.mkdir()

            common = [
                "--map", str(map_path),
                "--wb-home", str(wb_home),
                "--backup-parent", str(backup_parent),
                "--skip-process-check",
                "--no-chdir",
            ]

            # 1. Dry-run must pass and keep new_root uncreated
            self.assertEqual(mw.main(common + ["--dry-run"]), 0)
            self.assertFalse(new_root.exists())

            # 2. Apply must succeed and verify 4 layers
            self.assertEqual(mw.main(common + ["--apply"]), 0)
            self.assertTrue((new_root / "pro" / "proj-a" / "marker.txt").is_file())
            self.assertTrue((new_root / "pro" / "proj-a-ext" / "marker.txt").is_file())
            self.assertTrue((new_root / "tmp" / "marker.txt").is_file())
            self.assertTrue((new_root / "pro" / "auto-job-1" / "marker.txt").is_file())
            self.assertTrue((new_root / "PATH_MAP.md").is_file())
            # Skipped dir remains untouched in place
            self.assertTrue((old_root / "90_Archive" / "marker.txt").is_file())
            self.assertFalse(mw.is_reparse_point(old_root / "90_Archive"))
            # Junction works transparently
            old_link = old_root / "01_Projects" / "中文项目甲"
            self.assertTrue(mw.is_reparse_point(old_link))
            self.assertEqual((old_link / "marker.txt").read_text(encoding="utf-8"), "hello from 中文项目甲")

            # 3. Verify passes standalone
            self.assertEqual(mw.main(common + ["--verify"]), 0)

            # 4. Remove junctions safely without deleting real target data
            self.assertEqual(mw.main(common + ["--remove-junctions"]), 0)
            self.assertFalse(old_link.exists())
            self.assertTrue((new_root / "pro" / "proj-a" / "marker.txt").is_file())

    def test_apply_and_full_rollback(self) -> None:
        with tempfile.TemporaryDirectory(prefix="wb-mig-rb-") as td:
            base = Path(td)
            old_root, new_root, wb_home, map_path = _create_mock_env(base)
            backup_parent = base / "backups"
            backup_parent.mkdir()

            common = [
                "--map", str(map_path),
                "--wb-home", str(wb_home),
                "--backup-parent", str(backup_parent),
                "--skip-process-check",
                "--no-chdir",
            ]
            self.assertEqual(mw.main(common + ["--apply"]), 0)
            backups = list(backup_parent.glob("workbuddy-migration-backup-*"))
            self.assertEqual(len(backups), 1)

            # Rollback must restore directories, DB, JSON, and projects/
            rc = mw.main([
                "--rollback", str(backups[0]),
                "--skip-process-check",
                "--no-chdir",
            ])
            self.assertEqual(rc, 0)
            self.assertFalse(new_root.exists())
            orig_proj_a = old_root / "01_Projects" / "中文项目甲"
            self.assertTrue((orig_proj_a / "marker.txt").is_file())
            self.assertFalse(mw.is_reparse_point(orig_proj_a))

            # Verify DB was restored back to original path
            con = sqlite3.connect(str(wb_home / "workbuddy.db"))
            row = con.execute("SELECT primary_folder_path FROM spaces WHERE id='s1'").fetchone()
            con.close()
            self.assertEqual(row[0], str(orig_proj_a))

    def test_remove_junction_refuses_real_directory(self) -> None:
        with tempfile.TemporaryDirectory(prefix="wb-mig-safe-") as td:
            real_dir = Path(td) / "real_folder"
            real_dir.mkdir()
            with self.assertRaises(RuntimeError):
                mw.remove_junction_safe(real_dir)


if __name__ == "__main__":
    unittest.main()
