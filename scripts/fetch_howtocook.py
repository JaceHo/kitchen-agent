#!/usr/bin/env python3
"""把 HowToCook（Unlicense，社区精确量化菜谱库）的安全映射菜谱导入灶灵。

设计原则：
- 只覆盖与现有菜谱**同名**或已验证可安全映射的菜谱；不凭模型编造步骤/克数。
- 保留灶灵现有的 `needs/extra_needs/tags/primary_ingredients`（推荐契约不变），
  只替换 `steps`（3–8 步，保留克数/毫升/时间/火候），并按新步骤重建 `timers`。
- 记录来源：`source`=GitHub blob URL、`_src=howtocook`、`source_type=open-unlicense`、
  `license=Unlicense`；来源标题不同时写 `source_title`。
- 其余菜谱由 `scripts/original_rewrites.py` clean-room 重写并标
  `_src=zaoling-original` / `source_type=project-original` / `license=ZaoLing-Original-1.0`
  （0 legacy-unknown、0 UGC URL）；本脚本只维护 44 道 HowToCook 映射。
- 首次导入前请备份/提交；默认只预览，`--apply` 才写入 `kitchen/recipes.json`。

Usage:
  python3 scripts/fetch_howtocook.py
  python3 scripts/fetch_howtocook.py --apply --cache ~/cowork/scratch/zaoling/htc_live
"""
from __future__ import annotations

import argparse
import json
import math
import re
import subprocess
import sys
import time
import urllib.parse
from pathlib import Path, PurePosixPath

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))

from scripts.validate_recipes import check  # noqa: E402

REPO = "Anduin2017/HowToCook"
BRANCH = "master"
RAW_BASE = f"https://raw.githubusercontent.com/{REPO}/{BRANCH}/"
CDN_BASIS = [
    f"https://cdn.jsdelivr.net/gh/{REPO}@{BRANCH}/",
    f"https://fastly.jsdelivr.net/gh/{REPO}@{BRANCH}/",
]

