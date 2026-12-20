# 左上角预览为什么不是实时？——诊断与最佳实践（2026-12-21）

> **修复状态（2026-12-21 00:30，已部署 camai）**：以下「结论先行」及方案 A 为修复前诊断，保留作历史。
> 最终实现升级为 **`RealtimeCamera` 单常驻相机实例**：同时供实时预览与巡检快照
> （`capture()` 复制当前内存帧，不二次开相机，避免 AX_POOL 冲突）；巡检页/菜谱页都刷新
> 「实时台面」；语音输入前 `pause()` 真正 close 相机、结束后 `resume()`；launcher 默认 0.25s。
> 真机 10s 测试写入 28 帧（≈2.8fps，a/b 两槽原子轮换），巡检页快照显示实时画面；
> 另把巡检 MAP/VLM 判定移到后台线程（主线程只回收报告/状态），避免启动首轮巡检
> 阻塞 20s+ 导致预览再次冻结；真机实际入口 t+7s/t+9s 均持续刷新 live_a/b。
> 全量 `933 passed`。
>
> **历史结论（修复前）：**

左上角预览**不是**摄像头坏了，是**代码里根本没开实时抓帧**。功能已写好（并发会话 commit `c068b59`），
但入口 `board_run.py` 没把 `live_interval` 传进 `run_ui_loop`，默认值 `0.0` = 实时抓帧关闭。
所以预览显示的是「最近一次拍一下盘点 / 巡检」留下的静态帧，用户不动它就一直是旧画面。

三个叠加原因，按影响排序：

| # | 原因 | 证据 | 影响 |
|---|------|------|------|
| 1 | `run_ui_loop` 的 `live_interval` 默认 0，入口没接线 | `board_run.py:162` 调用 `run_ui_loop(...)` 未传 `live_interval` / `live_frame_fn`；`board_ui.py:691` 写「live_interval=0（默认）完全关闭实时抓帧」 | **决定性**：实时分支 `if live_interval > 0 ...` 永不进入 |
| 2 | 用了 on-demand「拍一下」抓帧模型，不是连续预览 | `board.py:make_capture_fn` 每次 `cam.capture()` 开/关相机写盘；`board_ui.py:543` 预览回退到 `live_frame or recipe_frame or frame_path` | 没有帧就不刷新，天然静态 |
| 3 | 官方最佳实践是「单相机实例 + 常驻 read() 循环 + 每帧 show」 | 官方 `local_vlm/main.py:333-360`：`self.cam = camera.Camera(640,360)` 一次创建，主循环 `self.vlm_img = self.cam.read()` 持续读，`self.show_ui()` 每轮 `disp.show(img)` | 我们缺这个连续循环 |

设备端 `board_ui.py` md5 与本地一致（`d3173fe...`），即**新版 UI 代码已在板上**，只差入口接线。

## 官方 app 怎么做（权威样本，设备上可查）

`/maixapp/apps/local_vlm/main.py`：

```python
self.cam = camera.Camera(640, 360)          # ① 启动时建一次相机
def run(self):
    while not app.need_exit():              # ② 常驻循环
        if sta == IDLE:   self.vlm_img = self.cam.read()
        elif sta == RUNNING: self.vlm_img = self.cam.read()   # ③ 每轮读帧
        self.show_ui()                      # ④ 每轮刷屏（disp.show）
```

`camera/camera` 官方 app 同理：相机常驻、循环 `read()` + `disp.show()`。
要点：**一个相机实例，反复 read，不每次 capture 重开**——重开相机在 MaixPy 上会触发 `AX_POOL`、过曝前 5 帧等问题（本项目 `DEPLOY.md §6` 已踩过）。

## 我们的现状为什么慢/静态

`run_ui_loop` 已经内置实时抓帧分支（`board_ui.py:756-767`）：

```python
if live_interval > 0 and ui.page == "recipe" and time.time() >= next_live:
    frame = _live_grab()                      # 优先 live_frame_fn，否则 capture_fn
    ui.set_live_frame(frame, now=time.time())
    ui.render()
    next_live = time.time() + max(0.05, live_interval)
```

但没人把 `live_interval` 设成 >0。`run_ui_loop` 是有意做成「默认关闭、注入才开」的
（保护器件的相机独占 + 功耗），所以这是**配置缺口**，不是 bug 崩溃。

## 方案（按推荐度）

### 方案 A（推荐，最小侵入）：入口接线 + 独立轻量抓帧器

1. `board_run.py` 加 `--live-interval` 参数（默认 0，保持 CLI 冒烟零行为变化）；
   launcher 入口 `board_app/main.py` 给常驻 UI 模式传 `live_interval=0.25`（≈4fps）。
2. 注入 `live_frame_fn`——单独一个 `camera.Camera(640,480)` 实例常驻 `read()`，
   只写固定路径 `/tmp/kitchen_live.jpg`（覆盖写，不每次新文件名），与巡检相机**分时复用**：
   只在 `ui.page == "recipe"` 时抓（run_ui_loop 已用 page 互斥保证不与巡检并发）。
3. 抓帧失败保留上一帧、`ui.live_error` 记原因（代码已实现）。

优点：不动 board_ui 逻辑、不动识别链、符合官方「单实例 read()」实践、相机不重开。
代价：菜谱页多一个相机实例轮询；4fps 草稿画面足够「实时感」，不做 30fps（省 NPU/功耗）。

### 方案 B（更彻底）：把预览改成 `disp.show` 原生实时层

照官方 local_vlm，把相机 `read()` 的图像直接画到离屏 canvas 再 `disp.show`，
与 UI 合成一帧输出。优点帧率最高；代价要改 `board_ui.render` 的合成路径，风险大。

### 方案 C（不做）：每次 capture 都重开相机

`capture_fn` 每次 `cam.capture()` 开/关——就是现状「非实时」的来源，且会踩 AX_POOL，**不要**用它做实时预览。

## 关于「识别」的实时性（别把预览和识别混为一谈）

- **预览实时** = 摄像头画面连续刷屏（方案 A 解决）。
- **识别实时** = 每帧或每 N 帧跑 VLM 出食材。这个**不该**做：官方 local_vlm 也只在 `IDLE` 触发一次 VLM，
  `RUNNING` 时只 `cam.read()` 不重复推理。持续 VLM 会吃满 NPU、拖垮巡检。
  正确做法是「实时预览 + 用户点『拍一下盘点』才识别一次」，与现有设计一致。

## 现状一句话

功能代码在板上、只差入口把 `live_interval` 打开；最佳做法是照官方 local_vlm 的
「单相机常驻 read() + 每帧 show」，用方案 A 的 `live_frame_fn` 注入即可，不动识别链。
