# -*- coding: utf-8 -*-
"""WorkBuddy 工作目录同盘无损迁移与旧路径联接兼容工具。

严格读取 path_map.json 执行迁移：
  python src/migrate_workbuddy.py --map path_map.json --dry-run         # 默认：纯只读预检演练（零写入）
  python src/migrate_workbuddy.py --map path_map.json --apply           # 执行完整迁移（须先退出 WorkBuddy）
  python src/migrate_workbuddy.py --map path_map.json --verify          # 迁移后 4 层健康体检
  python src/migrate_workbuddy.py --rollback <backup_dir>               # 一键全量回滚
  python src/migrate_workbuddy.py --map path_map.json --remove-junctions # 安全拆除旧路径联接

特性：
- 纯 Python 3 标准库，零第三方依赖
- 最长前缀优先单遍正则替换：盘符大小写不敏感匹配、输出保留原盘符大小写与斜杠风格
- JSON 文件与 SQLite JSON 列统一结构化递归改写，文件级 .tmp -> os.replace 原子写入
- 同盘原子移动排在 DB/JSON 改写之前，任一句柄占用失败即刻自动回退磁盘，零局部污染
- 旧路径 NTFS Directory Junction 兼容兜底，拆除前严格校验 Reparse Point 标志
"""

from __future__ import annotations

import argparse
import ctypes
import datetime as dt
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import time
import urllib.parse
from dataclasses import dataclass
from pathlib import Path
from typing import Any

BLOCKING_PROCS = ("workbuddy", "codebuddy", "tencent-docs-engine")
FILE_ATTRIBUTE_REPARSE_POINT = 0x0400

# workbuddy.db 中需更新的表与列：(table, pk_col, [(col, is_json), ...])
DB_TARGETS: list[tuple[str, str, list[tuple[str, bool]]]] = [
    ("spaces", "id", [("primary_folder_path", False), ("create_folder_path", False)]),
    ("space_folders", "rowid", [("path", False)]),
    ("workspaces", "rowid", [("path", False)]),
    ("sessions", "id", [("cwd", False), ("addon_selection", True)]),
    ("automations", "id", [("cwds", True), ("prompt", False)]),
    ("automation_runs", "thread_id", [("source_cwd", False), ("runs_json", True)]),
    ("workspace_trust_decisions", "rowid", [("workspace_key", False)]),
]


@dataclass(frozen=True)
class RuntimeContext:
    wb_home: Path
    backup_parent: Path | None = None
    skip_process_check: bool = False
    no_chdir: bool = False

    @property
    def wb_db(self) -> Path:
        return self.wb_home / "workbuddy.db"

    @property
    def wb_projects_dir(self) -> Path:
        return self.wb_home / "projects"

    def resolve_backup_parent(self, new_root: Path) -> Path:
        return self.backup_parent if self.backup_parent is not None else new_root.parent


class Logger:
    def __init__(self, log_paths: list[Path] | None = None) -> None:
        self.lines: list[str] = []
        self.log_paths = log_paths or []

    def log(self, msg: str) -> None:
        ts = dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        line = f"[{ts}] {msg}"
        self.lines.append(line)
        print(line)

    def flush(self) -> None:
        text = "\n".join(self.lines) + "\n"
        for p in self.log_paths:
            try:
                p.parent.mkdir(parents=True, exist_ok=True)
                atomic_write_text(p, text)
            except Exception as exc:
                print(f"[WARN] 无法写入日志 {p}: {exc}")


def atomic_write_text(path: Path, text: str) -> None:
    tmp = path.with_name(path.name + ".migrate.tmp")
    with open(tmp, "w", encoding="utf-8", newline="\n") as f:
        f.write(text)
    os.replace(tmp, path)


def atomic_write_json(path: Path, obj: Any, indent: int | None = 2) -> None:
    if indent is None:
        text = json.dumps(obj, ensure_ascii=False, separators=(",", ":"))
    else:
        text = json.dumps(obj, ensure_ascii=False, indent=indent) + "\n"
    atomic_write_text(path, text)


def is_reparse_point(path: Path) -> bool:
    if not os.path.lexists(path):
        return False
    if os.name != "nt":
        return os.path.islink(path)
    attrs = ctypes.windll.kernel32.GetFileAttributesW(str(path))
    if attrs == -1:
        return False
    return bool(attrs & FILE_ATTRIBUTE_REPARSE_POINT)


def get_running_blocking_processes(skip: bool = False) -> list[str]:
    if skip or os.name != "nt":
        return []
    ps = (
        "Get-Process -ErrorAction SilentlyContinue | "
        "Select-Object -ExpandProperty ProcessName -Unique"
    )
    res = subprocess.run(
        ["powershell", "-NoProfile", "-Command", ps],
        capture_output=True,
        text=True,
        errors="replace",
    )
    found: list[str] = []
    for line in res.stdout.splitlines():
        name = line.strip()
        if any(b in name.lower() for b in BLOCKING_PROCS):
            found.append(name)
    return sorted(set(found))


def split_drive_tail(win_path: str) -> tuple[str, str]:
    norm = os.path.normpath(win_path)
    drive, rest = os.path.splitdrive(norm)
    if not drive:
        raise ValueError(f"必须提供带盘符的绝对路径: {win_path}")
    return drive[0], rest.lstrip("\\/")


def load_path_map(map_path: Path) -> dict[str, Any]:
    with open(map_path, "r", encoding="utf-8") as f:
        data = json.load(f)
    if "root" not in data or "top_level" not in data or "level2" not in data:
        raise ValueError(f"path_map.json 缺少必要字段 (root / top_level / level2): {map_path}")
    return data


