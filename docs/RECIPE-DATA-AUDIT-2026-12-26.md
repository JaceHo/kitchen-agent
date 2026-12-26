# 灶灵菜谱数据审计与来源合规终态（2026-12-26）

审计对象：`kitchen/recipes.json`（**163 道 / 884 步**）
复算命令：

```bash
cd ~/code/zaoling
python3.12 scripts/audit_recipes.py --howtocook-tree /tmp/htc_tree_live.json
python3.12 scripts/validate_recipes.py
python3.12 scripts/rebuild_original_recipes.py
python3.12 scripts/fetch_howtocook.py --cache ~/cowork/scratch/zaoling/htc_path_cache
python3.12 scripts/enrich_recipe_timers.py
python3.12 -m pytest -q tests/test_recipe_howtocook_import.py tests/test_recipe_step_quality.py \
  tests/test_recipe_timers_enrichment.py tests/test_recipe_data_integrity.py \
  tests/test_recipe_ingredient_truth.py tests/test_pipeline_gates.py
```

## 一、结论（先说答案）

1. **剩余两大问题已清零**：`legacy-unknown` 16 → **0**；带第三方 UGC URL 的菜谱 77 → **0**；同时清掉 `cookery1.csv` 23 道与 `curated-gap` 3 道的不明来源。全库来源只剩两类：
   - **44 道 HowToCook（Unlicense，公共领域）**：`source` 为 GitHub 原文件 URL，`_src=howtocook`、`source_type=open-unlicense`、`license=Unlicense`；4 道 Unlicense 改编保留 `source_adaptation`。
   - **119 道 ZaoLing 原创（clean-room 重写）**：`_src=zaoling-original`、`source_type=project-original`、`license=ZaoLing-Original-1.0`，**不写外部 `source`**，步骤由 `scripts/original_rewrites.py` 重新撰写，不复制第三方 UGC 文案。
2. **保留原菜名/食材/标签/时长契约**：163 道的 `needs`/`extra_needs`/`tags`/`mins` 与推荐、营养、UI、CRO、测试口径不变；常见食材池覆盖仍为 **82/82（ratio=1.0，pass=True，underused=0）**。
3. **质量指标全面高于上一版**：884 步、均值 5.42 步、中位 24 字；≤6 字薄步骤 **0**、≤4 字 **0**、元步骤 **0**、带序号残留 **0**；含明确分量步骤 **697/884（78.8%）**、含分量菜谱 **163/163（100%）**；含时间/火候步骤 **416/884（47.1%）**、含时间/火候菜谱 **163/163（100%）**；119 道原创菜谱自身步骤 8–45 字、568 步、0 条模糊词；全库模糊词仅剩 HowToCook 3 步（0.3%）。
4. **timers 保持充分**：**142 道 / 234 条**（HowToCook 44 道中 27 道 / 35 条；原创 119 道中 115 道 / 199 条）；`enrich_recipe_timers.plan()` 为空，`可乐排骨`、`冬瓜排骨汤`、`青椒塞肉`、`清炖羊肉萝卜汤` 等既有定时断言保持。
5. **不伪造来源、不把原创冒充外部抓取**：119 道原创没有 `source` URL；许可与边界写入 `docs/RECIPE-LICENSES.md`。

## 二、来源审计（在线调研，2026-12-26）

| 候选源 | 许可/合规事实 | 结论 |
|---|---|---|
| **HowToCook** `https://github.com/Anduin2017/HowToCook` | GitHub API `license=unlicense`；LICENSE 声明 public domain，可商用/修改/再分发；375 个菜谱 md，375 个唯一菜名 | **唯一直接落地的主开放源，接入 44 道**；不与本库 119 个菜名精确重合，不强行改名映射 |
| 美食天下 / 下厨房 UGC（此前 77 条 URL） | 用户 UGC 著作权；下厨房要求署名+原链接+不得修改演绎；平台条款限制抓取/再分发 | **不能用于公开商用**；本轮彻底移除 URL 与派生文本 |
| CookLikeHOC `https://github.com/Gar-b-age/CookLikeHOC` | API `license: null`；README 自述大段复制自《老乡鸡菜品溯源报告》并整理 | 授权不明确，不采用 |
| ModelScope `eagle9527/recipe-1000` | 标称 Apache 2.0，但预览为模板化合成；同作者 `recipe-100000-data-zh` 为 CC BY-NC 4.0 | 质量/授权均不适合 |
| FoodSky / FoodEarth（Zenodo 14892842） | 整体标 CC0，但论文列出的底层数据源混有 CC BY-NC 3.0 等 | 不视为干净商用源 |
| Wikibooks Cookbook | CC BY-SA 4.0（可商用但 ShareAlike），中文覆盖有限 | 暂不引入 |
| HuggingFace `cookery1.csv`（此前 23 道） | 许可未标注 | 已从库中清除，仅保留历史脚本不参与生产数据 |

## 三、最终量化对比

