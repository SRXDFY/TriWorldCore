# -*- coding: utf-8 -*-
"""
retrieval.py —— 前台并行检索层（逻辑脑 / 记忆脑 / 代词兜底）

职责：
1. 逻辑脑短总结：查物理世界 + 事件世界，只输出简短事实总结与待询问事项（后台日志/情绪回血）。
2. 记忆脑短总结：查记忆树（多逻辑线图谱），只输出简短关系总结 + 情绪味道（后台日志/排查）。
3. 前台唯一事实入口 build_fact_card：只针对当前句按需检索三世界，净化成 ≤80 字纯自然语言短事实；
   原始带权重总结绝不直接交给最终人格 Prompt。
4. 代词兜底：
   - 先让模型读短期原文上下文，框架不抢答、不强制反问；
   - 仅当规则确认短期上下文里找不到可指代对象时，才按
     short_term → physics → event → memory 顺序兜底；
   - 拿不准只返回极短候选词（PRONOUN_MAX_HINTS）或空串。
5. 检索查询只使用当前 user_msg（最多拼最近 1 条 user 原文供代词理解），
   禁止拿整个多轮窗口当查询，防止旧高频词每轮复活回血。

注意：这里的逻辑脑/记忆脑是确定性的“短总结生成”（不是完整人格模型调用），
      以避免在首字前增加两次本地大模型调用；需要换小模型润色时另加配置开关。
"""
import asyncio
import re

import agents
import config
import emotion_engine
import memory_manager
import persona_self_notes
import source_trust
import tick_clock
from event_world import event_manager
from physics_world import physics_manager


def _recent_text(recent_logs, n=8):
    logs = recent_logs[-n:] if recent_logs else []
    return "\n".join(str(l.get("content", "")) for l in logs if isinstance(l, dict))


# ================= 查询构造（只针对当前句，最多 + 最近 1 条 user） =================
def _last_user_message(recent_logs):
    """最近 1 条 user 原文（供代词理解）。"""
    for l in reversed(recent_logs or []):
        if not isinstance(l, dict) or l.get("role") != "user":
            continue
        content = str(l.get("content", "") or "").strip()
        if content:
            return content
    return ""


def _retrieval_query(user_msg, recent_logs=None):
    """
    检索查询只使用当前 user_msg，最多拼最近 1 条 user 原文（供代词理解）；
    禁止把最近多条窗口整体当查询，防止旧高频词每轮复活回血。
    """
    current = str(user_msg or "").strip()
    last_user = _last_user_message(recent_logs)
    if last_user and last_user != current:
        return f"{current}\n{last_user}" if current else last_user
    return current


# ================= 逻辑脑：物理 + 事件 =================
def logic_brain_summary(user_msg, recent_context="", recent_logs=None, turn_ts=None):
    """物理/事件 → 逻辑脑只出简短总结（后台日志/情绪回血用；查询仅当前句 + 最近 1 条 user）。"""
    query = _retrieval_query(user_msg, recent_logs)
    physics_text = physics_manager.query_physics(context_text=query)
    events_text = event_manager.query_events(context_text=query)

    parts = []
    if physics_text and physics_text != "无相关物理状态。":
        parts.append(physics_text)
    if events_text and events_text != "无相关活跃事件。":
        parts.append(events_text)
    # 检索命中事件时带出情绪并回血（乘数在 reward_on_hit 内部读取 EMOTION_MULTIPLIER）
    # 说明：这是逻辑脑/后台日志路径；前台事实卡 build_fact_card 走只读查询（heal=False），不触发回血
    try:
        matched_events = event_manager.get_matched_active_events(query, limit=3)
        for ev in matched_events:
            emo = ev.get("emotion") or {}
            if emo.get("tag"):
                emotion_engine.reward_on_hit(emo.get("tag"), emo.get("intensity") or "轻微", emo.get("polarity"))
    except Exception as e:
        print(f"[逻辑脑] 事件情绪回血失败（忽略）：{e}")
    if not parts:
        return "【逻辑脑短总结】\n物理世界与事件世界暂无相关记录。"
    return "【逻辑脑短总结】\n" + "\n".join(parts)


