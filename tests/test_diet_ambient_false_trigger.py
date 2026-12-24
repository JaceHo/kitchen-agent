from __future__ import annotations

from kitchen import diet_dialogue as dd


def test_tv_chatter_does_not_mutate_family_profile():
    # 2026-12-24 真机日志里的环境电视/闲聊误识别：不能写档案、不能唤醒屏幕。
    samples = [
        "14块钱你也在乎你两个人都够吃吃还。",
        "打摩就下了，懂不懂，一个人没得他。",
        "媳妇。",
        "那我在网上看到了一个人儿。",
        "因我们我论我的老公俺老伴都行。",
        "他正老公。",
        "但人和孩子。",
        "哎，我找个男人饭。",
        "Yes他是男人男女吧。",
    ]
    for t in samples:
        assert dd.classify_diet_intent(t) == "none", t
        assert dd.classify_diet_intent(t) != "diet_profile_add", t


def test_explicit_family_profile_commands_still_work():
    cases = {
        "我是男的": "diet_profile_set",
        "只有我一个人吃": "diet_profile_set",
        "我家三个人": "diet_profile_set",
        "家里三口人": "diet_profile_set",
        "三口之家": "diet_profile_set",
        "加一个老人": "diet_profile_add",
        "再加一个成年女性": "diet_profile_add",
        "我家有老人": "diet_profile_add",
        "家里老人也吃": "diet_profile_add",
    }
    for t, want in cases.items():
        assert dd.classify_diet_intent(t) == want, (t, dd.classify_diet_intent(t))


def test_watch_backoff_step_keeps_short_commands_fast():
    from kitchen import board
    assert board.watch_backoff_step(1.75, "巡检模式") == 1.75
    assert board.watch_backoff_step(1.75, "烹饪模式") == 1.75
    assert board.watch_backoff_step(1.75, "小灵，帮我看看微波炉加热要多久") == 1.75
    assert board.watch_backoff_step(1.75, "") > 1.75
    assert 3.0 <= board.watch_backoff_step(1.75, "x" * 30) <= 3.5
    ambient = board.watch_backoff_step(1.75, "啊。", 0)
    assert 1.75 < ambient < 2.8
    assert 3.0 < board.watch_backoff_step(1.75, "啊。", 4) <= 3.5
    assert board.watch_backoff_step(1.75, "小灵", 4) == 1.75
