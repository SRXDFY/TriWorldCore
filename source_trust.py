# -*- coding: utf-8 -*-
"""
source_trust.py —— 记忆防污染：来源角色硬校验 / 可信度 / 确认晋升

双通道 + 来源标记的唯一规则来源：
- 关于主人的事实：source_role == "user"（或 confirmed == True）才可信，才允许进 fact_card；
- 器灵自己的话：source_role == "persona"、confirmed == False，永不进 fact_card，只走自述旁路；
- 角色判定由代码侧拿主人原话硬校验，不轻信五格模型自己填的 source_role；
- 旧数据缺字段时按 source_ptr 反查 short_term 的 role：只有纯 user 才可信，
  含 assistant / 无法回溯一律按 mixed/persona 保守处理（不删除，只是不进事实卡）。
"""
import json
import re

import config

ROLE_USER = "user"
ROLE_PERSONA = "persona"
ROLE_MIXED = "mixed"
VALID_ROLES = (ROLE_USER, ROLE_PERSONA, ROLE_MIXED)

# 指向“主人本人/器灵本人”的指代词，不做字面出现校验
SELF_ALIASES = {"主人", "我", "你", "自己", "用户", "他", "她"}

_PUNCT_RE = re.compile(r"[\s，。！？、；：,.!?;:~～\"'“”‘’（）()【】\[\]<>《》]+")
_PTR_RE = re.compile(r"short_term\s*[:：]\s*(\d+(?:\s*,\s*\d+)*)", re.IGNORECASE)
_ROLE_MAP_CACHE = {}
_STOP_BIGRAMS = {
    "今天", "明天", "昨天", "现在", "时候", "什么", "怎么", "可以", "就是", "还是",
    "这个", "那个", "我们", "你们", "他们", "她们", "自己", "一下", "有点", "感觉",
    "真的", "不是", "没有", "知道", "记得", "主人", "一个", "然后", "但是", "所以",
    "因为", "如果", "已经", "还有", "起来", "出来", "过来", "东西", "事情", "问题",
    "最近", "刚才", "好像", "应该", "可能", "要不", "其实", "只是", "不过", "现在",
    "这样", "那样", "这种", "那种", "这里", "那里", "什么", "为什么", "怎么样",
}


# ================= 角色 / 可信度 =================
def normalize_role(value, default=ROLE_PERSONA):
    v = str(value or "").strip().lower()
    if v in VALID_ROLES:
        return v
    return default


def trust_for(role, confirmed=False):
    """user 侧 1.0；persona 侧 0.0~0.3（默认 0.2）。
    仅作诊断/预留字段：当前检索打分未把它当乘数，事实卡只放行 trusted（trust=1.0）记录。
    """
    role = normalize_role(role)
    if role == ROLE_USER or bool(confirmed):
        return 1.0
    try:
        return float(getattr(config, "SOURCE_TRUST_PERSONA", 0.2))
    except Exception:
        return 0.2


def is_trusted_role(role, confirmed=False):
    return normalize_role(role) == ROLE_USER or bool(confirmed)


def is_trusted_record(rec):
    """记录是否可进入事实卡：source_role == user 或 confirmed == True。"""
    if not isinstance(rec, dict):
        return False
    role = str(rec.get("source_role") or "").strip().lower()
    return role == ROLE_USER or bool(rec.get("confirmed"))


def is_persona_record(rec):
    if not isinstance(rec, dict):
        return False
    return normalize_role(rec.get("source_role")) == ROLE_PERSONA and not bool(rec.get("confirmed"))


def source_filter_enabled():
    return bool(getattr(config, "ENABLE_SOURCE_ROLE_FILTER", True))


