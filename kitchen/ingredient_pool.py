#!/usr/bin/env python3
"""统一食材池（相机实时 + 手机补图 + 随口说）—— 带来源、可核对、用户确认后才用。

修的是交互闭环而不是显示层：此前相机重拍会覆盖食材、手机补图和口述各走各的、
扫完直接推荐（用户没机会把误识别或已用完的食材拿掉）。本模块是纯逻辑层：
- `IngredientPool`：按标准名归一合并，保留每样食材的来源集合（camera/phone/voice），
  支持用户在确认页点掉/恢复某样；被用户点掉的不会被相机/手机/口述重新激活；
- `parse_spoken_ingredients`：把「还有西红柿、鸡蛋，一点青菜」这类随口说解析成
  标准食材（词表来自 cooking 白名单 + 菜谱库 needs，方言/英文别名经 cooking._norm 归一）；
  否定分句（「没有鸡蛋」）不加入；没听出食材就返回空列表，不猜不凑数。
无硬件依赖，dev 与板端共用。
"""
from __future__ import annotations

from functools import lru_cache

from . import cooking

SOURCE_LABELS = {"camera": "相机", "phone": "手机", "voice": "口述",
                 "manual": "手动", "pool": "手动", "photo": "照片",
                 "board": "设备", "admin": "管理台"}
SOURCE_ORDER = ("camera", "phone", "voice", "manual", "pool", "photo",
                "board", "admin")


def source_label(src: str) -> str:
    return SOURCE_LABELS.get(str(src), str(src))


def _canonical_names(names) -> list[str]:
    """归一化去重（别名→标准名），过滤空串/非字符串脏值；保持输入顺序。

    旧实现 str(x) 包装把 None 变成「None」再归一成假食材 none，且 names 为
    非可迭代标量（5）时直接 TypeError 打崩相机/语音写入。
    """
    if isinstance(names, str):
        names = [names]
    elif isinstance(names, (list, tuple, set)):
        names = list(names)
    else:
        return []
    cleaned = [x.strip() for x in names
               if isinstance(x, str) and x.strip()]
    return cooking.merge_inventory(cleaned)


class IngredientPool:
    """统一食材池：name -> {sources}，excluded 里的条目用户主动去掉了。"""

    def __init__(self, items: list[str] | None = None, *,
                 sources: dict[str, list[str]] | None = None,
                 excluded: list[str] | None = None):
        self._order: list[str] = []
        self._sources: dict[str, set[str]] = {}
        self._excluded: set[str] = set()
        if isinstance(sources, dict):
            for src, names in sources.items():
                self.add(names, src)
        if items:
            self.add(items, "camera")
        for name in _canonical_names(excluded or []):
            if name in self._sources:
                self._excluded.add(name)

    def _resolve(self, name) -> str | None:
        """把别名/带空白/脏输入归一到池内标准键；未知返回 None。"""
        if not isinstance(name, str):
            return None
        if name in self._sources:
            return name
        canon = _canonical_names([name])
        if canon and canon[0] in self._sources:
            return canon[0]
        return None

    # ------------------------------------------------------------ 写入
    def add(self, names, source: str) -> list[str]:
        """并入来源；返回本次新进入池且未被用户点掉的食材（用于提示/埋点）。"""
        src = str(source or "").strip() or "unknown"
        added: list[str] = []
        for name in _canonical_names(names):
            if name not in self._sources:
                self._sources[name] = set()
                self._order.append(name)
                if name not in self._excluded:
                    added.append(name)
            self._sources[name].add(src)
        return added

    def toggle(self, name: str) -> bool | None:
        """点一下食材：启用 ↔ 用户点掉；返回切换后的启用状态。未知条目 None。"""
        key = self._resolve(name)
        if key is None:
            return None
        if key in self._excluded:
            self._excluded.remove(key)
            return True
        self._excluded.add(key)
        return False

    def remove(self, name: str) -> bool:
        """用户点掉某样（幂等）；未知条目 False。"""
        key = self._resolve(name)
        if key is None:
            return False
        self._excluded.add(key)
        return True

    def restore(self, name: str) -> bool:
        key = self._resolve(name)
        if key is not None and key in self._excluded:
            self._excluded.remove(key)
            return True
        return False

    def clear(self) -> None:
        self._order.clear()
        self._sources.clear()
        self._excluded.clear()

    # ------------------------------------------------------------ 读取
    def all_names(self) -> list[str]:
        return list(self._order)

    def active_names(self) -> list[str]:
        return [n for n in self._order if n not in self._excluded]

    def excluded_names(self) -> list[str]:
        return [n for n in self._order if n in self._excluded]

    def is_excluded(self, name: str) -> bool:
        key = self._resolve(name)
        return key is not None and key in self._excluded

    def sources_of(self, name: str) -> list[str]:
        key = self._resolve(name)
        srcs = (self._sources.get(key) or set()) if key is not None else set()
        orderd = [s for s in SOURCE_ORDER if s in srcs]
        orderd.extend(sorted(s for s in srcs if s not in SOURCE_ORDER))
        return orderd

    def source_text(self, name: str) -> str:
        return "+".join(source_label(s) for s in self.sources_of(name))

    def source_counts(self) -> dict[str, int]:
        counts = {s: 0 for s in SOURCE_ORDER}
        for n in self.active_names():
            for s in self._sources.get(n, set()):
                counts[s] = counts.get(s, 0) + 1
        return counts

    def source_summary(self) -> str:
        counts = self.source_counts()
        parts = [f"{source_label(s)}{counts[s]}" for s in SOURCE_ORDER if counts.get(s)]
        parts.extend(f"{source_label(s)}{v}" for s, v in sorted(counts.items())
                     if s not in SOURCE_ORDER and v)
        return " · ".join(parts)

    def snapshot(self) -> dict:
        return {
            "items": [{"name": n, "sources": self.sources_of(n),
                       "excluded": n in self._excluded} for n in self._order],
            "active": self.active_names(),
            "excluded": self.excluded_names(),
        }


