# workbuddy-path-migrator

> 面向 Windows 用户的 **WorkBuddy 工作区同盘无损迁移与旧路径联接兼容工具**：纯 Python 3 标准库、零第三方依赖、默认 `--dry-run` 只读预检、支持 4 层健康体检与一键全量回滚。

[![Python 3.10+](https://img.shields.io/badge/Python-3.10%2B-3776AB?logo=python&logoColor=white)](https://www.python.org/)
[![Zero Dependencies](https://img.shields.io/badge/Dependencies-Standard%20Library%20Only-2EA44F)](#)
[![License: MIT](https://img.shields.io/badge/License-MIT-green.svg)](LICENSE)

## 解决什么问题？

在 Windows 上长期使用 AI 工作台后，中文深层路径、空格或历史目录命名常导致 CLI 工具、Python `.venv`、Git 与自动化任务报错。如果直接手动重命名或移动文件夹，会导致 WorkBuddy 侧边栏、历史会话、`workbuddy.db` 与各类 JSON 配置全部断链。

`workbuddy-path-migrator` 通过一份声明式 `path_map.json` 完成全链路无损迁移：

1. **同盘 O(1) 原子移动**：先移动目录再改写配置；任意目录被句柄占用失败时立即全量自动回退磁盘，零局部污染。
2. **旧路径 NTFS Directory Junction 兜底**：可选在原位置创建目录联接，让尚未更新路径的外部脚本平滑过渡；拆除时严格校验 `FILE_ATTRIBUTE_REPARSE_POINT`，拒绝误删真实目录。
3. **最长前缀优先单遍路径改写**：盘符大小写不敏感匹配，同时保留原盘符大小写、斜杠风格（`\` / `/` / `file:///`）以及 `.workbuddy/projects/` 编码目录名。
4. **事务级 SQLite + 原子 JSON 更新**：对 `workbuddy.db`（7 张表、含 JSON 列递归改写 + 唯一键去重）执行事务更新并跑 `PRAGMA integrity_check`；所有 JSON 配置经 `.tmp -> os.replace` 原子落盘，并自动保留原中文侧边栏显示名。
5. **一致性备份与一键回滚**：迁移前通过 `sqlite3.backup` 导出数据库快照、备份全部活跃 JSON 并生成 `rollback_manifest.json`，随时可执行 `--rollback` 还原。

## 快速开始

```bash
git clone https://github.com/xingyutan42/workbuddy-path-migrator.git
cd workbuddy-path-migrator

# 1. 复制示例映射配置并按实际目录编辑
copy examples\path_map.example.json path_map.json

# 2. 纯只读预检演练（零写入，验证覆盖率、DB 事务模拟与命名碰撞）
python src/migrate_workbuddy.py --map path_map.json --dry-run

# 3. 退出 WorkBuddy 桌面端后，在源目录外部终端执行正式迁移
python src/migrate_workbuddy.py --map path_map.json --apply

# 4. 迁移后独立复查 4 层健康体检
python src/migrate_workbuddy.py --map path_map.json --verify
```

### 过渡期维护与回滚

```bash
# 观察无异常后，安全拆除旧路径 NTFS Directory Junction（不触碰新目录真实数据）
python src/migrate_workbuddy.py --map path_map.json --remove-junctions

# 如需完整回滚（须先退出 WorkBuddy）
python src/migrate_workbuddy.py --rollback "D:\path\to\workbuddy-migration-backup-YYYYMMDD-HHMMSS"
```

## 命令行参数

| 参数 | 默认值 | 说明 |
| :--- | :--- | :--- |
| `--map PATH` | `path_map.json` | 迁移映射配置文件路径 |
| `--wb-home PATH` | `~/.workbuddy` | WorkBuddy 数据目录路径 |
| `--backup-parent PATH` | `new_root` 上级目录 | 一致性备份目录父路径 |
| `--dry-run` | *(默认模式)* | 只读预检演练（零写入） |
| `--apply` | — | 执行正式迁移 + 自动运行 4 层体检 |
| `--verify` | — | 对已迁移环境运行 4 层健康体检 |
| `--rollback BACKUP_DIR` | — | 按备份清单全量回滚 |
| `--remove-junctions` | — | 安全拆除旧路径目录联接并清理已空父目录 |

## `path_map.json` 支持的顶层动作

- `migrate_children`：将某顶层目录（如 `01_Projects`）下的全部子项目按 `level2` 映射表逐一重命名迁入新路径（未覆盖子目录会在 `--dry-run` 被硬拦截）。
- `move_dir`：将整个顶层目录原地原子移动到新相对路径（如 `99_Scratch` → `tmp`）。
- `merge_children`：取消旧顶层目录，将其下指定子目录合并迁入目标父目录。
- `skip`：保持原位不动，不迁移、不改引用、不建联接。

完整示例见 [examples/path_map.example.json](examples/path_map.example.json)。

## 运行隔离测试

测试套件会在临时目录中自动构造模拟 WorkBuddy 工作区、SQLite 数据库与活跃 JSON，完整验证 `--dry-run`、`--apply`、`--verify`、`--remove-junctions`、`--rollback` 以及非联接目录防误删拦截，**不会触碰宿主机任何真实目录**：

```bash
python -m unittest discover -s tests -p "test_*.py" -v
```

## License

[MIT](LICENSE) © 2026 xingyutan42
