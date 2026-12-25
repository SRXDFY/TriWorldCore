# -*- coding: utf-8 -*-
"""
physics_world/physics_manager.py —— 物理世界（状态台账 + 世界实体感知）

规则（不可违反）：
1. 只记录人 / 地点 / 物体（动产、不动产）/ 状态 / 统一时间戳。
2. 不调用大模型、不删实体、不配置权重。
3. 动产：状态为“未知/无状态/空”或超过 PHYSICS_EXPIRE_TICKS 个 tick 未更新 → 生成“待询问事项”。
4. 不动产（PHYSICS_IMMOVABLE_OBJECTS）：状态默认不覆盖（已有有效状态时只补上下文）。
5. 写入先进入短期缓冲 PHYSICS_BUFFER_FILE，攒够条数/字符数再批量合并进
   PHYSICS_STATE_FILE（原子替换后清空缓冲），不每句直接扫盘写长期。
6. 模块级锁保证线程安全；读取兼容旧格式 {"physics": {...}} 并适配为 v2 entities。

数据格式（v2）：
{
  "version": 2,
  "entities": {
    "手机": {
      "name": "手机", "entity_type": "object", "object_type": "动产",
      "state": "在书桌上", "ts": 12,
      "person": "主人", "place": "宿舍", "source_ptr": "short_term:1,2"
    }
  }
}
"""
import json
import os
import re
import threading
from pathlib import Path

import config
import source_trust
import tick_clock

LOCK = threading.RLock()


def _to_tick(value, default=None):
    if value is None:
        return int(tick_clock.current_tick() if default is None else default)
    try:
        v = float(value)
    except Exception:
        return int(tick_clock.current_tick() if default is None else default)
    if v > 100_000_000:
        return int(tick_clock.current_tick() if default is None else default)
    return max(0, int(v))


def _format_tick(ts):
    t = _to_tick(ts, default=tick_clock.current_tick())
    per_day = int(getattr(config, "TICKS_PER_DAY", 4))
    slots = ("上午", "下午", "晚上", "深夜")
    return f"第{t // per_day + 1}天{slots[t % per_day]}"

# 模块级路径（测试/调用方会重定向这些变量，必须保留）
PHYSICS_FILE = config.PHYSICS_STATE_FILE
BUFFER_FILE = config.PHYSICS_BUFFER_FILE

# 兼容旧引用
EXPIRED_TICKS = float(getattr(config, "PHYSICS_EXPIRE_TICKS", 8))
EXPIRED_HOURS = EXPIRED_TICKS * float(getattr(config, "TICK_HOURS", 6))  # 兼容旧引用（仅展示用）
STATIC_OBJECTS = set(config.PHYSICS_IMMOVABLE_OBJECTS)
MOBILE_OBJECTS = set(config.PHYSICS_MOVABLE_OBJECTS)


# ================= 基础文件工具 =================
def _schema_version():
    return int(getattr(config, "PHYSICS_STATE_SCHEMA_VERSION", 2))


def _empty_state():
    return {"version": _schema_version(), "entities": {}}


def _read_json(path, default):
    try:
        path = Path(path)
        if path.exists():
            with open(path, "r", encoding="utf-8-sig") as f:
                return json.load(f)
    except Exception as e:
        print(f"[物理世界] 读取失败 {path}: {e}")
    return default


def _atomic_write_json(path, data):
    """写临时文件 + os.replace 原子替换，避免半截文件。"""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
            f.flush()
            try:
                os.fsync(f.fileno())
            except OSError:
                pass
        os.replace(tmp, path)
    finally:
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass


def _static_names():
    return set(getattr(config, "PHYSICS_IMMOVABLE_OBJECTS", ())) | STATIC_OBJECTS


def _mobile_names():
    return set(getattr(config, "PHYSICS_MOVABLE_OBJECTS", ())) | MOBILE_OBJECTS


def _guess_object_type(name, explicit=None):
    """判定物体类型：不动产登记表优先，其次显式声明，再其次动产表，默认动产。"""
    name = str(name or "").strip()
    if name in _static_names():
        return "不动产"
    if explicit in ("动产", "不动产"):
        return explicit
    if name in _mobile_names():
        return "动产"
    return "动产"


def _is_unknown_state(state):
    if state is None:
        return True
    s = str(state).strip()
    unknown = set(getattr(config, "PHYSICS_UNKNOWN_STATES", {"未知", "无状态", ""}))
    return s == "" or s in unknown


def _safe_int(value, default=0):
    try:
        return int(value)
    except Exception:
        return default


