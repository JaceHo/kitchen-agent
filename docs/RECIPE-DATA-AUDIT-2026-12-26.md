# 灶灵菜谱数据审计与 HowToCook 升级落地（2026-12-26）

审计对象：`kitchen/recipes.json`（163 道，945 步）
复算命令：

```bash
cd ~/code/zaoling
python3.12 scripts/audit_recipes.py --howtocook-tree /tmp/htc_tree_live.json
python3.12 scripts/validate_recipes.py
python3.12 scripts/enrich_recipe_timers.py            # dry-run：确认无待补 timers
python3.12 -m pytest -q tests/test_recipe_howtocook_import.py tests/test_recipe_timers_enrichment.py \
  tests/test_pipeline_gates.py tests/test_recipe_ingredient_truth.py tests/test_cooking.py \
  tests/test_recipe_data_integrity.py tests/test_journeys.py tests/test_user_journeys.py \
  tests/test_timing_journey.py tests/test_nutrition_memory.py tests/test_nutrition_ui_integration.py
```

## 结论（先说答案）

1. **已升级 44 道菜谱为 HowToCook 精确量化步骤**（分四批）：从 `Anduin2017/HowToCook@master` 的 375 个菜谱 md / 375 个唯一菜名中，采用 33 道精确同名（29 道原样替换 + 4 道按 Unlicense 改编补回本库食材）+ 11 道安全别名。每道写入 `source`（GitHub 原文件 URL）、`_src=howtocook`、`source_type=open-unlicense`、`license=Unlicense`；改编菜另写 `source_adaptation` 说明，不冒充上游原版。
2. **4 道此前因缺食材跳过的同名菜已按 Unlicense 改编升级**：`凉拌木耳` 补黄瓜、`凉拌金针菇` 补黄瓜丝、`凉拌鸡丝` 补黄瓜丝/胡萝卜丝、`红烧冬瓜` 补香菇。上游 Unlicense 允许修改，保留其量化步骤与火候，只补回本库 `needs` 所需食材；从此不再有“缺食材跳过”的菜。
3. **全库来源不再有空白**：44 道 `howtocook` · 77 道 URL（47.2%）· 23 道 `cookery1.csv` · 3 道 `curated-*` · 16 道显式标 `legacy-unknown`（只表示来源缺失，不伪造抓取来源）。
4. **量化分量、时间火候、薄步骤继续改善**：含明确分量的步骤 141→286（17.2%→30.3%），含分量菜谱 91→109（55.8%→66.9%）；含时间/火候步骤 235→328（28.7%→34.7%），含时间/火候菜谱 128→142（78.5%→87.1%）；模糊词 80→71 步、57→52 道；≤6 字薄步骤 115→0；步骤中位字数 12→17。
5. **新增 39 道菜的 timers 自动补齐**（后续随步骤修整重建）：只从步骤里明确的单一确定时长（60–3600 秒）生成，跳过“3-5 分钟”这类区间；带 timers 的菜谱 38→77 道（timers 条目 100，其中 HowToCook 35）。
8. **第 5 批：清理料理机话术与薄步骤**：`芦笋炒虾仁`/`辣炒鱿鱼`/`酸辣鸡爪` 3 道 `cookery1.csv` 菜谱的“主锅 / Varoma / 反转小勺 / 速度 5 / 5 秒钟”改写为普通锅灶可执行步骤；`羊肉炖萝卜` 定时器指向的步骤补明“煮 3 分钟”；`凉拌木耳` 总时长 10→55 分钟以覆盖干木耳泡发 45 分钟；HowToCook 导入器把末尾孤立的“浇汁/起锅”并回上一步（`油焖大虾`、`红烧鱼`），薄步骤再减 7 条。
9. **第 6 批：全库清掉 ≤6 字碎片步（51→0）**：15 道 `legacy-unknown` 的 4–6 字碎片步改写为可执行整句（不编造精确克数、不伪造来源）；17 道 URL/cookery 菜谱的个别碎片步按原意扩写；HowToCook 导入器新增自动折叠 ≤6 字步骤（`西红柿炒鸡蛋`、`西红柿鸡蛋汤` 并回相邻步骤，同步修正定时器下标）。
6. **修掉一个真实错配菜谱**：旧 `肉末四季豆` 步骤全是“五花肉+宜宾芽菜”，根本没有四季豆；已换成 HowToCook `榄菜肉末四季豆` 的 8 步精确步骤（含四季豆必须炒 5 分钟熟透的安全提示）。
7. **"for all" 不能靠单一免费抓取源一次覆盖**：下厨房/美食天下是用户 UGC（著作权+平台条款限制抓取/再分发）；ModelScope 菜谱集 CC BY-NC 且模板合成；Edamam Web 菜谱无烹饪步骤。现实方案就是本轮落地的混合结构：HowToCook 覆盖重叠菜 + 保留可追溯 UGC 长尾 + 16 道 legacy 诚实标记并等待逐个换源/人工核验，**不用模型随机编克数**。

