# 灶灵菜谱数据审计与 HowToCook 升级落地（2026-12-26）

审计对象：`kitchen/recipes.json`（163 道，942 步）
复算命令：

```bash
cd ~/code/zaoling
python3.12 scripts/audit_recipes.py --howtocook-tree /tmp/htc_tree_live.json
python3.12 scripts/validate_recipes.py
python3.12 -m pytest -q tests/test_recipe_howtocook_import.py tests/test_pipeline_gates.py \
  tests/test_recipe_ingredient_truth.py tests/test_cooking.py tests/test_recipe_data_integrity.py \
  tests/test_journeys.py tests/test_user_journeys.py tests/test_timing_journey.py \
  tests/test_nutrition_memory.py tests/test_nutrition_ui_integration.py
```

## 结论（先说答案）

1. **已实际升级 40 道菜谱为 HowToCook 精确量化步骤**（分三批）：从 `Anduin2017/HowToCook@master` 的 375 个菜谱 md / 375 个唯一菜名中，精确同名 33 道，替换 29 道 + 安全别名 11 道。每道写入 `source`（GitHub 原文件 URL）、`_src=howtocook`、`source_type=open-unlicense`、`license=Unlicense`。
2. **4 道精确同名明确不替换**：`凉拌木耳`（缺黄瓜）、`凉拌金针菇`（缺黄瓜）、`凉拌鸡丝`（缺黄瓜/胡萝卜）、`红烧冬瓜`（缺香菇）。HowToCook 版本缺少本库 `needs` 里的食材，换过去会让“用了什么/缺什么”推荐口径失真。
3. **全库来源不再有空白**：40 道 `howtocook` · 79 道 URL（48.5%）· 23 道 `cookery1.csv` · 4 道 `curated-*` · 17 道显式标 `legacy-unknown`（只表示来源缺失，不伪造抓取来源）。
4. **量化分量与时间火候明显提升**：含明确分量的步骤 141→274（17.2%→29.1%），含分量菜谱 91→107（55.8%→65.6%）；含时间/火候步骤 235→311（28.7%→33.0%），含时间/火候菜谱 128→137（78.5%→84.0%）；模糊词 80→77 步、57→55 道；≤6 字薄步骤 115→60；步骤中位字数 12→16。
5. **修掉一个真实错配菜谱**：旧 `肉末四季豆` 步骤全是“五花肉+宜宾芽菜”，根本没有四季豆；已换成 HowToCook `榄菜肉末四季豆` 的 8 步精确步骤（含四季豆必须炒 5 分钟熟透的安全提示）。
6. **"for all" 不能靠单一免费抓取源一次覆盖**：下厨房/美食天下是用户 UGC（著作权+平台条款限制抓取/再分发）；ModelScope 菜谱集 CC BY-NC 且模板合成；Edamam Web 菜谱无烹饪步骤。现实方案就是本轮落地的混合结构：HowToCook 覆盖重叠菜 + 保留可追溯 UGC 长尾 + 17 道 legacy 诚实标记并等待逐个换源/人工核验，**不用模型随机编克数**。

## 一、升级前后量化对比

| 指标 | 升级前 | 升级后 |
|---|---:|---:|
| 菜谱数 / 步骤数 | 163 / 819 | 163 / 942 |
| 每道步数 | 3–8，均值 5.02 | 3–8，均值 5.78 |
| 步骤中位字数 | 12 | 16 |
| 步骤 ≤6 字 / ≤4 字 | 115 / 39 | 60 / 21 |
| 唯一步骤字符串 | 800 / 819 | 937 / 942 |
| 步骤含明确分量 | 141 / 819（17.2%） | 274 / 942（29.1%） |
| 菜谱至少一处明确分量 | 91 / 163（55.8%） | 107 / 163（65.6%） |
| 步骤含时间/火候 | 235 / 819（28.7%） | 311 / 942（33.0%） |
| 菜谱含时间/火候 | 128 / 163（78.5%） | 137 / 163（84.0%） |
| 步骤含模糊词 | 80（9.8%），57 道 | 77（8.2%），55 道 |
| 来源：HowToCook / URL / cookery1 / curated / legacy-unknown | 0 / 81 / 25 / 4 / 0（另有 53 无标记） | 40 / 79 / 23 / 4 / 17 |
| 带 timers 总数（其中 HowToCook） | 23 | 51（32） |
| 结构校验 `check()` | 163/163 通过 | 163/163 通过（0 拒绝） |
| 元步骤/序号残留 | 0 / 0 | 0 / 0 |
| HowToCook 在线覆盖 | 333 md / 332 名，精确 32 + 近似 11 | 375 md / 375 名，精确 33 + 近似 11 = 最多 44/163 |