def build_plan(cfg: dict[str, Any]) -> dict[str, Any]:
    old_root = Path(cfg["root"]["old"])
    new_root = Path(cfg["root"]["new"])
    old_drive, old_root_tail = split_drive_tail(str(old_root))
    new_drive, new_root_tail = split_drive_tail(str(new_root))

    options = cfg.get("options", {})
    default_create_j = bool(options.get("create_old_path_junctions", True))

    moves: list[dict[str, Any]] = []
    junctions: list[dict[str, Any]] = []
    prefix_rules: list[tuple[str, str, str]] = []
    display_entries: list[dict[str, str]] = []
    skipped_dirs: list[Path] = []
    migrate_parents: list[tuple[str, str]] = []
    cleanup_empty_parents: list[Path] = []

    def join_tail(*parts: str) -> str:
        cleaned = [p.strip("\\/") for p in parts if p and p.strip("\\/")]
        return "\\".join(cleaned)

    for top in cfg["top_level"]:
        old_name = top["old_name"]
        action = top["action"]
        new_rel = top.get("new_rel")
        create_j = bool(top.get("create_junction", default_create_j))

        if action == "skip":
            skipped_dirs.append(old_root / old_name)
            continue

        if action == "migrate_children":
            migrate_parents.append((old_name, str(new_rel)))
            cleanup_empty_parents.append(old_root / old_name)
            children = cfg["level2"].get(old_name, [])
            for item in children:
                c_old = item["old_name"]
                c_new = item["new_name"]
                disp = item.get("display_name", c_old)
                src = old_root / old_name / c_old
                dst = new_root / new_rel / c_new
                moves.append(
                    {
                        "kind": "project",
                        "parent_old": old_name,
                        "old_name": c_old,
                        "new_name": c_new,
                        "display_name": disp,
                        "has_git": bool(item.get("has_git", False)),
                        "src": str(src),
                        "dst": str(dst),
                    }
                )
                if create_j:
                    junctions.append({"link": str(src), "target": str(dst)})
                prefix_rules.append(
                    (
                        join_tail(old_root_tail, old_name, c_old),
                        join_tail(new_root_tail, new_rel, c_new),
                        f"project:{c_old}->{c_new}",
                    )
                )
                display_entries.append({"path_bs": str(dst), "display_name": disp})

            prefix_rules.append(
                (
                    join_tail(old_root_tail, old_name),
                    join_tail(new_root_tail, new_rel),
                    f"top_fallback:{old_name}->{new_rel}",
                )
            )

        elif action == "move_dir":
            src = old_root / old_name
            dst = new_root / new_rel
            moves.append(
                {
                    "kind": "top_dir",
                    "parent_old": "",
                    "old_name": old_name,
                    "new_name": new_rel,
                    "display_name": top.get("display_name", old_name),
                    "has_git": False,
                    "src": str(src),
                    "dst": str(dst),
                }
            )
            if create_j:
                junctions.append({"link": str(src), "target": str(dst)})
            prefix_rules.append(
                (
                    join_tail(old_root_tail, old_name),
                    join_tail(new_root_tail, new_rel),
                    f"top_move:{old_name}->{new_rel}",
                )
            )
            display_entries.append(
                {"path_bs": str(dst), "display_name": top.get("display_name", old_name)}
            )

        elif action == "merge_children":
            cleanup_empty_parents.append(old_root / old_name)
            for child in top.get("children", []):
                c_old = child["old_name"]
                c_new = child["new_name"]
                disp = child.get("display_name", c_old)
                src = old_root / old_name / c_old
                dst = new_root / new_rel / c_new
                moves.append(
                    {
                        "kind": "merged_child",
                        "parent_old": old_name,
                        "old_name": f"{old_name}\\{c_old}",
                        "new_name": c_new,
                        "display_name": disp,
                        "has_git": False,
                        "src": str(src),
                        "dst": str(dst),
                    }
                )
                if create_j:
                    junctions.append({"link": str(src), "target": str(dst)})
                prefix_rules.append(
                    (
                        join_tail(old_root_tail, old_name, c_old),
                        join_tail(new_root_tail, new_rel, c_new),
                        f"merge_child:{old_name}\\{c_old}->{new_rel}\\{c_new}",
                    )
                )
                # 兼容早期直接挂在旧根目录下的同名子目录引用
                prefix_rules.append(
                    (
                        join_tail(old_root_tail, c_old),
                        join_tail(new_root_tail, new_rel, c_new),
                        f"legacy_root:{c_old}->{new_rel}\\{c_new}",
                    )
                )
            prefix_rules.append(
                (
                    join_tail(old_root_tail, old_name),
                    join_tail(new_root_tail, new_rel),
                    f"merge_parent:{old_name}->{new_rel}",
                )
            )
        else:
            raise ValueError(f"不支持的 top_level action: {action!r} ({old_name})")

    # 最长前缀优先排序，避免短前缀抢先匹配
    prefix_rules.sort(key=lambda r: len(r[0]), reverse=True)

    default_ws_rel = options.get("default_workspace_new_rel")
    default_ws_path = str(new_root / default_ws_rel) if default_ws_rel else ""

    raw_md = options.get("generate_path_map_md", "PATH_MAP.md")
    if raw_md:
        md_p = Path(raw_md)
        path_map_md: Path | None = md_p if md_p.is_absolute() else (new_root / md_p)
    else:
        path_map_md = None

    return {
        "old_root": old_root,
        "new_root": new_root,
        "old_drive": old_drive,
        "new_drive": new_drive,
        "moves": moves,
        "junctions": junctions,
        "prefix_rules": prefix_rules,
        "display_entries": display_entries,
        "skipped_dirs": skipped_dirs,
        "migrate_parents": migrate_parents,
        "cleanup_empty_parents": cleanup_empty_parents,
        "default_ws_path": default_ws_path,
        "path_map_md": path_map_md,
    }