def _inquiry_allowed(rec, now):
    """待询问过滤：已关闭 / 超过最多次数 / 冷却中 → 不再输出提醒。"""
    if not isinstance(rec, dict):
        return False
    if not getattr(config, "ENABLE_REPEAT_GUARD", True):
        return True
    if bool(rec.get("inquiry_closed", False)):
        return False
    count = _safe_int(rec.get("inquiry_count"), 0)
    if count >= int(getattr(config, "INQUIRY_MAX_TIMES", 2)):
        return False
    last = _safe_int(rec.get("last_inquiry_tick"), 0)
    cooldown = int(getattr(config, "INQUIRY_COOLDOWN_TICKS", 2))
    if last > 0 and (int(now) - last) < cooldown:
        return False
    return True


def _is_terminal_state(text):
    s = str(text or "").strip()
    if not s:
        return False
    return any(k and k in s for k in getattr(config, "INQUIRY_TERMINAL_STATE_KEYWORDS", ()))


def _terminal_state_from_msg(user_msg):
    t = str(user_msg or "")
    rules = (
        (("喝完", "喝光", "喝掉"), "已喝完"),
        (("扔", "丢"), "已扔掉"),
        (("盖好", "盖上"), "已盖好"),
        (("收好", "收起来", "放好"), "已收好"),
        (("还了", "还回去", "归还"), "已归还"),
        (("修好", "搞定", "弄好", "处理"), "已处理完毕"),
    )
    for keys, state in rules:
        if any(k in t for k in keys):
            return state
    return "已处理完毕"


def _is_dismiss_msg(user_msg):
    t = str(user_msg or "")
    return any(k in t for k in ("知道了", "不用管", "不用问", "不用再问", "别问", "别再提", "别再问", "别管了", "没事了", "已经好了"))


def _text_clauses(text):
    return [c.strip() for c in re.split(r"[，,。；;！!？?\n]+", str(text or "")) if c.strip()]


def _update_buffer_closure(target_names, terminal_state, now):
    """物理缓冲里点名的未落盘记录也同步关闭；返回改写条数。"""
    path = Path(BUFFER_FILE)
    if not path.exists() or not target_names:
        return 0
    changed = 0
    out = []
    try:
        with open(path, "r", encoding="utf-8-sig") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    rec = json.loads(line)
                except Exception:
                    out.append(line)
                    continue
                if isinstance(rec, dict) and str(rec.get("object") or "").strip() in target_names \
                        and source_trust.is_trusted_record(rec):
                    rec["inquiry_closed"] = True
                    rec["pending_question"] = False
                    rec["state"] = terminal_state
                    rec["ts"] = now
                    rec.setdefault("inquiry_count", 0)
                    rec.setdefault("last_inquiry_tick", 0)
                    changed += 1
                    out.append(json.dumps(rec, ensure_ascii=False))
                else:
                    out.append(json.dumps(rec, ensure_ascii=False) if isinstance(rec, dict) else line)
        if changed:
            tmp = path.with_name(path.name + ".close.tmp")
            with open(tmp, "w", encoding="utf-8") as f:
                for line in out:
                    f.write(line + "\n")
            os.replace(tmp, path)
    except Exception as e:
        print(f"[物理世界] 同步关闭缓冲失败（忽略）：{e}")
        return 0
    return changed


def _normalize_entity(name, rec):
    """把单条实体记录补全成 v2 字段；保留已有语义，不删字段内容。"""
    if not isinstance(rec, dict):
        return None
    entity_type = rec.get("entity_type")
    if entity_type not in ("object", "person", "place"):
        entity_type = "object" if (rec.get("object_type") or rec.get("state") or rec.get("status")) else "person"
    if entity_type == "object":
        object_type = rec.get("object_type") or rec.get("type") or _guess_object_type(name)
        if name in _static_names():
            object_type = "不动产"
    elif entity_type == "place":
        object_type = rec.get("object_type") or "不动产"
    else:
        object_type = rec.get("object_type") or ""
    state = rec.get("state") if "state" in rec else rec.get("status", "")
    state = "" if state is None else str(state)
    ts = _to_tick(rec.get("ts"), default=tick_clock.current_tick())
    # 来源标记：新记录保留字段；旧记录缺字段时按 source_ptr 反查角色，无法回溯按 persona 保守处理
    source_role = str(rec.get("source_role") or "").strip().lower()
    if source_role not in source_trust.VALID_ROLES:
        source_role = source_trust.resolve_legacy_role(rec.get("source_ptr"))
    source_role = source_trust.normalize_role(source_role)
    if "confirmed" in rec and rec.get("confirmed") is not None:
        confirmed = bool(rec.get("confirmed"))
    else:
        confirmed = source_role == source_trust.ROLE_USER and not source_role == source_trust.ROLE_MIXED
    try:
        trust = float(rec.get("trust", source_trust.trust_for(source_role, confirmed)))
    except Exception:
        trust = source_trust.trust_for(source_role, confirmed)
    return {
        "name": rec.get("name") or name,
        "entity_type": entity_type,
        "object_type": object_type,
        "state": state,
        "ts": ts,
        "person": str(rec.get("person") or ""),
        "place": str(rec.get("place") or ""),
        "source_ptr": str(rec.get("source_ptr") or ""),
        "source_role": source_role,
        "confirmed": confirmed,
        "trust": trust,
        "origin_seq": source_trust.parse_origin_seq(rec.get("origin_seq")) or source_trust.parse_origin_seq(rec.get("source_ptr")),
        "pending_question": bool(rec.get("pending_question", False)),
        "inquiry_count": _safe_int(rec.get("inquiry_count"), 0),
        "inquiry_closed": bool(rec.get("inquiry_closed", False)),
        "last_inquiry_tick": _safe_int(rec.get("last_inquiry_tick"), 0),
    }