# 验证过来源路径的映射：our_name -> (howtocook_title, repo_path)
# 2026-12-26 对照 GitHub master 的 dishes/ 清单逐个核对。
SOURCES: dict[str, tuple[str, str]] = {
    "上汤娃娃菜": ("上汤娃娃菜", "dishes/vegetable_dish/上汤娃娃菜/上汤娃娃菜.md"),
    "凉拌黄瓜": ("凉拌黄瓜", "dishes/vegetable_dish/凉拌黄瓜.md"),
    "可乐鸡翅": ("可乐鸡翅", "dishes/meat_dish/可乐鸡翅.md"),
    "回锅肉": ("回锅肉", "dishes/meat_dish/回锅肉/回锅肉.md"),
    "地三鲜": ("地三鲜", "dishes/vegetable_dish/地三鲜/地三鲜.md"),
    "宫保鸡丁": ("宫保鸡丁", "dishes/meat_dish/宫保鸡丁/宫保鸡丁.md"),
    "手撕包菜": ("手撕包菜", "dishes/vegetable_dish/手撕包菜/手撕包菜.md"),
    "油焖大虾": ("油焖大虾", "dishes/aquatic/油焖大虾/油焖大虾.md"),
    "洋葱炒鸡蛋": ("洋葱炒鸡蛋", "dishes/vegetable_dish/洋葱炒鸡蛋/洋葱炒鸡蛋.md"),
    "清蒸鲈鱼": ("清蒸鲈鱼", "dishes/aquatic/清蒸鲈鱼/清蒸鲈鱼.md"),
    "炒馍花": ("炒馍", "dishes/staple/炒馍.md"),
    "玉米排骨汤": ("玉米排骨汤", "dishes/soup/玉米排骨汤/玉米排骨汤.md"),
    "白灼菜心": ("白灼菜心", "dishes/vegetable_dish/白灼菜心/白灼菜心.md"),
    "白灼虾": ("白灼虾", "dishes/aquatic/白灼虾/白灼虾.md"),
    "糖醋排骨": ("糖醋排骨", "dishes/meat_dish/糖醋排骨/糖醋排骨.md"),
    "紫菜蛋花汤": ("紫菜蛋花汤", "dishes/soup/紫菜蛋花汤.md"),
    "红烧肉": ("湖南家常红烧肉", "dishes/meat_dish/湖南家常红烧肉/湖南家常红烧肉.md"),
    "红烧茄子": ("红烧茄子", "dishes/vegetable_dish/红烧茄子.md"),
    "红烧鱼": ("红烧鱼", "dishes/aquatic/红烧鱼.md"),
    "红烧鸡翅": ("红烧鸡翅", "dishes/meat_dish/红烧鸡翅.md"),
    "葱油拌面": ("葱油拌面", "dishes/staple/葱油拌面.md"),
    "蒜蓉空心菜": ("蒜蓉空心菜", "dishes/vegetable_dish/蒜蓉空心菜/蒜蓉空心菜.md"),
    "蒸水蛋": ("蒸水蛋", "dishes/breakfast/蒸水蛋.md"),
    "蚝油生菜": ("蚝油生菜", "dishes/vegetable_dish/蚝油生菜.md"),
    "蛋炒饭": ("蛋炒饭", "dishes/staple/蛋炒饭.md"),
    "西红柿炒鸡蛋": ("西红柿炒鸡蛋", "dishes/vegetable_dish/西红柿炒鸡蛋.md"),
    "西红柿鸡蛋汤": ("西红柿鸡蛋汤", "dishes/soup/西红柿鸡蛋汤.md"),
    "辣椒炒肉": ("辣椒炒肉", "dishes/meat_dish/辣椒炒肉.md"),
    "酸辣土豆丝": ("酸辣土豆丝", "dishes/vegetable_dish/酸辣土豆丝.md"),
    "香葱煎豆腐": ("葱煎豆腐", "dishes/vegetable_dish/葱煎豆腐.md"),
    "鱼香肉丝": ("鱼香肉丝", "dishes/meat_dish/鱼香肉丝.md"),
    "麻婆豆腐": ("麻婆豆腐", "dishes/meat_dish/麻婆豆腐/麻婆豆腐.md"),
    # 第二批：近似名安全别名（needs 可由 HowToCook 精确覆盖，见 INGREDIENT_PATCHES）
    "土豆炖牛肉": ("西红柿土豆炖牛肉", "dishes/meat_dish/西红柿土豆炖牛肉/西红柿土豆炖牛肉.md"),
    "肉末四季豆": ("榄菜肉末四季豆", "dishes/vegetable_dish/榄菜肉末四季豆/榄菜肉末四季豆.md"),
    "西红柿炖牛腩": ("西红柿牛腩", "dishes/meat_dish/西红柿牛腩/西红柿牛腩.md"),
    "蒜薹炒肉": ("蒜苔炒肉末", "dishes/meat_dish/蒜苔炒肉末.md"),
    "咖喱鸡肉饭": ("日式咖喱饭", "dishes/staple/日式咖喱饭/日式咖喱饭.md"),
    "西红柿鸡蛋面": ("西红柿鸡蛋挂面", "dishes/staple/西红柿鸡蛋挂面/西红柿鸡蛋挂面.md"),
    "韭菜炒鸡蛋": ("韭菜炒蛋", "dishes/vegetable_dish/韭菜炒蛋/韭菜炒蛋.md"),
    "肉末蒸蛋": ("肉饼炖蛋", "dishes/meat_dish/肉饼炖蛋.md"),
    # 第四批：同名上游缺本库必需食材，按 Unlicense 允许的「改编」保留上游量化步骤并补回本库食材
    "凉拌木耳": ("凉拌木耳", "dishes/vegetable_dish/凉拌木耳/凉拌木耳.md"),
    "凉拌金针菇": ("凉拌金针菇", "dishes/vegetable_dish/凉拌金针菇.md"),
    "凉拌鸡丝": ("凉拌鸡丝", "dishes/meat_dish/凉拌鸡丝/凉拌鸡丝.md"),
    "红烧冬瓜": ("红烧冬瓜", "dishes/vegetable_dish/红烧冬瓜/红烧冬瓜.md"),
}

# 明确不升级为 HowToCook 的菜（目前 0 道：此前因缺食材跳过的 4 道已在第四批按
# Unlicense 许可做「上游步骤 + 补回本库食材」改编升级，改编说明见 ADAPTED）。
SKIPPED_EXACT: dict[str, str] = {}

# 第四批：同名 HowToCook 版本缺少本库 needs 食材，Unlicense 允许修改，按「保留上游
# 量化步骤与火候、只在对应步骤补回本库食材」处理；不冒充原版，写 source_adaptation。
ADAPTED: dict[str, str] = {
    "凉拌木耳": "基于 HowToCook 凉拌木耳步骤，补回本库所需的黄瓜（拍碎切块同拌）",
    "凉拌金针菇": "基于 HowToCook 凉拌金针菇步骤，补回本库所需的黄瓜丝",
    "凉拌鸡丝": "基于 HowToCook 凉拌鸡丝步骤，补回本库所需的黄瓜丝、胡萝卜丝",
    "红烧冬瓜": "基于 HowToCook 红烧冬瓜步骤，补回本库所需的香菇（泡发切块同烧）",
}

