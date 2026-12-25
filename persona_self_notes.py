# -*- coding: utf-8 -*-
"""
persona_self_notes.py —— 器灵自述旁路（承诺 / 自我设定 / 立场态度）

定位：
- 只保存“器灵自己说过的话/立场/承诺”，用于保持前后口吻与态度一致；
- 独立落盘 persona_self_notes.jsonl（追加写 + 启动重放），绝不写主人事实图谱/物理/事件主表；
- 注入时明确标注为“自述/立场，不是事实证据”，绝不以“你记得……”形式回流；
- 不参与事实卡、不参与反转降养老、不参与 tick 巡检状态机。
"""
import hashlib
import json
import re
import threading
from pathlib import Path

import config
import source_trust

_LOCK = threading.RLock()
_KINDS = ("promise", "self_setting", "stance")
_KIND_LABEL = {
    "promise": "你自己答应过",
    "self_setting": "你自己的设定",
    "stance": "你自己的立场",
}

_PATTERNS = (
    ("promise", re.compile(r"(我答应|我保证|我承诺|说好了|我以后不|以后我不|我不会再|下次不|我不再)")),
    ("self_setting", re.compile(r"(我怕|我最怕|我喜欢|我不喜欢|我讨厌|我记性|我习惯|我其实)")),
    ("stance", re.compile(r"(我觉得|我认为|我支持|我反对|我赞成|我希望)")),
)

_SENT_SPLIT_RE = re.compile(r"[。！？!?；;\n]+")


def _file_path():
    return Path(getattr(config, "PERSONA_SELF_NOTES_FILE",
                        config.MEMORY_DIR / "persona_self_notes.jsonl"))


def _norm_text(text):
    return re.sub(r"[\s，。！？、；：,.!?;:…~～\"'“”‘’（）()]+", "", str(text or "")).lower()


def _note_hash(text):
    return hashlib.md5(_norm_text(text).encode("utf-8")).hexdigest()[:12]


def _note_limit():
    try:
        return int(getattr(config, "SELF_NOTE_MAX_CHARS", 40))
    except Exception:
        return 40


def _starts_with_self(text):
    s = re.sub(r"^[（(][^）)]{0,12}[）)]\s*", "", str(text or "").strip())
    return s.startswith("我")


def _note_text_ok(text):
    s = str(text or "").strip()
    if not s or len(s) > _note_limit():
        return False
    if not _starts_with_self(s):
        return False
    bad = getattr(config, "SELF_NOTE_BAD_MARKERS", ())
    if any(m and m in s for m in bad):
        return False
    return True


def _note_is_valid(note):
    if not isinstance(note, dict):
        return False
    if note.get("kind") not in _KINDS:
        return False
    return _note_text_ok(note.get("text") or "")


def _clean_text(text, limit=None):
    limit = _note_limit() if limit is None else int(limit)
    s = str(text or "").strip().strip("，,。；;：:")
    s = re.sub(r"\s+", " ", s)
    return s[:limit]


def _classify(text):
    for kind, pat in _PATTERNS:
        if pat.search(text or ""):
            return kind
    return ""