class PathRewriter:
    """单遍最长前缀正则替换器，盘符大小写不敏感匹配并保留原盘符大小写与斜杠风格。"""

    def __init__(self, prefix_rules: list[tuple[str, str, str]], old_drive: str) -> None:
        self.old_drive = old_drive.lower()
        self.bs_map: dict[str, str] = {}
        self.fs_map: dict[str, str] = {}
        self.uri_map: dict[str, str] = {}
        self.proj_map: dict[str, str] = {}

        bs_alts: list[str] = []
        fs_alts: list[str] = []
        uri_alts: list[str] = []
        proj_alts: list[str] = []

        for old_bs, new_bs, _ in prefix_rules:
            old_fs = old_bs.replace("\\", "/")
            new_fs = new_bs.replace("\\", "/")
            old_uri = "/".join(urllib.parse.quote(seg, safe="._-~") for seg in old_fs.split("/"))
            new_uri = "/".join(urllib.parse.quote(seg, safe="._-~") for seg in new_fs.split("/"))
            old_proj = old_bs.replace("\\", "-")
            new_proj = new_bs.replace("\\", "-")

            if old_bs.lower() not in self.bs_map:
                self.bs_map[old_bs.lower()] = new_bs
                bs_alts.append(re.escape(old_bs))
            if old_fs.lower() not in self.fs_map:
                self.fs_map[old_fs.lower()] = new_fs
                fs_alts.append(re.escape(old_fs))
            if old_uri.lower() not in self.uri_map:
                self.uri_map[old_uri.lower()] = new_uri
                uri_alts.append(re.escape(old_uri))
            if old_proj.lower() not in self.proj_map:
                self.proj_map[old_proj.lower()] = new_proj
                proj_alts.append(re.escape(old_proj))

        drv = re.escape(self.old_drive)
        boundary = r"(?=$|[\\/\"',\s\}\]\)\r\n])"
        self.re_bs = re.compile(
            rf"(?i)(?<![A-Za-z0-9_])([{drv}{drv.upper()}]):\\({'|'.join(bs_alts)}){boundary}"
        )
        self.re_fs = re.compile(
            rf"(?i)(?<![A-Za-z0-9_])([{drv}{drv.upper()}]):/({'|'.join(fs_alts)}){boundary}"
        )
        self.re_uri = re.compile(
            rf"(?i)(file:///([{drv}{drv.upper()}]):/)({'|'.join(uri_alts)}){boundary}"
        )
        self.re_proj = re.compile(
            rf"(?i)^([{drv}{drv.upper()}])-({'|'.join(proj_alts)})(?=$|-)"
        )

    def rewrite_str(self, s: str) -> str:
        if not s:
            return s
        out = self.re_bs.sub(lambda m: f"{m.group(1)}:\\{self.bs_map[m.group(2).lower()]}", s)
        out = self.re_fs.sub(lambda m: f"{m.group(1)}:/{self.fs_map[m.group(2).lower()]}", out)
        out = self.re_uri.sub(lambda m: f"{m.group(1)}{self.uri_map[m.group(3).lower()]}", out)
        return out

    def rewrite_json_obj(self, obj: Any) -> tuple[Any, int]:
        """递归改写 JSON 对象的 dict key 与 string value，返回 (新对象, 改动计数)。"""
        if isinstance(obj, str):
            new_s = self.rewrite_str(obj)
            return new_s, (1 if new_s != obj else 0)
        if isinstance(obj, list):
            changed = 0
            new_list = []
            for item in obj:
                ni, c = self.rewrite_json_obj(item)
                changed += c
                new_list.append(ni)
            return new_list, changed
        if isinstance(obj, dict):
            changed = 0
            new_dict = {}
            for k, v in obj.items():
                nk = self.rewrite_str(k) if isinstance(k, str) else k
                if nk != k:
                    changed += 1
                nv, c = self.rewrite_json_obj(v)
                changed += c
                new_dict[nk] = nv
            return new_dict, changed
        return obj, 0

    def rewrite_project_dir_name(self, name: str) -> str:
        return self.re_proj.sub(lambda m: f"{m.group(1)}-{self.proj_map[m.group(2).lower()]}", name)


def compute_project_dir_renames(
    ctx: RuntimeContext, rewriter: PathRewriter
) -> tuple[list[tuple[str, str]], list[str]]:
    """计算 .workbuddy/projects 下所有需重命名的目录，返回 (renames, collisions)。"""
    if not ctx.wb_projects_dir.is_dir():
        return [], []
    existing = sorted(os.listdir(ctx.wb_projects_dir))
    existing_lower = {e.lower(): e for e in existing}

    renames: list[tuple[str, str]] = []
    target_seen: dict[str, str] = {}
    collisions: list[str] = []

    for old_name in existing:
        new_name = rewriter.rewrite_project_dir_name(old_name)
        if new_name == old_name:
            continue
        key = new_name.lower()
        if key in target_seen:
            collisions.append(f"多源碰撞: {target_seen[key]} 与 {old_name} 均映射到 {new_name}")
        elif key in existing_lower and existing_lower[key] != old_name:
            collisions.append(f"目标已存在: {old_name} -> {new_name} (已存在 {existing_lower[key]})")
        else:
            target_seen[key] = old_name
            renames.append((old_name, new_name))
    return renames, collisions


def collect_active_json_files(ctx: RuntimeContext) -> list[Path]:
    """自动发现 .workbuddy 下活跃 JSON 配置文件（无需硬编码用户 UUID）。"""
    files: list[Path] = []
    fixed = [
        ctx.wb_home / "app" / "app-config.json",
        ctx.wb_home / "workspace-display-names.json",
    ]
    for p in fixed:
        if p.is_file():
            files.append(p)
    if ctx.wb_home.is_dir():
        for snap in sorted(ctx.wb_home.glob("*/sidebar-list-snapshot.json")):
            if snap.is_file():
                files.append(snap)
    dir_groups = [
        ctx.wb_home / "space-history" / "spaces",
        ctx.wb_home / "artifact-index",
        ctx.wb_home / "agent-cli-prompt-vars",
    ]
    for d in dir_groups:
        if d.is_dir():
            for fn in sorted(os.listdir(d)):
                if fn.endswith(".json"):
                    files.append(d / fn)
    return files