# 针对上游文本里 TTS 容易读错的公式/口语做极小、可审计的替换。
TEXT_FIXES: dict[str, list[tuple[str, str]]] = {
    "红烧茄子": [
        ("（面粉÷20）克的盐", "盐（约为面粉量的二十分之一）"),
        ("依次加入少量水", "依次加入 20 克水"),
    ],
    "蒜蓉空心菜": [
        ("锅里先倒少量油", "锅里先倒 10 毫升油"),
        ("然后再倒入剩余的油", "然后再倒入剩余 10 毫升油"),
    ],
    "麻婆豆腐": [
        ("五花肉切成肉糜", "五花肉 120 克切成肉糜"),
        ("鸭蛋用菜刀", "鸭蛋 1 个用菜刀"),
    ],
    "西红柿鸡蛋面": [
        ("，如果不太会切建议先百度一下~", ""),
        ("：鸡蛋没有拍照用网图来代替吧", ""),
    ],
}

# HowToCook 版本中明确使用、且落在灶灵食材池内的新增食材，同步补进 needs/extra_needs，
# 让「用了什么/缺什么」与精确步骤一致（池外食材如午餐肉/火腿肠/鸭蛋暂不硬塞）。
INGREDIENT_PATCHES: dict[str, dict[str, list[str]]] = {
    "鱼香肉丝": {"needs": ["胡萝卜"]},
    "手撕包菜": {"needs": ["五花肉"], "extra_needs": ["蒜苗"]},
    "红烧茄子": {"needs": ["西红柿", "洋葱", "鸡蛋", "青椒"], "extra_needs": ["面粉"]},
    "上汤娃娃菜": {"needs": ["金针菇"]},
    "白灼虾": {"needs": ["洋葱"]},
    "玉米排骨汤": {"needs": ["胡萝卜"]},
    # 第二批别名替换：needs 对齐 HowToCook 实际主料
    "土豆炖牛肉": {"needs": ["西红柿", "洋葱"]},
    "蒜薹炒肉": {"needs": ["五花肉"], "drop_needs": ["猪里脊"]},
    "西红柿鸡蛋面": {"needs": ["青椒"]},
    "麻婆豆腐": {"needs": ["五花肉", "鸭蛋"]},
}

# HowToCook 描述用中文数字写总耗时（如“三十分钟”），_parse_mins 读不到时手工锁定。
MINS_OVERRIDE: dict[str, int] = {"肉末四季豆": 30, "凉拌木耳": 55}

