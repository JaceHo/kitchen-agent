#!/usr/bin/env python3
"""轻量关系索引：similar dish + ingredient substitute（普通 dict，无向量库/图库）。

P1-A/B 的确定性内核：
- 启动时从 `recipes.json` 构建 `dish_ingredients` / `dish_tags` /
  `by_ingredient` / `cooccur` 四个普通 dict；
- `similar()`：0.75 * 食材 Jaccard + 0.25 * 标签 Jaccard，要求至少共享 1 样食材，
  先过滤当前菜 / 已看过 / 忌口，再按「相似度 → 当前食材缺料数 → 耗时 → 菜名」排序；
- `substitutes()`：只在 `nutrition_data.FOODS` 同一 coarse group 内找候选，
  分数为该食材在本地菜谱中的共现比例；只做搭配建议，不做营养等价承诺。

纯本地、无网络、无后台进程、无随机性；不修改 recipes.json，也不替代
`cooking.recommend()` 的初始推荐算法。
"""
from __future__ import annotations

from collections import Counter
from typing import Iterable

from . import cooking
from . import nutrition_data as nd

GROUP_LABELS = {
    "veg": "蔬菜",
    "fruit": "水果",
    "animal": "肉蛋水产",
    "soy_nuts": "豆制品/坚果",
    "grain": "主食",
    "tuber": "根茎",
    "other": "其他",
}
DEFAULT_LIMIT = 3
SIM_INGREDIENT_WEIGHT = 0.75
SIM_TAG_WEIGHT = 0.25


def _as_names(raw, *, split_commas: bool = False) -> list[str]:
    """把单值 / 容器 / 字符串统一成去重保序的名字列表（脏输入不炸）。"""
    if raw is None:
        return []
    if isinstance(raw, str):
        items = raw.replace("，", ",").split(",") if split_commas else [raw]
    elif isinstance(raw, (list, tuple, set)):
        items = list(raw)
    else:
        return []
    out: list[str] = []
    for item in items:
        if item is None:
            continue
        s = str(item).strip()
        if s and s not in out:
            out.append(s)
    return out


def _norm_ingredient(raw) -> str:
    return cooking.normalize_ingredient(raw)


def _safe_int(raw, default: int = 0) -> int:
    if isinstance(raw, bool):
        return default
    try:
        return int(raw)
    except (TypeError, ValueError, OverflowError):
        return default


def _safe_limit(raw, default: int = DEFAULT_LIMIT) -> int:
    return max(0, _safe_int(raw, default))


def _jaccard(a: set[str], b: set[str]) -> float:
    if not a or not b:
        return 0.0
    return len(a & b) / float(len(a | b))


def _group_of(ingredient: str) -> str:
    info = nd.FOODS.get(ingredient)
    if isinstance(info, dict):
        return str(info.get("group") or "")
    return ""


