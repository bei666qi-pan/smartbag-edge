# Jetson 语音助手「小乐」

语音主程序用 ALSA 采集声音，Silero VAD 分句，SenseVoice 在 CPU 上识别语音。常用控制指令直接转成 MQTT 消息，普通对话交给 Ollama，回复按短句合成和播放。云端推理、MQTT 和对话上报默认关闭。

## 先在电脑上验证逻辑

在 `voice/` 目录下使用 Python 3.10 或 3.11。

```sh
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements-test.txt
python -m pytest -q
```

这些测试无需模型、麦克风或网络服务。

## 在 Jetson 上运行

原型使用 Jetson Orin Nano 8GB 和 ReSpeaker 双通道麦克风。准备 Linux、ALSA 工具、libsndfile、espeak-ng 和本机 Ollama 服务。诊断压缩录音时还需要 FFmpeg。安装与设备架构匹配的 Python 依赖，并在本机拉取模型。

```sh
python -m pip install -r requirements.txt
ollama pull qwen3:1.7b
cp .env.example .env
```

按各模型的使用条款单独获取文件，保持模型包内目录结构。配置见 [config.py](config.py)。

| 相对路径 | 所需文件 |
| --- | --- |
| `models/vad/` | Silero 的 `silero_vad.onnx` |
| `models/asr/` | sherpa-onnx 适用的 SenseVoice-Small `model.int8.onnx` 和 `tokens.txt` |
| `models/tts/kokoro-int8-multi-lang-v1_1/` | 可选 Kokoro 多语模型包，含模型、音色、词表、词典与 espeak-ng 数据。不可用时回退到系统 espeak-ng。 |

```sh
arecord -l
aplay -l
python wake_assistant.py --selftest 20
python wake_assistant.py
```

叫一声“小乐”，听到回应后再提问。说“再见”可结束本轮对话。麦克风通道由 [wake_assistant.py](wake_assistant.py) 中的 `MIC_CHANNELS` 与 `USE_CHANNEL` 控制，播放设备可在 `config.py` 中指定。

## 可选接入

- **控制板**　按照[设备联动](../README.md#设备联动)配置 MQTT。语音命令发往 `v5/bag/voice/cmd`，Web 留言从 `v5/bag/cmd` 读取。收到留言后，播放队列会按顺序朗读。
- **对话上报**　`IOT_REPORT_DIALOG=1` 会向 MQTT 发送对话文本。只在已授权且订阅权限受控的环境中使用。运行日志也可能包含识别文本。
- **云端服务**　`USE_CLOUD_WHEN_ONLINE=1` 后才在语音主流程启用已配置的 MiMo 语音服务或 DeepSeek 对话服务。相关音频或文本会发送到对应服务，可能产生费用。单独运行 `gen_canned_audio.py` 会直接使用 MiMo。
- **性能测试**　准备好设备与模型后执行 `python -m pytest -q -m hardware`。联网用例还需配置云端服务。仓库内的 [baseline.json](baseline.json) 是原型历史采样，其他硬件需重新测量。