# 旧菜谱里已有的计时点，按新步骤重新落位（不沿用旧 at，避免播报错步）。
# 板端 2.4" 实时窄栏在 0.68 档最多约 13 字/行 × 7 行（≈91 字）；对上游合并后仍超过
# 84 字的 5 道菜，按原文压缩冗词、保留用量和动作顺序（不新增事实、不删关键火候）。
STEP_REWRITES: dict[str, dict[int, str]] = {
    "地三鲜": {
        1: "土豆、茄子、尖椒洗净；土豆去皮，茄子、土豆切小块，尖椒撕成略大的块；擦干表面水分，避免炸锅",
        2: "葱切 5克小段，蒜剁 15克蒜蓉分两份，姜 5克切末；空碗加生抽 10毫升、糖 10克、淀粉 8克、清水 80毫升拌匀备用",
        4: "加入土豆煎炸 3-4 分钟至金黄、筷子能扎透，捞出留油；加入茄子炸 2-3 分钟至七分熟、边缘微焦，捞出",
        7: "放入葱 5克、姜 5克、蒜 7.5克中小火爆香；加豆瓣酱 15毫升小火炒出红油，倒入调料碗，大火搅拌约 10 秒至冒泡黏稠",
    },
    "白灼菜心": {
        6: "另起小锅倒料汁，小火煮开；锅底少油五成热，爆香一半蒜末、洋葱碎和小米辣，再倒入料汁烧开",
    },
    "糖醋排骨": {
        3: "锅中倒约 300毫升油烧至 170摄氏度，下排骨炸 3-5 分钟至表面金黄，捞出控油",
        5: "排骨下糖水锅翻炒 30 秒，加香醋 5毫升、生抽 5毫升、蚝油 5毫升、鸡精 2克、番茄酱 10克、五香粉 0.5克，再炒 30 秒，加开水没过排骨",
    },
    "红烧鸡翅": {
        3: "锅中加清水没过鸡翅，冷水下锅放入处理好的鸡翅，加料酒 20毫升、姜片 5克，大火烧开后再煮 2-3 分钟，撇去浮沫",
        5: "油温五成热加 15克冰糖，大火熬融后转小火炒至枣红色，立即下鸡翅翻炒 1-2 分钟，均匀裹上糖色",
        6: "加入香叶 1 片、八角 1 个、干辣椒 2 个、剩余姜片 5克、葱段 15克和蒜，煸炒 30 秒；沿锅边淋料酒 15毫升、生抽 15毫升，快炒 10 秒",
        8: "捡出香料，转大火翻炒 1-2 分钟收汁至粘稠；关火装盘，淋上汤汁，撒 3克白芝麻和 5克小葱花",
    },
    "葱油拌面": {
        6: "锅中葱油加生抽 60毫升、老抽 20毫升、糖 15克，小火搅拌约 1 分钟至糖溶化，关火倒出放凉",
        7: "取 80克干面条；1000毫升水烧开下面，按包装说明煮 3-8 分钟至熟，捞出沥干装碗",
    },
    "凉拌木耳": {
        1: "干木耳加约 400毫升水泡发 45 分钟（湿木耳跳过）；黄瓜洗净拍碎切块备用",
        2: "将泡发好的木耳去根处理，并彻底洗净",
        3: "起锅烧水，水开后放入木耳，大火煮 1.5-2 分钟",
        4: "将蒜瓣、小米辣切碎放入碗中，依次加入盐、糖、生抽、醋、香油和 2 克芥末，调成料汁",
        5: "木耳捞出沥水，和黄瓜一起放入料汁碗中",
        6: "充分拌匀，让黄瓜木耳裹上料汁，端盘",
    },
    "凉拌金针菇": {
        1: "将金针菇根部切除，用清水冲洗干净，黄瓜洗净切丝备用",
        2: "小葱洗净切葱花；大蒜去皮切蒜末，备用",
        3: "锅中加入 1000毫升饮用水，大火烧开",
        4: "放入金针菇，煮 1-2 分钟，至金针菇变软",
        5: "将煮好的金针菇捞出，沥干水分，和黄瓜丝一起放入大碗",
        6: "另取小碗，加入 15毫升生抽、10毫升醋、3克白糖（可选）、5毫升香油（可选）",
        7: "加入蒜末搅拌均匀，使白糖充分溶解，将酱汁均匀淋在金针菇上",
        8: "撒上葱花，按喜好淋 5毫升辣椒油（可选），用筷子轻轻拌匀即可食用",
    },
    "凉拌鸡丝": {
        1: "姜切片备用；锅中倒入 4 升水，加入鸡胸肉、姜片",
        2: "倒入 20 毫升料酒，开大火不盖盖将水烧开",
        3: "水开后转中火，用勺子将浮沫撇干净",
        4: "继续煮 5-7 分钟：非冷冻肉煮 5 分钟，冷冻肉煮 7 分钟",
        5: "用筷子插入鸡胸肉，能轻松插入代表熟了；不熟就延长煮制时间",
        6: "捞出鸡胸肉，用凉白开水冲泡降温至室温；黄瓜、胡萝卜切丝备用",
        7: "顺着鸡胸肉纹理撕成细丝；碗中加生抽、香醋、白糖、盐、麻油调成料汁",
        8: "将料汁倒入鸡丝、黄瓜丝、胡萝卜丝中，充分搅拌均匀即可",
    },
    "红烧冬瓜": {
        1: "冬瓜去皮切边长不超过 2厘米小块；香菇泡发后切块",
        2: "起锅烧油，放入冬瓜，缓缓翻滚煎炸 2 分钟，直至表面泛金黄色",
        3: "取出冬瓜，放入大碗备用",
        4: "利用锅中余油，放入姜末、香菇、生抽、蚝油，翻炒 15秒",
        5: "重新倒入冬瓜，翻炒 30秒后加开水没过冬瓜，大火煮 10 分钟",
        6: "加入老抽上色，继续煮至冬瓜软糯，筷子能轻松插透",
        7: "加入鸡精、料酒、香葱翻炒 30 秒，把冬瓜盛出到大碗",
        8: "锅中汤汁保留，倒入水淀粉，煮开后浇在冬瓜表面即可",
    },
}

TIMERS_OVERRIDE: dict[str, list[dict]] = {
    "西红柿炒鸡蛋": [{"at": 4, "sec": 60, "say": "鸡蛋该盛出来了"}],
    "可乐鸡翅": [{"at": 6, "sec": 900, "say": "该收汁了"}],
    "蒸水蛋": [{"at": 5, "sec": 240, "say": "蒸蛋该好了"}],
    "凉拌木耳": [{"at": 3, "sec": 120}],
    "凉拌鸡丝": [{"at": 4, "sec": 300}],
    "红烧鸡翅": [{"at": 7, "sec": 420, "say": "鸡翅中火烧了7分钟，准备收汁"}],
    "白灼菜心": [{"at": 5, "sec": 120, "say": "菜心焯好了"}],
    "玉米排骨汤": [{"at": 7, "sec": 1200, "say": "20分钟到，可以放胡萝卜了"}],
    "凉拌金针菇": [{"at": 4, "sec": 120, "say": "金针菇煮好了"}],
    "糖醋排骨": [{"at": 3, "sec": 240, "say": "排骨炸了4分钟，检查是否金黄"}],
}

_ACT_RE = re.compile(
    r"切|洗|泡|焯|煮|蒸|炖|煎|炸|炒|煸|爆|捞|盛|倒|放|加|调|搅|拌|腌|去|剥|剁|拍|"
    r"揉|捏|擦|沥|烧|煮开|开火|关火|热锅|下锅|入味|装盘|摆盘|浇|淋|焖|煨|熬|收汁")