class RelationIndex:
    """158 道菜规模下的内存关系索引；所有结果可复算、顺序确定。"""

    def __init__(self, recipes: list[dict] | None = None):
        rows = recipes if recipes is not None else cooking.load_recipes()
        self._recipes: list[dict] = []
        self._by_name: dict[str, dict] = {}
        self._dish_ingredients: dict[str, frozenset[str]] = {}
        self._dish_tags: dict[str, frozenset[str]] = {}
        self._by_ingredient: dict[str, list[str]] = {}
        self._cooccur: dict[str, Counter] = {}
        self._ingredient_display: dict[str, str] = {}
        # 预计算条目：查询热路径只做集合交并，不再重复归一/拼串（板端 <5ms 关键）
        self._entries: list[tuple] = []
        self._entry_by_name: dict[str, tuple] = {}
        self._build(rows)

    # ------------------------------------------------------------ 构建
    def _build(self, rows) -> None:
        by_ing: dict[str, set[str]] = {}
        co: dict[str, Counter] = {}
        entries: list[tuple] = []
        for row in rows if isinstance(rows, (list, tuple)) else []:
            if not isinstance(row, dict):
                continue
            name = str(row.get("name") or "").strip()
            if not name or name in self._by_name:
                continue
            dish = dict(row)
            self._recipes.append(dish)
            self._by_name[name] = dish
            ings = []
            needs_orig = []
            needs_norm = []
            seen = set()
            for raw in _as_names(row.get("needs")):
                n = _norm_ingredient(raw)
                if not n or n in seen:
                    continue
                seen.add(n)
                ings.append(n)
                needs_orig.append(raw)
                needs_norm.append(n)
                self._ingredient_display.setdefault(n, raw)
            tags_tuple = tuple(_as_names(row.get("tags")))
            tags = set(tags_tuple)
            ings_fs = frozenset(ings)
            tags_fs = frozenset(tags)
            mins = max(0, _safe_int(row.get("mins"), 0))
            steps = [str(x) for x in (row.get("steps") or [])]
            hay = " ".join([name] + needs_orig + steps).lower()
            entry = (name, ings_fs, tags_fs, tags_tuple, mins,
                     tuple(needs_orig), tuple(needs_norm), hay)
            entries.append(entry)
            self._dish_ingredients[name] = ings_fs
            self._dish_tags[name] = tags_fs
            for ing in ings:
                by_ing.setdefault(ing, set()).add(name)
                c = co.setdefault(ing, Counter())
                for other in ings:
                    if other != ing:
                        c[other] += 1
        self._entries = sorted(entries, key=lambda e: e[0])
        self._entry_by_name = {e[0]: e for e in self._entries}
        self._by_ingredient = {
            ing: sorted(names) for ing, names in by_ing.items()
        }
        self._cooccur = co

    @property
    def recipe_count(self) -> int:
        return len(self._recipes)

    def get_recipe(self, name) -> dict | None:
        """按菜名取索引里的菜谱副本引用（不存在返回 None，不抛异常）。"""
        row = self._by_name.get(str(name or "").strip())
        return row if isinstance(row, dict) else None

    def describe(self) -> dict:
        """索引健康/规模摘要（供评测与调试；不含路径或用户数据）。"""
        return {
            "recipe_count": len(self._recipes),
            "ingredient_count": len(self._by_ingredient),
            "dish_ingredients": len(self._dish_ingredients),
            "dish_tags": len(self._dish_tags),
            "postings": sum(len(v) for v in self._by_ingredient.values()),
            "cooccur_pairs": sum(len(v) for v in self._cooccur.values()),
            "scoring": {
                "ingredient_weight": SIM_INGREDIENT_WEIGHT,
                "tag_weight": SIM_TAG_WEIGHT,
                "requires_shared_ingredient": True,
            },
            "uses_network": False,
            "uses_vector_db": False,
        }

    # ------------------------------------------------------------ 内部工具
    def _resolve_dish(self, dish) -> dict | None:
        if isinstance(dish, str):
            row = self._by_name.get(dish.strip())
            return row if isinstance(row, dict) else None
        if isinstance(dish, dict):
            name = str(dish.get("name") or "").strip()
            if name and name in self._by_name:
                return self._by_name[name]
            # 允许传入库外/临时推荐 dict：只要带 needs 就能计算，但不返回自己
            if name and isinstance(dish.get("needs"), (list, tuple)):
                return dish
        return None

    @staticmethod
    def _avoid_blocks(dish: dict, avoid_ingredients: set[str],
                      avoid_tags: set[str]) -> bool:
        tags = set(_as_names(dish.get("tags")))
        if avoid_tags & tags:
            return True
        if not avoid_ingredients:
            return False
        hay_parts = [str(dish.get("name") or "")]
        hay_parts.extend(str(x) for x in (dish.get("needs") or []))
        hay_parts.extend(str(x) for x in (dish.get("steps") or []))
        hay = " ".join(hay_parts).lower()
        return any(term in hay for term in avoid_ingredients)

    @staticmethod
    def _normal_avoid_tags(raw) -> set[str]:
        out: set[str] = set()
        for label in _as_names(raw, split_commas=True):
            alias = cooking.TAG_ALIASES.get(label, label)
            out.add(str(alias).strip())
        return out

    @staticmethod
    def _normal_avoid_ingredients(raw) -> set[str]:
        out: set[str] = set()
        for item in _as_names(raw, split_commas=True):
            n = _norm_ingredient(item)
            if n:
                out.add(n)
        return out

    # ------------------------------------------------------------ 相似菜
    def similar(self, dish, *, limit: int = DEFAULT_LIMIT,
                exclude: Iterable[str] | str = (),
                avoid_ingredients: Iterable[str] | str = (),
                avoid_tags: Iterable[str] | str = (),
                available: Iterable[str] | str = ()) -> list[dict]:
        """返回与 `dish` 至少共享 1 样食材的相似菜（确定性排序）。

        返回项：{dish, score, shared_ingredients, shared_tags, missing, mins}。
        先过滤：自己、exclude、avoid_tags、avoid_ingredients；不改变候选的
        初始推荐顺序，只服务显式「换一道类似的」请求。
        """
        k = _safe_limit(limit)
        if k <= 0:
            return []
        target = self._resolve_dish(dish)
        if not isinstance(target, dict):
            return []
        target_name = str(target.get("name") or "").strip()
        target_entry = self._entry_by_name.get(target_name)
        if target_entry is not None:
            target_ings = target_entry[1]
            target_tags = target_entry[2]
        else:
            # 库外/临时推荐 dict：临时归一一次，仍参与相似度计算
            target_ings = frozenset(
                n for n in (_norm_ingredient(x)
                            for x in (target.get("needs") or [])) if n)
            target_tags = frozenset(_as_names(target.get("tags")))
        if not target_ings:
            return []
        excluded = set(_as_names(exclude, split_commas=True))
        if target_name:
            excluded.add(target_name)
        avoid_ings = tuple(self._normal_avoid_ingredients(avoid_ingredients))
        avoid_tags = self._normal_avoid_tags(avoid_tags)
        avail_names = _as_names(available, split_commas=True)
        have = {n for n in (_norm_ingredient(x) for x in avail_names) if n}
        has_avail = bool(have)
        target_tag_len = len(target_tags)

        scored: list[tuple[tuple, dict]] = []
        for entry in self._entries:
            (name, cand_ings, cand_tags, cand_tags_tuple, mins,
             needs_orig, needs_norm, hay) = entry
            if name in excluded:
                continue
            if avoid_tags and not avoid_tags.isdisjoint(cand_tags):
                continue
            if avoid_ings:
                blocked = False
                for term in avoid_ings:
                    if term in hay:
                        blocked = True
                        break
                if blocked:
                    continue
            shared = target_ings & cand_ings
            if not shared:
                continue
            inter = len(shared)
            union = len(target_ings) + len(cand_ings) - inter
            ing_j = inter / float(union) if union else 0.0
            if target_tag_len and cand_tags:
                tshared = target_tags & cand_tags
                tag_union = target_tag_len + len(cand_tags) - len(tshared)
                tag_j = len(tshared) / float(tag_union) if tag_union else 0.0
            else:
                tshared = frozenset()
                tag_j = 0.0
            score = round(
                SIM_INGREDIENT_WEIGHT * ing_j + SIM_TAG_WEIGHT * tag_j, 3)
            if has_avail:
                missing = [orig for orig, norm in zip(needs_orig, needs_norm)
                           if norm not in have]
            else:
                missing = []
            shared_ingredients = [
                orig for orig, norm in zip(needs_orig, needs_norm)
                if norm in shared]
            shared_tags = [t for t in cand_tags_tuple if t in target_tags]
            item = {
                "dish": name,
                "score": score,
                "shared_ingredients": shared_ingredients,
                "shared_tags": shared_tags,
                "missing": missing,
                "mins": mins,
            }
            # 设计约定排序：相似度降序 → 当前食材缺料数升序 → 耗时升序 → 菜名升序
            key = (-score, len(missing), mins, name)
            scored.append((key, item))
        scored.sort(key=lambda pair: pair[0])
        return [item for _key, item in scored[:k]]

    # ------------------------------------------------------------ 食材替代
    def substitutes(self, ingredient, *, limit: int = 2,
                    avoid_ingredients: Iterable[str] | str = ()) -> list[dict]:
        """同 group 共现替代建议；仅搭配参考，不承诺营养等价。

        返回项：{ingredient, co_recipes, score, group}。
        无同 group 可靠共现候选时返回 []（上层必须诚实说找不到，不硬编）。
        """
        k = _safe_limit(limit, default=2)
        if k <= 0:
            return []
        target = _norm_ingredient(ingredient)
        if not target:
            return []
        group = _group_of(target)
        if not group:
            return []
        total = len(self._by_ingredient.get(target, ()))
        if total <= 0:
            return []
        avoid = self._normal_avoid_ingredients(avoid_ingredients)
        avoid.add(target)
        scored: list[tuple[tuple, dict]] = []
        for cand, co in (self._cooccur.get(target) or Counter()).items():
            if cand in avoid or co <= 0:
                continue
            if _group_of(cand) != group:
                continue
            score = round(co / float(total), 3)
            item = {
                "ingredient": self._ingredient_display.get(cand, cand),
                "co_recipes": int(co),
                "score": score,
                "group": group,
            }
            scored.append(((-score, -int(co), str(item["ingredient"])), item))
        scored.sort(key=lambda pair: pair[0])
        return [item for _key, item in scored[:k]]


def group_label(group: str) -> str:
    return GROUP_LABELS.get(str(group or ""), "同类食材")