def _normalize_state(raw):
    """把旧格式 {"physics": {...}} 或 v2 结构统一成 v2 内存结构。"""
    if not isinstance(raw, dict):
        return _empty_state()
    entities = {}
    if isinstance(raw.get("entities"), dict):
        for name, rec in raw["entities"].items():
            if not isinstance(rec, dict):
                continue
            norm = _normalize_entity(str(name), rec)
            if norm is not None:
                entities[str(name)] = norm
        return {"version": _schema_version(), "entities": entities}

    # 旧格式适配：{"physics": {noun: {type, status, ts}}}
    legacy = raw.get("physics") if isinstance(raw.get("physics"), dict) else {}
    for name, rec in legacy.items():
        if not isinstance(rec, dict):
            continue
        name = str(name)
        object_type = rec.get("type")
        if object_type not in ("动产", "不动产"):
            object_type = _guess_object_type(name)
        state = rec.get("status", "")
        ts = _to_tick(rec.get("ts"), default=tick_clock.current_tick())
        entities[name] = {
            "name": name,
            "entity_type": "object",
            "object_type": object_type,
            "state": "" if state is None else str(state),
            "ts": ts,
            "person": "",
            "place": "",
            "source_ptr": "legacy:physics_state.json",
        }
    return {"version": _schema_version(), "entities": entities}


def _load_state():
    with LOCK:
        raw = _read_json(PHYSICS_FILE, None)
        return _normalize_state(raw)


def _save_state(state):
    with LOCK:
        state = state if isinstance(state, dict) else _empty_state()
        state["version"] = _schema_version()
        state.setdefault("entities", {})
        _atomic_write_json(PHYSICS_FILE, state)


def _append_buffer(record):
    path = Path(BUFFER_FILE)
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a", encoding="utf-8") as f:
        f.write(json.dumps(record, ensure_ascii=False) + "\n")
        f.flush()


def _read_buffer():
    path = Path(BUFFER_FILE)
    if not path.exists():
        return [], 0
    records, chars = [], 0
    try:
        with open(path, "r", encoding="utf-8-sig") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                chars += len(line)
                try:
                    obj = json.loads(line)
                    if isinstance(obj, dict):
                        records.append(obj)
                except Exception:
                    # 坏行跳过，不阻塞其他记录
                    continue
    except Exception as e:
        print(f"[物理世界] 读取缓冲失败 {path}: {e}")
        return [], 0
    return records, chars


def _clear_buffer():
    """原子清空缓冲：先写临时空文件再 os.replace。"""
    path = Path(BUFFER_FILE)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".clear.tmp")
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            f.write("")
            f.flush()
        os.replace(tmp, path)
    finally:
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass


# ================= 实体合并 =================
def _merge_entity(state, rec):
    """把一个物理格记录合并进长期状态（不删除实体，不动产状态保护）。返回是否更新。
    来源保护：
    - 未确认 persona 不得覆盖 / 污染用户已确认（user / confirmed）实体状态与上下文；
    - 未确认 persona 可以写入低权未确认记录（pending_question=True），但永不进事实卡；
    - 用户侧（user / confirmed）来源遇到未确认旧记录时升级为 confirmed。
    """
    entities = state.setdefault("entities", {})
    obj = str(rec.get("object") or "").strip()
    person = str(rec.get("person") or "").strip()
    place = str(rec.get("place") or "").strip()
    ts = _to_tick(rec.get("ts"), default=tick_clock.current_tick())
    source_ptr = str(rec.get("source_ptr") or "")
    raw_state = rec.get("state")
    merge_state = "" if raw_state is None else str(raw_state).strip()
    force = bool(rec.get("force"))
    source_role = source_trust.normalize_role(
        rec.get("source_role"), default=source_trust.resolve_legacy_role(source_ptr))
    confirmed_raw = rec.get("confirmed")
    confirmed = bool(confirmed_raw) if confirmed_raw is not None else (source_role == source_trust.ROLE_USER)
    trusted = source_role == source_trust.ROLE_USER or confirmed
    trust = source_trust.trust_for(source_trust.ROLE_USER if trusted else source_trust.ROLE_PERSONA, trusted)
    origin_seq = source_trust.parse_origin_seq(rec.get("origin_seq")) or source_trust.parse_origin_seq(source_ptr)

    def _trust_fields(target):
        if trusted:
            target["source_role"] = source_trust.ROLE_USER
            target["confirmed"] = True
            target["trust"] = source_trust.trust_for(source_trust.ROLE_USER, True)
            target["pending_question"] = False
        else:
            target["source_role"] = source_trust.ROLE_PERSONA
            target["confirmed"] = False
            target["trust"] = trust
            target["pending_question"] = True
        if origin_seq:
            target["origin_seq"] = source_trust.merge_origin_seq(target.get("origin_seq"), origin_seq)
        target.setdefault("inquiry_count", 0)
        target.setdefault("inquiry_closed", False)
        target.setdefault("last_inquiry_tick", 0)

    def _absorb_origin(target):
        """本轮序号并入起点序号；返回是否发生变化（状态未变也要能匹配到最新轮晋升）。"""
        if not origin_seq:
            return False
        before = list(target.get("origin_seq") or [])
        merged = source_trust.merge_origin_seq(before, origin_seq)
        if merged != before:
            target["origin_seq"] = merged
            return True
        return False

    def _close_terminal(target, state_text):
        """用户侧/已确认来源抽到终态词：关闭追问（之后永不进待询问）。"""
        if not trusted or not _is_terminal_state(state_text):
            return False
        changed_flag = False
        if not target.get("inquiry_closed"):
            target["inquiry_closed"] = True
            changed_flag = True
        if target.get("pending_question"):
            target["pending_question"] = False
            changed_flag = True
        target.setdefault("inquiry_count", 0)
        target.setdefault("last_inquiry_tick", 0)
        return changed_flag

    def _new_entity_fields(name, entity_type, object_type, st):
        item = {
            "name": name,
            "entity_type": entity_type,
            "object_type": object_type,
            "state": st,
            "ts": ts,
            "person": person,
            "place": place,
            "source_ptr": source_ptr,
            "inquiry_count": 0,
            "inquiry_closed": False,
            "last_inquiry_tick": 0,
        }
        _trust_fields(item)
        _close_terminal(item, st)
        return item

    def _upsert_object(name, object_type, st):
        if not name:
            return False
        old = entities.get(name)
        static = name in _static_names()
        if static:
            object_type = "不动产"
        if not isinstance(old, dict):
            entities[name] = _new_entity_fields(name, "object", object_type, st)
            return True
        old_trusted = source_trust.is_trusted_record(old)
        if not trusted and old_trusted:
            # 未确认 persona 不得覆盖已确认用户的实体状态
            return False

        changed = False
        old_type = old.get("object_type") or _guess_object_type(name)
        immovable = static or old_type == "不动产"
        if immovable:
            # 不动产：已有有效状态时绝不覆盖状态与时间，只补上下文
            old_valid = not _is_unknown_state(old.get("state", ""))
            old["object_type"] = "不动产"
            if old_valid and not force:
                if person and not old.get("person"):
                    old["person"] = person
                    changed = True
                if place and not old.get("place"):
                    old["place"] = place
                    changed = True
                if source_ptr and old.get("source_ptr") != source_ptr and (trusted or not old_trusted):
                    old["source_ptr"] = source_ptr
                    changed = True
                if _absorb_origin(old):
                    changed = True
                if _close_terminal(old, st):
                    changed = True
                if changed:
                    _trust_fields(old)
                return changed
            # 旧状态未知/空，或显式 force：允许补齐状态
            if st or _is_unknown_state(old.get("state", "")):
                if old.get("state") != st or old.get("ts") != ts:
                    old["state"] = st
                    old["ts"] = ts
                    changed = True
        else:
            if old.get("state") != st or old.get("ts") != ts:
                old["state"] = st
                old["ts"] = ts
                changed = True
            if old.get("object_type") != object_type:
                old["object_type"] = object_type
                changed = True
        if person and old.get("person") != person:
            old["person"] = person
            changed = True
        if place and old.get("place") != place:
            old["place"] = place
            changed = True
        if source_ptr and old.get("source_ptr") != source_ptr:
            old["source_ptr"] = source_ptr
            changed = True
        # 可信度升级/降级：trusted 来源可升级未确认旧记录；persona 来源只能写未确认记录
        if trusted and not old_trusted:
            _trust_fields(old)
            changed = True
        elif not trusted:
            _trust_fields(old)
            changed = True
        if _absorb_origin(old):
            changed = True
        if _close_terminal(old, st):
            changed = True
        return changed

    changed = False
    if obj:
        otype = _guess_object_type(obj, rec.get("object_type"))
        changed = _upsert_object(obj, otype, merge_state) or changed

    # 人：作为实体登记；只有“无人/无物时的纯状态”才更新到人身上
    if person and person != obj:
        old = entities.get(person)
        if not isinstance(old, dict):
            entities[person] = _new_entity_fields(person, "person", "", merge_state if not obj else "")
            changed = True
        else:
            old_trusted = source_trust.is_trusted_record(old)
            if trusted or not old_trusted:
                if not old.get("entity_type"):
                    old["entity_type"] = "person"
                if place and not old.get("place"):
                    old["place"] = place
                    changed = True
                if source_ptr and old.get("source_ptr") != source_ptr:
                    old["source_ptr"] = source_ptr
                    changed = True
                if not obj and merge_state:
                    old["state"] = merge_state
                    old["ts"] = ts
                    changed = True
                if trusted and not old_trusted or not trusted:
                    _trust_fields(old)
                    changed = changed or trusted
                if _absorb_origin(old):
                    changed = True

    # 地点：按不动产登记；已有有效状态不随便改
    if place and place != obj and place != person:
        old = entities.get(place)
        if not isinstance(old, dict):
            entities[place] = _new_entity_fields(place, "place", "不动产", merge_state if not obj else "")
            changed = True
        else:
            old_trusted = source_trust.is_trusted_record(old)
            if trusted or not old_trusted:
                if person and not old.get("person"):
                    old["person"] = person
                    changed = True
                if source_ptr and old.get("source_ptr") != source_ptr:
                    old["source_ptr"] = source_ptr
                    changed = True
                if not obj and merge_state and _is_unknown_state(old.get("state", "")):
                    old["state"] = merge_state
                    old["ts"] = ts
                    changed = True
                if trusted and not old_trusted or not trusted:
                    _trust_fields(old)
                    changed = changed or trusted
                if _absorb_origin(old):
                    changed = True
    return changed