_QTY_RE = re.compile(
    r"\d+(?:\.\d+)?\s*(?:克|千克|毫升|升|分钟|小时|秒|个|只|根|瓣|片|块|段|颗|勺|"
    r"汤匙|茶匙|碗|杯|厘米|毫米)")
_DUR_RE = re.compile(r"(\d+(?:\.\d+)?)\s*(分钟|小时|秒)")


def clean_md(s: str) -> str:
    s = s.replace("\ufeff", "")
    s = re.sub(r"!\[[^\]]*\]\([^)]*\)", "", s)
    s = re.sub(r"\[([^\]]+)\]\([^)]*\)", r"\1", s)
    s = s.replace("`", "").replace("**", "").replace("__", "")
    s = re.sub(r"<[^>]+>", "", s)
    s = re.sub(r"^\s*>+\s*", "", s)
    s = re.sub(r"【参见图[^】]*】", "", s)
    s = re.sub(r"（(?:如图|参见图)[^）]*）", "", s)
    s = s.replace("胡箩卜", "胡萝卜").replace("慢顿", "慢炖")
    s = re.sub(r"加入适\s*(?=\d)", "加入约", s)
    s = s.replace("也可也可", "也可").replace("酱油酱油", "酱油")
    s = s.replace("汁儿", "汁").replace("十来秒吧", "十来秒")
    s = re.sub(r"(\d+(?:\.\d+)?)\s*克吧", r"\1克", s)
    # 单位转中文（负向前瞻代替 \b，中文紧邻单位时也可转换）
    s = re.sub(r"(\d+(?:\.\d+)?)\s*(?:ml|mL|ML)(?![A-Za-z])", r"\1毫升", s)
    s = re.sub(r"(\d+(?:\.\d+)?)\s*(?:kg|KG)(?![A-Za-z])", r"\1千克", s)
    s = re.sub(r"(\d+(?:\.\d+)?)\s*(?:g|G)(?![A-Za-z])", r"\1克", s)
    s = re.sub(r"(\d+(?:\.\d+)?)\s*(?:cm|CM)(?![A-Za-z])", r"\1厘米", s)
    s = re.sub(r"(\d+(?:\.\d+)?)\s*(?:mm|MM)(?![A-Za-z])", r"\1毫米", s)
    s = re.sub(r"(\d+(?:\.\d+)?)\s*(?:min)(?![A-Za-z])", r"\1分钟", s)
    s = re.sub(r"(\d+(?:\.\d+)?)\s*(?:S|s)(?![A-Za-z])", r"\1秒", s)
    s = re.sub(r"(\d+(?:\.\d+)?)\s*L(?![A-Za-z])", r"\1升", s)
    s = re.sub(r"(\d+(?:\.\d+)?)\s*(?:℃|°C)", r"\1摄氏度", s)
    s = s.replace(" * ", "×").replace(" / ", "÷")
    s = re.sub(r"[（(]\s*份数\s*[*×]\s*(\d+(?:\.\d+)?)\s*[)）]\s*(?:克|g)", r"\1克", s)
    s = re.sub(r"[（(]\s*份数\s*[*×]\s*(\d+(?:\.\d+)?)\s*[)）]\s*(?:毫升|ml)", r"\1毫升", s)
    s = re.sub(r"(\d+(?:\.\d+)?)\s*(毫升|克|个|片|根|瓣|勺)\s*[*×]\s*份数",
               r"\1\2（按份数调整）", s)
    s = re.sub(r"份数\s*[*×]\s*(\d+(?:\.\d+)?)\s*(毫升|克|个|片|根|瓣|勺)",
               r"\1\2（按份数调整）", s)
    s = re.sub(r"[ \t]+", " ", s).strip()
    s = re.sub(r"(?<=[\u4e00-\u9fff])\s+(?=[\u4e00-\u9fff])", "", s)
    s = re.sub(r"\s+([，。；：、）])", r"\1", s)
    s = re.sub(r"([（，。；：、])\s+", r"\1", s)
    s = re.sub(r"）\s+(?=[\u4e00-\u9fff])", "）", s)
    return s.strip(" :：")


def _extract_section(text: str, heading: str) -> str:
    lines = text.replace("\ufeff", "").splitlines()
    out, on = [], False
    for line in lines:
        if line.startswith("## "):
            on = line.strip() == f"## {heading}"
            continue
        if on:
            out.append(line)
    return "\n".join(out)


def _keep_note(note: str) -> bool:
    n = clean_md(note)
    if not n or n.startswith("!["):
        return False
    if n.startswith("这一步"):
        return False
    if re.search(r"补充.*(方法|说明)|参见图|如图", n):
        return False
    return True