# ================= 记忆脑：记忆树短总结（后台可读格式，不直接进前台 Prompt） =================
def memory_brain_summary(user_msg, recent_context="", recent_logs=None, turn_ts=None):
    """记忆树 → 记忆脑只出简短总结（含情绪味道）。查询仅当前原话 + 最近 1 条 user。"""
    query = str(user_msg or "").strip()
    last_user = _last_user_message(recent_logs)
    context_text = last_user if last_user and last_user != query else ""
    result = memory_manager.retrieve_memory_summary(query or context_text, context_text=context_text)
    return result.get("summary_text", "无相关记忆。")


# ================= 前台事实卡（净化短事实；前台唯一记忆入口） =================
_FACT_MAX_CHARS = 80
_FACT_FIELD_NAMES = (
    "from_anchor", "to_anchor", "logic_type", "direction", "emotion_tag",
    "emotion_intensity", "emotion_polarity", "source_ptr", "edge_id",
    "anchor", "weight", "score", "status", "summary", "emotion", "tick", "ts",
)
_FORBIDDEN_FACT_RE = re.compile(
    r"权重|关联分|→|←|->|<-|=>|×|养老|tick|from_anchor|to_anchor|logic_type|"
    r"emotion_tag|source_ptr|edge_id|score|weight|\{|\}",
    re.IGNORECASE,
)


def _sanitize_fact_text(text, max_chars=None):
    """净化成纯自然语言短事实：去权重/关联分/箭头/逻辑标签/养老/×/tick/JSON/内部字段名。"""
    s = str(text or "").strip()
    if not s:
        return ""
    s = re.sub(r"\[[^\]]*\]", "", s)
    s = re.sub(r"【[^】]*】", "", s)
    s = re.sub(r"×\s*\d+(?:\.\d+)?", "", s)
    s = s.replace("养老", "").replace("×", "")
    for sym in ("→", "←", "->", "<-", "=>"):
        s = s.replace(sym, "")
    s = re.sub(r"tick\s*[:：=]?\s*\d+", "", s, flags=re.I)
    s = re.sub(r"(?:权|权重|关联分|分数|关联|score|weight)\s*[:：=]?\s*\d+(?:\.\d+)?", "", s, flags=re.I)
    for name in _FACT_FIELD_NAMES:
        s = re.sub(re.escape(name) + r"\s*[:：=]?", "", s, flags=re.I)
    s = s.replace("{", "").replace("}", "").replace('"', "").replace("'", "")
    s = re.sub(r"[\r\n\t]+", " ", s)
    s = re.sub(r"[（(]\s*[)）]", "", s)
    s = s.replace("（，", "（").replace("(，", "(")
    s = re.sub(r"[，,]{2,}", "，", s)
    s = re.sub(r"\s{2,}", " ", s).strip(" ，,。；;：:")
    if max_chars:
        s = s[:max_chars].rstrip(" ，,。；;：:")
    return s


def _filter_on():
    return source_trust.source_filter_enabled()


def _inquiry_allowed(rec, now):
    """事实卡待询问过滤：已关闭 / 超过最多次数 / 冷却中 → 不注入提醒。"""
    if not isinstance(rec, dict):
        return False
    if not getattr(config, "ENABLE_REPEAT_GUARD", True):
        return True
    if bool(rec.get("inquiry_closed", False)):
        return False
    try:
        count = int(rec.get("inquiry_count") or 0)
    except Exception:
        count = 0
    if count >= int(getattr(config, "INQUIRY_MAX_TIMES", 2)):
        return False
    try:
        last = int(rec.get("last_inquiry_tick") or 0)
    except Exception:
        last = 0
    cooldown = int(getattr(config, "INQUIRY_COOLDOWN_TICKS", 2))
    if last > 0 and (int(now) - last) < cooldown:
        return False
    return True


_REMINDER_MARKERS = ("？", "?", "怎么样", "还在", "哪", "没更新", "过期", "状态", "是不是", "还记得", "问一句", "问问")


def _is_reminder_of(name, text):
    s = str(text or "")
    return bool(name and name in s and any(m in s for m in _REMINDER_MARKERS))


