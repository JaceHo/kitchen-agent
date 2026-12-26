# 灶灵菜谱来源与许可证说明（2026-12-26 终态）

`kitchen/recipes.json` 共 **163 道 / 884 步**，全部为可商用/可再分发的干净来源，**0 条 UGC URL、0 条 legacy-unknown、0 条无来源**。

| 来源 | 数量 | 许可证 | 说明 |
|---|---:|---|---|
| **HowToCook** (`Anduin2017/HowToCook@master`) | 44 | **Unlicense**（公共领域） | `source` 指向 GitHub 原文件；`_src=howtocook`、`source_type=open-unlicense`、`license=Unlicense`；4 道按 Unlicense 改编并保留 `source_adaptation` 说明 |
| **ZaoLing 原创整理** | 119 | **ZaoLing-Original-1.0**（项目自有） | 2026-12-26 clean-room 重新撰写步骤；不复制第三方 UGC 文本、不保留外部 `source`；`_src=zaoling-original`、`source_type=project-original` |

## 为什么是这两类，而不是继续抓 UGC

在线源审计结论（2026-12-26）：

- **HowToCook**：GitHub API 标明 `license=unlicense`，LICENSE 全文声明 public domain，允许商用、修改、再分发；375 个菜谱 md / 375 个唯一菜名。它是唯一可直接全量落地的中文量化菜谱开放源。
- **CookLikeHOC**：GitHub API `license: null`，README 说明文字大段 copy 自《老乡鸡菜品溯源报告》并二次整理；商用授权不明确，不采用。
- **ModelScope `eagle9527/recipe-1000`**：标称 Apache 2.0，但预览为“准备 X”模板化合成；同作者 `recipe-100000-data-zh` 为 CC BY-NC 4.0，质量与授权均不适合。
- **FoodSky / FoodEarth（Zenodo 14892842）**：数据集整体标 CC0，但论文列出的底层数据源包含 CC BY-NC 3.0 知识图谱等混合许可，不能视为干净商用源。
- **Wikibooks Cookbook**：CC BY-SA 4.0，可商用但带 ShareAlike，且中文家常菜覆盖有限，暂不引入。
- **美食天下 / 下厨房等 UGC**：用户著作权 + 平台条款限制抓取/再分发，且本轮前 77 道带 URL 的菜谱均存在公开商用合规风险 → **全部移除 UGC URL 与派生文案**。

## 119 道原创菜谱的边界

- 保留原菜名、`needs` / `extra_needs` / `tags` / `mins` 契约，保证推荐、食材覆盖（82/82）与客户端流程不回退。
- 步骤由 `scripts/original_rewrites.py` 重新撰写（4–8 步，平均 4.77 步；每步 ≤90 字，0 条 ≤6 字薄步骤；100% 菜谱含明确分量与时间/火候；0 条“适量/少许”类模糊词）。
- 可由 `python3.12 scripts/rebuild_original_recipes.py --apply` 幂等复现；`scripts/fetch_howtocook.py` 单独维护 44 道 HowToCook 映射。
- 若后续要再引入外部来源，必须先确认许可证允许商用/修改/再分发并在本文件登记，不允许静默混入 UGC。

## 复算

```bash
cd ~/code/zaoling
python3.12 scripts/validate_recipes.py
python3.12 scripts/audit_recipes.py --howtocook-tree /tmp/htc_tree_live.json
python3.12 scripts/rebuild_original_recipes.py
python3.12 -m pytest -q tests/test_recipe_howtocook_import.py tests/test_recipe_step_quality.py \
  tests/test_recipe_data_integrity.py tests/test_recipe_ingredient_truth.py
```