## 一、升级前后量化对比

| 指标 | 升级前 | 升级后 |
|---|---:|---:|
| 菜谱数 / 步骤数 | 163 / 819 | 163 / 945 |
| 每道步数 | 3–8，均值 5.02 | 3–8，均值 5.80 |
| 步骤中位字数 | 12 | 17 |
| 步骤 ≤6 字 / ≤4 字 | 115 / 39 | 0 / 0 |
| 唯一步骤字符串 | 800 / 819 | 940 / 945 |
| 步骤含明确分量 | 141 / 819（17.2%） | 286 / 945（30.3%） |
| 菜谱至少一处明确分量 | 91 / 163（55.8%） | 109 / 163（66.9%） |
| 步骤含时间/火候 | 235 / 819（28.7%） | 328 / 945（34.7%） |
| 菜谱含时间/火候 | 128 / 163（78.5%） | 142 / 163（87.1%） |
| 步骤含模糊词 | 80（9.8%），57 道 | 71（7.5%），52 道 |
| 来源：HowToCook / URL / cookery1 / curated / legacy-unknown | 0 / 81 / 25 / 4 / 0（另有 53 无标记） | 44 / 77 / 23 / 3 / 16 |
| 带 timers 的菜谱数 / timers 条目 | 未统计 / 23 | 77 道 / 100 条（HowToCook 35 条） |
| 结构校验 `check()` | 163/163 通过 | 163/163 通过（0 拒绝） |
| 元步骤/序号残留 | 0 / 0 | 0 / 0 |
| HowToCook 在线覆盖 | 333 md / 332 名，精确 32 + 近似 11 | 375 md / 375 名，精确 33；脚本启发式近似 11（人工别名另有发现） |

> 来源分布有交叉替换：原 81 URL 中 4 道被 HowToCook 替换（第一批 2 道 + 凉拌鸡丝、红烧冬瓜）；原 25 道 cookery1 中 2 道被替换（含肉末四季豆）；原 4 道 curated 中 1 道被替换（凉拌金针菇）；原 53 道无来源中 37 道升级，剩余 16 道标 `legacy-unknown`。

## 二、本轮实际改动

改动文件：
- 新增 `scripts/fetch_howtocook.py`：可复跑的 HowToCook 导入器（默认 dry-run，`--apply` 才写盘）。
- 新增 `scripts/enrich_recipe_timers.py`：无 timers 菜谱按明确单一时长补 timers（默认 dry-run，可复跑幂等）。
- 新增 `scripts/curate_recipe_steps.py`：19 道整菜改写（4 道料理机/时长修整 + 15 道 legacy 碎片步）+ 17 道单步修补（URL/cookery 碎片步），默认 dry-run，`--apply` 才写盘；改动菜谱清空旧 timers 后由 timers 脚本重建。
- 新增 `tests/test_recipe_step_quality.py`：锁定无料理机话术/无 emoji/无孤立元步骤、`羊肉炖萝卜` 定时器步骤与时长一致、`凉拌木耳` 总时长覆盖泡发等回归。
- 新增 `tests/test_recipe_howtocook_import.py`、`tests/test_recipe_timers_enrichment.py`：锁定来源字段、44 道清单、4 道改编说明、食材补丁、legacy 不伪造来源、步骤长度红线、上游口语清理、timers 生成与幂等。
- 修改 `scripts/audit_recipes.py`：来源分类支持 `howtocook` / `legacy_unknown`；HowToCook 重合度兼容 GitHub live tree 和 jsDelivr 扁平树。
- 更新 `kitchen/recipes.json`：44 道 HowToCook 升级、16 道 `legacy-unknown` 标记、77 道菜 timers 补齐、3 道料理机菜谱改写、`羊肉炖萝卜`/`凉拌木耳` 修整、全库 ≤6 字碎片步清零。
- 更新本报告。

### 1. 解析与清洗