def _recently_reminded(name, recent_logs, n=2):
    """最近 n 条 assistant 回复是否已经提醒过这个实体（避免同一实体连续复读）。"""
    assistants = [str(l.get("content") or "") for l in (recent_logs or [])
                  if isinstance(l, dict) and l.get("role") == "assistant"]
    for t in assistants[-int(n):]:
        if _is_reminder_of(name, t):
            return True
    return False


def recent_reminded_entities(recent_logs, n=2):
    """最近 n 轮 assistant 已提醒过的物理实体名（输出护栏也用）。"""
    names = []
    try:
        all_names = physics_manager.get_entity_names()
    except Exception:
        return names
    for name in all_names:
        name = str(name or "").strip()
        if len(name) >= 2 and _recently_reminded(name, recent_logs, n):
            names.append(name)
    return names


def _inquiry_candidate(name, rec, now, recent_logs, score=0.35):
    """为一个可选待询问动产构造事实卡候选；不满足锁定/冷却/近2轮已提醒则返回 None。"""
    try:
        if not isinstance(rec, dict):
            return None
        if rec.get("entity_type") != "object" or rec.get("object_type") != "动产":
            return None
        if not _inquiry_allowed(rec, now):
            return None
        if _recently_reminded(name, recent_logs):
            return None
        text = _sanitize_fact_text(f"可以自然问一句：主人之前提过的「{name}」现在怎么样了？", _FACT_MAX_CHARS)
        if not text:
            return None
        return {"score": score, "priority": 0, "text": text,
                "inquiry": {"type": "physics", "name": name}}
    except Exception:
        return None


def _physics_fact_candidates(query, current, recent_logs=None):
    out = []
    only_confirmed = _filter_on()
    try:
        now = tick_clock.current_tick()
        expire_ticks = float(getattr(config, "PHYSICS_EXPIRE_TICKS", 8))
        unknown_states = getattr(config, "PHYSICS_UNKNOWN_STATES", {"未知", "无状态", ""})
        names = physics_manager.get_entity_names()
    except Exception:
        return out
    for name in names:
        name = str(name or "").strip()
        if len(name) < 2 or name not in query:
            continue
        try:
            rec = physics_manager.lookup_entity(name, only_confirmed=only_confirmed)
        except TypeError:
            rec = physics_manager.lookup_entity(name)
        except Exception:
            continue
        if not isinstance(rec, dict):
            continue
        # 双通道闸门：只放行 source_role==user / confirmed==True；未确认 persona 永不进事实卡
        if only_confirmed and not source_trust.is_trusted_record(rec):
            continue
        if only_confirmed and rec.get("pending_question"):
            continue
        state = str(rec.get("state") or "").strip()
        unknown = (not state) or state in unknown_states
        if unknown:
            continue
        # 物理世界降为“确认型辅佐”：只给历史上确认过的状态，不断言“现在”，不往事实卡塞待询问模板
        if rec.get("entity_type") == "object" and rec.get("object_type") == "动产":
            ts_val = rec.get("ts")
            try:
                ts = int(ts_val) if ts_val is not None else None
            except Exception:
                ts = None
            expired = ts is None or (now - ts) >= expire_ticks
            if expired:
                score = 0.8 if name in current else 0.5
                text = _sanitize_fact_text(
                    f"你之前确认过「{name}」：{state}（这是最后一次记录，可能已经变了）。", _FACT_MAX_CHARS)
                if text:
                    out.append({"score": score, "priority": 2, "text": text})
                continue
        score = 1.0 if name in current else 0.6
        text = _sanitize_fact_text(f"你之前确认过「{name}」：{state}。", _FACT_MAX_CHARS)
        if text:
            out.append({"score": score, "priority": 3, "text": text})
    return out


def _physics_pending_inquiry_candidates(query, recent_logs=None):
    """物理世界降为确认型辅佐：不再主动把待询问模板塞进事实卡。"""
    return []


_QUERY_STOP_BIGRAMS = {
    "今天", "明天", "昨天", "现在", "时候", "什么", "怎么", "可以", "就是", "还是",
    "这个", "那个", "我们", "你们", "他们", "她们", "自己", "一下", "有点", "感觉",
    "真的", "不是", "没有", "知道", "记得", "主人", "一个", "然后", "但是", "所以",
    "因为", "如果", "已经", "还有", "起来", "出来", "过来", "东西", "事情", "问题",
    "最近", "刚才", "好像", "应该", "可能", "要不", "其实", "只是", "不过",
}


