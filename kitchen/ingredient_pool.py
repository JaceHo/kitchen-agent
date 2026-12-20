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

SOURCE_LABELS = {"camera": "相机", "phone": "手机", "voice": "口述"}
SOURCE_ORDER = ("camera", "phone", "voice")


def source_label(src: str) -> str:
    return SOURCE_LABELS.get(str(src), str(src))


def _canonical_names(names) -> list[str]:
    """归一化去重（别名→标准名），过滤空串；保持输入顺序。"""
    if isinstance(names, str):
        names = [names]
    if not names:
        return []
    cleaned = [str(x).strip() for x in names if str(x).strip()]
    return cooking.merge_inventory(cleaned)


class IngredientPool:
    """统一食材池：name -> {sources}，excluded 里的条目用户主动去掉了。"""

    def __init__(self, items: list[str] | None = None, *,
                 sources: dict[str, list[str]] | None = None,
                 excluded: list[str] | None = None):
        self._order: list[str] = []
        self._sources: dict[str, set[str]] = {}
        self._excluded: set[str] = set()
        for src, names in (sources or {}).items():
            self.add(names, src)
        if items:
            self.add(items, "camera")
        for name in _canonical_names(excluded or []):
            if name in self._sources:
                self._excluded.add(name)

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
        key = next((n for n in self._order if n == name), None)
        if key is None:
            canon = _canonical_names([name])
            key = canon[0] if canon and canon[0] in self._sources else None
        if key is None:
            return None
        if key in self._excluded:
            self._excluded.remove(key)
            return True
        self._excluded.add(key)
        return False

    def remove(self, name: str) -> bool:
        """用户点掉某样（幂等）；未知条目 False。"""
        key = name if name in self._sources else None
        if key is None:
            canon = _canonical_names([name])
            key = canon[0] if canon and canon[0] in self._sources else None
        if key is None:
            return False
        self._excluded.add(key)
        return True

    def restore(self, name: str) -> bool:
        if name in self._excluded:
            self._excluded.remove(name)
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
        return name in self._excluded

    def sources_of(self, name: str) -> list[str]:
        srcs = self._sources.get(name) or set()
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
_SPLIT_RE = None


def _split_spoken(text: str) -> list[str]:
    """按标点/并列连接词切分句；连接词只切不吞，保留「还有」给词表扫描。"""
    import re
    global _SPLIT_RE
    if _SPLIT_RE is None:
        _SPLIT_RE = re.compile(r"[，,、；;/。.!！?？\s]+|以及|外加|另外|还有|和|跟|与|及|加上")
    return [s for s in _SPLIT_RE.split(str(text or "")) if s and s.strip()]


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


def parse_spoken_ingredients(text: str) -> list[str]:
    """解析随口说的食材：支持「还有西红柿、鸡蛋」「两个土豆和一点青菜」。

    - 词表命中才算（白名单 + 菜谱库 needs），方言/英文经 cooking._norm 归一；
    - 否定分句（没有鸡蛋/不要青菜）整段跳过；
    - 输出标准名去重保序；无命中返回 []（不猜）。
    """
    vocab, singles, max_len = _spoken_vocab()
    out: list[str] = []

    def _push(name: str) -> None:
        c = cooking._norm(name)
        if c and c not in out:
            out.append(c)

    for seg in _split_spoken(text):
        seg = seg.strip().lower()
        if not seg:
            continue
        # 去语气/量词头尾，只用于单字整段判断；多字靠子串词表扫描
        core = seg
        for p in ("还有", "家里有", "家里还有", "冰箱里有", "冰箱里还有", "有", "嗯", "那个"):
            if core.startswith(p):
                core = core[len(p):]
        core = core.strip(" 了呀啊吧呢哦的点儿")
        if not core:
            continue
        if any(core.startswith(p) for p in _NEG_PREFIX):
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