# ---------------------------------------------------------------- 随口说解析
_NEG_PREFIX = ("没有", "没", "不要", "不用", "不想", "别", "不")
_CLAUSE_RE = None
_ITEM_RE = None
_NEG_RE = None
_NEG_TAIL_RE = None


def _split_clauses(text: str) -> list[str]:
    """先按标点/独立分句词切句；否定词作用在整个分句上。

    旧实现先按「和/、」拆成词段再判断否定，导致「没有西红柿和鸡蛋」只跳过
    西红柿、把鸡蛋当肯定食材加入（否定作用域被连接词截断）。
    「还有」视为新分句（「没有西红柿，还有鸡蛋」里的鸡蛋是肯定项）。
    """
    import re
    global _CLAUSE_RE
    if _CLAUSE_RE is None:
        # 转折词/「只有」开启新的肯定分句：「没有西红柿但是有鸡蛋」
        # 不能因为否定词在整句开头就把后面的鸡蛋一起丢掉。
        _CLAUSE_RE = re.compile(
            r"[，,；;。.!！?？\n]+|但是|但|不过|可是|然而|还有|另外|外加|只有")
    return [s for s in _CLAUSE_RE.split(str(text or "")) if s and s.strip()]


# 口述主语/场景头：家里、冰箱、厨房柜/橱柜/柜子都是常见来源；
# 必须连同「里」一起先剥掉，否则「橱柜里没有面条」绕过否定判断被当成肯定食材。
_SUBJECT_LEADS = ("我们家里", "我家里", "我家", "我们", "咱们", "我",
                  "冰箱里面", "冰箱里", "厨房柜里面", "厨房柜里",
                  "橱柜里面", "橱柜里", "柜子里面", "柜子里",
                  "厨房里", "家里", "冰箱", "厨房柜", "橱柜", "柜子")
_INGREDIENT_LEADS = ("还有", "家里有", "家里还有", "冰箱里有", "冰箱里还有",
                     "厨房柜里有", "厨房柜里还有", "橱柜里有", "橱柜里还有",
                     "柜子里有", "柜子里还有", "有", "嗯", "那个")


def _strip_leads(text: str) -> str:
    """剥掉口语句首主语与垫词（「我家」「我」「有」「嗯」…），用于否定判断。"""
    s = str(text or "").strip()
    changed = True
    while changed and s:
        changed = False
        for p in _SUBJECT_LEADS + _INGREDIENT_LEADS:
            if s.startswith(p):
                s = s[len(p):].strip()
                changed = True
                break
    return s.strip(" 了呀啊吧呢哦的点儿")


def _split_spoken(text: str) -> list[str]:
    """在肯定分句内按顿号/并列连接词切出单个食材短语。"""
    import re
    global _ITEM_RE
    if _ITEM_RE is None:
        _ITEM_RE = re.compile(r"[、/\s]+|以及|和|跟|与|及|加上")
    return [s for s in _ITEM_RE.split(str(text or "")) if s and s.strip()]


@lru_cache(maxsize=1)
def _spoken_vocab() -> tuple[dict[str, str], set[str], int]:
    """(词表 raw→canonical, 单字白名单, 最长词长)。"""
    names: list[str] = []
    for group in cooking.COMMON_INGREDIENTS.values():
        names.extend(group)
    names.extend(cooking.PANTRY)
    names.extend(cooking.INGREDIENT_ALIASES.keys())
    names.extend(cooking.INGREDIENT_ALIASES.values())
    for r in cooking.load_recipes():
        names.extend(r.get("needs") or [])
    vocab: dict[str, str] = {}
    singles: set[str] = set()
    for raw in names:
        s = str(raw or "").strip().lower()
        if not s:
            continue
        canon = cooking._norm(s)
        if len(s) == 1:
            singles.add(canon)
        else:
            vocab.setdefault(s, canon)
            vocab.setdefault(canon, canon)
    max_len = max([len(k) for k in vocab] or [0])
    return vocab, singles, max_len