def simulate_or_apply_db(
    db_path: Path,
    rewriter: PathRewriter,
    apply: bool,
    logger: Logger,
) -> tuple[dict[str, int], list[str]]:
    """分析或事务改写 workbuddy.db。dry-run 时在内存副本上验证 0 约束冲突。"""
    stats: dict[str, int] = {}
    errors: list[str] = []

    if apply:
        con = sqlite3.connect(str(db_path), timeout=20)
    else:
        src_con = sqlite3.connect(f"file:{db_path.as_posix()}?mode=ro", uri=True)
        con = sqlite3.connect(":memory:")
        src_con.backup(con)
        src_con.close()

    cur = con.cursor()
    try:
        if apply:
            cur.execute("BEGIN IMMEDIATE")

        for table, pk_col, col_specs in DB_TARGETS:
            exists = cur.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)
            ).fetchone()
            if not exists:
                continue

            cols_sql = ", ".join([pk_col] + [c for c, _ in col_specs])
            rows = cur.execute(f'SELECT {cols_sql} FROM "{table}"').fetchall()
            changed_rows = 0

            for row in rows:
                pk_val = row[0]
                updates: dict[str, str] = {}
                for idx, (col, is_json) in enumerate(col_specs, start=1):
                    val = row[idx]
                    if not isinstance(val, str) or not val:
                        continue
                    if is_json:
                        try:
                            parsed = json.loads(val)
                            new_obj, cnt = rewriter.rewrite_json_obj(parsed)
                            if cnt > 0:
                                updates[col] = json.dumps(
                                    new_obj, ensure_ascii=False, separators=(",", ":")
                                )
                        except json.JSONDecodeError:
                            new_val = rewriter.rewrite_str(val)
                            if new_val != val:
                                updates[col] = new_val
                    else:
                        new_val = rewriter.rewrite_str(val)
                        if new_val != val:
                            updates[col] = new_val

                if not updates:
                    continue

                set_clause = ", ".join(f'"{c}" = ?' for c in updates)
                params = list(updates.values()) + [pk_val]
                try:
                    cur.execute(
                        f'UPDATE "{table}" SET {set_clause} WHERE {pk_col} = ?',
                        params,
                    )
                    changed_rows += 1
                except sqlite3.IntegrityError as exc:
                    if table in ("workspaces", "space_folders"):
                        cur.execute(f'DELETE FROM "{table}" WHERE {pk_col} = ?', (pk_val,))
                        changed_rows += 1
                        logger.log(
                            f"  [DEDUP] {table}({pk_col}={pk_val}) 映射后与已有唯一键重复，已合并去重 ({exc})"
                        )
                    else:
                        errors.append(f"{table}({pk_col}={pk_val}) 约束冲突: {exc}")

            stats[table] = changed_rows

        integrity = cur.execute("PRAGMA integrity_check").fetchone()[0]
        if integrity != "ok":
            errors.append(f"SQLite integrity_check 异常: {integrity}")

        if apply:
            if errors:
                con.rollback()
            else:
                con.commit()
    except Exception as exc:
        if apply:
            con.rollback()
        errors.append(f"SQLite 执行异常: {exc}")
    finally:
        con.close()

    return stats, errors


def update_workspace_display_names(
    data: dict[str, Any],
    rewriter: PathRewriter,
    plan: dict[str, Any],
    preserve_display_names: bool,
) -> tuple[dict[str, Any], int, int]:
    """更新已有条目并补齐已迁移项目的侧边栏显示名。"""
    new_data, rewrite_hits = rewriter.rewrite_json_obj(data)
    ws_map = new_data.setdefault("workspaces", {})
    added_cn = 0
    now_ms = int(time.time() * 1000)

    if preserve_display_names:
        for entry in plan["display_entries"]:
            path_bs = entry["path_bs"]
            disp = entry["display_name"]
            key = path_bs.replace("\\", "/")
            key = key[0].lower() + key[1:]
            if key not in ws_map:
                ws_map[key] = {
                    "id": key,
                    "path": path_bs,
                    "displayName": disp,
                    "updatedAt": now_ms,
                }
                added_cn += 1
    return new_data, rewrite_hits, added_cn


def build_path_map_markdown(
    cfg: dict[str, Any],
    plan: dict[str, Any],
    backup_dir: Path | None,
) -> str:
    now_str = dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    lines = [
        f"# WorkBuddy 目录重构对照表（`{plan['new_root']}`）",
        "",
        f"- 迁移时间：{now_str}",
        f"- 原根目录：`{plan['old_root']}`",
        f"- 新根目录：`{plan['new_root']}`",
    ]
    if plan["default_ws_path"]:
        lines.append(f"- 默认工作区（`defaultWorkspacePath`）：`{plan['default_ws_path']}`")
    lines.append(
        f"- 旧路径联接兜底：共 {len(plan['junctions'])} 个 NTFS Directory Junction"
    )
    if backup_dir:
        lines.append(f"- 迁移备份目录：`{backup_dir}`")

    lines += [
        "",
        "---",
        "",
        "## 一、顶层目录规则",
        "",
        "| 原顶层目录 | 处置方式 | 目标相对路径 | 旧路径联接 |",
        "| --- | --- | --- | :---: |",
    ]
    for top in cfg["top_level"]:
        old_n = top["old_name"]
        act = top["action"]
        new_rel = top.get("new_rel") or "—"
        j_flag = "✓" if (act != "skip" and top.get("create_junction", True)) else "—"
        lines.append(f"| `{old_n}` | `{act}` | `{new_rel}` | {j_flag} |")

    proj_moves = [m for m in plan["moves"] if m["kind"] == "project"]
    if proj_moves:
        lines += [
            "",
            "---",
            "",
            f"## 二、子项目迁移对照表（共 {len(proj_moves)} 项）",
            "",
            "| # | 原名称（侧边栏显示名） | 新目录名 | 新完整路径 | 原路径 | Git |",
            "| ---: | --- | --- | --- | --- | :---: |",
        ]
        for idx, m in enumerate(proj_moves, start=1):
            git_mark = "✓" if m["has_git"] else "—"
            lines.append(
                f"| {idx} | {m['display_name']} | `{m['new_name']}` | `{m['dst']}` | `{m['src']}` | {git_mark} |"
            )

    lines += [
        "",
        "---",
        "",
        "## 三、过渡期维护与回滚命令",
        "",
        "> [!CAUTION]",
        "> 未来拆除旧路径目录联接时，**严禁使用 `rm -rf` 或强删工具**，只能使用脚本自带的安全拆除模式（仅对验证过的 NTFS Reparse Point 调用 `rmdir`）：",
        "",
        "```powershell",
        "# 1. 观察过渡期无异常后，安全拆除所有旧路径联接",
        'python src/migrate_workbuddy.py --map path_map.json --remove-junctions',
        "",
        "# 2. 若需回滚本次迁移（先退出 WorkBuddy 桌面端）",
        f'python src/migrate_workbuddy.py --rollback "{backup_dir or "<BACKUP_DIR>"}"',
        "```",
        "",
    ]
    return "\n".join(lines)


def create_junction(link_path: Path, target_path: Path) -> None:
    link_path.parent.mkdir(parents=True, exist_ok=True)
    if os.name == "nt":
        res = subprocess.run(
            ["cmd", "/c", "mklink", "/J", str(link_path), str(target_path)],
            capture_output=True,
            text=True,
            errors="replace",
        )
        if res.returncode != 0:
            raise RuntimeError(
                f"mklink /J 失败 ({link_path} -> {target_path}): {res.stdout.strip()} {res.stderr.strip()}"
            )
    else:
        os.symlink(target_path, link_path, target_is_directory=True)


