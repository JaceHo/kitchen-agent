# 灶灵菜谱数据审计与数据源方案（2026-12-26）

审计对象：`kitchen/recipes.json`（163 道，819 步）
复算命令：

```bash
cd ~/code/zaoling
python3.12 scripts/audit_recipes.py --howtocook-tree /tmp/htc_tree.json
python3.12 scripts/validate_recipes.py
```

## 结论（先说答案）

1. **现状不能算“步骤丰富且全部正确”**：结构闸门全绿（163/163 通过 `validate_recipes.check()`，无重名，coverage 100%），但只有 **55.8% 的菜谱（91/163）** 在步骤里写了明确数字/分量，**32.5%（53/163）没有任何来源标记**；平均 5.02 步、步骤中位 12 字，**80/819 步**仍用“适量/少许/少量/酌情/若干/随意”，**115/819 步 ≤6 字**。
2. **是“拼装库”，不是全量抓取库**：81 道有来源 URL（49.7%，主要是美食天下 UGC），25 道 `_src=cookery1.csv`，4 道 `curated-*`，53 道无来源。把无来源的 53 道说成 scraped data 不成立。
3. **今天已修掉 11 类确认缺陷**（见下）；剩余大量菜谱只是“能照着做但偏口述简写”，不是错误，但达不到“精确克数/时间”的产品标准。
4. **最适合作为更新主源的是 HowToCook（`Anduin2017/HowToCook`，Unlicense）**：当前 master 有 333 个菜谱 md / 332 个唯一菜名，模板强制写“必备原料和工具 / 计算 / 操作”，明确克数、毫升、时间和火候；与本库精确同名 32 道 + 近似映射 11 道 = **最多覆盖 43/163**。它无法一键覆盖全量，但足以把最高频家常菜升级成精确版本。
5. **不建议全量替换成任何单一“免费抓取源”**：下厨房/美食天下/豆果是用户 UGC，版权归作者、平台协议限制抓取与再分发；HuggingFace 上的下厨房语料许可不明；ModelScope `recipe-100000-data-zh` 是 CC BY-NC 4.0 且步骤为模板合成；Edamam Web 菜谱不带烹饪步骤且禁止缓存抓取。**“for all”只能走混合方案：HowToCook 替换重叠菜 + 现有可追溯 UGC 保留长尾 + 53 道 legacy 手工核验/换源，不用模型编克数。**

## 一、现状量化

| 指标 | 数值 |
|---|---:|
| 菜谱数 / 步骤数 | 163 / 819 |
| 每道步数 | 3–8，均值 5.02 |
| 步骤中位字数 | 12 字 |
| 步骤 ≤6 字 / ≤4 字 | 115 / 39 |
| 唯一步骤字符串 | 800 / 819 |
| 步骤含明确分量（数字或中文数量+单位） | 141 / 819（17.2%） |
| 菜谱至少一处明确分量 | 91 / 163（55.8%） |
| 步骤含时间/火候 | 235 / 819（28.7%） |
| 菜谱含时间/火候 | 128 / 163（78.5%） |
| 步骤含模糊词（适量/少许/…） | 80 / 819（9.8%），涉及 57 道 |
| 来源：URL / cookery1.csv / curated / 无来源 | 81 / 25 / 4 / 53 |
| 来源 URL 主要域名 | `m.meishichina.com` 72、`home.meishichina.com` 2、下厨房系 4、maigoo 1、163.com 1 |
| 结构校验 `check()` | 163/163 通过（0 拒绝） |
| HowToCook 覆盖（2026-12-26 master） | 精确同名 32 / 近似 11 / 合计 43（26.4%） |

典型“偏薄”例子：`白灼秋葵`（3 步、无明确克数）、`凉拌黄瓜`（3 步、无时间火候）、`蒜蓉青菜`（4 步、无分量）；大量步骤是“加盐翻匀即出锅”这类口述表达。

## 二、今天修复的正确性/规范问题

改动文件：`kitchen/recipes.json`、`scripts/validate_recipes.py`、`tests/test_pipeline_gates.py`、`tests/test_recipe_ingredient_truth.py`；新增审计脚本 `scripts/audit_recipes.py`。