| 指标 | 上一版（8c9bd68） | 本轮终态 |
|---|---:|---:|
| 菜谱数 / 步骤数 | 163 / 945 | 163 / 884 |
| 每道步数 | 3–8，均值 5.80 | 3–8，均值 5.42 |
| 步骤中位字数 | 17 | 24 |
| 步骤 ≤6 字 / ≤4 字 | 0 / 0 | 0 / 0 |
| 唯一步骤字符串 | 940 / 945 | 856 / 884 |
| 步骤含明确分量 | 286 / 945（30.3%） | 697 / 884（78.8%） |
| 菜谱至少一处明确分量 | 109 / 163（66.9%） | 163 / 163（100%） |
| 步骤含时间/火候 | 328 / 945（34.7%） | 416 / 884（47.1%） |
| 菜谱含时间/火候 | 142 / 163（87.1%） | 163 / 163（100%） |
| 步骤含模糊词 | 71（7.5%），52 道 | 3（0.3%）· 3 道（全部为 HowToCook 保留步骤） |
| 来源：HowToCook / 原创 / URL / cookery1 / curated / legacy | 44 / 0 / 77 / 23 / 3 / 16 | **44 / 119 / 0 / 0 / 0 / 0** |
| 带 timers 菜谱 / 条目 | 77 / 100 | 142 / 234 |
| 结构校验 `check()` | 163/163 | 163/163（0 拒绝） |
| 元步骤 / 带序号残留 / 重名 | 0 / 0 / 0 | 0 / 0 / 0 |
| 食材池覆盖 | 82/82 ratio 1.0 | 82/82 ratio 1.0 |

> 来源：`python3.12 scripts/audit_recipes.py --howtocook-tree /tmp/htc_tree_live.json --json`。`mention_candidates=26` 是启发式“步骤提及但未列 needs/extra_needs”候选（多为同义/复合词误报，如胡萝卜→萝卜、牛肉粉→牛肉，以及 HowToCook 池外配料），不是结构错误。

## 四、本轮实际改动

- **数据** `kitchen/recipes.json`：
  - 44 道 HowToCook 保持不变；
  - 119 道非 HowToCook 菜谱步骤全部 clean-room 重写（`scripts/original_rewrites.py`），按新步骤重建 `timers`；
  - provenance 统一写入 `zaoling-original` / `project-original` / `ZaoLing-Original-1.0`，删除全部 UGC `source` / `source_title` / `source_adaptation` 旧字段。
- **脚本**：
  - 新增 `scripts/original_rewrites.py`（119 道原创步骤数据）与 `scripts/rebuild_original_recipes.py`（默认 dry-run、`--apply` 写入、幂等、写入前逐条 `validate_recipes.check()`）。
  - `scripts/curate_recipe_steps.py`：对 `zaoling-original` 跳过旧补丁（旧料理机/legacy/URL 修整逻辑退役，保持幂等）。
  - `scripts/fetch_howtocook.py`：文档与兜底标记更新为 `zaoling-original` 语义，仍只维护 44 道 HowToCook 映射。
  - `scripts/audit_recipes.py`：来源分类新增 `zaoling-original`（`zaoling_original` / `project-original`），`no_source=0`。
- **测试**：
  - `tests/test_recipe_howtocook_import.py`：锁定 163 = 44 HowToCook + 119 原创、0 legacy、0 UGC URL、原创无 `source` 且带许可证、重写脚本幂等且无第三方域名/文案。
  - `tests/test_recipe_step_quality.py` / `tests/test_recipe_ingredient_truth.py`：旧料理机改写断言更新为 clean-room 原创契约；其余步骤质量闸（无器具话术、无 emoji、无薄步骤、无 ≤6 字、timers 下标）继续生效。
  - `tests/test_competition_ready.py`、`tests/test_feast_gaps.py`、`tests/test_language_timing_gaps.py`：对齐现有 HowToCook `西红柿炒鸡蛋` 7 步 / `可乐鸡翅` 第 6 步 timers 契约。
- **文档**：新增 `docs/RECIPE-LICENSES.md`；更新本审计报告、`README.md`、`docs/COOKING-SKILL.md`、`docs/PITCH.md` 的来源口径。

## 五、验证记录

- `python3.12 scripts/validate_recipes.py`：163 道结构校验 0 拒绝；`coverage pass=True`。
- `python3.12 scripts/audit_recipes.py --howtocook-tree /tmp/htc_tree_live.json`：见上表（884 步、HowToCook 44、原创 119、URL 0、legacy 0、无来源 0、≤6 字 0）。
- `python3.12 scripts/rebuild_original_recipes.py`：`changed=0`（幂等）。
- `python3.12 scripts/enrich_recipe_timers.py`：`updated=0`（`plan(RECIPES)==[]`）。
- 目标回归：`tests/test_recipe_howtocook_import.py`、`test_recipe_step_quality.py`、`test_recipe_timers_enrichment.py`、`test_recipe_data_integrity.py`、`test_recipe_ingredient_truth.py`、`test_pipeline_gates.py`、`test_culinary_step_tips.py`、`test_feast_gaps.py`、`test_language_timing_gaps.py`、`test_competition_ready.py`：**全部通过**。
- 全量 `pytest -q`：修复本轮 7 个连带失败后仅剩并发 WIP 未提交的 `test_cro_v4.py` 巡检确认 UI 用例（不由本轮菜谱改动触碰；未提交其 WIP）。

## 六、已知局限与后续

1. 119 道原创是项目自有内容而非外部“抓取来源”；如评审要求全部外部开放源，只能接受菜名/覆盖大幅替换为 HowToCook 375 道中的其他菜，或引入带 ShareAlike 的 Wikibooks 等源，需产品裁决。
2. HowToCook 仍有 3 步带“适量/少许”类模糊词（0.3%），属于上游原文保留；若要全库 0 模糊词可再逐条补量化。
3. 全库 timers 由明确单一确定时长自动生成（60–3600 秒，跳过区间、同一步多时长、过短/过长）；更复杂的“水开后再计时”仍由步骤文本提示。
4. `primary_ingredients` 等旧增强字段保持不变；若未来重新引入任何外部源，必须先通过许可证登记和测试闸。