# ================= 核心接口 1：写入短期缓冲（五格物理格入口） =================
def write_physics_grid(record):
    """写入一条物理格记录到短期缓冲；不直接写长期状态。"""
    if not isinstance(record, dict):
        return False
    person = str(record.get("person") or "").strip()
    place = str(record.get("place") or "").strip()
    obj = str(record.get("object") or "").strip()
    blocked = set(getattr(config, "PHYSICS_BLOCKED_OBJECTS", set()) or set())
    if obj and obj in blocked:
        return False
    if not (person or place or obj):
        return False
    object_type = str(record.get("object_type") or "").strip()
    if object_type not in ("动产", "不动产"):
        object_type = _guess_object_type(obj) if obj else ""
    raw_state = record.get("state")
    ts = _to_tick(record.get("ts"), default=tick_clock.current_tick())
    source_ptr = str(record.get("source_ptr") or "")
    source_role = source_trust.normalize_role(
        record.get("source_role"), default=source_trust.resolve_legacy_role(source_ptr))
    confirmed_raw = record.get("confirmed")
    confirmed = bool(confirmed_raw) if confirmed_raw is not None else (source_role == source_trust.ROLE_USER)
    if confirmed and source_role != source_trust.ROLE_USER:
        source_role = source_trust.ROLE_USER
    item = {
        "op": "grid",
        "person": person,
        "place": place,
        "object": obj,
        "object_type": object_type,
        "state": "" if raw_state is None else str(raw_state).strip(),
        "ts": ts,
        "source_ptr": source_ptr,
        "source_role": source_role,
        "confirmed": confirmed,
        "trust": source_trust.trust_for(source_role, confirmed),
        "origin_seq": source_trust.parse_origin_seq(record.get("origin_seq")) or source_trust.parse_origin_seq(source_ptr),
        "inquiry_count": _safe_int(record.get("inquiry_count"), 0),
        "inquiry_closed": bool(record.get("inquiry_closed", False)),
        "last_inquiry_tick": _safe_int(record.get("last_inquiry_tick"), 0),
    }
    with LOCK:
        try:
            _append_buffer(item)
        except Exception as e:
            print(f"[物理世界] 写入缓冲失败：{e}")
            return False
    return True