def _query_overlap(query, summary):
    """有效重叠：忽略“今天/什么”这类闲聊高频二元组，避免普通闲聊误命中旧事。"""
    q = str(query or "")
    s = str(summary or "")
    toks = set(re.findall(r"[A-Za-z0-9_]{2,}", q))
    for seg in re.findall(r"[\u4e00-\u9fff]{2,}", q):
        for i in range(len(seg) - 1):
            bg = seg[i:i + 2]
            if bg not in _QUERY_STOP_BIGRAMS:
                toks.add(bg)
    return sum(1 for t in toks if t and t in s)


_EVENT_STATUS_CN = {"ongoing": "还在进行中", "suspend": "暂时搁置着", "done": "已经完成", "abandon": "已经放弃了"}


def _event_fact_candidates(query):
    out = []
    only_confirmed = _filter_on()
    done_ticks = int(getattr(config, "EVENT_DONE_RECALL_TICKS", 40))
    try:
        matched = event_manager.get_matched_active_events(
            context_text=query, limit=3, only_confirmed=only_confirmed,
            include_done=True, done_within_ticks=done_ticks)
    except TypeError:
        try:
            matched = event_manager.get_matched_active_events(context_text=query, limit=3)
        except Exception:
            return out
    except Exception:
        return out
    if not matched:
        return out
    scored = []
    for idx, ev in enumerate(matched):
        if not isinstance(ev, dict):
            continue
        if only_confirmed and not source_trust.is_trusted_record(ev):
            continue
        summary = str(ev.get("summary") or "").strip()
        if not summary:
            continue
        variants = [str(v) for v in (ev.get("summary_variants") or []) if str(v or "").strip()]
        anchors = [str(a) for a in (ev.get("subject_anchors") or []) if str(a or "").strip()]
        blob = " ".join([summary] + variants + anchors)
        overlap = _query_overlap(query, blob)
        if overlap <= 0:
            continue
        scored.append((overlap, -idx, ev, summary, variants))
    if not scored:
        return out
    scored.sort(key=lambda x: (x[0], x[1]), reverse=True)
    overlap, _, ev, summary, variants = scored[0]
    # 已完成事件优先展示最新进展摘要（如“老张归还宿舍钥匙”），原摘要仍保留在 summary 字段
    display = variants[-1] if (ev.get("status") in ("done", "abandon") and variants) else summary
    summary_txt = _sanitize_fact_text(display, 30)
    if not summary_txt:
        return out
    status_txt = _EVENT_STATUS_CN.get(ev.get("status"), "还在进行中")
    text = _sanitize_fact_text(f"你记得主人之前提过「{summary_txt}」，{status_txt}。", _FACT_MAX_CHARS)
    if text:
        out.append({"score": min(0.95, 0.7 + 0.05 * overlap), "priority": 2, "text": text})
    return out


def _memory_fact_candidates(query, current, last_user):
    out = []
    only_confirmed = _filter_on()
    try:
        graph = memory_manager.retrieve_graph_sync(
            current or query, query_triplet=None, context_text=last_user, heal=False,
            only_confirmed=only_confirmed)
    except TypeError:
        try:
            graph = memory_manager.retrieve_graph_sync(
                current or query, query_triplet=None, context_text=last_user, heal=False)
        except Exception:
            return out
    except Exception:
        return out
    if not isinstance(graph, dict):
        return out
    edges = graph.get("edges") or []
    if not edges:
        return out
    top = {}
    for e in edges:
        if not isinstance(e, dict):
            continue
        if only_confirmed and not source_trust.is_trusted_record(e):
            continue
        top = e
        break
    if not top:
        return out
    try:
        score = float(top.get("score") or 0.0)
    except Exception:
        score = 0.0
    content = _sanitize_fact_text(top.get("content", ""), 46)
    frm = _sanitize_fact_text(top.get("from", ""), 12)
    to = _sanitize_fact_text(top.get("to", ""), 12)
    if content:
        text = f"你记得{content}。"
    elif frm and to:
        text = f"你记得{frm}和{to}之间有过一段关系。"
    else:
        return out
    text = _sanitize_fact_text(text, _FACT_MAX_CHARS)
    if text:
        out.append({"score": max(0.0, min(score, 0.98)), "priority": 1, "text": text})
    return out