| 问题 | 修复 |
|---|---|
| `丝瓜蛋花汤` 步骤用鸡蛋，`needs` 只有丝瓜 | `needs` 补 `鸡蛋` |
| `青椒塞肉` 步骤用鸡蛋，未列入需要 | `needs` 补 `鸡蛋` |
| `煎鱼`、`香煎巴沙鱼`、`炸藕夹` 步骤裹面粉，未列入需要 | `extra_needs` 补 `面粉` |
| `腐乳空心菜` 步骤用腐乳，未列入需要 | `extra_needs` 补 `腐乳` |
| `羊肉炖萝卜` 需求写 `粉丝`，步骤写 `粉条` | `extra_needs` 统一为 `粉条` |
| `炖蛋` 需求写 `虾`，步骤写 `虾仁` | `needs` 统一为 `虾仁` |
| `荷兰豆炒木耳` 出现“备好食材”“出锅”两个水步 | 改写为“摘筋洗净/泡发/打散”和“翻炒均匀后出锅”，合并为 4 步 |
| `香干炒肉` 首步是“所有食材备好（…）” | 改写为实际切配步骤 |
| `酸辣鸡爪` 首步是“首先准备好所有的食材” | 改写为鸡爪/柠檬/配料预处理 |
| `干煸鸡` 8 步带 `1.`…`8.` 序号，且“小粉”含糊 | 去序号，`小粉` 改 `淀粉` |
| `蒜薹炒鸡蛋` “油锅烧至六成热倒入玉米油”语序错误 | 改为“热锅倒入玉米油，烧至六成热，倒入鸡蛋糊快速炒开” |
| `validate_recipes.py` 的 `_META_STEP_RE` 漏掉“备好食材/所有食材备好/首先准备好所有的食材” | 补进回归闸门；新增测试锁住 `bad_steps_meta` |

验证：`python3.12 -m pytest -q tests/test_pipeline_gates.py tests/test_recipe_ingredient_truth.py` → 44 passed；`tests/test_journeys.py tests/test_nutrition_memory.py` → 190 passed, 2 skipped；全库 `check()` 0 拒绝。

### 仍需人工核的口径（未擅自改）

- `丝瓜蛋花汤` 步骤里的“牛肉粉”不常见，来源是美食天下 UGC，需按原链接复核；不要直接改成鸡精/不加，否则无据。
- `海带豆腐汤` 的虾皮/枸杞、`家常版黄焖鸡腿` 的青椒块是“可点缀/可加”的可选表述，暂不作为必备食材强制。
- `酸辣鸡爪` 步骤保留“5 秒钟/速度 5”等料理机话术，适合后续按源改写为普通锅具步骤。
- `鲜嫩清蒸巴沙鱼片` 的“柠檬蒸鱼酱油”是复合调味料，不等于需要买柠檬。
- 23 道带 `timers`、11 道带 `primary_ingredients` 等增强字段，后续换源时需同步迁移，不能丢。

## 三、数据源评估（在线调研结论）

| 候选 | 许可/合规 | 内容质量与规模 | 适配结论 |
|---|---|---|---|
| **HowToCook** `github.com/Anduin2017/HowToCook`（站点 `howtocook.aiursoft.com`） | **Unlicense**（公共领域，最干净） | 333 个菜谱 md / 332 唯一菜名；强制“原料和工具 / 计算 / 操作”结构，写克数/毫升/时间/油温，贡献模板明确禁用“适量/少许”；当前与本库 32 精确同名 + 11 近似 | **主更新源（P0）**：先把 32 道同名 + 可确认的近似菜换成精确量化步骤，保留现有 `needs/tags/timers` 并标注来源 URL。注意：不能声称覆盖全量 |
| 美食天下 / 下厨房 UGC（现有 81 条 URL） | 用户 UGC 著作权；下厨房《社区指导原则》要求非商业转载注明原作者+来源+原链接且不得修改演绎；平台条款限制抓取 | 菜系长尾丰富，但步骤偏口述、质量参差 | **保留为可追溯长尾，不扩大抓取**；现有演示可保留出处，公开商用前逐条合规复核或换源 |
| HuggingFace `xzm1999/XiaChuFang_Recipe_Corpus` | 许可未明示，属抓取下厨房用户内容 | 含菜名/食材数组/步骤/作者，字段较全 | **不用作生产主源**（许可与再分发风险未解） |
| ModelScope `eagle9527/recipe-100000-data-zh` | CC BY-NC 4.0 | 步骤明显是“准备牛排250g…最后按顺序烹饪…”模板合成 | **拒绝**：不真实、质量差、限非商用 |
| Edamam Recipe API | Web 内容不允许自动抓取/缓存/保存；自有授权菜谱需付费企业方案并强制署名 | 200 万 web recipes 但不含 cooking instructions | **不适合离线板端库** |
| TheMealDB | 免费测试 key，上线需 supporter key | 西餐为主，中文家常覆盖有限 | 仅可作西餐补充 |
| RecipeGen / RGB（arXiv 2503.05228） | 数据来自豆果美食，平台 UGC 抓取，条款风险 | 21,944 recipes，T2I 研究用 | **不作为生产源** |
| 历史菜谱语料（CC-BY-4.0） | 许可干净 | 公有领域历史菜谱，非现代家常步骤 | 只能作为改写素材，不能直接替代 |