def buffer_ready():
    """缓冲是否达到落长期阈值（条数或字符数）。"""
    with LOCK:
        records, chars = _read_buffer()
        return (len(records) >= int(getattr(config, "PHYSICS_BUFFER_FLUSH_COUNT", 10))
                or chars >= int(getattr(config, "PHYSICS_BUFFER_FLUSH_CHARS", 500)))


def flush_physics_buffer(force=False):
    """把物理短期缓冲批量合并进长期状态，原子替换后清空缓冲。返回合并条数。"""
    with LOCK:
        records, chars = _read_buffer()
        if not records:
            return 0
        ready = (len(records) >= int(getattr(config, "PHYSICS_BUFFER_FLUSH_COUNT", 10))
                 or chars >= int(getattr(config, "PHYSICS_BUFFER_FLUSH_CHARS", 500)))
        if not force and not ready:
            return 0
        state = _load_state()
        merged = 0
        for rec in records:
            if not isinstance(rec, dict):
                continue
            if rec.get("op", "grid") != "grid":
                continue
            if _merge_entity(state, rec):
                merged += 1
        _save_state(state)
        _clear_buffer()
        return merged


def flush_if_ready():
    """五格后台调度用：达到阈值才落盘。返回合并条数。"""
    return flush_physics_buffer(force=False)


# ================= 兼容旧接口 =================
def update_physics(noun: str, status: str, is_movable: bool = True):
    """旧接口兼容：仍然先写短期缓冲，达到阈值才落长期；不动产由合并逻辑保护。"""
    if not noun:
        return False
    otype = "动产" if is_movable else "不动产"
    if noun in _static_names():
        otype = "不动产"
    elif noun in _mobile_names():
        otype = "动产"
    ok = write_physics_grid({"object": noun, "object_type": otype, "state": status, "ts": tick_clock.current_tick()})
    flush_if_ready()
    return ok


# ================= 核心接口 2：查询（逻辑脑/检索用，只出简短内容） =================
def _match_entities(entities, nouns=None, context_text="", only_confirmed=False):
    if only_confirmed and source_trust.source_filter_enabled():
        entities = {k: v for k, v in entities.items() if source_trust.is_trusted_record(v)}
    if nouns:
        if isinstance(nouns, str):
            nouns = [nouns]
        names = []
        for n in nouns:
            n = str(n or "").strip()
            if not n:
                continue
            if n in entities and n not in names:
                names.append(n)
            else:
                for k in entities.keys():
                    if len(n) >= 2 and n in k and k not in names:
                        names.append(k)
        return names
    text = str(context_text or "")
    if not text:
        # 同源必修：无上下文匹配时不再“猜实体”，宁缺毋滥（防止事实卡配错实体）
        return []
    matched = []
    for name in entities.keys():
        if name and name in text and name not in matched:
            matched.append(name)
    return matched


def query_physics(context_text="", nouns=None, only_confirmed=False):
    """
    返回【物理世界状态】简短总结 +【待询问事项】。
    - 动产未知状态或超过 PHYSICS_EXPIRE_TICKS 个 tick 未更新 → 进入待询问事项（不再当作当前事实）。
    - 不动产不生成“过期/未知”追问，只展示已记录状态。
    - 人 / 地点只展示登记信息。
    """
    if isinstance(context_text, (list, tuple, set)) and nouns is None:
        nouns = list(context_text)
        context_text = ""
    if isinstance(nouns, str):
        nouns = [nouns]
    with LOCK:
        state = _load_state()
    entities = state.get("entities", {})
    names = _match_entities(entities, nouns=nouns, context_text=context_text, only_confirmed=only_confirmed)
    if not names:
        return "无相关物理状态。"

    now = tick_clock.current_tick()
    expire_ticks = float(getattr(config, "PHYSICS_EXPIRE_TICKS", 8))
    tick_hours = float(getattr(config, "TICK_HOURS", 6))
    results, inquiry_prompts = [], []
    for name in names[:20]:
        data = entities.get(name)
        if not isinstance(data, dict):
            continue
        if only_confirmed and source_trust.source_filter_enabled() and not source_trust.is_trusted_record(data):
            continue
        entity_type = data.get("entity_type", "object")
        otype = data.get("object_type", "动产")
        status = data.get("state", "")
        ts = _to_tick(data.get("ts"), default=0)
        updated = _format_tick(ts) if ts else "未知时间"

        # 只有“动产”才做未知与过期判定；人/地点/不动产不追问状态
        if entity_type == "object" and otype == "动产":
            if _is_unknown_state(status):
                if _inquiry_allowed(data, now):
                    inquiry_prompts.append(f"「{name}」当前状态未知，可自然问一句主人它现在怎么样了。")
                continue
            elapsed_ticks = (now - ts) if ts else 999.0
            if elapsed_ticks >= expire_ticks:
                if _inquiry_allowed(data, now):
                    inquiry_prompts.append(
                        f"「{name}」已超过 {int(expire_ticks * tick_hours)} 小时没更新（最后记录：{status}），"
                        f"可顺带问一句现在如何。")
                continue

        ctx = []
        if data.get("person"):
            ctx.append(f"相关人：{data['person']}")
        if data.get("place"):
            ctx.append(f"地点：{data['place']}")
        type_txt = otype if otype else ("人物" if entity_type == "person" else "实体")
        suffix = f"（{type_txt}，{'，'.join(ctx)}，更新于 {updated}）" if ctx else f"（{type_txt}，更新于 {updated}）"
        results.append(f"{name}：{status if status else '已登记'}{suffix}")

    parts = []
    if results:
        parts.append("【物理世界状态】\n" + "\n".join(results))
    if inquiry_prompts:
        parts.append("【待询问事项（自然带出，不要生硬追问）】\n" + "\n".join(inquiry_prompts))
    return "\n".join(parts) if parts else "无相关物理状态。"