def build_self_card(user_msg="") -> str:
    """器灵自述旁路槽位（persona_self_card）：只保持前后一致，不是事实证据，不进 fact_card。"""
    if not getattr(config, "ENABLE_SELF_CARD_CHANNEL", True):
        return ""
    try:
        return persona_self_notes.build_self_card(user_msg)
    except Exception as e:
        print(f"[自述旁路] 构建失败（忽略）：{e}")
        return ""


def build_fact_card_detail(user_msg, recent_logs=None) -> dict:
    """
    前台事实卡（带待询问元数据）：
    - 事实卡本身仍是 ≤80 字、只放行用户侧可信记录；
    - 待询问提醒受 inquiry_closed / INQUIRY_MAX_TIMES / 冷却 / 近2轮已提醒 过滤；
    - 返回 {"card": str, "released_inquiries": [{"type":"physics","name":...}]}，
      供 app 在本轮真正输出后记数（inquiry_count += 1 / last_inquiry_tick）。
    """
    current = str(user_msg or "").strip()
    if not current:
        return {"card": "", "released_inquiries": []}
    query = _retrieval_query(current, recent_logs)
    last_user = _last_user_message(recent_logs)
    if last_user == current:
        last_user = ""
    candidates = []
    candidates.extend(_physics_fact_candidates(query, current, recent_logs))
    candidates.extend(_event_fact_candidates(query))
    candidates.extend(_memory_fact_candidates(query, current, last_user))
    if not candidates and getattr(config, "ENABLE_REPEAT_GUARD", True) \
            and getattr(config, "ENABLE_PROACTIVE_INQUIRY_IN_FACT_CARD", False):
        candidates.extend(_physics_pending_inquiry_candidates(query, recent_logs))
    if not candidates:
        return {"card": "", "released_inquiries": []}
    candidates.sort(key=lambda c: (float(c.get("score") or 0.0), int(c.get("priority") or 0)), reverse=True)
    top = candidates[0]
    fact = _sanitize_fact_text(top.get("text", ""), _FACT_MAX_CHARS)
    if not fact or _FORBIDDEN_FACT_RE.search(fact):
        return {"card": "", "released_inquiries": []}
    if not fact.endswith(("。", "！", "？", "…")) and len(fact) < _FACT_MAX_CHARS:
        fact += "。"
    released = [dict(top["inquiry"])] if isinstance(top.get("inquiry"), dict) else []
    return {"card": fact, "released_inquiries": released}


def build_fact_card(user_msg, recent_logs=None) -> str:
    """兼容旧调用：只返回事实卡文本。"""
    return build_fact_card_detail(user_msg, recent_logs).get("card", "")


async def retrieve_parallel(user_msg, recent_context="", recent_logs=None, turn_ts=None):
    """并行检索（后台日志/情绪回血）：逻辑脑与记忆脑互不阻塞，返回 (logic_summary, memory_result)。
    注意：原始带权重总结不再交给前台 Prompt，前台只使用 build_fact_card 的净化结果。"""
    logic_fut = asyncio.to_thread(logic_brain_summary, user_msg, recent_context, recent_logs, turn_ts)
    memory_fut = asyncio.to_thread(memory_brain_summary, user_msg, recent_context, recent_logs, turn_ts)
    logic_summary, memory_summary = await asyncio.gather(logic_fut, memory_fut)
    return logic_summary, memory_summary


# ================= 代词兜底（不抢答，不强制反问） =================
def _known_names_in_short_term(recent_logs):
    """短期窗口里能找到的已知实体名（记忆锚点 + 物理实体 + 事件摘要关键词太宽，这里只查实体名）。"""
    text = "\n".join(str(l.get("content", "")) for l in (recent_logs or []) if isinstance(l, dict))
    if not text.strip():
        return []
    names = []
    try:
        for anchor in memory_manager._state.get("anchors", {}).keys():
            if (anchor and anchor not in config.EMOTION_LABELS and len(anchor) >= 2
                    and anchor in text and anchor not in names):
                names.append(anchor)
    except Exception:
        pass
    try:
        for name in physics_manager.get_entity_names():
            if name and len(name) >= 2 and name in text and name not in names:
                names.append(name)
    except Exception:
        pass
    return names


