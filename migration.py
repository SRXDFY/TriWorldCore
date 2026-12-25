# -*- coding: utf-8 -*-
"""
migration.py —— 旧目录数据 → 三世界规范目录迁移脚本（可重复执行，不覆盖已有新数据）

迁移内容：
1. 先把旧目录/旧文件完整备份到 backup/pre_migration_<时间戳>/
2. 记忆树/short_term.json        → memory_world/short_term.json（schema 不变，直接复制）
3. 记忆树/long_term_staging.json → 旧"摘要 staging"归档为 memory_world/legacy_staging_summaries.json；
                                    新 staging 初始化为 {"items": [], "current_chars": 0}
                                    （旧摘要禁止再用于记忆抽取，避免摘要/扩写稿污染长期记忆）
4. 物理世界/physics_state.json   → physics_world/physics_state.json（旧 {"physics":...} 转 v2 entities）
5. 事件世界/event_history.json、todo_tasks.json → event_world/ 下 v2 结构
6. 旧 memory_tree.json 只备份，不迁移（旧单线三元组图谱模型已淘汰）

运行：python migration.py
"""
import json
import shutil
import time
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent

OLD_MEMORY_DIR = BASE_DIR / "记忆树"
OLD_PHYSICS_DIR = BASE_DIR / "物理世界"
OLD_EVENT_DIR = BASE_DIR / "事件世界"

NEW_MEMORY_DIR = BASE_DIR / "memory_world"
NEW_PHYSICS_DIR = BASE_DIR / "physics_world"
NEW_EVENT_DIR = BASE_DIR / "event_world"


def _read_json(path, default=None):
    try:
        if path.exists():
            with open(path, "r", encoding="utf-8") as f:
                return json.load(f)
    except Exception as e:
        print(f"[迁移] 读取失败 {path}: {e}")
    return default