def lookup_entity(name, only_confirmed=False):
    """代词兜底/事实卡：按名字精确/包含查询物理实体。返回实体 dict 或 None。"""
    name = str(name or "").strip()
    if not name:
        return None
    with LOCK:
        state = _load_state()
    entities = state.get("entities", {})

    def _allowed(rec):
        if not only_confirmed or not source_trust.source_filter_enabled():
            return True
        return source_trust.is_trusted_record(rec)

    if name in entities:
        rec = entities[name]
        if isinstance(rec, dict) and _allowed(rec):
            return dict(rec)
        if isinstance(rec, dict):
            return None
    for k, v in entities.items():
        if len(name) >= 2 and (name in k or k in name):
            if isinstance(v, dict) and _allowed(v):
                return dict(v)
    return None


def _promote_buffer_records(seqs):
    """把缓冲中匹配指定 seq 的未确认 persona 记录晋升为 user/confirmed。返回改写条数。"""
    path = Path(BUFFER_FILE)
    if not path.exists():
        return 0
    changed = 0
    out = []
    try:
        with open(path, "r", encoding="utf-8-sig") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    rec = json.loads(line)
                except Exception:
                    out.append(line)
                    continue
                if isinstance(rec, dict) and not source_trust.is_trusted_record(rec) \
                        and source_trust.record_matches_seqs(rec, seqs):
                    rec["source_role"] = source_trust.ROLE_USER
                    rec["confirmed"] = True
                    rec["trust"] = source_trust.trust_for(source_trust.ROLE_USER, True)
                    changed += 1
                    out.append(json.dumps(rec, ensure_ascii=False))
                else:
                    out.append(json.dumps(rec, ensure_ascii=False) if isinstance(rec, dict) else line)
        if changed:
            tmp = path.with_name(path.name + ".promote.tmp")
            with open(tmp, "w", encoding="utf-8") as f:
                for line in out:
                    f.write(line + "\n")
            os.replace(tmp, path)
    except Exception as e:
        print(f"[物理世界] 缓冲晋升失败（忽略）：{e}")
        return 0
    return changed


def promote_persona_records(seqs, turn_ts=None):
    """主人明确确认后，把关联的 persona 实体晋升为 confirmed/user。返回晋升条数。"""
    target = set()
    for s in seqs or []:
        try:
            target.add(int(s))
        except Exception:
            continue
    if not target:
        return 0
    promoted = _promote_buffer_records(target)
    with LOCK:
        try:
            state = _load_state()
            entities = state.get("entities", {})
            changed = False
            for name, rec in entities.items():
                if not isinstance(rec, dict) or source_trust.is_trusted_record(rec):
                    continue
                if not source_trust.record_matches_seqs(rec, target):
                    continue
                rec["source_role"] = source_trust.ROLE_USER
                rec["confirmed"] = True
                rec["trust"] = source_trust.trust_for(source_trust.ROLE_USER, True)
                rec["pending_question"] = False
                rec["promoted_at_tick"] = _to_tick(turn_ts, default=tick_clock.current_tick())
                changed = True
                promoted += 1
            if changed:
                _save_state(state)
        except Exception as e:
            print(f"[物理世界] 晋升失败（忽略）：{e}")
    return promoted