- 取 `## 操作` 编号步骤 + 子 bullet；`### ...版本` 多版本时只保留第一个主版本（解决宫保鸡丁/回锅肉等重复版本）。
- **DP 合并到 ≤8 步**，最小化最长步骤字数并惩罚跨 section 合并，避免贪心合并把开头堆成 140 字。
- 对合并/补写后仍 >84 字的菜按原文压缩冗词或补写时控制长度；当前全库最长步骤 90 字（西红柿牛腩第 2 步，板端窄栏 7 行可完整渲染），`test_edge_cro_all_recipe_steps_fit_and_longest_rendered_in_live_rail` 已复测通过。
- 单位转中文（`g→克`、`ml→毫升`、`cm→厘米`、`s→秒`、`°C→摄氏度`）；公式转可读中文；清 markdown 链接/粗体/图片/`【参见图】` 及上游错字；保留 `红烧茄子` 特例 `（面粉÷20）克的盐` → `盐（约为面粉量的二十分之一）`；清理 `西红柿鸡蛋面` 上游口语（“先百度一下~”“用网图来代替吧”）。
- 描述总耗时回填 `mins`（中文数字读不到时 `MINS_OVERRIDE` 锁定，如肉末四季豆 30 分钟）；重建 `timers`：手写 override（西红柿炒鸡蛋 at=5/60s；可乐鸡翅 at=6/900s；蒸水蛋 at=5/240s；凉拌木耳 at=3/120s；凉拌鸡丝 at=4/300s）+ 从确定单一时长自动生成（60–3600s，跳过范围；修复“1分钟至糖溶化”被误判为区间的 bug）。
- 抓取顺序 raw.githubusercontent.com → cdn.jsdelivr.net → fastly.jsdelivr.net，curl `-4` 重试；校验内容（去 BOM/空行后 `# ` 开头且含 `## 操作`）；44 道已缓存到 `~/cowork/scratch/zaoling/htc_path_cache/`，dry-run 重跑 `updated=44 skipped=0 missing=0`。

### 2. 44 道升级清单（菜名 ← HowToCook 标题 / 步数 / 分钟 / timers）

第一批 32 道：上汤娃娃菜 8/20/1；凉拌黄瓜 6/15/1；可乐鸡翅 7/40/1；回锅肉 8/40/1；地三鲜 8/40/0；宫保鸡丁 8/90/3；手撕包菜 8/20/3；油焖大虾 7/40/0；洋葱炒鸡蛋 3/5/1；清蒸鲈鱼 8/18/2；炒馍花←炒馍 8/15/0；玉米排骨汤 8/40/0；白灼菜心 7/15/0；白灼虾 6/15/0；糖醋排骨 7/45/0；紫菜蛋花汤 5/20/1；红烧肉←湖南家常红烧肉 6/60/1；红烧茄子 8/45/0；红烧鱼 8/40/1；红烧鸡翅 8/40/0；葱油拌面 8/20/1；蒜蓉空心菜 6/15/0；蒸水蛋 5/15/1；蚝油生菜 8/15/0；蛋炒饭 8/25/0；西红柿炒鸡蛋 8/15/1；西红柿鸡蛋汤 8/15/1；辣椒炒肉 8/30/2；酸辣土豆丝 7/20/0；香葱煎豆腐←葱煎豆腐 8/30/2；鱼香肉丝 8/40/0；麻婆豆腐 8/40/2。

第二/三批 8 道：土豆炖牛肉←西红柿土豆炖牛肉 8/90/1；肉末四季豆←榄菜肉末四季豆 8/30/1；西红柿炖牛腩←西红柿牛腩 7/90/1；蒜薹炒肉←蒜苔炒肉末 8/10/1；咖喱鸡肉饭←日式咖喱饭 8/60/2；西红柿鸡蛋面←西红柿鸡蛋挂面 8/20/0；韭菜炒鸡蛋←韭菜炒蛋 8/10/0；肉末蒸蛋←肉饼炖蛋 3/20/1。

第四批 4 道（Unlicense 改编，均写 `source_adaptation`）：凉拌木耳 6/10/1（补黄瓜）；凉拌金针菇 8/10/0（补黄瓜丝）；凉拌鸡丝 8/30/1（补黄瓜丝、胡萝卜丝）；红烧冬瓜 8/25/1（补香菇）。

### 3. 食材需求同步（只补池内、有步骤证据的）

| 菜名 | needs 变更 | extra_needs 变更 |
|---|---|---|
| 鱼香肉丝 | +胡萝卜 | — |
| 手撕包菜 | +五花肉 | +蒜苗 |
| 红烧茄子 | +西红柿、洋葱、鸡蛋、青椒 | +面粉 |
| 上汤娃娃菜 | +金针菇 | — |
| 白灼虾 | +洋葱 | — |
| 玉米排骨汤 | +胡萝卜 | — |
| 土豆炖牛肉 | +西红柿、洋葱 | — |
| 蒜薹炒肉 | +五花肉，移除猪里脊 | — |
| 西红柿鸡蛋面 | +青椒 | — |

HowToCook 里出现的池外食材（如麻婆豆腐的咸鸭蛋、上汤娃娃菜的火腿肠/午餐肉、肉末四季豆的橄榄菜）**没有硬塞进 needs/extra_needs**，避免 `check()` 白名单失败或推荐口径失真。`肉末四季豆` 的 `extra_needs=['四季豆']` 保持原池外扩展约定。