def remove_junction_safe(link_path: Path) -> bool:
    """仅当目标是 NTFS 重解析点（或符号链接）时安全拆除，绝不触碰真实目录内容。"""
    if not os.path.lexists(link_path):
        return False
    if not is_reparse_point(link_path):
        raise RuntimeError(f"安全拦截：{link_path} 不是目录联接（Reparse Point），拒绝删除！")
    if os.name == "nt":
        res = subprocess.run(
            ["cmd", "/c", "rmdir", str(link_path)],
            capture_output=True,
            text=True,
            errors="replace",
        )
        if res.returncode != 0:
            raise RuntimeError(f"rmdir 拆联接失败 ({link_path}): {res.stdout.strip()} {res.stderr.strip()}")
    else:
        os.unlink(link_path)
    return True


def run_dry_run(
    ctx: RuntimeContext,
    cfg: dict[str, Any],
    plan: dict[str, Any],
    rewriter: PathRewriter,
    logger: Logger,
) -> int:
    logger.log("========== DRY-RUN 只读演练开始（零文件修改）==========")
    blockers: list[str] = []

    procs = get_running_blocking_processes(skip=ctx.skip_process_check)
    if procs:
        blockers.append(f"检测到运行中进程: {procs}（--apply 前必须退出）")
        logger.log(f"[BLOCK] 运行中进程: {procs}")
    else:
        logger.log("[OK] 进程检测通过：无阻塞进程运行")

    if plan["old_drive"].lower() != plan["new_drive"].lower():
        blockers.append(f"跨盘移动不支持原子改名: {plan['old_drive']}: -> {plan['new_drive']}:")
    else:
        logger.log(f"[OK] 同盘检测通过: {plan['old_drive']}: -> {plan['new_drive']}:（O(1) 原子移动）")

    if plan["new_root"].exists():
        blockers.append(f"目标根目录已存在: {plan['new_root']}")
    else:
        logger.log(f"[OK] 目标根目录空闲: {plan['new_root']}")

    missing_srcs = [m["src"] for m in plan["moves"] if not Path(m["src"]).is_dir()]
    reparse_srcs = [m["src"] for m in plan["moves"] if is_reparse_point(Path(m["src"]))]
    dst_dups = len({m["dst"].lower() for m in plan["moves"]}) != len(plan["moves"])
    if missing_srcs:
        blockers.append(f"源目录缺失 ({len(missing_srcs)}): {missing_srcs[:5]}")
    if reparse_srcs:
        blockers.append(f"源目录已是联接（可能已迁移过）({len(reparse_srcs)}): {reparse_srcs[:5]}")
    if dst_dups:
        blockers.append("目标路径存在大小写不敏感重名冲突！")

    for parent_old, _ in plan["migrate_parents"]:
        p_dir = plan["old_root"] / parent_old
        if p_dir.is_dir():
            actual = {d for d in os.listdir(p_dir) if (p_dir / d).is_dir()}
            mapped = {item["old_name"] for item in cfg["level2"].get(parent_old, [])}
            unmapped = sorted(actual - mapped)
            if unmapped:
                blockers.append(f"{parent_old} 下存在未映射目录: {unmapped}")
            else:
                logger.log(f"[OK] {parent_old} 全部 {len(actual)} 个子目录 100% 覆盖，无遗漏、无重名")

    logger.log(f"[PLAN] 磁盘原子移动: {len(plan['moves'])} 项")
    logger.log(f"[PLAN] 旧路径联接: {len(plan['junctions'])} 个 NTFS Directory Junction")
    for sdir in plan["skipped_dirs"]:
        logger.log(f"[PLAN] 跳过保留原位目录: {sdir}")

    if ctx.wb_db.is_file():
        db_stats, db_errs = simulate_or_apply_db(ctx.wb_db, rewriter, apply=False, logger=logger)
        logger.log(f"[PLAN] workbuddy.db 预计改写行数: {db_stats}")
        if db_errs:
            blockers.extend(db_errs)
            for e in db_errs:
                logger.log(f"[BLOCK] DB: {e}")
        else:
            logger.log("[OK] workbuddy.db 内存事务模拟 + integrity_check 通过，0 约束错误")
    else:
        blockers.append(f"找不到数据库: {ctx.wb_db}")

    preserve_disp = bool(cfg.get("options", {}).get("preserve_chinese_display_names", True))
    json_files = collect_active_json_files(ctx)
    json_hit_files = 0
    json_hit_count = 0
    ws_cn_add = 0
    for jf in json_files:
        try:
            obj = json.loads(jf.read_text(encoding="utf-8"))
        except Exception as exc:
            blockers.append(f"JSON 解析失败 {jf}: {exc}")
            continue
        if jf.name == "workspace-display-names.json":
            _, hits, added = update_workspace_display_names(obj, rewriter, plan, preserve_disp)
            ws_cn_add = added
            if hits or added:
                json_hit_files += 1
                json_hit_count += hits
        else:
            _, hits = rewriter.rewrite_json_obj(obj)
            if hits:
                json_hit_files += 1
                json_hit_count += hits
    logger.log(
        f"[PLAN] .workbuddy 活跃 JSON: 扫描 {len(json_files)} 份，将更新 {json_hit_files} 份"
        f"（路径字段替换 {json_hit_count} 处；补齐侧边栏显示名 {ws_cn_add} 条）"
    )

    proj_renames, proj_collisions = compute_project_dir_renames(ctx, rewriter)
    if proj_collisions:
        blockers.extend(proj_collisions)
        for c in proj_collisions:
            logger.log(f"[BLOCK] projects/ 碰撞: {c}")
    else:
        logger.log(f"[OK] .workbuddy/projects/ 预计重命名 {len(proj_renames)} 个目录，0 碰撞")

    cwd_now = os.getcwd()
    if str(plan["old_root"]).lower() in cwd_now.lower():
        logger.log(
            f"[WARN] 当前终端工作目录在源目录内 ({cwd_now})；正式 --apply 时请在源目录外部终端执行！"
        )

    if blockers:
        logger.log(f"========== DRY-RUN 发现 {len(blockers)} 项阻塞，禁止执行 --apply ==========")
        for b in blockers:
            logger.log(f"  - {b}")
        return 1

    logger.log("========== DRY-RUN 全部门禁通过（0 阻塞 / 0 碰撞），可执行 --apply ==========")
    return 0