def _write_json(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    tmp.replace(path)


def _backup():
    stamp = time.strftime("%Y%m%d_%H%M%S")
    backup_dir = BASE_DIR / "backup" / f"pre_migration_{stamp}"
    backup_dir.mkdir(parents=True, exist_ok=True)
    targets = [
        OLD_MEMORY_DIR, OLD_PHYSICS_DIR, OLD_EVENT_DIR,
        BASE_DIR / "data", BASE_DIR / "emotion_state.json",
        BASE_DIR / "world_framework.py",
    ]
    for src in targets:
        if not src.exists():
            continue
        dst = backup_dir / src.name
        if src.is_dir():
            shutil.copytree(src, dst, dirs_exist_ok=True)
        else:
            shutil.copy2(src, dst)
    print(f"[迁移] 旧数据已备份到：{backup_dir}")
    return backup_dir


def migrate_short_term():
    src = OLD_MEMORY_DIR / "short_term.json"
    dst = NEW_MEMORY_DIR / "short_term.json"
    if dst.exists():
        print(f"[迁移] 跳过 short_term：目标已存在 {dst}")
        return
    data = _read_json(src)
    if data is None:
        # 无旧数据则初始化空窗口，保持字段完整
        data = {"logs": [], "next_seq": 1, "summary": "", "summary_chars": 0, "pending_retry": []}
        print("[迁移] 未找到旧 short_term.json，已初始化空窗口")
    else:
        # 补齐旧文件可能缺失的字段
        data.setdefault("logs", [])
        data.setdefault("next_seq", (max([l.get("seq", 0) for l in data["logs"] if isinstance(l, dict)] or [0]) + 1))
        data.setdefault("summary", "")
        data.setdefault("summary_chars", len(data.get("summary", "")))
        data.setdefault("pending_retry", [])
        print(f"[迁移] short_term：{len(data['logs'])} 条原文日志，摘要 {data['summary_chars']} 字")
    _write_json(dst, data)


def migrate_staging():
    src = OLD_MEMORY_DIR / "long_term_staging.json"
    dst = NEW_MEMORY_DIR / "long_term_staging.json"
    legacy_dst = NEW_MEMORY_DIR / "legacy_staging_summaries.json"
    old = _read_json(src)
    if old and old.get("summaries") and not legacy_dst.exists():
        _write_json(legacy_dst, {
            "note": "旧版 staging 摘要，仅归档展示，不再作为新记忆抽取输入（禁止摘要/扩写稿污染）",
            "ts": time.time(),
            "summaries": old.get("summaries", []),
        })
        print(f"[迁移] 旧 staging 摘要已归档：{len(old.get('summaries', []))} 条")
    if dst.exists():
        print(f"[迁移] 跳过 staging：目标已存在 {dst}")
        return
    _write_json(dst, {"items": [], "current_chars": 0})
    print("[迁移] 新 staging 已初始化（原文逻辑线物品队列，攒够字数再落图）")


def migrate_physics():
    src = OLD_PHYSICS_DIR / "physics_state.json"
    dst = NEW_PHYSICS_DIR / "physics_state.json"
    if dst.exists():
        print(f"[迁移] 跳过物理世界：目标已存在 {dst}")
        return
    old = _read_json(src)
    entities = {}
    if isinstance(old, dict):
        legacy = old.get("physics") if isinstance(old.get("physics"), dict) else {}
        for name, rec in legacy.items():
            if not isinstance(rec, dict):
                continue
            entities[name] = {
                "name": name,
                "entity_type": "object",
                "object_type": rec.get("type", "动产"),
                "state": rec.get("status", ""),
                "ts": float(rec.get("ts", time.time())),
                "person": "",
                "place": "",
                "source_ptr": "legacy:physics_state.json",
            }
    _write_json(dst, {"version": 2, "entities": entities})
    print(f"[迁移] 物理世界：{len(entities)} 个实体" + ("（旧数据转换）" if old else "（初始化空状态）"))


def migrate_events():
    ev_src = OLD_EVENT_DIR / "event_history.json"
    td_src = OLD_EVENT_DIR / "todo_tasks.json"
    ev_dst = NEW_EVENT_DIR / "event_history.json"
    td_dst = NEW_EVENT_DIR / "todo_tasks.json"

    if not ev_dst.exists():
        old_ev = _read_json(ev_src)
        events = {}
        if isinstance(old_ev, dict):
            # 兼容旧格式 {event_id: {...}} 与可能的新格式 {"events": {...}}
            src_map = old_ev.get("events") if isinstance(old_ev.get("events"), dict) else old_ev
            for eid, ev in src_map.items():
                if not isinstance(ev, dict):
                    continue
                now = time.time()
                kind = ev.get("kind") or ("long" if ev.get("status") in ("ongoing", "suspend") else "short")
                events[eid] = {
                    "event_id": eid,
                    "summary": ev.get("summary", ""),
                    "kind": kind,
                    "status": ev.get("status", "ongoing"),
                    "start_ts": ev.get("start_ts", now),
                    "last_active_ts": ev.get("last_active_ts", ev.get("start_ts", now)),
                    "end_ts": ev.get("end_ts"),
                    "weight": ev.get("weight", 1.0),
                    "manual_modify": bool(ev.get("manual_modify", False)),
                    "whitelist": bool(ev.get("whitelist", False)),
                    "emotion": ev.get("emotion", {"tag": "", "intensity": "轻微", "polarity": "neutral"}),
                    "source_ptr": ev.get("source_ptr", "legacy:event_history.json"),
                }
        _write_json(ev_dst, {"version": 2, "events": events})
        print(f"[迁移] 事件历史：{len(events)} 条" + ("（旧数据转换）" if old_ev else "（初始化空）"))

    if not td_dst.exists():
        old_td = _read_json(td_src)
        todos = {}
        if isinstance(old_td, dict):
            src_map = old_td.get("todos") if isinstance(old_td.get("todos"), dict) else old_td
            for tid, td in src_map.items():
                if not isinstance(td, dict):
                    continue
                now = time.time()
                todos[tid] = {
                    "todo_id": tid,
                    "event_id": td.get("event_id", ""),
                    "status": td.get("status", "ongoing"),
                    "kind": td.get("kind", "long"),
                    "created_ts": td.get("created_ts", now),
                    "last_active_ts": td.get("last_active_ts", td.get("created_ts", now)),
                    "manual_modify": bool(td.get("manual_modify", False)),
                    "whitelist": bool(td.get("whitelist", False)),
                    "query_count": int(td.get("query_count", 0)),
                }
        _write_json(td_dst, {"version": 2, "todos": todos})
        print(f"[迁移] 待办：{len(todos)} 条" + ("（旧数据转换）" if old_td else "（初始化空）"))

def migrate_memory_graph():
    """旧长期图谱 memory_graph.jsonl → memory_world/memory_graph.jsonl。
    memory_manager._replay_graph 会自动把旧 指向/伴随/引发 迁移成新多逻辑线。
    """
    src = OLD_MEMORY_DIR / "memory_graph.jsonl"
    dst = NEW_MEMORY_DIR / "memory_graph.jsonl"
    if dst.exists():
        print(f"[迁移] 跳过 memory_graph：目标已存在 {dst}")
        return
    NEW_MEMORY_DIR.mkdir(parents=True, exist_ok=True)
    if src.exists():
        shutil.copy2(src, dst)
        print("[迁移] 已复制旧长期图谱 memory_graph.jsonl（启动时自动迁移旧边格式）")
    else:
        dst.touch()
        print("[迁移] 未找到旧 memory_graph.jsonl，已创建空文件")


def run():
    print("=" * 60)
    print("[迁移] 开始迁移：三世界规范目录 memory_world / physics_world / event_world")
    for d in (NEW_MEMORY_DIR, NEW_PHYSICS_DIR, NEW_EVENT_DIR):
        d.mkdir(parents=True, exist_ok=True)
    _backup()
    migrate_short_term()
    migrate_staging()
    migrate_memory_graph()
    migrate_physics()
    migrate_events()
    print("[迁移] 完成。旧目录未删除，作为历史保留。")
    print("=" * 60)


if __name__ == "__main__":
    run()