关键外部依据：
- HowToCook 仓库与 README：`https://github.com/Anduin2017/HowToCook`，站点 `https://howtocook.aiursoft.com/`
- 下厨房社区指导原则（转载署名/原链接/不得修改演绎）：`https://www.xiachufang.com/principle/`
- Edamam API 文档（Web recipes 不含 instructions、条款限制）：`https://developer.edamam.com/edamam-docs-recipe-api`
- ModelScope 数据集许可证：`https://modelscope.cn/datasets/eagle9527/recipe-100000-data-zh`

## 四、“更新全量”的落地路线（不合成分量，不伪造来源）

### P0：把可确定的高频菜换成精确版本
1. 写 `scripts/fetch_howtocook.py`：从 jsDelivr 镜像按 `tree` 清单拉取匹配菜名的 Markdown（直连 GitHub 本机常 TLS 失败；实测 `fastly.jsdelivr.net/gh/Anduin2017/HowToCook@master/...` 可直接取到 LICENSE 与菜谱，`cdn.jsdelivr.net` 可作重试备选）。
2. 解析 `## 必备原料和工具` / `## 计算` / `## 操作`：
   - `needs/extra_needs` 按现有的 82 样 + EXTRA 白名单映射；池外食材留在 `extra_needs`；
   - 步骤保留“克数/毫升/时间/火候”，按 3–8 步压缩/合并，保留 `tags/timers/mins`；
   - 写入 `source: https://github.com/Anduin2017/HowToCook/blob/master/dishes/...`、`_src: howtocook`、`source_type: open-unlicense`。
3. 先接 **32 道精确同名**，再人工确认 **9–11 道近似菜**（如 土豆炖牛肉→西红柿土豆炖牛肉、家常版黄焖鸡腿/焖鸡→黄焖鸡、排骨豆角焖面→豆角焖面、炒牛肉→尖椒炒牛肉、炒馍花→炒馍、红烧肉→红烧肉系列、肉末四季豆→榄菜肉末四季豆、辣炒年糕→炒年糕、香葱煎豆腐→葱煎豆腐；`炖蛋` 不等同 `肉饼炖蛋`，不映射）。
4. 每批用 `validate_recipes.py` + 现有测试 + 新增量化闸门；不合规则不落盘。

### P1：给全库补溯源与质量门禁
- 统一 `source` / `_src` / `source_type` / `license` 字段；把 53 道无来源标成 `legacy-curated`（仅表示“来源缺失的手工整理”，不冒充抓取），并逐道给出来源或人工核验记录。
- 给 `validate_recipes` 增加软/硬质量指标：新入库/替换菜谱要求“至少 1 处明确分量 + 至少 1 处时间/火候”，全库目标逐步 ≥80% 菜谱有明确分量（当前 55.8%）。
- 定时运行 `python3 scripts/audit_recipes.py`，把来源缺失、模糊词、过短步骤作为审计输出。

### P2：长尾补齐
- 约 120 道 HowToCook 未覆盖菜：优先保留已有 URL 的 81 道并核验出处；没有来源的 53 道优先人工从**允许再分发的开放来源**补，或联系原作者/平台授权；找不到就不硬编，改为“基础步骤 + 明确提示按个人口味调整”。
- 不建议做“全量换 UGC 爬虫”：法律风险高、步骤质量不稳定，且会破坏现有 `needs/tags/primary_ingredients` 等推荐契约。

## 五、验收口径

- 数据：163 道仍通过 `validate_recipes.check()` 与 coverage；来源字段 0 缺失（`unknown` 也必须显式标 `legacy-curated` 而不是空）。
- 质量：替换后的 HowToCook 菜谱每道含明确克数/时间；模糊词显著下降；所有步骤无元步骤、无序号残留。
- 回归：`pytest -q tests/test_pipeline_gates.py tests/test_recipe_ingredient_truth.py tests/test_journeys.py tests/test_nutrition_memory.py` 全绿。
- 对外口径：只能说“已审计 163 道、修复 11 类确认缺陷、锁定 HowToCook 为重叠菜主源”；**不能说“163 道全部更新为精确抓取数据”**，直到 P0/P1 实际完成。