def _parse_items(op_text: str) -> list[dict]:
    items: list[dict] = []
    section, cur, skip_section = "", None, False
    for raw in op_text.splitlines():
        s = raw.rstrip()
        if not s.strip():
            continue
        if s.startswith("### "):
            section = clean_md(s[4:])
            # 同一菜谱里并排多个版本（宫保鸡丁、回锅肉等）只保留第一个/主版本
            if "版本" in section and len(items) > 0:
                skip_section = True
            elif skip_section and "版本" in section:
                skip_section = True
            else:
                skip_section = False
            cur = None
            continue
        if skip_section:
            continue
        m = re.match(r"^\s*(\d+)\.\s+(.+?)\s*$", s)
        if m:
            cur = {"section": section, "text": clean_md(m.group(2)), "notes": []}
            items.append(cur)
            continue
        if re.match(r"^\s+[-*]\s+", s):
            note = clean_md(re.sub(r"^\s+[-*]\s+", "", s))
            if cur is not None and _keep_note(note):
                cur["notes"].append(note)
            continue
        if re.match(r"^\s*[-*]\s+", s) and not re.match(r"^\s+", s):
            note = clean_md(re.sub(r"^\s*[-*]\s+", "", s))
            if _keep_note(note):
                cur = {"section": section, "text": note, "notes": []}
                items.append(cur)
            continue
        if cur is not None:
            note = clean_md(s)
            if _keep_note(note):
                cur["notes"].append(note)
    return items


def _note_is_ingredient(note: str) -> bool:
    n = clean_md(note)
    if not n:
        return False
    if _ACT_RE.search(n[:6]):
        return False
    if _QTY_RE.search(n):
        return True
    return len(n) <= 14 and not _ACT_RE.search(n)


def _join_items(items: list[dict]) -> list[tuple[str, str]]:
    out: list[tuple[str, str]] = []
    for it in items:
        sec, text, notes = it["section"], it["text"], it["notes"]
        if not text:
            continue
        if re.fullmatch(r"(完成|开吃|出锅|装盘)[✅!！。]*", text):
            continue
        if not notes:
            out.append((sec, text))
            continue
        split = False
        if text.endswith((":", "：")) or len(text) <= 8:
            split = True
        elif any(_ACT_RE.search(n[:8]) for n in notes) and not all(
                _note_is_ingredient(n) for n in notes):
            if text.endswith(("制作", "处理", "准备", "备菜", "开始制作", "炖煮", "炒制")):
                split = True
            elif not re.search(r"加入|放入|下入|倒入|调|混合|淋|放", text):
                split = True
        if split:
            for n in notes:
                if n and not re.fullmatch(r"(完成|开吃|出锅|装盘)[✅!！。]*", n):
                    out.append((sec, n))
        else:
            joined = "；".join(notes)
            out.append((sec, f'{text.rstrip("：:")}：{joined}'))
    return out


def _merge_for_limit(steps: list[tuple[str, str]], limit: int = 8) -> list[tuple[str, str]]:
    """把上游 N 个操作步骤合并到 ≤limit 步；用 DP 最小化「最长一步的字数」，
    避免贪心合并把开头几步堆成 140 字、在板端 2.4" 窄栏里放不下（库内红线 ≤90 字左右）。
    跨 section 合并加 500 字惩罚，尽量不把「焯水」和「调汁」揉成一步。
    """
    steps = list(steps)
    n = len(steps)
    if n <= limit:
        return steps
    k_groups = limit
    # prefix[i] = 合并 steps[:i] 成一段时的近似代价长度
    def seg_len(i: int, j: int) -> int:
        body = "；".join(s[1].rstrip("。；;，,、 ") for s in steps[i:j])
        secs = {s[0] for s in steps[i:j] if s[0]}
        return len(body) + (500 if len(secs) > 1 else 0)

    INF = 10**9
    dp = [[INF] * (n + 1) for _ in range(k_groups + 1)]
    prev = [[0] * (n + 1) for _ in range(k_groups + 1)]
    dp[0][0] = 0
    for k in range(1, k_groups + 1):
        for i in range(k, n + 1):
            for j in range(k - 1, i):
                if dp[k - 1][j] >= INF:
                    continue
                v = max(dp[k - 1][j], seg_len(j, i))
                if v < dp[k][i]:
                    dp[k][i] = v
                    prev[k][i] = j
    groups = []
    i = n
    for k in range(k_groups, 0, -1):
        j = prev[k][i]
        groups.append((j, i))
        i = j
    groups.reverse()
    out: list[tuple[str, str]] = []
    for a, b in groups:
        chunk = steps[a:b]
        merged = "；".join(x[1].rstrip("。；;，,、 ") for x in chunk)
        sec = next((x[0] for x in chunk if x[0]), "")
        if sec and any(x[0] and x[0] != sec for x in chunk):
            sec = chunk[0][0]
        out.append((sec, merged))
    return out


def parse_steps(md_text: str) -> list[str]:
    items = _parse_items(_extract_section(md_text, "操作"))
    steps = _merge_for_limit(_join_items(items), 8)
    out = []
    for _, s in steps:
        s = clean_md(s).rstrip("。；;，,、 ")
        if s:
            out.append(s)
    return out