# ================= source_ptr / 序号 =================
def parse_origin_seq(source_ptr):
    """从 'short_term:1,2' 解析短期日志序号列表；解析不到返回 []。"""
    if source_ptr is None:
        return []
    if isinstance(source_ptr, (list, tuple)):
        out = []
        for x in source_ptr:
            try:
                out.append(int(x))
            except Exception:
                continue
        return out
    if isinstance(source_ptr, (int, float)):
        try:
            return [int(source_ptr)]
        except Exception:
            return []
    m = _PTR_RE.search(str(source_ptr))
    if not m:
        return []
    out = []
    for part in m.group(1).split(","):
        part = part.strip()
        if part.isdigit():
            out.append(int(part))
    return out


def merge_origin_seq(existing, incoming):
    """合并起点序号（旧 + 新，去重保序），供三世界合并/更新时累积 origin_seq。"""
    out, seen = [], set()
    for seqs in (existing, incoming):
        for s in parse_origin_seq(seqs):
            if s not in seen:
                seen.add(s)
                out.append(s)
    return out


def origin_seq_of(rec):
    if not isinstance(rec, dict):
        return []
    seqs = parse_origin_seq(rec.get("origin_seq"))
    if not seqs:
        seqs = parse_origin_seq(rec.get("source_ptr"))
    return seqs


def record_matches_seqs(rec, seqs):
    """记录是否关联到给定短期序号（用于确认晋升、检索回溯）。"""
    target = set()
    for s in seqs or []:
        try:
            target.add(int(s))
        except Exception:
            continue
    if not target:
        return False
    if not isinstance(rec, dict):
        return False
    for s in origin_seq_of(rec):
        if s in target:
            return True
    # 兜底：source_ptr 文本里直接含序号
    ptr = str(rec.get("source_ptr") or "")
    for s in target:
        if re.search(r"(?<!\d)%d(?!\d)" % s, ptr):
            return True
    return False


# ================= 旧数据回溯（short_term role） =================
def _short_term_role_map():
    """读取当前短期窗口的 seq -> role 映射（按文件 mtime/size 缓存）；失败返回空 dict。"""
    global _ROLE_MAP_CACHE
    try:
        path = config.SHORT_TERM_FILE
        if not path.exists():
            return {}
        st = path.stat()
        key = (str(path), st.st_mtime_ns, st.st_size)
        cached = _ROLE_MAP_CACHE.get(key)
        if cached is not None:
            return cached
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        role_map = {}
        for log in (data.get("logs") or []):
            if isinstance(log, dict) and log.get("seq") is not None:
                role_map[int(log["seq"])] = str(log.get("role") or "")
        if len(_ROLE_MAP_CACHE) > 8:
            _ROLE_MAP_CACHE.clear()
        _ROLE_MAP_CACHE[key] = role_map
        return role_map
    except Exception:
        return {}


def _short_term_logs():
    try:
        path = config.SHORT_TERM_FILE
        if not path.exists():
            return []
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        return [l for l in (data.get("logs") or []) if isinstance(l, dict)]
    except Exception:
        return []


def resolve_role_from_source_ptr(source_ptr, role_map=None):
    """
    旧记录无 source_role 时，按 source_ptr 反查角色：
    - 只落在 user 序号 → "user"
    - 只落在 assistant 序号 → "persona"
    - 同时含 user + assistant（旧 source_ptr 固定是 short_term:user_seq,assistant_seq）→ "mixed"（不可信）
    - 序号已滚动/无法回溯 → None（调用方按 persona 保守处理）
    """
    seqs = parse_origin_seq(source_ptr)
    if not seqs:
        return None
    if role_map is None:
        role_map = _short_term_role_map()
    roles = {role_map.get(s) for s in seqs}
    roles.discard(None)
    roles.discard("")
    if not roles:
        return None
    if roles == {"user"}:
        return ROLE_USER
    if roles == {"assistant"}:
        return ROLE_PERSONA
    if "user" in roles and "assistant" in roles:
        return ROLE_MIXED
    return None


def resolve_legacy_role(source_ptr):
    """旧记录缺省角色：可回溯且纯 user 才给 user，其余一律 persona（保守）。"""
    role = resolve_role_from_source_ptr(source_ptr)
    return ROLE_USER if role == ROLE_USER else ROLE_PERSONA