def run_apply(
    ctx: RuntimeContext,
    cfg: dict[str, Any],
    plan: dict[str, Any],
    rewriter: PathRewriter,
    map_path: Path,
    logger: Logger,
) -> int:
    ts = dt.datetime.now().strftime("%Y%m%d-%H%M%S")
    backup_parent = ctx.resolve_backup_parent(plan["new_root"])
    backup_dir = backup_parent / f"workbuddy-migration-backup-{ts}"
    logger.log_paths.append(backup_dir / "migration.log")
    logger.log(f"========== APPLY 正式迁移开始（备份目录: {backup_dir}）==========")

    procs = get_running_blocking_processes(skip=ctx.skip_process_check)
    if procs:
        logger.log(f"[ABORT] 检测到运行中进程 {procs}，请先完全退出后再运行 --apply！")
        return 1
    if plan["new_root"].exists():
        logger.log(f"[ABORT] 目标目录已存在: {plan['new_root']}")
        return 1
    for m in plan["moves"]:
        src = Path(m["src"])
        if not src.is_dir() or is_reparse_point(src):
            logger.log(f"[ABORT] 源目录异常（缺失或已是联接）: {src}")
            return 1

    proj_renames, proj_collisions = compute_project_dir_renames(ctx, rewriter)
    if proj_collisions:
        logger.log(f"[ABORT] .workbuddy/projects/ 存在碰撞: {proj_collisions}")
        return 1

    if not ctx.no_chdir:
        os.chdir(f"{plan['old_drive']}:\\")
    logger.log(f"[Phase 0] 硬门禁通过（CWD={os.getcwd()}）")

    # Phase 1: 一致性备份
    backup_dir.mkdir(parents=True, exist_ok=False)
    shutil.copy2(map_path, backup_dir / "path_map.json")

    db_bak = backup_dir / "workbuddy.db"
    src_con = sqlite3.connect(str(ctx.wb_db), timeout=20)
    dst_con = sqlite3.connect(str(db_bak))
    src_con.backup(dst_con)
    dst_con.close()
    src_con.close()
    logger.log(f"[Phase 1] 已通过 sqlite3.backup 导出一致性数据库备份 -> {db_bak}")

    json_files = collect_active_json_files(ctx)
    json_bak_root = backup_dir / "dot_workbuddy"
    for jf in json_files:
        rel = jf.relative_to(ctx.wb_home)
        dst = json_bak_root / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(jf, dst)
    logger.log(f"[Phase 1] 已备份 {len(json_files)} 份活跃 JSON 配置至 {json_bak_root}")

    manifest = {
        "timestamp": ts,
        "wb_home": str(ctx.wb_home),
        "old_root": str(plan["old_root"]),
        "new_root": str(plan["new_root"]),
        "path_map_md": str(plan["path_map_md"]) if plan["path_map_md"] else "",
        "moves": plan["moves"],
        "junctions": plan["junctions"],
        "project_dir_renames": [{"old": o, "new": n} for o, n in proj_renames],
        "backed_up_json_rel_paths": [str(jf.relative_to(ctx.wb_home)) for jf in json_files],
    }
    atomic_write_json(backup_dir / "rollback_manifest.json", manifest, indent=2)
    logger.log("[Phase 1] 已写入 rollback_manifest.json")

    # Phase 2: 同盘原子移动（任一失败即全量回退磁盘，零局部污染）
    plan["new_root"].mkdir(parents=True, exist_ok=True)
    completed_moves: list[tuple[Path, Path]] = []
    created_parents: list[Path] = []
    try:
        for m in plan["moves"]:
            src = Path(m["src"])
            dst = Path(m["dst"])
            if not dst.parent.exists():
                dst.parent.mkdir(parents=True, exist_ok=True)
                created_parents.append(dst.parent)
            os.rename(src, dst)
            completed_moves.append((src, dst))
        logger.log(f"[Phase 2] 全部 {len(completed_moves)} 项同盘原子移动完成")
    except Exception as exc:
        logger.log(f"[ERROR] Phase 2 移动失败（通常为句柄占用）: {exc}")
        logger.log(f"[ROLLBACK] 正在自动退回已移动的 {len(completed_moves)} 项...")
        for src, dst in reversed(completed_moves):
            try:
                os.rename(dst, src)
            except Exception as rexc:
                logger.log(f"[CRITICAL] 自动退回失败 {dst} -> {src}: {rexc}")
        for pdir in reversed(created_parents):
            try:
                if pdir.is_dir() and not os.listdir(pdir):
                    pdir.rmdir()
            except Exception:
                pass
        try:
            if plan["new_root"].is_dir() and not os.listdir(plan["new_root"]):
                plan["new_root"].rmdir()
        except Exception:
            pass
        logger.log("[ABORT] 已中止迁移，数据库与 JSON 均未改动。")
        return 1

    # Phase 3: 创建旧路径 NTFS Directory Junction
    for j in plan["junctions"]:
        create_junction(Path(j["link"]), Path(j["target"]))
    logger.log(f"[Phase 3] 已创建 {len(plan['junctions'])} 个旧路径目录联接")

    # Phase 4: 事务改写 workbuddy.db
    db_stats, db_errs = simulate_or_apply_db(ctx.wb_db, rewriter, apply=True, logger=logger)
    if db_errs:
        logger.log(f"[ERROR] Phase 4 数据库更新失败: {db_errs}")
        logger.log(f'[HINT] 请执行 --rollback "{backup_dir}" 恢复')
        return 1
    logger.log(f"[Phase 4] workbuddy.db 更新完成并通过 integrity_check: {db_stats}")

    # Phase 5: 原子改写 .workbuddy 活跃 JSON
    preserve_disp = bool(cfg.get("options", {}).get("preserve_chinese_display_names", True))
    updated_json = 0
    for jf in json_files:
        obj = json.loads(jf.read_text(encoding="utf-8"))
        if jf.name == "workspace-display-names.json":
            new_obj, hits, added = update_workspace_display_names(obj, rewriter, plan, preserve_disp)
            if hits or added:
                atomic_write_json(jf, new_obj, indent=2)
                updated_json += 1
                logger.log(
                    f"[Phase 5] workspace-display-names.json: 改写 {hits} 处，补齐显示名 {added} 条"
                )
        elif jf.name == "app-config.json":
            new_obj, hits = rewriter.rewrite_json_obj(obj)
            if plan["default_ws_path"]:
                new_obj["defaultWorkspacePath"] = plan["default_ws_path"]
            atomic_write_json(jf, new_obj, indent=2)
            updated_json += 1
            logger.log(f"[Phase 5] app-config.json 已更新")
        else:
            new_obj, hits = rewriter.rewrite_json_obj(obj)
            if hits:
                atomic_write_json(jf, new_obj, indent=2 if jf.stat().st_size < 4096 else None)
                updated_json += 1
    logger.log(f"[Phase 5] 已原子更新 {updated_json}/{len(json_files)} 份活跃 JSON 配置")

    # Phase 6: 重命名 .workbuddy/projects/ 编码目录
    for old_p, new_p in proj_renames:
        os.rename(ctx.wb_projects_dir / old_p, ctx.wb_projects_dir / new_p)
    logger.log(f"[Phase 6] 已重命名 {len(proj_renames)} 个 .workbuddy/projects/ 目录")

    # Phase 7: 生成 PATH_MAP.md
    if plan["path_map_md"] is not None:
        md_text = build_path_map_markdown(cfg, plan, backup_dir)
        plan["path_map_md"].parent.mkdir(parents=True, exist_ok=True)
        atomic_write_text(plan["path_map_md"], md_text)
        logger.log(f"[Phase 7] 已生成对照文档 -> {plan['path_map_md']}")

    rc = run_verify(ctx, cfg, plan, rewriter, logger)
    if rc == 0:
        logger.log("========== APPLY 迁移 + 自动化体检全部通过 ==========")
    else:
        logger.log(f'========== APPLY 完成但体检有告警，如需回滚请运行 --rollback "{backup_dir}" ==========')
    return rc