def pronoun_fallback_detail(user_msg, recent_logs=None):
    """
    返回 {needed, source, candidates, hint, log}：
    - 若没有代词 → needed=False。
    - 若短期窗口已经能定位到已知实体（模型读窗口就能理解）→ needed=False，不注入提示、不抢答。
    - 否则按 physics → event → memory 兜底；最多给 PRONOUN_MAX_HINTS 个候选提示。
    - 永不返回强制反问句（config.PRONOUN_ALLOW_FORCE_COUNTER_QUESTION 默认 False）。
    """
    user_msg = str(user_msg or "")
    tokens = [p for p in config.PRONOUN_TOKENS if p in user_msg]
    detail = {"needed": False, "source": "", "candidates": [], "hint": "", "tokens": tokens}
    if not tokens:
        return detail

    # 第一级：短期窗口可定位 → 框架不插手，模型自己读懂上下文
    short_names = _known_names_in_short_term(recent_logs)
    if short_names:
        detail.update({"source": "short_term", "candidates": short_names[:config.PRONOUN_MAX_HINTS]})
        return detail

    recent_text = _recent_text(recent_logs, n=6)
    candidates = []

    # 第二级：人和物 → 物理世界（优先匹配当前对话里出现过的实体，匹配不到再按最近时间兜底）
    try:
        blob = f"{user_msg}\n{recent_text}"
        matched, recent_entities = [], []
        for name in physics_manager.get_entity_names():
            rec = physics_manager.lookup_entity(name)
            if not isinstance(rec, dict) or rec.get("entity_type") not in ("object", "person"):
                continue
            ts = float(rec.get("ts") or 0.0)
            recent_entities.append((ts, name))
            if len(name) >= 2 and name in blob:
                matched.append((ts, name))
        pool = matched if matched else recent_entities
        pool.sort(reverse=True)
        candidates = [n for _, n in pool[:config.PRONOUN_MAX_HINTS]]
        if candidates:
            detail.update({"needed": True, "source": "physics", "candidates": candidates})
    except Exception as e:
        print(f"[代词兜底] 物理世界查询失败（忽略）：{e}")

    # 第三级：事件 → 事件世界
    if not candidates:
        try:
            ev = event_manager.lookup_event(f"{user_msg}\n{recent_text}")
            if ev:
                candidates = [ev]
                detail.update({"needed": True, "source": "event", "candidates": candidates})
        except Exception as e:
            print(f"[代词兜底] 事件世界查询失败（忽略）：{e}")

    # 第四级：最后才查记忆图谱已知锚点
    if not candidates:
        try:
            cands = memory_manager.get_graph_anchor_candidates(
                f"{user_msg}\n{recent_text}",
                limit=config.PRONOUN_MAX_HINTS
            )
            if cands:
                candidates = cands
                detail.update({"needed": True, "source": "memory", "candidates": candidates})
        except Exception as e:
            print(f"[代词兜底] 记忆图谱查询失败（忽略）：{e}")

    if detail["candidates"]:
        names = " / ".join(str(c) for c in detail["candidates"][:config.PRONOUN_MAX_HINTS])
        # 只保留极短候选词，不再拼长段落提示
        detail["hint"] = names
    return detail

   

def pronoun_fallback(user_msg, recent_logs=None):
    """返回极短指代候选词（如“导师 / 女友”）或空串；并写 pronoun_log.jsonl。"""
    detail = pronoun_fallback_detail(user_msg, recent_logs)
    if detail.get("tokens"):
        try:
            agents.log_pronoun_result({
                "ts": tick_clock.current_tick(),
                "tokens": detail.get("tokens"),
                "needed": detail.get("needed"),
                "source_world": detail.get("source"),
                "candidates": detail.get("candidates"),
                "hint": detail.get("hint"),
                "decision": "fallback_hint" if detail.get("needed") else "defer_to_model",
            })
        except Exception:
            pass
    candidates = detail.get("candidates") or []
    if not detail.get("needed") or not candidates:
        return ""
    return " / ".join(str(c) for c in candidates[:config.PRONOUN_MAX_HINTS])