# ================= 文本硬校验（拿用户原话核对，不轻信模型） =================
def _norm_text(text):
    return _PUNCT_RE.sub("", str(text or "")).lower()


def _key_tokens(text):
    t = _norm_text(text)
    tokens = set()
    for seg in re.findall(r"[\u4e00-\u9fff]+", t):
        if len(seg) < 2:
            continue
        for i in range(len(seg) - 1):
            bg = seg[i:i + 2]
            if bg not in _STOP_BIGRAMS:
                tokens.add(bg)
    for w in re.findall(r"[a-z0-9_]{2,}", t):
        tokens.add(w)
    return tokens


def is_self_ref(term):
    t = _norm_text(term)
    return t in {_norm_text(x) for x in SELF_ALIASES}


def _expand_synonyms(term):
    """同义组扩展：同簇词视为同一实体（校验侧与检索侧同源，均读 config.SYNONYM_CLUSTERS）。"""
    t = str(term or "").strip()
    if not t:
        return []
    out = [t]
    for cluster in getattr(config, "SYNONYM_CLUSTERS", []) or []:
        group = [str(x).strip() for x in cluster if str(x).strip()]
        if t in group:
            for g in group:
                if g not in out:
                    out.append(g)
    return out


def _validate_min_ratio():
    try:
        return float(getattr(config, "SOURCE_VALIDATE_MIN_RATIO", 0.3))
    except Exception:
        return 0.3


def _token_in_user(token, user_norm):
    if not token or not user_norm:
        return False
    if token in user_norm:
        return True
    for alias in _expand_synonyms(token):
        a = _norm_text(alias)
        if a and a != token and a in user_norm:
            return True
    return False


def term_in_user(term, user_norm):
    """术语（锚点）是否被用户原话支持：自指放行；原词、同义组扩展词直接命中；
    否则按二元组重合率（统一阈值 SOURCE_VALIDATE_MIN_RATIO）判定。"""
    t = _norm_text(term)
    if not t:
        return False
    if t in {_norm_text(x) for x in SELF_ALIASES}:
        return True
    if not user_norm:
        return False
    if t in user_norm:
        return True
    for alias in _expand_synonyms(term):
        a = _norm_text(alias)
        if a and a != t and a in user_norm:
            return True
    toks = _key_tokens(t)
    if not toks:
        return False
    hits = sum(1 for tok in toks if _token_in_user(tok, user_norm))
    return hits >= 1 and (hits / float(len(toks))) >= _validate_min_ratio()


def text_supported_by_user(text, user_msg, min_ratio=None):
    """一段文字（状态/摘要/内容）是否能在用户原话里找到依据（原词或同义组扩展词）。"""
    t = _norm_text(text)
    if not t:
        return False
    user_norm = _norm_text(user_msg)
    if not user_norm:
        return False
    if t in user_norm:
        return True
    ratio = _validate_min_ratio() if min_ratio is None else float(min_ratio)
    toks = _key_tokens(t)
    if not toks:
        return False
    hits = sum(1 for tok in toks if _token_in_user(tok, user_norm))
    return hits >= 1 and (hits / float(len(toks))) >= ratio


_NEG_PREFIXES = ("不", "没", "别", "未", "无", "非", "勿")


def _token_negated(token, norm_text):
    if not token or not norm_text:
        return False
    idx = norm_text.find(token)
    while idx != -1:
        prefix = norm_text[max(0, idx - 2):idx]
        if prefix and any(prefix.endswith(n) for n in _NEG_PREFIXES):
            return True
        idx = norm_text.find(token, idx + 1)
    return False


def conflicts_with_user(text, user_msg):
    """轻量矛盾判定（谓语/状态串用）：关键词在原话与产出里是否呈相反极性（否定/肯定）。
    只判“不与用户原话矛盾”，不再要求谓语逐字被原话覆盖，放行合理抽象/同义改写。
    """
    tnorm = _norm_text(text)
    unorm = _norm_text(user_msg)
    if not tnorm or not unorm:
        return False
    for tok in _key_tokens(text):
        if not _token_in_user(tok, unorm):
            continue
        if _token_negated(tok, tnorm) != _token_negated(tok, unorm):
            return True
    return False


