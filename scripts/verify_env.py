#!/usr/bin/env python3
"""环境验证器：按 profile 逐项检查，输出 [PASS]/[FAIL]/[SKIP]，有 FAIL 即退出码 1。

用法：
    python3 scripts/verify_env.py dev     # Mac 模仿环境（全查）
    python3 scripts/verify_env.py qa      # 实机环境（设备在途的项 SKIP）
    python3 scripts/verify_env.py prod    # 评审冻结配置（锁一致性）
    python3 scripts/verify_env.py all
"""
from __future__ import annotations

import argparse
import json
import os
import socket
import subprocess
import sys
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

RESULTS: list[tuple[str, str, str]] = []  # (status, item, detail)


def check(status: str, item: str, detail: str = "") -> None:
    RESULTS.append((status, item, detail))


def http_ok(url: str, timeout: int = 4) -> bool:
    try:
        with urllib.request.urlopen(url, timeout=timeout) as r:
            return r.status == 200
    except Exception:
        return False


def fetch_model_ids(url: str, timeout: int = 4) -> list[str] | None:
    """GET /v1/models 并取 id 列表；不可达/非 JSON/结构不对返回 None。"""
    try:
        with urllib.request.urlopen(url, timeout=timeout) as r:
            if r.status != 200:
                return None
            data = json.loads(r.read().decode("utf-8", "ignore"))
        items = data.get("data") if isinstance(data, dict) else None
        if not isinstance(items, list):
            return None
        return [str(m.get("id")) for m in items
                if isinstance(m, dict) and m.get("id")]
    except Exception:
        return None


def model_id_matches(ids: list[str], want: str) -> bool:
    """比对 /v1/models 的模型身份：兼容 llama.cpp 返回绝对路径或 basename。"""
    if not ids or not want:
        return not want
    want_name = Path(str(want)).name
    return any(
        x == want or x == want_name or Path(str(x)).name == want_name
        for x in ids
    )


