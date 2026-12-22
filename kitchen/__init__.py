# 灶灵 ZaoLing · 松果CAM 厨房双技能 Agent（松果CAM × MiniCPM 火种计划 S2）
# 对外品牌：灶灵 ZaoLing；项目目录 zaoling（板端 app id 保留 kitchen_agent，Python 包保留 kitchen）。
# 技能一「灶台哨兵」：双模式时序安全盯防；技能二「灶台私厨」：料理教学与食材决策。

from .http_ssl import ensure_ca_bundle as _ensure_ca_bundle

# 在任何网络请求建立 SSL context 之前兜底 CA bundle（板端默认 verify path 可能缺 cert）
_ensure_ca_bundle()
