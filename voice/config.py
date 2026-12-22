"""
语音助手配置文件
所有可调参数集中管理
"""

import os as _os


def _env_secret(key, default=None):
    """读取密钥：环境变量优先，其次同目录 .env（.env 已在 .gitignore，绝不入库）。

    安全约定：不要把任何真实密钥写进本文件或其它会提交的 .py 源文件。
    复制 .env.example 为 .env 并填入真实值即可。
    """
    val = _os.environ.get(key)
    if val:
        return val
    env_path = _os.path.join(_os.path.dirname(_os.path.abspath(__file__)), ".env")
    try:
        with open(env_path, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                k, v = line.split("=", 1)
                if k.strip() == key:
                    return v.strip().strip('"').strip("'")
    except OSError:
        pass
    return default

# ============================================
# ASR — SenseVoice-Small (sherpa-onnx / ONNX Runtime)
# ============================================
# 说明：Jetson Orin Nano 是统一内存架构，CPU/GPU 共享同一块 LPDDR5。
# ASR 用 ONNX Runtime 的 CPU provider 运行，常驻仅 ~350MB（PyTorch 版要 3GB）。
# GPU 完全留给 LLM，这里用 CPU 不是为了"省显存"，而是因为轻量 runtime 足够快。
ASR_MODEL_PATH = "models/asr/model.int8.onnx"   # SenseVoice-Small int8 ONNX 权重
ASR_TOKENS_PATH = "models/asr/tokens.txt"       # token 表
ASR_NUM_THREADS = 4                             # ONNX Runtime 线程数（6核留2核给系统/LLM调度）
ASR_LANGUAGE = "zh"                            # 只认中文（去掉 auto 多语种判别，减少误判）
ASR_USE_ITN = True                              # 逆文本归一化（数字、标点）

# ============================================
# LLM — Qwen3-1.7B (Ollama, GPU)
# ============================================
LLM_MODEL = "qwen3:1.7b"                # ollama 模型名（1.7b 延迟 ~0.5s，4b ~15s 不可接受）
LLM_API_BASE = "http://localhost:11434"   # ollama API 地址
LLM_NUM_PREDICT = 256                     # 单次回复最大 token 数（防止跑飞）
LLM_NUM_PREDICT_SHORT = 64                # 短问候/极简问句
LLM_SHORT_MAX_CHARS = 12                  # 低于此字数用 SHORT predict
LLM_KEEP_ALIVE = -1                       # 模型常驻显存(-1=永久)，零冷启动
LLM_DISABLE_THINKING = True               # 关闭 Qwen3 思维链（意图/对话场景不需要，省大量延迟）
LLM_OPTIONS = {"temperature": 0.3, "top_p": 0.9}  # 减少废话 token，缩短整轮

# 流式切句（wake_assistant / bench 共用 streaming_utils）
CLAUSE_COMMA_MIN = 8
CLAUSE_FORCE_LEN = 20                     # 无句末标点时强制切子句（原 24）
CLAUSE_FORCE_LEN_FIRST = 16               # 首子句更激进，降低 TTFA


# ============================================
# 音频参数
# ============================================
SAMPLE_RATE = 16000                   # 录音采样率 (Hz)
RECORD_DURATION = 5                   # 录音时长 (秒)
RECORD_CHANNELS = 2                   # 录音声道数 (ReSpeaker 是2声道)
RECORD_FORMAT = "S16_LE"             # 录音格式

# ============================================
# 扬声器配置
# ============================================
# ReSpeaker XVF3800 的 3.5mm 输出口存在已知固件问题：
# USB 播放数据能送到设备（aplay rc=0），但 DSP 固件默认不把
# USB playback 路由到 3.5mm 模拟输出。该口是 TRRS 耳麦口，
# 需要 XMOS xvf_host 工具通过 I2C 配置 DSP 路由表才能激活。
#
# 推荐解决方案：购买 USB 声卡（如 CM108，¥20 左右），
# 将外接音箱插到 USB 声卡上，完全绕过 XVF3800 的输出问题。
#
# SPEAKER_DEVICE_OVERRIDE：留空 = 自动检测；
# 设为 "plughw:1,0" 等来手动指定播放设备。
# 插入 USB 声卡后，运行 'aplay -l' 查看新设备 card 号。
SPEAKER_DEVICE_OVERRIDE = ""          # 例: "plughw:2,0"（USB声卡通常是新 card）
TTS_VOLUME_GAIN = 2.0                 # 已弃用，改用峰值归一化；保留兼容
TTS_PEAK_NORM = 0.90                  # TTS 峰值归一化目标（留模拟端余量防喇叭过载失真；太小则偏轻）
TTS_SPEED = 1.00                      # TTS 语速（仅 vits 用）
TTS_NUM_THREADS = 4                   # TTS 合成线程数（6核 CPU，留 2 核给 ASR/系统）

# TTS 引擎：vits-melo 本机糊/失真已弃用；kokoro 神经中文需耳朵确认后启用；
# espeak 随时可回退（清晰但机械）。
TTS_ENGINE = "kokoro"                 # "kokoro" | "espeak" | "vits"（回退改 espeak）
TTS_ESPEAK_VOICE = "cmn"              # 普通话
TTS_ESPEAK_SPEED = 140                # 语速（字/分钟，越小越慢越清晰）
TTS_ESPEAK_PITCH = 30                 # 音调（0-99，越小越低沉）

# Kokoro-82M (sherpa-onnx int8 multi-lang v1.1)
KOKORO_DIR = "models/tts/kokoro-int8-multi-lang-v1_1"
KOKORO_MODEL = "model.int8.onnx"      # int8 包内文件名；非 int8 包用 model.onnx
KOKORO_SID = 3                      # zf_001 中文女声（sid 3-57 为 zf_*）
KOKORO_SPEED = 1.12                 # 语速倍率（略快于 1.0，缩短正句回复）

# 固定短句预生成 Kokoro 音频（assets/canned/，由 gen_canned_audio.py 生成）
CANNED_AUDIO_DIR = "assets/canned"

# ============================================
# 系统提示词 (LLM)
# ============================================
SYSTEM_PROMPT = """你叫小乐，是一个语音助手。
规则：①每次只说 1-2 句，口语化，不加敬语；②不知道就说不知道，不猜不编；③离线时不能查天气、新闻等实时信息；④直接回答，不说"好的""当然"之类废话开头；⑤禁止客服套话（如"有什么可以帮你的吗""请问还有什么需要"），用户没问就不要反问；⑥不要重复上一句已说过的内容；若无法回答，用一句不同表述结束，不要循环同一句。"""

# 联网 + 复杂问题走 DeepSeek 时的提示词（可稍长）
SYSTEM_PROMPT_CLOUD = """你叫小乐，语音助手。可联网作答。
规则：①必须极简短，最多 2 句、尽量 1 句话说完，适合朗读；②不知道就说不知道；③直接给答案，不说"好的""当然"等废话开头；④禁止客服套话与反问；⑤不要重复上一句；无法回答时换一句简短说明，勿复读。"""

# 可选云端服务。默认只在本机处理。
USE_CLOUD_WHEN_ONLINE = _env_secret("USE_CLOUD_WHEN_ONLINE", "0") == "1"

# 联网探测缓存：is_online() 原先在每次 ASR / LLM / 每个 TTS 子句前都同步探测一次
# （每次最多阻塞 ~4s），现改为带 TTL 缓存，单轮对话最多探测一次。
ONLINE_PROBE_TTL = 8.0          # is_online() 结果缓存秒数；设 0 = 每次都实时探测（旧行为）
ONLINE_PROBE_TIMEOUT = 2.0      # 单次 TCP 探测超时(秒)
# 云端 SDK 单请求超时：防止 DeepSeek / MiMo 连接挂起时无限等待（之后还会叠加本地兜底延迟）
CLOUD_REQUEST_TIMEOUT = 20.0    # 秒；云端整轮基线 ~11s，留足余量但挂起可快速失败回退本地

# 休眠态唤醒复核：本地 ASR 未命中唤醒词时，是否再用云端 MiMo ASR 复核一遍。
# 原行为对每个非唤醒 VAD 段都云端复核一次（环境噪声也烧 token + 增延迟）。
# 置 True 时仅当本地识别出非空文本才云端复核（纯噪声/静音段直接跳过）。
WAKE_CLOUD_RETRY_REQUIRE_LOCAL_TEXT = True

# ============================================
# 输出文件
# ============================================
TEMP_AUDIO_INPUT = "/tmp/voice_input.wav"
TEMP_TTS_OUTPUT = "/tmp/voice_output.wav"

# ============================================
# 对话管理（上下文窗口 — 速度 + 防重复/违规污染）
# ============================================
MAX_CONVERSATION_HISTORY = 2          # session 模式最大轮数（1.7B 轮数过多易变慢且复读）
CONTEXT_POLICY_STATELESS = 0          # 寒暄/极短：不带历史
CONTEXT_POLICY_SHORT = 1              # 普通本地：最近 1 轮
CONTEXT_POLICY_SESSION = 2            # 复杂云端：最近 2 轮（≤ MAX_CONVERSATION_HISTORY）
MAX_CONTEXT_CHARS = 900               # 历史总字符上限（不含 system / 当前 user）
MAX_TURN_CHARS = 240                  # 单条 user/assistant 写入历史的截断长度
STRIP_USER_ON_REFUSAL = True          # 拒答轮不落库 user，避免违规词+拒答成对污染
REFUSAL_PATTERNS = []                 # 额外拒答子串/正则，追加到内置模板
# 寒暄/报时不写入历史，减少 prompt 体积、避免无意义多轮
CONTEXT_EPHEMERAL_RE = (
    r"^(现在)?几点了?|现在几点|什么时间|今天几号|星期几|"
    r"^(你好|您好|嗨|哈喽|在吗|在不在)[\?？!！。、]*$"
)
REPORT_MEMORY = False                 # 关闭每轮内存打印（正常使用时无需）

# ============================================
# IoT 接入（智能书包 v5/bag MQTT 系统）
# ============================================
# 把「小乐」语音助手接入与 ESP32/网页端同一套 MQTT 系统。
# 严格约定（见 iot_bridge.py 顶部说明）：
#  - 对 v5/bag/cmd 只被动订阅（朗读 screen_text / 感知 mode_switch），绝不发 ACK（ESP32 独占）。
#  - 自身状态/事件走独立命名空间 v5/bag/voice/*，对硬件零影响。
#  - paho-mqtt 未安装或 broker 连不上时自动降级，不影响语音主流程。
IOT_ENABLED = _env_secret("IOT_ENABLED", "0") == "1"
IOT_MQTT_HOST = _env_secret("IOT_MQTT_HOST", "127.0.0.1")
IOT_MQTT_PORT = int(_env_secret("IOT_MQTT_PORT", "1883"))
IOT_MQTT_USERNAME = _env_secret("IOT_MQTT_USERNAME")
IOT_MQTT_PASSWORD = _env_secret("IOT_MQTT_PASSWORD")
IOT_CLIENT_ID = None                  # None=自动生成 jetson_voice_xxxx（勿与 ESP32_S3_BAG_001 重名）
IOT_TOPIC_CMD = "v5/bag/cmd"          # 被动订阅：家长下发的命令
IOT_TOPIC_VOICE_STATUS = "v5/bag/voice/status"  # 语音助手在线状态（含 LWT）
IOT_TOPIC_VOICE_EVENT = "v5/bag/voice/event"    # 唤醒/对话事件上报
IOT_SPEAK_INCOMING_SCREEN_TEXT = True # 收到 screen_text 时由书包朗读出来
IOT_ANNOUNCE_MODE_SWITCH = True       # 收到 mode_switch 时语音确认（专注/普通模式）
IOT_REPORT_DIALOG = _env_secret("IOT_REPORT_DIALOG", "0") == "1"

# ---- [语音联动] Jetson → ESP32 单向控制（新建专用主题，不复用 v5/bag/cmd）----
# 设计：Jetson 发布到 v5/bag/voice/cmd（ESP32 额外订阅它），payload 故意**不带 id 字段**，
# 配合 ESP32 按 topic 跳过 ACK —— 双重保证不污染浏览器的 cmd/ack 命令闭环；Jetson 自己不订阅
# 该主题，故无自回声。详见《语音联动说明.md》。
IOT_TOPIC_VOICE_CMD = "v5/bag/voice/cmd"   # Jetson→ESP32 控制下行（单向）
IOT_SEND_VOICE_CMD = True                  # 总开关：是否允许语音侧向 ESP32 下发控制（False=完全不发）
IOT_VOICE_MODE_SWITCH = True               # 语音「进入专注/普通模式」→ 下发 mode_switch 给 ESP32
IOT_VOICE_WAKE_INDICATOR = True            # 唤醒→indicator(listening)、休眠→indicator(idle) 驱动书包指示灯
IOT_VOICE_THINKING_INDICATOR = True        # LLM 生成期间亮 indicator(thinking) 琥珀灯，结束回 listening
                                           # （仅在 IOT_VOICE_WAKE_INDICATOR 也为 True 时生效）
IOT_VOICE_MIRROR_REPLY_TO_SCREEN = False   # 把小乐的回复以 screen_text 镜像到书包屏幕
                                           # （默认关：ESP32 暂无屏幕驱动；开启前建议 setBufferSize 见说明文档）

# ============================================
# 麦克风健康看门狗 / 告警（2026-06-15 overrun 卡死防护；判据见 mic_recovery.py）
# ============================================
# 背景：ReSpeaker USB 等时流会周期性 overrun 卡死，软件复位救不回（所在 hub 假 ppps +
# 内核缺 CVE-2024-26659 修复），只能物理拔插。看门狗：检测两种坏相 → 停采集止血(防刷屏/刷盘)
# → MQTT/语音告警"请拔插" → 周期探测，拔插后自动恢复（不再 sys.exit 触发重启风暴）。
IOT_TOPIC_VOICE_HEALTH = "v5/bag/voice/health"  # 麦克风/语音健康"当前态"（retain，仪表盘读最新值）
IOT_HEALTH_REPORT = True            # 是否把健康状态发到 MQTT
MIC_HEALTH_SPEAK = True             # 坏流/恢复时是否语音播报（"请拔插" / "我又能听见了"）
MIC_CHK_PERIOD = 5.0                # 健康检测周期（秒）
MIC_BAD_STREAK = 3                  # 连续判坏多少次才确认坏流（防抖；×PERIOD≈确认时长，约 15s）
MIC_STANDBY_RECHECK = 30.0          # 坏流待命态：多久探测一次是否已恢复（秒）；不采集→不刷 overrun
MIC_REALERT = 300.0                 # 坏流待命态：重复告警/语音求助的最小间隔（秒）

# ============================================
# 打断（barge-in）：小乐播报时可被用户打断
# ============================================
# 背景：原先 TTS 播放期间麦克风数据被 drain 丢弃，用户喊"停"无效、必须等说完。
# 现在：播报时后台监听唤醒词/停止词，命中即立刻停播并回到聆听，符合儿童交互直觉。
# 用唤醒词/停止词而非纯能量判据——播放时扬声器声音会回灌麦克风，纯能量必然自触发；
# 这些词很少出现在小乐自己的回复里，对自身回声鲁棒。全程 try/except 包裹，
# 监听失败即回退为正常阻塞播放（贴合麦克风链路脆弱、必须 fail-safe 的现实）。
BARGE_IN_ENABLED = True              # 总开关；若打断逻辑在某些声学环境下不稳，置 False 即恢复旧行为
BARGE_IN_WORDS = ["停", "停一下", "别说了", "闭嘴", "安静", "等一下"]  # 停止词（唤醒词另从 WAKE_WORDS 取）
BARGE_IN_MIN_PEAK = 0.18            # 仅当输入峰值≥此值才跑识别：低于则视为底噪/自身回声，跳过省算力
BARGE_IN_DECODE_GAP = 0.45         # 监听线程两次本地识别的最小间隔（秒），限制播放期间 CPU 占用