def get_entity_names():
    with LOCK:
        state = _load_state()
    return [str(k) for k in state.get("entities", {}).keys()]


def record_inquiry(name, turn_ts=None):
    """本轮输出确实含某实体待询问提醒后调用：inquiry_count += 1，刷新冷却起点。"""
    name = str(name or "").strip()
    if not name:
        return False
    now = _to_tick(turn_ts, default=tick_clock.current_tick())
    with LOCK:
        try:
            state = _load_state()
            entities = state.get("entities", {})
            rec = entities.get(name)
            if not isinstance(rec, dict):
                for k, v in entities.items():
                    if isinstance(v, dict) and len(name) >= 2 and (name in k or k in name):
                        rec = v
                        break
            if not isinstance(rec, dict):
                return False
            rec["inquiry_count"] = _safe_int(rec.get("inquiry_count"), 0) + 1
            rec["last_inquiry_tick"] = now
            _save_state(state)
            return True
        except Exception as e:
            print(f"[物理世界] 记录追问次数失败（忽略）：{e}")
            return False


def close_inquiries_from_user(user_msg, turn_ts=None):
    """用户原话明确结束/处理完/无需再管：只关闭“终止子句”点名的物体（同时查主表与物理缓冲）。
    未点名时最多只关最近一条进入过追问的物体，绝不批量误关。
    """
    msg = str(user_msg or "")
    if not msg:
        return 0
    keywords = getattr(config, "INQUIRY_TERMINAL_KEYWORDS", ())
    action_clauses = [c for c in _text_clauses(msg) if any(k and k in c for k in keywords)]
    if not action_clauses:
        return 0
    now = _to_tick(turn_ts, default=tick_clock.current_tick())
    terminal_state = _terminal_state_from_msg(msg)
    closed = 0
    with LOCK:
        try:
            state = _load_state()
            entities = state.get("entities", {})
            buffer_recs, _ = _read_buffer()
            buffer_objs = {str(r.get("object") or "").strip() for r in buffer_recs
                           if isinstance(r, dict) and str(r.get("object") or "").strip()}
            known_names = set(entities.keys()) | buffer_objs
            target_names = set()
            for clause in action_clauses:
                for nm in known_names:
                    nm = str(nm or "").strip()
                    if len(nm) >= 2 and nm in clause:
                        target_names.add(nm)
            if not target_names:
                # 未点名（如“知道了/别再提了”）：最多只关最近一条进入过追问的物体
                latest_tick, latest_name = -1, None
                for name, rec in entities.items():
                    if not isinstance(rec, dict) or rec.get("entity_type") != "object":
                        continue
                    if not source_trust.is_trusted_record(rec):
                        continue
                    last = _safe_int(rec.get("last_inquiry_tick"), 0)
                    if (_safe_int(rec.get("inquiry_count"), 0) > 0 or last > 0) and last > latest_tick:
                        latest_tick, latest_name = last, str(name)
                if latest_name:
                    target_names.add(latest_name)
            if not target_names:
                return 0
            for name, rec in entities.items():
                if str(name) not in target_names:
                    continue
                if not isinstance(rec, dict) or rec.get("entity_type") != "object":
                    continue
                if not source_trust.is_trusted_record(rec):
                    continue
                rec["inquiry_closed"] = True
                rec["pending_question"] = False
                rec["state"] = terminal_state
                rec["ts"] = now
                rec.setdefault("inquiry_count", 0)
                rec.setdefault("last_inquiry_tick", 0)
                closed += 1
            if closed:
                _save_state(state)
            closed += _update_buffer_closure(target_names, terminal_state, now)
        except Exception as e:
            print(f"[物理世界] 关闭追问失败（忽略）：{e}")
            return 0
    return closed


def get_blocked_inquiry_names():
    """已关闭或已超过最大追问次数的实体名（输出护栏用于拦截“绝不再问”的提醒）。"""
    try:
        with LOCK:
            state = _load_state()
    except Exception:
        return []
    max_times = int(getattr(config, "INQUIRY_MAX_TIMES", 2))
    names = []
    for name, rec in (state.get("entities") or {}).items():
        if not isinstance(rec, dict):
            continue
        if bool(rec.get("inquiry_closed", False)) or _safe_int(rec.get("inquiry_count"), 0) >= max_times:
            names.append(str(name))
    return names


def get_pending_inquiries(context_text=""):
    """单独拿待询问事项（测试/巡检用）。"""
    text = query_physics(context_text=context_text)
    idx = text.find("【待询问事项")
    return text[idx:] if idx != -1 else ""