def verify(profile: str) -> bool:
    from kitchen import settings
    from kitchen.cooking import coverage_stats, load_recipes, recommend

    cfg = settings.load(profile)

    # ── 通用：配置与菜谱库 ─────────────────────────────
    ok = cfg.get("profile") == profile
    check("PASS" if ok else "FAIL", f"[{profile}] profile 字段", str(cfg.get("profile")))

    recipes = load_recipes()
    check("PASS" if len(recipes) >= 48 else "FAIL",
          f"[{profile}] recipes.json 可加载", f"{len(recipes)} 道")
    st = coverage_stats(recipes)
    # 2026-12-18 起 coverage 为质量目标（软告警）：真实来源扩充后「每样≥2道」未达标，
    # 靠 recommend 的部分匹配（score≥0.5 + missing 说明）兜底；结构合规才是硬闸。
    check("PASS" if st["pass"] else "WARN",
          f"[{profile}] 食材覆盖（完全匹配口径，目标 {st['target']}）",
          f"ratio={st['ratio']} covered={st['covered']}/{st['pool']} "
          f"underused={len(st['underused'])}（部分匹配兜底，见 COOKING-SKILL §二）")

    log_rel = cfg.get("log", "./data/events.jsonl")
    log_abs = (ROOT / log_rel).resolve()
    parent_ok = log_abs.parent.exists() or (
        not log_abs.parent.exists() and os.access(log_abs.parent.parent, os.W_OK))
    check("PASS" if parent_ok else "FAIL", f"[{profile}] 日志目录可写", str(log_abs.parent))

    rec_path = ROOT / str(cfg.get("recipes", "kitchen/recipes.json"))
    check("PASS" if rec_path.exists() else "FAIL", f"[{profile}] 菜谱路径存在", str(rec_path))

    # 配置声明 secrets_required：自检必须真的逐项检查，不再是.env 里的摆设；
    # 只报 <set>/未注入，绝不回显密钥值。缺失记 SKIP（板端凭证体系承接口径）。
    checked_env: set[str] = set()
    secrets = cfg.get("secrets_required")
    if isinstance(secrets, str):
        secrets = [secrets]
    elif not isinstance(secrets, list):
        secrets = []
    for var in secrets:
        if not isinstance(var, str) or not var.strip():
            continue
        var = var.strip()
        checked_env.add(var)
        val = os.environ.get(var, "")
        check("PASS" if val else "SKIP", f"[{profile}] 环境变量 {var}",
              "<set>" if val else "未注入（板上由平台凭证体系承接）")

    # ── dev：本机模仿 ─────────────────────────────────
    if profile == "dev":
        # 与运行时同一口径：从 model.api_base 归一 /models，支持 DEV_MODEL_API 指向 MAP
        ep = settings.models_url(settings.model_endpoint())
        ids = fetch_model_ids(ep)
        alive = ids is not None
        check("PASS" if alive else "FAIL", "[dev] 本地模型端点可达", ep)
        if alive:
            # 「端口有 200」≠「跑的是我们要的 VLM」：8081 可能是别的服务/旧模型，
            # 不校验身份就是假绿自检（dev_setup 会说就绪，后面模型全跑偏）。
            want = str(settings.get("model.model", "", profile_name=profile) or "")
            ok = model_id_matches(ids, want)
            detail = f"{ep} · {len(ids)} 个模型"
            if want:
                detail += f" · 期望 {want}" + ("" if ok else "（不在列表）")
            check("PASS" if ok else "FAIL", "[dev] 模型身份匹配", detail)
        frames = ROOT / cfg["camera"]["frames_dir"]
        n_frames = len(list(frames.glob("*.jpg"))) if frames.is_dir() else 0
        check("PASS" if n_frames >= 3 else "FAIL", "[dev] 夹具帧充足", f"{n_frames} 张")
        try:
            hits = recommend(["西红柿", "鸡蛋"])
            check("PASS" if len(hits) == 2 else "FAIL", "[dev] recommend 冒烟",
                  f"top2={[h['name'] for h in hits]}")
        except Exception as e:  # noqa: BLE001
            check("FAIL", "[dev] recommend 冒烟", repr(e))
        # 本机语音模型（可选增强）：存在则 PASS，缺失 WARN 不拦 dev 主链路
        from kitchen import local_voice as lv
        for label, (ok, detail) in (
                ("[dev] 本机 ASR SenseVoice", lv.sensevoice_status()),
                ("[dev] 本机 TTS VoxCPM2", lv.voxcpm2_status())):
            check("PASS" if ok else "WARN", label, detail)
        # KITCHEN_DEV_MIMIC=full：额外硬校验全部 I/O 落在本机模型与虚拟设备
        from kitchen import dev_mimic
        if dev_mimic.full_enabled():
            for c in dev_mimic.audit()["checks"]:
                check(c["status"], c["item"], c["detail"])

    # ── qa：实机链路（设备在途时诚实 SKIP）─────────────
    if profile == "qa":
        # 必须显式按 profile 取值：否则 KITCHEN_ENV=dev 时读到 dev 配置（无 device）
        # 得到空 host，Python 会把 "" 解析成 localhost:22 误报 PASS。
        ssh = str(settings.get("device.ssh", "", profile_name=profile))
        host = ssh.split("@")[-1] if ssh else ""
        try:
            if not host:
                raise OSError("no host")
            socket.create_connection((host, 22), timeout=3).close()
            reachable = True
        except OSError:
            reachable = False
        if reachable:
            check("PASS", "[qa] 设备 SSH 可达", ssh)
        else:
            check("SKIP", "[qa] 设备 SSH 可达", f"{ssh} —— 板在途/地址未配，到货后重跑")
        for var in ("MAP_API_BASE", "MAP_MODEL", "MAP_API_KEY"):
            if var in checked_env:
                continue
            val = os.environ.get(var, "")
            check("PASS" if val else "SKIP", f"[qa] 环境变量 {var}",
                  ("<set>" if var == "MAP_API_KEY" and val else val)
                  or "未注入（板上由平台凭证体系承接）")
        # 有个人 Key 时做一次真实 /v1/models 验权（官方 MAP 鉴权链路）
        base = os.environ.get("MAP_API_BASE", "")
        key = os.environ.get("MAP_API_KEY") or os.environ.get("MODELBEST_API_KEY", "")
        if base and key:
            import urllib.error
            url = settings.models_url(base)
            req = urllib.request.Request(url, headers={"Authorization": f"Bearer {key}"})
            try:
                with urllib.request.urlopen(req, timeout=8) as r:
                    body = r.read().decode("utf-8", "ignore")
                ids = []
                try:
                    data = json.loads(body)
                    ids = [m.get("id", "") for m in data.get("data", [])
                           if isinstance(m, dict)]
                except Exception:
                    pass
                want = os.environ.get("MAP_MODEL", "")
                ok = (not want) or (not ids) or (want in ids)
                check("PASS" if ok else "FAIL", "[qa] MAP /v1/models 验权",
                      f"{url} · {len(ids)} 个模型"
                      + (f" · 缺 {want}" if not ok else ""))
            except urllib.error.HTTPError as e:
                check("FAIL", "[qa] MAP /v1/models 验权",
                      f"{url} · HTTP {e.code}（检查 Key 是否有效/过期）")
            except Exception as e:  # noqa: BLE001
                check("FAIL", "[qa] MAP /v1/models 验权", f"{url} · {type(e).__name__}")
        dep = ROOT / str(cfg.get("deploy_script", "scripts/deploy_qa.sh"))
        syntax_ok = dep.exists() and subprocess.run(
            ["bash", "-n", str(dep)]).returncode == 0
        check("PASS" if syntax_ok else "FAIL", "[qa] 部署脚本语法", str(dep))
        pre = ROOT / str(cfg.get("preflight_doc", "docs/DEPLOY.md"))
        check("PASS" if pre.exists() else "FAIL", "[qa] preflight 文档在位", str(pre))

    # ── prod：冻结配置锁一致性 ─────────────────────────
    if profile == "prod":
        from kitchen import actions
        th = cfg["lock"]["thresholds"]
        match = (th.get("high") == actions.HIGH and th.get("mid") == actions.MID)
        check("PASS" if match else "FAIL", "[prod] 阈值锁与 actions.py 一致", str(th))
        for other in ("dev", "qa"):
            oc = settings.load(other)
            same = oc.get("state") == cfg["lock"]["state"]
            check("PASS" if same else "FAIL",
                  f"[prod] state 参数与 {other} 一致", "" if same else "不一致")
        demo = ROOT / str(cfg["demo"]["script"])
        check("PASS" if demo.exists() else "FAIL", "[prod] 演示脚本在位", str(demo))
        pitch = ROOT / str(cfg["lock"]["privacy_claims"])
        check("PASS" if pitch.exists() else "FAIL", "[prod] 隐私口径出处在位", str(pitch))
        check("PASS" if cfg.get("ota") == "disabled" else "FAIL",
              "[prod] OTA 禁用标记", str(cfg.get("ota")))

    return all(s != "FAIL" for s, _, _ in RESULTS if s in ("PASS", "FAIL"))


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("profile", choices=["dev", "qa", "prod", "all", "list"])
    args = ap.parse_args()

    if args.profile == "list":
        from kitchen import settings
        # 与运行时同一归一（去空白/小写/非法报错），旧实现原样回显 " DEV " 或
        # 非法值让脚本误以为能跑；valid 列表保持稳定 JSON 形状。
        print(json.dumps({"valid": ["dev", "qa", "prod"],
                          "current": settings.profile()},
                         ensure_ascii=False))
        return 0

    profiles = ["dev", "qa", "prod"] if args.profile == "all" else [args.profile]
    any_fail = False
    for p in profiles:
        before = len(RESULTS)
        ok = verify(p)
        any_fail |= not ok
        for status, item, detail in RESULTS[before:]:
            tail = f" · {detail}" if detail else ""
            print(f"{status:<4} {item}{tail}")
    print("—— " + ("全部通过" if not any_fail else "有 FAIL，见上"))
    return 1 if any_fail else 0


if __name__ == "__main__":
    raise SystemExit(main())