> 来源分布有交叉替换：原 81 URL 中 2 道被 HowToCook 替换；原 25 道 cookery1 中 2 道被替换（肉末四季豆、西红柿鸡蛋面）；原 53 道无来源中 36 道升级，剩余 17 道标 `legacy-unknown`。

## 二、本轮实际改动

改动文件：
- 新增 `scripts/fetch_howtocook.py`：可复跑的 HowToCook 导入器（默认 dry-run，`--apply` 才写盘）。
- 新增 `tests/test_recipe_howtocook_import.py`：锁定来源字段、40 道清单、别名/食材补丁、legacy 不伪造来源、步骤长度红线、上游口语清理。
- 修改 `scripts/audit_recipes.py`：来源分类支持 `howtocook` / `legacy_unknown`；HowToCook 重合度兼容 GitHub live tree（`tree[].path`）和 jsDelivr 扁平树（`files[].name`）。
- 更新 `kitchen/recipes.json`：40 道替换、17 道 `legacy-unknown` 标记。
- 更新本报告。

### 1. 解析与清洗

- 取 `## 操作` 编号步骤 + 子 bullet；`### ...版本` 多版本时只保留第一个主版本（解决宫保鸡丁/回锅肉等重复版本）。
- **DP 合并到 ≤8 步**，最小化最长步骤字数并惩罚跨 section 合并，避免贪心合并把开头堆成 140 字。
- 对合并后仍 >84 字的 5 道菜（地三鲜、白灼菜心、糖醋排骨、红烧鸡翅、葱油拌面）按原文压缩冗词、保留用量与火候顺序；当前全库最长步骤 90 字（西红柿牛腩第 2 步，板端窄栏 7 行可完整渲染），`test_edge_cro_all_recipe_steps_fit_and_longest_rendered_in_live_rail` 已复测通过。
- 单位转中文（`g→克`、`ml→毫升`、`cm→厘米`、`s→秒`、`°C→摄氏度`）；公式转可读中文；清 markdown 链接/粗体/图片/`【参见图】` 及上游错字；保留 `红烧茄子` 特例 `（面粉÷20）克的盐` → `盐（约为面粉量的二十分之一）`；清理 `西红柿鸡蛋面` 上游口语（“先百度一下~”“用网图来代替吧”），不让废话进入板端 TTS。
- 描述总耗时回填 `mins`（中文数字读不到时 `MINS_OVERRIDE` 锁定，如肉末四季豆 30 分钟）；重建 `timers`：手写 override（西红柿炒鸡蛋 at=5/60s/“鸡蛋该盛出来了”；可乐鸡翅 at=6/900s/“该收汁了”；蒸水蛋 at=5/240s/“蒸蛋该好了”）+ 从确定单一时长自动生成（60–3600s，跳过范围；修复“1分钟至糖溶化”被误判为区间的 bug）。
- 抓取顺序 raw.githubusercontent.com → cdn.jsdelivr.net → fastly.jsdelivr.net，curl `-4` 重试；校验内容（去 BOM/空行后 `# ` 开头且含 `## 操作`）；40 道已缓存到 `~/cowork/scratch/zaoling/htc_path_cache/`，dry-run 重跑 `updated=40 skipped=0 missing=0`。

### 2. 40 道升级清单（菜名 ← HowToCook 标题 / 步数 / 分钟 / timers）

上汤娃娃菜 8/20/1；凉拌黄瓜 6/15/1；可乐鸡翅 7/40/1；回锅肉 8/40/1；地三鲜 8/40/0；宫保鸡丁 8/90/3；手撕包菜 8/20/3；油焖大虾 7/40/0；洋葱炒鸡蛋 3/5/1；清蒸鲈鱼 8/18/2；炒馍花←炒馍 8/15/0；玉米排骨汤 8/40/0；白灼菜心 7/15/0；白灼虾 6/15/0；糖醋排骨 7/45/0；紫菜蛋花汤 5/20/1；红烧肉←湖南家常红烧肉 6/60/1；红烧茄子 8/45/0；红烧鱼 8/40/1；红烧鸡翅 8/40/0；葱油拌面 8/20/1；蒜蓉空心菜 6/15/0；蒸水蛋 5/15/1；蚝油生菜 8/15/0；蛋炒饭 8/25/0；西红柿炒鸡蛋 8/15/1；西红柿鸡蛋汤 8/15/1；辣椒炒肉 8/30/2；酸辣土豆丝 7/20/0；香葱煎豆腐←葱煎豆腐 8/30/2；鱼香肉丝 8/40/0；麻婆豆腐 8/40/2；土豆炖牛肉←西红柿土豆炖牛肉 8/90/1；肉末四季豆←榄菜肉末四季豆 8/30/1；西红柿炖牛腩←西红柿牛腩 7/90/1；蒜薹炒肉←蒜苔炒肉末 8/10/1；咖喱鸡肉饭←日式咖喱饭 8/60/2；西红柿鸡蛋面←西红柿鸡蛋挂面 8/20/0；韭菜炒鸡蛋←韭菜炒蛋 8/10/0；肉末蒸蛋←肉饼炖蛋 3/20/1。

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