def _parse_mins(description: str, fallback: int) -> int:
    for m in re.finditer(r"(\d+(?:\.\d+)?)\s*(小时|分钟)", description):
        lo = max(0, m.start() - 24)
        ctx = description[lo:m.end() + 4]
        if not re.search(r"约|需|耗时|时长|全程|只需|大约|预计|从.*到", ctx):
            continue
        val = float(m.group(1))
        mins = int(round(val * 60 if m.group(2) == "小时" else val))
        if 3 <= mins <= 180:
            return mins
    return fallback


_TRAILING_META_RE = re.compile(r"^(浇汁|起锅|出锅|装盘|盛盘)[。！!]*$")


def _merge_trailing_meta(steps: list[str]) -> list[str]:
    """把末尾孤立的「浇汁/起锅/出锅/装盘/盛盘」并回上一步，避免板端出现 2 字一步。"""
    steps = list(steps)
    if len(steps) >= 4 and _TRAILING_META_RE.match(steps[-1].strip()):
        tail = steps[-1].strip().rstrip("。！!")
        prev = steps[-2].rstrip("。；;，,、 ")
        steps[-2:] = [f"{prev}；{tail}"]
    return steps


def _fold_short_steps(steps: list[str], max_chars: int = 6, max_len: int = 90) -> list[str]:
    """把 ≤6 字的薄步骤并进相邻步骤（开头并进下一步，其余并进上一步），避免板端/语音出现碎片步。"""
    steps = list(steps)
    if len(steps) <= 3:
        return steps
    i = 0
    while i < len(steps):
        cur = steps[i].strip()
        if len(cur) <= max_chars:
            if i == 0 and len(steps) > 1:
                merged = f"{cur}；{steps[1]}"
                if len(merged) <= max_len:
                    steps[:2] = [merged]
                    continue
            elif i > 0:
                merged = f"{steps[i - 1].rstrip('。；; ')}；{cur}"
                if len(merged) <= max_len:
                    steps[i - 1:i + 1] = [merged]
                    i = max(0, i - 1)
                    continue
        i += 1
    return steps


def build_timers(steps: list[str], overrides: list[dict] | None = None) -> list[dict]:
    if overrides is not None:
        return [dict(t) for t in overrides]
    timers: list[dict] = []
    for idx, step in enumerate(steps, 1):
        matches = list(_DUR_RE.finditer(step))
        if len(matches) != 1:
            continue
        m = matches[0]
        # 跳过范围/约数（3-5 分钟、30-45秒），避免把区间下界当成确定计时
        left = step[max(0, m.start() - 3):m.start()]
        right = step[m.end():m.end() + 4]
        # 「至」只有在后面紧跟数字时才是区间（3至5分钟）；「1分钟至糖溶化」是确定时长
        if re.search(r"[-–~到至]\s*$", left) or re.match(r"\s*[-–~到至]\s*\d", right):
            continue
        val = float(m.group(1))
        sec = val * (3600 if m.group(2) == "小时" else 60 if m.group(2) == "分钟" else 1)
        if not (60 <= sec <= 3600):
            continue
        timers.append({"at": idx, "sec": int(round(sec))})
        if len(timers) >= 3:
            break
    return timers


def _source_url(path: str) -> str:
    return f"https://github.com/{REPO}/blob/{BRANCH}/{urllib.parse.quote(path)}"


def _fetch_markdown(path: str, cache_dir: Path) -> str:
    key = urllib.parse.quote(path)
    dest = cache_dir / (path.replace("/", "__"))
    dest.parent.mkdir(parents=True, exist_ok=True)
    if dest.exists() and dest.stat().st_size > 200:
        txt = dest.read_text(encoding="utf-8", errors="ignore")
        if txt.lstrip("\ufeff \n\r\t").startswith("# ") and "## 操作" in txt:
            return txt
    errors = []
    for base in [RAW_BASE] + CDN_BASIS:
        url = base + key
        for attempt in range(3):
            p = subprocess.run(
                ["curl", "-4", "-sS", "-L", "--max-time", "25", url, "-o", str(dest)],
                capture_output=True)
            if p.returncode == 0 and dest.exists() and dest.stat().st_size > 200:
                txt = dest.read_text(encoding="utf-8", errors="ignore")
                if txt.lstrip("\ufeff \n\r\t").startswith("# ") and "## 操作" in txt:
                    return txt
            errors.append(p.stderr.decode("utf-8", "ignore")[:100])
            time.sleep(0.4)
    raise RuntimeError(f"fetch failed for {path}: {errors[-1] if errors else 'unknown'}")


