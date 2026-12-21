#!/usr/bin/env python3
"""dev Mac 本地 CV 预筛 mimic / OpenCV HOG 测试。"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from kitchen import local_cv, patrol as patrol_mod  # noqa: E402

FIXTURE = ROOT / "tests" / "fixtures" / "ingredients1.jpg"


def test_dev_probe_mimic_person_and_empty_schema():
    person = local_cv.DevPersonProbe("person").detect(str(FIXTURE))
    empty = local_cv.DevPersonProbe("empty").detect(str(FIXTURE))
    assert person["available"] is True and person["person_present"] is True
    assert person["person_count"] == 1 and person["max_person_score"] >= 0.9
    assert person["source"] == "local_cv_dev_mimic"
    assert empty["available"] is True and empty["person_present"] is False
    assert empty["person_count"] == 0 and empty["source"] == "local_cv_dev_mimic"


def test_dev_probe_auto_uses_local_cv_or_degrades_honestly():
    pytest.importorskip("cv2")
    r = local_cv.DevPersonProbe("auto").detect(str(FIXTURE))
    assert r["available"] is True
    assert isinstance(r["person_present"], bool)
    assert r["source"] == "local_cv_mac" and r["model"] == "hog_people"
    bad = local_cv.DevPersonProbe("auto").detect("/tmp/definitely-missing-frame.jpg")
    assert bad["available"] is False and bad["person_present"] is None


def test_dev_probe_invalid_mimic_defaults_to_auto():
    assert local_cv.DevPersonProbe("weird").mimic == "auto"


def test_make_person_probe_profile_split(monkeypatch):
    monkeypatch.setenv("KITCHEN_LOCAL_CV_MIMIC", "person")
    dev_probe = local_cv.make_person_probe(enabled=True, profile_name="dev")
    r = dev_probe(str(FIXTURE))
    assert r["available"] and r["person_present"] is True
    assert r["source"] == "local_cv_dev_mimic"

    qa_probe = local_cv.make_person_probe(
        enabled=True, profile_name="qa", model_path="/nonexistent/yolo.mud")
    r2 = qa_probe(str(FIXTURE))
    assert r2["available"] is False
    assert r2["source"] == "local_yolo"
    assert "FileNotFoundError" in r2["error"]


def test_patrol_records_dev_probe_source_not_hardcoded_yolo():
    dev_probe = local_cv.DevPersonProbe("person").detect
    rep = patrol_mod.patrol(
        lambda t: str(FIXTURE),
        lambda f: {"scene": "厨房", "hazards": [], "normal": True, "summary": "ok"},
        {}, targets=[patrol_mod.KITCHEN_TARGETS[2]], local_probe_fn=dev_probe)
    v = rep["detail"][0]
    assert v["person_present"] is True
    assert v["person_present_source"] == "local_cv_dev_mimic"
    assert v["local_cv"]["source"] == "local_cv_dev_mimic"
