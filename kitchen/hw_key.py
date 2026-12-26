"""松果 CAM 顶部 USER/OK 硬件键：接管 MaixPy 默认退出语义，改为屏幕开关。

MaixPy 默认会把 user/ok 按键注册成「退出应用」：按下后
`maix.app.set_exit_flag(True)`，任何用 `app.need_exit()` 作为循环条件的 App
都会直接退出回到 launcher（随后被 board_watchdog 拉起，看起来像崩溃重启）。
用户按这颗顶部键的预期是「亮屏/熄屏」，所以在 UI 主循环里注册自定义
`maix.key.Key` 回调：取消默认退出行为，只上报按键按下事件。
"""
from __future__ import annotations

from typing import Callable


def install_hw_key_listener(
    on_press: Callable[[object], None],
    *,
    key_mod=None,
    app_mod=None,
):
    """安装硬件键监听并返回需要保活的 Key 对象；无 maix/失败返回 None。

    on_press 在 MaixPy 的按键线程里调用，回调实现只应投递标志，不要直接操作
    UI 或相机。同时清掉可能被默认监听器写上的 exit flag，避免误退出。
    """
    try:
        if key_mod is None:
            from maix import key as key_mod  # type: ignore
        if app_mod is None:
            from maix import app as app_mod  # type: ignore
        pressed_state = int(getattr(key_mod.State, "KEY_PRESSED", 1))

        def _on_key(key_id, state):
            try:
                if int(state) == pressed_state:
                    on_press(key_id)
            except Exception:
                pass
            try:
                app_mod.set_exit_flag(False)
            except Exception:
                pass

        return key_mod.Key(_on_key)
    except Exception:
        return None