### 4. 来源字段规范

- `howtocook`：`source=https://github.com/Anduin2017/HowToCook/blob/master/<quoted path>`、`_src="howtocook"`、`source_type="open-unlicense"`、`license="Unlicense"`；别名菜另写 `source_title`；改编菜另写 `source_adaptation`。
- `legacy-unknown`：只写 `_src="legacy-unknown"`，**不写 `source`**。
- 原有 `cookery1.csv` / `curated-*` / URL 保留原字段。

### 5. timers 补齐规则

- 只处理原本没有 timers 的菜谱；已有 timers 不覆盖。
- 复用 HowToCook 导入器的 `build_timers`：一步里恰好一个 60–3600 秒确定时长才生成；区间（3-5 分钟）、多时长同一步、小于 60 秒或大于 1 小时跳过；每道最多 3 个。
- 本轮补 39 道、38→77 道有 timers；不修改任何步骤文本、不编造时间。

## 三、数据源评估（在线调研结论，不变）

| 候选 | 许可/合规 | 适配结论 |
|---|---|---|
| **HowToCook** `github.com/Anduin2017/HowToCook` | **Unlicense**（公共领域，可修改可再分发）；375 md / 375 唯一名；模板强制写克数/毫升/时间/火候 | **主更新源，已接入 44 道**；不能声称覆盖全量 |
| 美食天下 / 下厨房 UGC（现 77 条 URL） | 用户 UGC 著作权；下厨房原则要求署名+原链接+不得修改演绎；平台条款限制抓取 | **保留为可追溯长尾，不扩大抓取**；公开商用前逐条复核或换源 |
| HuggingFace `xzm1999/XiaChuFang_Recipe_Corpus` | 许可未明示 | 不用作生产源 |
| ModelScope `recipe-100000-data-zh` | CC BY-NC 4.0，模板合成 | 拒绝 |
| Edamam Recipe API | Web 内容禁止自动抓取/缓存，且无 cooking instructions | 不适合离线板端库 |
| TheMealDB | 西餐为主 | 仅可作西餐补充 |
| RecipeGen / RGB | 豆果 UGC 抓取 | 不作生产源 |

## 四、仍需人工核验 / 已知局限

1. **16 道 legacy-unknown 仍无真实来源**，需要逐个从开放许可来源补或人工核验，不能把它们说成抓取数据：青椒土豆丝、干煸豆角、蒜蓉青菜、清炒油麦菜、家常豆腐、可乐排骨、木须肉、葱花摊鸡蛋、酱油炒饭、蒜蓉生菜、香煎带鱼、番茄龙利鱼、冬瓜排骨汤、菌菇鸡汤、土豆烧鸡块、蛋炒面。
2. **77 道 UGC/cookery/curated URL 的再分发合规风险未消失**；演示可保留，公开商用前需换源或取得授权。
3. 审计启发式仍报 **21 条“步骤提及但未列 needs/extra_needs”候选**，其中多数是 substring/同义误报（胡萝卜→萝卜、玉米油→玉米、牛肉粉→牛肉、鸡胸肉→鸡肉、肉馅=猪肉末）或可选点缀（虾皮、枸杞、青椒块）；HowToCook 池外食材也在此列。
4. 导入器以本地缓存优先，缓存缺失时需要走 GitHub/jsDelivr 网络；重新全量抓取受网络影响，44 道缓存已齐可离线 dry-run。
5. `primary_ingredients` 等旧增强字段保持不变；后续继续换源时要继续同步迁移。

## 五、验证记录

- `python3.12 scripts/validate_recipes.py`：163 道结构校验 0 拒绝；全库逐条 `check()` 0 失败。
- `python3.12 scripts/audit_recipes.py --howtocook-tree /tmp/htc_tree_live.json`：见第一节指标（945 步、≤6 字 0、286 含量化分量、142 道含时间火候、44 HowToCook、16 legacy-unknown）。
- `pytest -q tests/test_recipe_step_quality.py tests/test_recipe_howtocook_import.py tests/test_recipe_timers_enrichment.py tests/test_pipeline_gates.py tests/test_recipe_ingredient_truth.py tests/test_board_adapter.py tests/test_board_ui.py tests/test_board_load_optimization.py tests/test_board_interaction_responsiveness.py`：**137 passed**（含 ≤6 字薄步骤清零、HTC 折步与 timers 下标回归；板端全菜谱步骤适配渲染回归通过）。
- `pytest -q tests/test_cooking.py tests/test_recipe_data_integrity.py tests/test_recipe_voice_sota_p0_p1.py tests/test_journeys.py tests/test_user_journeys.py tests/test_timing_journey.py tests/test_nutrition_memory.py tests/test_nutrition_ui_integration.py`：**274 passed, 2 skipped**。