def load_notes(limit=None):
    path = _file_path()
    if not path.exists():
        return []
    notes = []
    try:
        with open(path, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    rec = json.loads(line)
                except Exception:
                    continue
                if isinstance(rec, dict) and rec.get("text"):
                    notes.append(rec)
    except Exception as e:
        print(f"[自述旁路] 读取失败：{e}")
        return []
    if limit:
        notes = notes[-int(limit):]
    return notes


def _append(rec):
    path = _file_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a", encoding="utf-8") as f:
        f.write(json.dumps(rec, ensure_ascii=False) + "\n")


def append_note(kind, text, said_at_tick, source_ptr="", seq=None):
    """追加一条自述；同文本去重。返回是否新增。"""
    if not getattr(config, "ENABLE_SELF_CARD_CHANNEL", True):
        return False
    kind = kind if kind in _KINDS else (_classify(text) or "stance")
    text = _clean_text(text)
    if not _note_text_ok(text):
        return False
    if not text:
        return False
    h = _note_hash(text)
    with _LOCK:
        recent = load_notes(limit=200)
        if any((n.get("hash") or _note_hash(n.get("text", ""))) == h for n in recent):
            return False
        rec = {
            "kind": kind,
            "text": text,
            "hash": h,
            "said_at_tick": int(said_at_tick) if said_at_tick is not None else 0,
            "last_consistent_tick": int(said_at_tick) if said_at_tick is not None else 0,
            "confirmed": False,
            "seq": seq,
            "source_ptr": str(source_ptr or ""),
            "origin_seq": source_trust.parse_origin_seq(source_ptr if source_ptr else seq),
        }
        try:
            _append(rec)
        except Exception as e:
            print(f"[自述旁路] 写入失败：{e}")
            return False
    return True


def extract_from_turn(assistant_msg, persona_memory_lines=None, turn_ts=None, source_ptr="", seq=None):
    """
    从器灵本轮原话 + 五格中属于器灵侧的 memory 行里提炼自述条目。
    只入库承诺/自我设定/立场三类，不抽任何“关于主人的事实”。
    返回新增条数。
    """
    if not getattr(config, "ENABLE_SELF_CARD_CHANNEL", True):
        return 0
    added = 0
    # 1) 器灵原话逐句匹配
    for sent in _SENT_SPLIT_RE.split(str(assistant_msg or "")):
        sent = _clean_text(sent)
        if not sent or len(sent) < 3 or len(sent) > _note_limit():
            continue
        if not _note_text_ok(sent):
            continue
        kind = _classify(sent)
        if not kind:
            continue
        if append_note(kind, sent, turn_ts, source_ptr=source_ptr, seq=seq):
            added += 1
        if added >= 3:
            break
    # 2) 不再从五格 memory 的器灵侧行抓自述：旧路径会把器灵的复述/长建议句带入 self_card，
    #    统一为只从器灵原话严格模式抽（persona_memory_lines 参数仅保留兼容签名）。
    return added


def promote_notes(seqs, turn_ts=None):
    """主人明确确认后，把关联自述标记 confirmed（只影响自述可信标记，不变事实）。"""
    target = set()
    for s in seqs or []:
        try:
            target.add(int(s))
        except Exception:
            continue
    if not target:
        return 0
    path = _file_path()
    if not path.exists():
        return 0
    changed = 0
    out = []
    with _LOCK:
        try:
            with open(path, "r", encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        rec = json.loads(line)
                    except Exception:
                        continue
                    if isinstance(rec, dict) and not rec.get("confirmed"):
                        if any(s in target for s in (rec.get("origin_seq") or [])) or rec.get("seq") in target:
                            rec["confirmed"] = True
                            rec["last_consistent_tick"] = int(turn_ts) if turn_ts is not None else rec.get("last_consistent_tick", 0)
                            changed += 1
                    out.append(rec)
            if changed:
                tmp = path.with_suffix(".jsonl.tmp")
                with open(tmp, "w", encoding="utf-8") as f:
                    for rec in out:
                        f.write(json.dumps(rec, ensure_ascii=False) + "\n")
                tmp.replace(path)
        except Exception as e:
            print(f"[自述旁路] 晋升写回失败：{e}")
            return 0
    return changed


def _relevance_score(note, user_msg):
    text = str(note.get("text") or "")
    user = str(user_msg or "")
    if not user:
        return 0.0
    score = 0.0
    toks = source_trust._key_tokens(user)
    for tok in toks:
        if tok in text:
            score += 1.0
    return score


def build_self_card(user_msg=""):
    """
    组装注入人格 Prompt 的 persona_self_card 槽位文本：
    - 只取最相关的 1~2 条（容量上限，防撑胖 Prompt）；
    - 明确标注“自述/立场，不是事实证据”；
    - 措辞用“你自己……”，禁止“你记得你答应过……”。
    """
    if not getattr(config, "ENABLE_SELF_CARD_CHANNEL", True):
        return ""
    notes = load_notes(limit=int(getattr(config, "SELF_NOTES_MAX_KEEP", 300)))
    if not notes:
        return ""
    max_items = int(getattr(config, "SELF_CARD_MAX_ITEMS", 2))
    scored = []
    for idx, n in enumerate(notes):
        if not _note_is_valid(n):
            continue
        sc = _relevance_score(n, user_msg)
        # 相关度优先，其次新近度
        scored.append((sc, idx, n))
    scored.sort(key=lambda x: (x[0], x[1]), reverse=True)
    picked = [n for sc, _, n in scored[:max_items]]
    if not picked:
        return ""
    lines = []
    for n in picked:
        kind = n.get("kind") if n.get("kind") in _KINDS else "stance"
        text = _clean_text(n.get("text") or "", _note_limit())
        if not text or not _note_text_ok(text):
            continue
        lines.append(f"- {_KIND_LABEL[kind]}：{text}（本轮保持前后一致）")
    if not lines:
        return ""
    header = ("【你自己的自述与立场（自述/立场，不是事实证据；仅用于保持口吻与态度一致，"
              "不要当作关于主人的事实向主人复述，也不要用回忆口吻开头）】")
    body = "\n".join(lines)
    max_chars = int(getattr(config, "SELF_CARD_MAX_CHARS", 160))
    return (header + "\n" + body)[:max_chars]