def _optimize_recipe(recipe: dict, md_text: str, src_title: str, path: str) -> dict:
    steps = parse_steps(md_text)
    for old, new in TEXT_FIXES.get(recipe["name"], []):
        steps = [s.replace(old, new) for s in steps]
    for idx, text in STEP_REWRITES.get(recipe["name"], {}).items():
        if 1 <= idx <= len(steps):
            steps[idx - 1] = text
    steps = _merge_trailing_meta(steps)
    steps = _fold_short_steps(steps)
    header = "\n".join(md_text.replace("\ufeff", "").split("## 必备原料和工具")[0].splitlines())
    description = "\n".join(l for l in header.splitlines() if l.strip() and not l.startswith("#"))
    out = dict(recipe)
    out["steps"] = steps
    patch = INGREDIENT_PATCHES.get(recipe["name"], {})
    for field in ("needs", "extra_needs"):
        if field in patch or f"drop_{field}" in patch:
            vals = list(out.get(field) or [])
            drops = set(patch.get(f"drop_{field}", []))
            vals = [x for x in vals if x not in drops]
            for ing in patch.get(field, []):
                if ing not in vals:
                    vals.append(ing)
            if vals:
                out[field] = vals
            else:
                out.pop(field, None)
    err = check(out)
    if err:
        raise ValueError(f"check failed for {recipe['name']} ({src_title}): {err}")
    out["mins"] = MINS_OVERRIDE.get(recipe["name"], _parse_mins(description, int(recipe.get("mins", 15))))
    out["timers"] = build_timers(steps, TIMERS_OVERRIDE.get(recipe["name"]))
    out["source"] = _source_url(path)
    out["_src"] = "howtocook"
    out["source_type"] = "open-unlicense"
    out["license"] = "Unlicense"
    if src_title != recipe["name"]:
        out["source_title"] = src_title
    if recipe["name"] in ADAPTED:
        out["source_adaptation"] = ADAPTED[recipe["name"]]
    return out


def apply(recipes: list[dict], cache_dir: Path) -> tuple[list[dict], list[dict], list[str]]:
    by_name = {r["name"]: i for i, r in enumerate(recipes)}
    updated = []
    skipped = []
    missing = []
    for ours, (src_title, path) in SOURCES.items():
        if ours not in by_name:
            missing.append(ours)
            continue
        try:
            md = _fetch_markdown(path, cache_dir)
            recipes[by_name[ours]] = _optimize_recipe(recipes[by_name[ours]], md, src_title, path)
            updated.append({"name": ours, "source_title": src_title,
                            "steps": len(recipes[by_name[ours]]["steps"]),
                            "mins": recipes[by_name[ours]]["mins"],
                            "timers": len(recipes[by_name[ours]]["timers"])})
        except Exception as e:  # noqa: BLE001 — 一条源失败不能拖垮全批，但必须报告
            skipped.append({"name": ours, "why": str(e)})
    for r in recipes:
        if not r.get("source") and not r.get("_src"):
            r["_src"] = "zaoling-original"
            r["source_type"] = "project-original"
            r["license"] = "ZaoLing-Original-1.0"
    return updated, skipped, missing


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true", help="写入 kitchen/recipes.json")
    ap.add_argument("--cache", default=str(Path.home() / ".cache/zaoling/howtocook"))
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args()
    p = ROOT / "kitchen/recipes.json"
    doc = json.loads(p.read_text(encoding="utf-8"))
    updated, skipped, missing = apply(doc["recipes"], Path(args.cache).expanduser())
    summary = {
        "recipes": len(doc["recipes"]),
        "updated": len(updated),
        "skipped": skipped,
        "missing_in_library": missing,
        "howtocook_skipped_exact": SKIPPED_EXACT,
        "howtocook_steps_total": sum(u["steps"] for u in updated),
        "timers_total": sum(u["timers"] for u in updated),
        "legacy_unknown": sum(1 for r in doc["recipes"] if r.get("_src") == "legacy-unknown"),
        "zaoling_original": sum(1 for r in doc["recipes"] if r.get("_src") == "zaoling-original"),
        "updated_detail": updated,
    }
    print(json.dumps(summary, ensure_ascii=False, indent=2) if args.json else
          f"updated={len(updated)} skipped={len(skipped)} missing={len(missing)} "
          f"steps={summary['howtocook_steps_total']} timers={summary['timers_total']} "
          f"legacy_unknown={summary['legacy_unknown']}\n"
          + "\n".join(f"  - {u['name']} <- {u['source_title']}: {u['steps']}步 {u['mins']}分钟 "
                      f"timers={u['timers']}" for u in updated)
          + ("\n跳过:\n" + "\n".join(f"  ! {s['name']}: {s['why']}" for s in skipped) if skipped else ""))
    if args.apply:
        if skipped:
            print("[fetch_howtocook] 有 skipped，默认不写入；请先修复或明确移除映射。", file=sys.stderr)
            return 2
        p.write_text(json.dumps(doc, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        print(f"[fetch_howtocook] wrote {p}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())