# ================= 明确确认 / 晋升 =================
_CONFIRM_STRONG = (
    "就按你说的", "按你说的办", "按你说的来", "按这个来", "就按这个", "照你说的",
    "照这个来", "把那个拿来", "把那个给我", "听你的", "就这么办", "就这么定了",
    "就照这个", "按你刚才说的", "你刚才说的对", "按这个做", "照这个做", "按你说的做",
)
_CONFIRM_NEG = (
    "不对", "不是", "不行", "不可以", "不要", "不用", "错了", "算了", "没让你",
    "别再", "别去", "别这样", "别催", "别说", "别乱", "别问", "别管", "别动", "别闹",
)
# 单字“别”只在句首或标点后的独立祈使位置判否定；“特别/别的/识别/区别/级别”不算否定
_NEG_BIE_RE = re.compile(r"(?:^|[，,。；;：:！!？?\s])别")


def is_explicit_confirmation(text):
    """主人是否在明确肯定 / 承接 / 执行上一轮器灵的说法。"""
    t = _norm_text(text)
    if not t:
        return False
    raw_text = str(text or "").strip()
    if any(neg in t for neg in _CONFIRM_NEG):
        return False
    if _NEG_BIE_RE.search(raw_text):
        return False
    if any(p in t for p in _CONFIRM_STRONG):
        return True
    # 短肯定句（≤12 字）才按语气词判首字，避免“好的，我今天……”误晋升
    raw = raw_text
    if len(raw) <= 12:
        if re.match(r"^(对|是|嗯|行|好|可以|没错|中|成)", t):
            return True
    return False


def confirmation_follows(assistant_seq):
    """检查短期窗口里紧跟在 assistant_seq 后的用户原话是否为明确确认。
    仅作诊断/测试辅助：主链路晋升已收敛到 app.py 的 promote_previous_turn 单一入口。
    """
    try:
        seq = int(assistant_seq)
    except Exception:
        return False
    for log in _short_term_logs():
        try:
            if int(log.get("seq", -1)) == seq + 1 and log.get("role") == "user":
                return is_explicit_confirmation(log.get("content", ""))
        except Exception:
            continue
    return False


def promote_previous_turn(prev_assistant_seq, turn_ts=None, user_msg=""):
    """
    主人明确确认上一轮时，把关联的 persona 记录晋升为 confirmed=True / source_role=user。
    返回各世界晋升条数；异常吞掉只返回 {}，不影响主链路。
    """
    try:
        seq = int(prev_assistant_seq)
    except Exception:
        return {}
    if not source_filter_enabled() or not is_explicit_confirmation(user_msg):
        return {}
    result = {"memory": 0, "physics": 0, "event": 0, "self_notes": 0}
    try:
        import persona_self_notes
        result["self_notes"] = persona_self_notes.promote_notes([seq], turn_ts=turn_ts)
    except Exception as e:
        print(f"[来源晋升] 自述标记失败（忽略）：{e}")
    try:
        import memory_manager
        result["memory"] = memory_manager.promote_persona_records([seq], turn_ts=turn_ts)
    except Exception as e:
        print(f"[来源晋升] 记忆晋升失败（忽略）：{e}")
    try:
        from physics_world import physics_manager
        result["physics"] = physics_manager.promote_persona_records([seq], turn_ts=turn_ts)
    except Exception as e:
        print(f"[来源晋升] 物理晋升失败（忽略）：{e}")
    try:
        from event_world import event_manager
        result["event"] = event_manager.promote_persona_records([seq], turn_ts=turn_ts)
    except Exception as e:
        print(f"[来源晋升] 事件晋升失败（忽略）：{e}")
    return result