def run_verify(
    ctx: RuntimeContext,
    cfg: dict[str, Any],
    plan: dict[str, Any],
    rewriter: PathRewriter,
    logger: Logger,
) -> int:
    logger.log("========== VERIFY 迁移后 4 层健康体检开始 ==========")
    issues: list[str] = []

    ok_moves = 0
    for m in plan["moves"]:
        dst = Path(m["dst"])
        if dst.is_dir():
            ok_moves += 1
        else:
            issues.append(f"新目录缺失: {dst}")
    ok_junc = 0
    for j in plan["junctions"]:
        lp = Path(j["link"])
        if is_reparse_point(lp) and lp.is_dir():
            ok_junc += 1
        else:
            issues.append(f"联接异常: {lp}")
    for sdir in plan["skipped_dirs"]:
        if sdir.is_dir() and not is_reparse_point(sdir):
            logger.log(f"[OK] 跳过目录保持原位未动: {sdir}")
    if plan["path_map_md"] is not None:
        if plan["path_map_md"].is_file():
            logger.log(f"[OK] 对照文档存在: {plan['path_map_md']}")
        else:
            issues.append(f"缺少对照文档: {plan['path_map_md']}")
    logger.log(f"[CHECK] 磁盘新目录: {ok_moves}/{len(plan['moves'])}；旧路径联接: {ok_junc}/{len(plan['junctions'])}")

    con = sqlite3.connect(f"file:{ctx.wb_db.as_posix()}?mode=ro", uri=True)
    cur = con.cursor()
    integrity = cur.execute("PRAGMA integrity_check").fetchone()[0]
    if integrity != "ok":
        issues.append(f"SQLite integrity_check={integrity}")
    stale_db = 0
    for table, pk_col, col_specs in DB_TARGETS:
        exists = cur.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)
        ).fetchone()
        if not exists:
            continue
        for col, _ in col_specs:
            for (val,) in cur.execute(f'SELECT "{col}" FROM "{table}" WHERE "{col}" IS NOT NULL'):
                if isinstance(val, str) and rewriter.rewrite_str(val) != val:
                    stale_db += 1
    if stale_db:
        issues.append(f"workbuddy.db 仍残留 {stale_db} 处可改写旧路径")
    else:
        logger.log("[OK] workbuddy.db integrity_check=ok，已迁移路径残留数 = 0")
    con.close()

    json_files = collect_active_json_files(ctx)
    stale_json = 0
    for jf in json_files:
        try:
            obj = json.loads(jf.read_text(encoding="utf-8"))
        except Exception as exc:
            issues.append(f"JSON 损坏 {jf}: {exc}")
            continue
        _, hits = rewriter.rewrite_json_obj(obj)
        stale_json += hits
        if jf.name == "app-config.json" and plan["default_ws_path"]:
            if obj.get("defaultWorkspacePath") != plan["default_ws_path"]:
                issues.append(f"app-config.json defaultWorkspacePath={obj.get('defaultWorkspacePath')}")
    if stale_json:
        issues.append(f"活跃 JSON 仍残留 {stale_json} 处旧路径")
    else:
        logger.log(f"[OK] 全部 {len(json_files)} 份活跃 JSON 解析正常，旧路径残留数 = 0")

    rem, _ = compute_project_dir_renames(ctx, rewriter)
    if rem:
        issues.append(f".workbuddy/projects/ 仍有 {len(rem)} 个旧前缀目录未改名")
    else:
        logger.log("[OK] .workbuddy/projects/ 旧前缀残留数 = 0")

    if issues:
        logger.log(f"========== VERIFY 发现 {len(issues)} 项异常 ==========")
        for it in issues:
            logger.log(f"  - {it}")
        return 1
    logger.log("========== VERIFY 4 层校验全部通过 ==========")
    return 0


