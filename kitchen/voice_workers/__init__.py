"""dev 本机语音 worker：用 ~/code/ai/voice-venv 的 Python 单独运行。

系统 Python（kitchen-agent 常用运行时）不装 torch/onnx，worker 以 JSON-lines
协议常驻，避免每次识别/合成重复加载模型（VoxCPM2 加载约 20s+）。
"""