def _extract_spoken_names(fragment: str) -> list[str]:
    """从一段已确认是肯定语气的文本里扫描标准食材名（不猜未知词）。"""
    vocab, singles, max_len = _spoken_vocab()
    out: list[str] = []

    def _push(name: str) -> None:
        c = cooking._norm(name)
        if c and c not in out:
            out.append(c)

    for seg in _split_spoken(fragment):
        seg = seg.strip().lower()
        if not seg:
            continue
        core = _strip_leads(seg)
        if not core or _NEG_RE.match(core):
            continue
        if core in singles:
            _push(core)
            continue
        i, n = 0, len(seg)
        while i < n:
            hit = None
            for ln in range(min(max_len, n - i), 1, -1):
                term = seg[i:i + ln]
                if term in vocab:
                    hit = (term, vocab[term])
                    break
            if hit:
                _push(hit[1])
                i += len(hit[0])
            else:
                i += 1
    return out


def parse_spoken_ingredients(text: str) -> list[str]:
    """解析随口说的食材：支持「还有西红柿、鸡蛋」「两个土豆和一点青菜」。

    - 词表命中才算（白名单 + 菜谱库 needs），方言/英文经 cooking._norm 归一；
    - 否定分句（没有鸡蛋/不要青菜）整段跳过，连接词「和/、」不截断否定作用域；
    - 输出标准名去重保序；无命中返回 []（不猜）。
    """
    import re
    global _NEG_RE, _NEG_TAIL_RE
    if _NEG_RE is None:
        _NEG_RE = re.compile(r"^(?:也|都|还)?(?:没有|没|不要|不用|不想|别|不)")
    if _NEG_TAIL_RE is None:
        _NEG_TAIL_RE = re.compile(r"(?:也|都|还)?(?:没有|没|没了|不要|不用)$")
    vocab, singles, max_len = _spoken_vocab()
    out: list[str] = []

    def _push(name: str) -> None:
        c = cooking._norm(name)
        if c and c not in out:
            out.append(c)

    for clause in _split_clauses(text):
        clause = clause.strip().lower()
        if not clause:
            continue
        # 先剥主语/语气量词头尾，再做分句级否定判断
        probe = _strip_leads(clause)
        if not probe or _NEG_RE.match(probe) or _NEG_TAIL_RE.search(probe):
            continue
        for seg in _split_spoken(clause):
            seg = seg.strip().lower()
            if not seg:
                continue
            # 去主语/语气/量词头尾，只用于单字整段判断；多字靠子串词表扫描
            core = _strip_leads(seg)
            if not core or _NEG_RE.match(core):
                continue
            if core in singles:
                _push(core)
                continue
            i = 0
            n = len(seg)
            matched_any = False
            while i < n:
                hit = None
                for ln in range(min(max_len, n - i), 1, -1):
                    term = seg[i:i + ln]
                    if term in vocab:
                        hit = (term, vocab[term])
                        break
                if hit:
                    _push(hit[1])
                    matched_any = True
                    i += len(hit[0])
                else:
                    i += 1
            # 段内没有任何词表命中：不猜（可能是闲聊/没听清）
            _ = matched_any
    return out


def parse_spoken_removals(text: str) -> list[str]:
    """解析随口纠正里「没有/不要/去掉」的已知食材（标准名，去重保序）。

    例：「没有西红柿和鸡蛋」→ ["西红柿", "鸡蛋"]；「西红柿没有了」→ ["西红柿"]；
    「不要第一个」等非食材否定句返回 []，不猜、不影响选菜语义。
    """
    import re
    global _NEG_RE, _NEG_TAIL_RE
    if _NEG_RE is None:
        _NEG_RE = re.compile(r"^(?:也|都|还)?(?:没有|没|不要|不用|不想|别|不)")
    if _NEG_TAIL_RE is None:
        _NEG_TAIL_RE = re.compile(r"(?:也|都|还)?(?:没有|没|没了|不要|不用)$")
    out: list[str] = []
    for clause in _split_clauses(text):
        clause = clause.strip().lower()
        if not clause:
            continue
        probe = _strip_leads(clause)
        if not probe:
            continue
        rest = None
        m = _NEG_RE.match(probe)
        if m:
            rest = probe[m.end():].strip(" 了呀啊吧呢哦的点儿")
        else:
            tm = _NEG_TAIL_RE.search(probe)
            if tm:
                rest = probe[:tm.start()].strip(" 了呀啊吧呢哦的点儿")
        if not rest:
            continue
        for name in _extract_spoken_names(rest):
            if name and name not in out:
                out.append(name)
    return out