def run_rollback(
    backup_dir: Path,
    logger: Logger,
    wb_home_override: Path | None = None,
    skip_process_check: bool = False,
    no_chdir: bool = False,
) -> int:
    logger.log(f"========== ROLLBACK 开始（依据: {backup_dir}）==========")
    manifest_path = backup_dir / "rollback_manifest.json"
    if not manifest_path.is_file():
        logger.log(f"[ABORT] 找不到回滚清单: {manifest_path}")
        return 1

    procs = get_running_blocking_processes(skip=skip_process_check)
    if procs:
        logger.log(f"[ABORT] 检测到运行中进程 {procs}，请先关闭后再回滚！")
        return 1

    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    wb_home = wb_home_override or Path(manifest.get("wb_home") or (Path.home() / ".workbuddy"))
    wb_db = wb_home / "workbuddy.db"
    wb_projects_dir = wb_home / "projects"

    new_root = Path(manifest["new_root"])
    old_drive, _ = split_drive_tail(manifest["old_root"])
    if not no_chdir:
        os.chdir(f"{old_drive}:\\")

    # 1. 拆除全部旧路径 Junction
    removed_j = 0
    for j in manifest["junctions"]:
        if remove_junction_safe(Path(j["link"])):
            removed_j += 1
    logger.log(f"[Rollback 1/5] 已安全拆除 {removed_j} 个旧路径联接")

    # 2. 移回全部目录
    restored_m = 0
    dst_parents: set[Path] = set()
    for m in reversed(manifest["moves"]):
        src = Path(m["src"])
        dst = Path(m["dst"])
        dst_parents.add(dst.parent)
        if dst.is_dir():
            src.parent.mkdir(parents=True, exist_ok=True)
            os.rename(dst, src)
            restored_m += 1

    pm_md_raw = manifest.get("path_map_md") or str(new_root / "PATH_MAP.md")
    if pm_md_raw and Path(pm_md_raw).is_file():
        Path(pm_md_raw).unlink()
    for pdir in sorted(dst_parents, key=lambda p: len(str(p)), reverse=True):
        if pdir.is_dir() and not os.listdir(pdir):
            pdir.rmdir()
    if new_root.is_dir() and not os.listdir(new_root):
        new_root.rmdir()
    logger.log(f"[Rollback 2/5] 已移回 {restored_m} 个目录")

    # 3. 还原 workbuddy.db（并清理 wal/shm）
    for ext in ("-wal", "-shm"):
        p = Path(str(wb_db) + ext)
        if p.exists():
            p.unlink()
    shutil.copy2(backup_dir / "workbuddy.db", wb_db)
    logger.log("[Rollback 3/5] 已还原 workbuddy.db")

    # 4. 还原活跃 JSON
    json_bak_root = backup_dir / "dot_workbuddy"
    restored_j = 0
    for rel in manifest["backed_up_json_rel_paths"]:
        src = json_bak_root / rel
        dst = wb_home / rel
        if src.is_file():
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, dst)
            restored_j += 1
    logger.log(f"[Rollback 4/5] 已还原 {restored_j} 份 JSON 配置")

    # 5. 逆向重命名 .workbuddy/projects/
    restored_p = 0
    for item in reversed(manifest["project_dir_renames"]):
        cur_p = wb_projects_dir / item["new"]
        orig_p = wb_projects_dir / item["old"]
        if cur_p.is_dir() and not orig_p.exists():
            os.rename(cur_p, orig_p)
            restored_p += 1
    logger.log(f"[Rollback 5/5] 已恢复 {restored_p} 个 .workbuddy/projects/ 目录")
    logger.log("========== ROLLBACK 完成 ==========")
    return 0


def run_remove_junctions(plan: dict[str, Any], logger: Logger) -> int:
    logger.log("========== REMOVE-JUNCTIONS 安全拆除旧路径联接 ==========")
    removed = 0
    for j in plan["junctions"]:
        lp = Path(j["link"])
        if os.path.lexists(lp):
            remove_junction_safe(lp)
            removed += 1
            logger.log(f"  [REMOVED] {lp}")
    for empty_cand in plan["cleanup_empty_parents"]:
        if empty_cand.is_dir() and not is_reparse_point(empty_cand) and not os.listdir(empty_cand):
            empty_cand.rmdir()
            logger.log(f"  [RMDIR EMPTY] {empty_cand}")
    logger.log(f"========== 完成：共安全拆除 {removed} 个联接（目标目录 {plan['new_root']} 零改动）==========")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="WorkBuddy 工作目录同盘无损迁移工具")
    parser.add_argument(
        "--map",
        type=Path,
        default=Path("path_map.json"),
        help="path_map.json 映射配置文件路径（默认当前目录 path_map.json）",
    )
    parser.add_argument(
        "--wb-home",
        type=Path,
        default=Path.home() / ".workbuddy",
        help="WorkBuddy 数据目录路径（默认 ~/.workbuddy）",
    )
    parser.add_argument(
        "--backup-parent",
        type=Path,
        default=None,
        help="一致性备份目录的父路径（默认 new_root 的上级目录）",
    )
    parser.add_argument(
        "--skip-process-check",
        action="store_true",
        help="跳过阻塞进程检查（仅用于离线模拟或自动化测试）",
    )
    parser.add_argument(
        "--no-chdir",
        action="store_true",
        help="执行时不切换进程工作目录（仅用于自动化测试）",
    )
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--dry-run", action="store_true", help="只读预检演练（默认）")
    group.add_argument("--apply", action="store_true", help="执行正式迁移")
    group.add_argument("--verify", action="store_true", help="迁移后 4 层体检")
    group.add_argument("--rollback", type=Path, metavar="BACKUP_DIR", help="依据备份目录一键回滚")
    group.add_argument("--remove-junctions", action="store_true", help="安全拆除旧路径联接")
    args = parser.parse_args(argv)

    logger = Logger()

    if args.rollback:
        wb_override = args.wb_home if args.wb_home != (Path.home() / ".workbuddy") else None
        rc = run_rollback(
            args.rollback,
            logger,
            wb_home_override=wb_override,
            skip_process_check=args.skip_process_check,
            no_chdir=args.no_chdir,
        )
        logger.flush()
        return rc

    if not args.map.is_file():
        logger.log(f"[ERROR] 找不到映射文件: {args.map}")
        return 1

    cfg = load_path_map(args.map)
    plan = build_plan(cfg)
    rewriter = PathRewriter(plan["prefix_rules"], plan["old_drive"])
    ctx = RuntimeContext(
        wb_home=args.wb_home,
        backup_parent=args.backup_parent,
        skip_process_check=args.skip_process_check,
        no_chdir=args.no_chdir,
    )

    if args.apply:
        rc = run_apply(ctx, cfg, plan, rewriter, args.map, logger)
    elif args.verify:
        rc = run_verify(ctx, cfg, plan, rewriter, logger)
    elif args.remove_junctions:
        rc = run_remove_junctions(plan, logger)
    else:
        rc = run_dry_run(ctx, cfg, plan, rewriter, logger)

    logger.flush()
    return rc


if __name__ == "__main__":
    if hasattr(sys.stdout, "reconfigure"):
        try:
            sys.stdout.reconfigure(encoding="utf-8", errors="replace")
            sys.stderr.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass
    sys.exit(main())
