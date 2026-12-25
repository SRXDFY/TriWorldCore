# -*- coding: utf-8 -*-
"""
rebuild_legacy_data.py —— P2 存量数据归档 + 从空目录重建（需显式 --yes 才执行）

背景：旧库存量记录缺少来源字段，按保守回退绝大多数进不了事实卡；叠加校验收紧后
事实卡对旧库近乎恒空。推荐做法是：整体归档为带时间戳的历史副本，再从空目录重建，
然后重跑 feed_script.py 让每条记录自带来源标签。

归档范围（只复制，不删除）：
  memory_world/  physics_world/  event_world/  emotion_state.json
归档到：backup/pre_rebuild_<时间戳>/

重建为空的文件（保留 schema 字段）：
  memory_world/memory_graph.jsonl            → 空文件
  memory_world/long_term_staging.json        → {"items": [], "current_chars": 0}
  memory_world/short_term.json               → 空窗口
  memory_world/clock.json                    → {"tick": 0}
  memory_world/persona_self_notes.jsonl      → 空文件
  physics_world/physics_state.json           → {"version": 2, "entities": {}}
  physics_world/physics_buffer.jsonl         → 空文件
  event_world/event_history.json             → {"version": 2, "events": {}}
  event_world/todo_tasks.json                → {"version": 2, "todos": {}}
  event_world/event_buffer.jsonl             → 空文件
  event_world/inspect_log.jsonl              → 空文件

用法：
  python rebuild_legacy_data.py            # 只预览，不改任何文件
  python rebuild_legacy_data.py --yes      # 真正执行（先备份，成功后才重建）
"""
import argparse
import json
import shutil
import sys
import time
from pathlib import Path

import config

BASE_DIR = Path(__file__).resolve().parent


def _atomic_write_json(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    tmp.replace(path)


def _atomic_write_text(path, text=""):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(text)
    tmp.replace(path)


def backup():
    stamp = time.strftime("%Y%m%d_%H%M%S")
    backup_dir = BASE_DIR / "backup" / f"pre_rebuild_{stamp}"
    backup_dir.mkdir(parents=True, exist_ok=False)
    targets = [
        config.MEMORY_DIR, config.PHYSICS_DIR, config.EVENT_DIR,
        BASE_DIR / "emotion_state.json",
    ]
    for src in targets:
        if not src.exists():
            continue
        dst = backup_dir / src.name
        if src.is_dir():
            shutil.copytree(src, dst)
        else:
            shutil.copy2(src, dst)
    return backup_dir


def rebuild():
    empty_window = {"logs": [], "next_seq": 1, "summary": "", "summary_chars": 0, "pending_retry": []}
    _atomic_write_text(config.MEMORY_DIR / "memory_graph.jsonl", "")
    _atomic_write_json(config.MEMORY_DIR / "long_term_staging.json", {"items": [], "current_chars": 0})
    _atomic_write_json(config.MEMORY_DIR / "short_term.json", empty_window)
    _atomic_write_json(config.MEMORY_DIR / "clock.json", {"tick": 0})
    _atomic_write_text(config.MEMORY_DIR / "persona_self_notes.jsonl", "")

    _atomic_write_json(config.PHYSICS_DIR / "physics_state.json",
                       {"version": int(getattr(config, "PHYSICS_STATE_SCHEMA_VERSION", 2)), "entities": {}})
    _atomic_write_text(config.PHYSICS_DIR / "physics_buffer.jsonl", "")

    ev_ver = int(getattr(config, "EVENT_SCHEMA_VERSION", 2))
    _atomic_write_json(config.EVENT_DIR / "event_history.json", {"version": ev_ver, "events": {}})
    _atomic_write_json(config.EVENT_DIR / "todo_tasks.json", {"version": ev_ver, "todos": {}})
    _atomic_write_text(config.EVENT_DIR / "event_buffer.jsonl", "")
    _atomic_write_text(config.EVENT_DIR / "inspect_log.jsonl", "")


def main():
    ap = argparse.ArgumentParser(description="P2：存量三世界数据归档并从空目录重建")
    ap.add_argument("--yes", action="store_true", help="确认执行归档 + 重建（不加只预览）")
    args = ap.parse_args()

    print("=" * 60)
    print("[重建] 将归档以下目录/文件到 backup/pre_rebuild_<时间戳>/：")
    for p in (config.MEMORY_DIR, config.PHYSICS_DIR, config.EVENT_DIR, BASE_DIR / "emotion_state.json"):
        print(f"  - {p}")
    print("[重建] 归档成功后，将把三世界主表、缓冲、短期窗口、自述文件、tick 归零重建。")
    print("[重建] 旧文件只复制归档，不删除。")
    if not args.yes:
        print("\n[预览模式] 未做任何改动。确认后执行：python rebuild_legacy_data.py --yes")
        return 0

    backup_dir = backup()
    print(f"[重建] 归档完成：{backup_dir}")
    rebuild()
    print("[重建] 三世界已从空目录重建。下一步：启动服务后运行 python feed_script.py 重灌数据。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