- `howtocook`：`source=https://github.com/Anduin2017/HowToCook/blob/master/<quoted path>`、`_src="howtocook"`、`source_type="open-unlicense"`、`license="Unlicense"`；别名菜另写 `source_title`。
- `legacy-unknown`：只写 `_src="legacy-unknown"`，**不写 `source`**。
- 原有 `cookery1.csv` / `curated-*` / URL 保留原字段。

## 三、数据源评估（在线调研结论，不变）

| 候选 | 许可/合规 | 适配结论 |
|---|---|---|
| **HowToCook** `github.com/Anduin2017/HowToCook` | **Unlicense**（公共领域，最干净）；375 md / 375 唯一名；模板强制写克数/毫升/时间/火候 | **主更新源，已接入 40 道**；不能声称覆盖全量 |
| 美食天下 / 下厨房 UGC（现 79 条 URL） | 用户 UGC 著作权；下厨房原则要求署名+原链接+不得修改演绎；平台条款限制抓取 | **保留为可追溯长尾，不扩大抓取**；公开商用前逐条复核或换源 |
| HuggingFace `xzm1999/XiaChuFang_Recipe_Corpus` | 许可未明示 | 不用作生产源 |
| ModelScope `recipe-100000-data-zh` | CC BY-NC 4.0，模板合成 | 拒绝 |
| Edamam Recipe API | Web 内容禁止自动抓取/缓存，且无 cooking instructions | 不适合离线板端库 |
| TheMealDB | 西餐为主 | 仅可作西餐补充 |
| RecipeGen / RGB | 豆果 UGC 抓取 | 不作生产源 |

## 四、仍需人工核验 / 已知局限

1. **17 道 legacy-unknown 仍无真实来源**，需要逐个从开放许可来源补或人工核验，不能把它们说成抓取数据（青椒土豆丝、干煸豆角、蒜蓉青菜、清炒油麦菜、家常豆腐、可乐排骨、木须肉、葱花摊鸡蛋、酱油炒饭、凉拌木耳、蒜蓉生菜、香煎带鱼、番茄龙利鱼、冬瓜排骨汤、菌菇鸡汤、土豆烧鸡块、蛋炒面）。
2. **79 道 UGC URL 的再分发合规风险未消失**；演示可保留，公开商用前需换源或取得授权。
3. **4 道精确同名 skipped**（缺食材，见结论 2）保持旧步骤，等 HowToCook 上游补配料或人工补写。
4. 审计启发式仍报 **21 条“步骤提及但未列 needs/extra_needs”候选**，其中多数是 substring/同义误报（胡萝卜→萝卜、玉米油→玉米、牛肉粉→牛肉、鸡胸肉→鸡肉、肉馅=猪肉末）或可选点缀（虾皮、枸杞、青椒块）；HowToCook 池外食材也在此列。
5. 导入器以本地缓存优先，缓存缺失时需要走 GitHub/jsDelivr 网络；重新全量抓取受网络影响，40 道缓存已齐可离线 dry-run。
6. 旧库未替换菜谱的 `timers` / `primary_ingredients` 等增强字段保持不变；后续继续换源时要继续同步迁移。

## 五、验证记录

- `python3.12 scripts/validate_recipes.py`：163 道结构校验 0 拒绝；全库逐条 `check()` 0 失败。
- `python3.12 scripts/audit_recipes.py --howtocook-tree /tmp/htc_tree_live.json`：见第一节指标；HowToCook 375 md / 375 唯一名、精确 33 + 近似 11 = 最多覆盖 44/163。
- `pytest -q tests/test_recipe_howtocook_import.py tests/test_pipeline_gates.py tests/test_recipe_ingredient_truth.py tests/test_board_adapter.py tests/test_board_ui.py tests/test_board_load_optimization.py tests/test_board_interaction_responsiveness.py`：**124 passed**（含板端全菜谱步骤适配渲染回归）。
- `pytest -q tests/test_cooking.py tests/test_recipe_data_integrity.py tests/test_recipe_voice_sota_p0_p1.py tests/test_journeys.py tests/test_user_journeys.py tests/test_timing_journey.py tests/test_nutrition_memory.py tests/test_nutrition_ui_integration.py`：**274 passed, 2 skipped**。
- 已推送 `github/main`：`e84fd1a` 为第一批，随后本批（40 道/alias/补丁/测试/报告）以新提交推送。