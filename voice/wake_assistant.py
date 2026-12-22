#!/usr/bin/env python3
"""
小乐 语音助手 —— 唤醒词 + 连续对话
- 说『小乐』唤醒 → 进入对话模式；不唤醒不响应。
- 唤醒后正常说话即可（无需再喊唤醒词）；静默超时自动休眠。
- 说『再见/闭嘴/不要说话了』等可手动休眠。

实现：arecord 持续采集 ReSpeaker(ch0) → Silero VAD 自动切句 →
SenseVoice(sherpa-onnx) 识别 → 命中唤醒词进入对话 → LLM(Ollama) → TTS 播放。

用法：
    python3 wake_assistant.py              # 正常运行
    python3 wake_assistant.py --selftest 20  # 只测麦克风/VAD/识别 20 秒（不调用 LLM/TTS）
"""
import sys, os, time, re, subprocess, fcntl, random, threading, itertools
import numpy as np

PROJECT_ROOT = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, PROJECT_ROOT)
import warnings; warnings.filterwarnings("ignore")
try:
    sys.stdout.reconfigure(line_buffering=True)  # 即使被重定向到日志也能实时看到输出
except Exception:
    pass

from config import *  # noqa
from audio_utils import find_audio_devices, play_audio
from canned_audio import CannedAudio
from pipeline import ASREngine, LLMEngine, TTSEngine
from cloud_services import build_hybrid_stack
from streaming_utils import clause_cut
from wake_detect import WAKE_WORDS, build_wake_norm, match_wake
from conversation_context import is_near_duplicate
from iot_bridge import build_bridge_from_config
import mic_recovery
import sherpa_onnx

# ================= 可调参数（不灵敏/误触发就调这里）=================
MIC_CHANNELS  = 2            # ReSpeaker 原生 2 声道
USE_CHANNEL   = 0            # 用 ch0（处理后主通道；ch1 基本是静音）
MIC_GAIN      = 1.0          # 不加数字增益：实测原始音频 peak~0.65/语音 rms~0.13 本就够响；
                             # 之前 >1 会 clip 削波，导致 Silero VAD 认不出语音、切出噪声碎片
FAST_WAKE     = True         # 后台线程滚动 ASR，不阻塞主循环（短促「小乐」主路径）
VAD_MODEL     = os.path.join(PROJECT_ROOT, "models/vad/silero_vad.onnx")
VAD_THRESHOLD = 0.15         # ReSpeaker 底噪下略降，避免永远「在说话」却不结句
VAD_FLUSH_INTERVAL = 1.0     # 休眠态：检测到语音后每隔 N 秒 flush 一次，逼 VAD 出段
SEG_MIN_PEAK  = 0.05         # 休眠态整段峰值门槛（原 0.08 易漏小声唤醒）
VAD_MIN_SIL   = 0.12         # 句末静音略短，更快出段
# 休眠态滚动 ASR：不等 VAD 切整句，听到「小乐」即唤醒
WAKE_SCAN_WIN = 1.6          # 滚动窗口（覆盖「小乐你好」）
WAKE_SCAN_HOP = 0.25         # 扫描间隔
WAKE_SCAN_MIN_PEAK = 0.04    # 滚动窗峰值门槛（低于 SEG_MIN_PEAK）
VAD_MIN_SPEE  = 0.15         # 最短语音（秒），允许只说「小乐」两字
VAD_MAX_SPEE  = 12.0         # 最长一句（秒）
ASR_MIN_RMS   = 0.006        # 低于此能量的"句子"当噪声丢弃（ch0 小声唤醒）
READ_MS       = 100          # 每次从麦克风读多少毫秒
IDLE_TIMEOUT  = 25.0         # 唤醒后无人说话多久自动休眠（秒）
# WAKE_WORDS / match_wake 见 wake_detect.py
SLEEP_WORDS   = [
    "再见", "退下", "拜拜", "休息吧", "先休息", "睡吧", "不用了", "没事了",
    "闭嘴", "闭嘴吧", "别说话", "不要说话", "不要说话了", "别说", "别说了",
    "安静", "安静点", "停", "停下", "别吵", "打住", "别讲了", "不要讲了",
]

# 唤醒回应：自然口语，随机一句，预生成零延迟
WAKE_ACKS     = ["哎，在呢", "嗯，我在", "诶，怎么啦", "在的，你说"]
WAKE_ACK_TEXT = WAKE_ACKS[0]   # 兼容旧引用
# 剥离唤醒词后若只剩寒暄，不当成「带问题」——避免误走 LLM+现场 Kokoro（慢）
REST_NOT_QUERY = frozenset({
    "你好", "您好", "嗨", "哈喽", "在吗", "吗", "呀", "啊", "嗯", "哈",
})
# 休眠回应
SLEEP_ACKS    = ["好嘞", "那我先歇着了", "随时叫我", "拜拜～"]
# 超时休眠
IDLE_ACKS     = ["没声了，我先休息一下", "好像没人说话，睡了啊", "那我歇会儿"]
# 思考提示音：关闭（Kokoro 合成慢，会多等数秒；LLM 本身约 0.5s）
THINKING_TIPS = [""]
ACK_SETTLE    = 0.12          # 预生成短句后的冷却（仅清回声，尽量短）
REPLY_SETTLE  = 0.50          # 长回复后的冷却（秒）
# ====================================================================


def _clear_dialog_context(llm) -> None:
    """休眠时清空共享对话历史，避免跨会话污染与复读。"""
    if llm is None:
        return
    if hasattr(llm, "clear_history"):
        llm.clear_history()
        print("  [上下文] 已清空对话历史")
        return
    ctx = getattr(llm, "context", None)
    if ctx is not None:
        ctx.clear()
        print("  [上下文] 已清空对话历史")


def _is_duplicate_playback(text: str) -> bool:
    """与上一轮播报高度相似则跳过 TTS，避免复读。"""
    ref, until = _spoken_snapshot()
    if time.time() > until:
        return False
    if not ref or not (text or "").strip():
        return False
    return is_near_duplicate(text, ref)


def norm_text(t: str) -> str:
    """去标点/空格，便于做唤醒词子串匹配。"""
    return re.sub(r"[\s,，。、!！?？.~…:：;；\"'`]+", "", t or "")


def is_real_query(rest: str) -> bool:
    """唤醒词后面是否跟了真实问题（「你好」等寒暄不算）。"""
    r = norm_text(rest)
    if not r:
        return False
    if r in REST_NOT_QUERY:
        return False
    if len(r) <= 2:
        return False
    return True


# ===== [语音联动] 语音控制书包模式：识别「进入专注/普通模式」意图，下发 mode_switch 给 ESP32 =====
# 先判“退出/普通”，避免「退出专注模式」里的“专注模式”被误判成进入专注。
_NORMAL_MODE_WORDS = ["普通模式", "正常模式", "退出专注", "关闭专注", "取消专注", "结束专注", "不专注了"]
_FOCUS_MODE_WORDS = ["专注模式", "进入专注", "开启专注", "打开专注", "开始专注", "专注一下"]


def match_mode_switch(nt: str):
    """nt 为 norm_text 后的识别文本；命中返回 'normal_mode'/'focus_mode'，否则 None。"""
    for w in _NORMAL_MODE_WORDS:
        if norm_text(w) in nt:
            return "normal_mode"
    for w in _FOCUS_MODE_WORDS:
        if norm_text(w) in nt:
            return "focus_mode"
    return None


# ===== 自身回声抑制：记住小乐刚说过的话，避免麦克风听到自己又触发一轮（死循环）=====
# _spoken 由主线程 / TTS 播放线程写，被后台快速唤醒线程读；用锁保证 (norm, until) 原子，
# 否则读线程可能看到「新 norm + 旧 until」的半更新状态，漏判回声或误丢用户命令。
_spoken = {"norm": "", "until": 0.0}
_spoken_lock = threading.Lock()

# 每轮流式合成用独立的临时文件名（含递增序号），避免上一轮残留 future 覆盖下一轮的同名 wav
_reply_seq = itertools.count()

# [打断] barge-in 协调用：_barge_run 标记"播报中、监听线程应运行"，_barge_event 标记"已检测到打断"。
# 播放函数据 _barge_event 终止 aplay；_speak_stream/handle 据其决定是否跳过"没听清"兜底与播后冷却。
_barge_run = threading.Event()
_barge_event = threading.Event()


def _spoken_snapshot():
    """原子读取 (norm, until)。"""
    with _spoken_lock:
        return _spoken["norm"], _spoken["until"]


def _remember_spoken(text: str, guard: float = 6.0):
    """记录小乐刚说出口的内容，并设一个回声保护窗口（从播放结束算起）。"""
    with _spoken_lock:
        _spoken["norm"] = norm_text(text)
        _spoken["until"] = time.time() + guard


def _is_self_echo(text: str) -> bool:
    """这段识别文本是否是小乐自己刚说的话（声音被麦克风收回去了）。"""
    ref, until = _spoken_snapshot()
    if time.time() > until:
        return False
    s = norm_text(text)
    if not s or not ref:
        return False
    # 短片段（如"再见""停""不用了"）一律放行，否则会把用户的休眠/打断命令误判成回声
    if len(s) < 4:
        return False
    if s in ref or ref in s:
        return True
    # 识别不全的回声：按字符重叠比例兜底
    common = sum(1 for ch in s if ch in ref)
    return common / len(s) >= 0.6


def normalize_audio(seg: np.ndarray, target_peak: float = 0.5) -> np.ndarray:
    """把一段语音的峰值拉到 target_peak，帮助识别偏小声的语音（仅用于识别，不影响 VAD）。"""
    if len(seg) == 0:
        return seg
    peak = float(np.max(np.abs(seg)))
    if peak < 1e-4:
        return seg
    gain = min(target_peak / peak, 8.0)
    return np.clip(seg * gain, -1.0, 1.0).astype(np.float32)


class BackgroundFastWake:
    """休眠态：后台线程周期性本地 ASR，主循环只喂音频不阻塞。"""
    def __init__(self, asr_engine, wake_norm: list, window_sec: float, hop_sec: float, min_peak: float):
        self.asr = asr_engine
        self.wake_norm = wake_norm
        self.max_n = int(16000 * window_sec)
        self.hop_sec = hop_sec
        self.min_peak = min_peak
        self._lock = threading.Lock()
        self._buf = np.zeros(0, dtype=np.float32)
        self._hit = None
        self._stop = False
        self._thread = threading.Thread(target=self._worker, name="fast_wake", daemon=True)
        self._thread.start()

    def _worker(self):
        while not self._stop:
            time.sleep(self.hop_sec)
            with self._lock:
                if len(self._buf) < int(16000 * 0.28):
                    continue
                buf = self._buf.copy()
            if float(np.max(np.abs(buf))) < self.min_peak:
                continue
            lock = getattr(self.asr, "_decode_lock", None)
            if lock:
                lock.acquire()
            try:
                st = self.asr.recognizer.create_stream()
                st.accept_waveform(16000, normalize_audio(buf))
                self.asr.recognizer.decode_stream(st)
                text = self.asr._clean_text(st.result.text or "")
            finally:
                if lock:
                    lock.release()
            if match_wake(text, self.wake_norm):
                with self._lock:
                    self._hit = text

    def feed(self, chunk: np.ndarray):
        with self._lock:
            self._buf = np.concatenate([self._buf, chunk.astype(np.float32)])
            if len(self._buf) > self.max_n:
                self._buf = self._buf[-self.max_n:]

    def pop_hit(self):
        with self._lock:
            hit = self._hit
            self._hit = None
            return hit

    def reset(self):
        with self._lock:
            self._buf = np.zeros(0, dtype=np.float32)
            self._hit = None

    def stop(self):
        self._stop = True


class StreamingVAD:
    """把任意长度的 float32 16k 音频喂进去，吐出完整的语音段。"""
    def __init__(self):
        c = sherpa_onnx.VadModelConfig()
        c.silero_vad.model = VAD_MODEL
        c.silero_vad.threshold = VAD_THRESHOLD
        c.silero_vad.min_silence_duration = VAD_MIN_SIL
        c.silero_vad.min_speech_duration = VAD_MIN_SPEE
        c.silero_vad.max_speech_duration = VAD_MAX_SPEE
        c.sample_rate = 16000
        self.window = c.silero_vad.window_size
        self.vad = sherpa_onnx.VoiceActivityDetector(c, buffer_size_in_seconds=30)
        self._buf = np.zeros(0, dtype=np.float32)

    def feed(self, samples: np.ndarray):
        out = []
        self._buf = np.concatenate([self._buf, samples.astype(np.float32)])
        while len(self._buf) >= self.window:
            frame = np.ascontiguousarray(self._buf[:self.window])
            self._buf = self._buf[self.window:]
            self.vad.accept_waveform(frame)
            while not self.vad.empty():
                out.append(np.array(self.vad.front.samples, dtype=np.float32))
                self.vad.pop()
        return out

    def flush_pending(self) -> list:
        """强制结束当前语音段（ReSpeaker 底噪下 VAD 可能长期不出句）。"""
        try:
            self.vad.flush()
        except Exception:
            pass
        out = []
        while not self.vad.empty():
            out.append(np.array(self.vad.front.samples, dtype=np.float32))
            self.vad.pop()
        return out

    def reset(self):
        try:
            self.vad.reset()
        except Exception:
            pass
        self._buf = np.zeros(0, dtype=np.float32)


def open_mic(mic_device: str) -> subprocess.Popen:
    cmd = ["arecord", "-D", mic_device, "-f", "S16_LE", "-r", "16000",
           "-c", str(MIC_CHANNELS), "-t", "raw", "-q", "-"]
    return subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)


def read_mono(mic: subprocess.Popen, n_bytes: int):
    raw = mic.stdout.read(n_bytes)
    if not raw:
        return None
    a = np.frombuffer(raw, dtype=np.int16).astype(np.float32) / 32768.0
    if MIC_CHANNELS > 1:
        n = (len(a) // MIC_CHANNELS) * MIC_CHANNELS
        a = a[:n].reshape(-1, MIC_CHANNELS)[:, USE_CHANNEL]
    if MIC_GAIN != 1.0:
        a = np.clip(a * MIC_GAIN, -1.0, 1.0)
    return np.ascontiguousarray(a)


def drain_mic(mic: subprocess.Popen, vad: StreamingVAD):
    """丢弃播放 TTS 期间缓冲的麦克风音频并重置 VAD，避免自己听到自己（回声自触发）。"""
    fd = mic.stdout.fileno()
    fl = fcntl.fcntl(fd, fcntl.F_GETFL)
    fcntl.fcntl(fd, fcntl.F_SETFL, fl | os.O_NONBLOCK)
    try:
        while True:
            d = mic.stdout.read(65536)
            if not d:
                break
    except Exception:
        pass
    finally:
        fcntl.fcntl(fd, fcntl.F_SETFL, fl)
    vad.reset()


def drain_settle(mic, vad, cooldown: float = 0.7):
    """播放后主动冷却：在 cooldown 秒内持续丢弃麦克风数据（吃掉回声尾巴+房间混响），
    再排空残留并重置 VAD。比"清一次→sleep→再清一次"更稳，能彻底掐断自触发循环。"""
    fd = mic.stdout.fileno()
    fl = fcntl.fcntl(fd, fcntl.F_GETFL)
    fcntl.fcntl(fd, fcntl.F_SETFL, fl | os.O_NONBLOCK)
    end = time.time() + cooldown
    try:
        while time.time() < end:
            try:
                d = mic.stdout.read(65536)
            except Exception:
                d = None
            if not d:
                time.sleep(0.02)   # 暂无数据，稍等让回声尾巴继续到达再丢弃
    finally:
        fcntl.fcntl(fd, fcntl.F_SETFL, fl)
    drain_mic(mic, vad)   # 最后再排空残留 + vad.reset()


def run_meter(mic_device: str, seconds: int):
    """实时电平表：每 0.5s 打印 ch0/ch1 的 rms/peak，用来确认麦克风到底采到多大的声音。"""
    mic = open_mic(mic_device)
    read_bytes = int(16000 * 0.1) * MIC_CHANNELS * 2
    win = int(16000 * 0.5)
    buf = np.zeros((0, MIC_CHANNELS), dtype=np.float32)
    mx0 = 0.0
    print(f"\n>>> 电平表 {seconds}s：请反复清晰地说『小乐你好』，看 ch0 数值随说话是否跳高：\n")
    t_end = time.time() + seconds
    while time.time() < t_end:
        raw = mic.stdout.read(read_bytes)
        if not raw:
            print("  [arecord 无数据]"); break
        a = np.frombuffer(raw, dtype=np.int16).astype(np.float32) / 32768.0
        n = (len(a) // MIC_CHANNELS) * MIC_CHANNELS
        a = a[:n].reshape(-1, MIC_CHANNELS)
        if MIC_GAIN != 1.0:
            a = np.clip(a * MIC_GAIN, -1.0, 1.0)
        buf = np.concatenate([buf, a])
        while len(buf) >= win:
            w = buf[:win]; buf = buf[win:]
            c0 = w[:, 0]; c1 = w[:, 1] if MIC_CHANNELS > 1 else w[:, 0]
            r0 = float(np.sqrt(np.mean(c0 ** 2))); p0 = float(np.max(np.abs(c0)))
            r1 = float(np.sqrt(np.mean(c1 ** 2))); p1 = float(np.max(np.abs(c1)))
            mx0 = max(mx0, p0)
            bar = "#" * min(50, int(r0 * 500))
            print(f"  ch0 rms={r0:.3f} peak={p0:.3f} | ch1 rms={r1:.3f} peak={p1:.3f} |{bar}")
    mic.terminate()
    print(f"\n>>> 电平表结束。ch0 最大峰值={mx0:.3f}")


def _acquire_singleton_lock():
    """避免两个进程同时占用 ReSpeaker（会导致 arecord 立刻 EOF）。"""
    path = "/tmp/xiaole_wake.lock"
    fp = open(path, "w")
    try:
        fcntl.flock(fp.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        print("错误：已有小乐进程在运行（麦克风被占用）。请先：")
        print("  systemctl --user stop xiaole   或   pkill -f wake_assistant.py")
        sys.exit(1)
    fp.write(str(os.getpid()))
    fp.flush()
    return fp


def main():
    _lock_fp = _acquire_singleton_lock()
    selftest = 0
    meter = 0
    if "--meter" in sys.argv:
        i = sys.argv.index("--meter")
        meter = int(sys.argv[i + 1]) if i + 1 < len(sys.argv) else 15
    if "--selftest" in sys.argv:
        i = sys.argv.index("--selftest")
        selftest = int(sys.argv[i + 1]) if i + 1 < len(sys.argv) else 15

    print("=" * 56)
    print("    小乐 语音助手" + ("（自检模式）" if selftest else "（唤醒词模式）"))
    print("=" * 56)

    mic_device, speaker = find_audio_devices()
    print(f"\n>>> 麦克风: {mic_device} (ch{USE_CHANNEL})  扬声器: {speaker}")

    # 把 ALSA 播放音量拉满，防止系统音量被调低导致听不见
    _card_m = re.search(r'\d+', speaker)
    if _card_m:
        _cn = _card_m.group()
        for _ctrl in ["PCM", "Master", "Speaker", "Headphone"]:
            subprocess.run(["amixer", "-c", _cn, "sset", _ctrl, "100%"],
                           capture_output=True, timeout=3, check=False)
        for _ctrl in ["Headset", "Capture", "Mic", "ADC"]:
            subprocess.run(["amixer", "-c", _cn, "sset", _ctrl, "100%"],
                           capture_output=True, timeout=3, check=False)

    if meter:
        run_meter(mic_device, meter)
        return

    print("\n>>> 初始化 ASR...")
    local_asr = ASREngine()
    local_asr._decode_lock = threading.Lock()
    vad = StreamingVAD()
    wake_norm = build_wake_norm()
    fast_wake = BackgroundFastWake(
        local_asr, wake_norm, WAKE_SCAN_WIN, WAKE_SCAN_HOP, WAKE_SCAN_MIN_PEAK
    )

    llm = tts = asr = None
    iot = None
    canned = CannedAudio(os.path.join(PROJECT_ROOT, globals().get("CANNED_AUDIO_DIR", "assets/canned")))
    if not selftest:
        print("\n>>> 初始化对话与语音合成引擎...")
        local_llm = LLMEngine()
        local_tts = TTSEngine()
        asr, llm, tts = build_hybrid_stack(local_asr, local_llm, local_tts)
        if canned.count() == 0:
            print("[TTS] 未找到预生成短句，将按需合成语音")
        else:
            print(f"[TTS] 预生成短句 {canned.count()} 条（Kokoro 零延迟播放）✓")

        # 接入智能书包 v5/bag MQTT（朗读家长消息 / 上报语音事件；不可用时自动降级，不影响语音）
        try:
            iot = build_bridge_from_config()
            iot.start()
        except Exception as _e:
            print(f"[IoT] 初始化异常，忽略并继续：{_e}")
            iot = None

    def asr_text(seg: np.ndarray, force_local: bool = False) -> str:
        if asr is not None:
            return asr.transcribe_segment(normalize_audio(seg), 16000, force_local=force_local)
        with local_asr._decode_lock:
            st = local_asr.recognizer.create_stream()
            st.accept_waveform(16000, normalize_audio(seg))
            local_asr.recognizer.decode_stream(st)
            return local_asr._clean_text(st.result.text or "")

    def say(text: str, streaming: bool = False, preset: bool = False):
        """preset=True：播放预生成 Kokoro wav；否则现场 Kokoro 合成（LLM 回复）。"""
        if tts is None or not text:
            return
        if not preset and _is_duplicate_playback(text):
            print(f"[跳过重复播报] {text[:40]!r}...")
            return
        if streaming:
            tts.synthesize_streaming(text, speaker)
            _remember_spoken(text)
            return
        wav = canned.path_for(text) if preset else None
        if not wav:
            wav = tts.synthesize(text)
        if wav:
            play_audio(speaker, wav, quiet=preset)
        _remember_spoken(text)

    def say_streaming(text: str):
        """句级流式：把回复按中文标点切句，第一句合成完立即播放，
        播放当前句的同时后台合成下一句（用 MiMo/本地）。单句回复等同普通播放。
        注意：当前已由 _speak_stream 取代，未被调用（保留作参考）。"""
        if tts is None or not text:
            return
        import queue as _q
        sents = [s.strip() for s in re.split(r'(?<=[。！？!?\n])', text) if s.strip()]
        if len(sents) <= 1:
            wav = tts.synthesize(text)
            if wav:
                play_audio(speaker, wav, quiet=True)
            _remember_spoken(text)
            return
        tok = next(_reply_seq)
        pq = _q.Queue()

        def _player():
            while True:
                w = pq.get()
                if w is None:
                    break
                try:
                    play_audio(speaker, w, quiet=True)
                except Exception:
                    pass
        pt = threading.Thread(target=_player, daemon=True)
        pt.start()
        try:
            for i, s in enumerate(sents):
                wav = tts.synthesize(s, f"/tmp/xiaole_reply_{tok}_{i}.wav")
                if wav:
                    pq.put(wav)
        finally:
            pq.put(None)
            pt.join()
        _remember_spoken(text)

    def _speak_stream(make_iter):
        """消费 LLM token 流：凑够一个子句就提交合成（多句并发，不串行等待），
        播放线程按生成顺序依次播放。LLM 生成 + 多句 TTS 合成 + 播放三者全程重叠。
        返回 (是否出过声, 完整文本)。"""
        from concurrent.futures import ThreadPoolExecutor
        import queue as _q
        snap_norm, snap_until = _spoken_snapshot()
        tok = next(_reply_seq)        # 本轮临时文件名前缀，避免跨轮同名覆盖
        ex = ThreadPoolExecutor(max_workers=4)
        fq = _q.Queue()           # 按序传递 future 给播放线程
        full = ""
        buf = ""
        idx = 0
        spoke = False
        first_clause = True
        dup_logged = False
        submitted = []            # 本轮已提交的子句，用于轮内去重（防小模型复读同一句）

        def _synth(seg, i):
            try:
                return tts.synthesize(seg, f"/tmp/xiaole_reply_{tok}_{i}.wav")
            except Exception:
                return ""

        def _player():
            while True:
                fut = fq.get()
                if fut is None:
                    break
                if _barge_event.is_set():
                    # [打断] 已被打断：排空剩余 future + 删临时文件，不再播放
                    try:
                        _w = fut.result()
                        if _w:
                            os.unlink(_w)
                    except Exception:
                        pass
                    continue
                try:
                    wav = fut.result()
                except Exception:
                    wav = ""
                if wav:
                    try:
                        play_audio(speaker, wav, quiet=True,
                                   stop_event=(_barge_event if _barge_on else None))
                    except Exception:
                        pass
                    finally:
                        try:
                            os.unlink(wav)   # 播完即删，避免 /tmp 堆积
                        except OSError:
                            pass
        # [打断] 开播前清打断标志并启动监听线程（播报中可被唤醒词/停止词打断）
        _barge_event.clear()
        bt = None
        if _barge_on:
            _barge_run.set()
            bt = threading.Thread(target=_barge_listener, daemon=True)
            bt.start()
        pt = threading.Thread(target=_player, daemon=True)
        pt.start()

        def _submit(seg):
            nonlocal idx, spoke, dup_logged
            # 跨轮去重：与上一轮播报高度相似则跳过
            if (
                snap_norm
                and time.time() <= snap_until
                and is_near_duplicate(seg, snap_norm)
            ):
                if not dup_logged:
                    print(f"[跳过重复播报] {seg[:40]!r}...")
                    dup_logged = True
                return
            # 轮内去重：本轮已说过的子句不再重复（小模型有时会复读同一句）
            if any(is_near_duplicate(seg, prev) for prev in submitted):
                if not dup_logged:
                    print(f"[跳过轮内重复] {seg[:40]!r}...")
                    dup_logged = True
                return
            fq.put(ex.submit(_synth, seg, idx))   # 立即并发提交，不等结果
            submitted.append(seg)
            idx += 1
            spoke = True

        try:
            for piece in make_iter():
                if not piece:
                    continue
                buf += piece
                full += piece
                while True:
                    cut = clause_cut(buf, is_first=first_clause)
                    if cut is None:
                        break
                    sent = buf[:cut].strip()
                    buf = buf[cut:]
                    if sent:
                        _submit(sent)
                        first_clause = False
            rem = buf.strip()
            if rem:
                _submit(rem)
        except Exception as e:
            print(f"[流式播报错误] {e}")
        finally:
            fq.put(None)
            pt.join()
            _barge_run.clear()
            if bt is not None:
                bt.join(timeout=1.0)   # 确保监听线程退出，主循环恢复独占麦克风
            ex.shutdown(wait=False)
        if full.strip():
            _remember_spoken(full)
        return spoke, full.strip()

    def handle(query: str, ack: bool = False):
        """流式处理：先即时应答(可选)，再 LLM 边生成边按句合成播放，最大化重叠。"""
        print(f"  你说：{query}")
        t_start = time.time()
        if ack:
            say(random.choice(WAKE_ACKS), preset=True)
        drain_mic(mic, vad)
        # [语音联动] LLM 生成期间亮琥珀「思考」指示灯，生成结束回「在听」（受唤醒指示灯总开关约束）
        _think_ind = (
            iot is not None
            and globals().get("IOT_VOICE_WAKE_INDICATOR", True)
            and globals().get("IOT_VOICE_THINKING_INDICATOR", True)
        )
        if _think_ind:
            iot.publish_cmd("indicator", "thinking")
        try:
            spoke, full = _speak_stream(lambda: llm.chat_stream(query))
        except Exception as e:
            print(f"[流式失败，回退非流式] {e}")
            spoke, full = False, ""
        interrupted = _barge_on and _barge_event.is_set()   # [打断] 本轮是否被用户插话打断
        if _think_ind:
            iot.publish_cmd("indicator", "listening")
        # 被打断时不要再播"没听清"——那是没出声时的兜底，打断属于正常停播
        if not spoke and not interrupted:
            say(random.choice(["没听清，再说一遍？", "嗯……我没太明白", "这个我不太确定"]),
                preset=True)
        route = getattr(llm, "last_route", "local")
        print(f"  小乐：{full}   ({time.time() - t_start:.1f}s, {route}{'，被打断' if interrupted else ''})")
        if iot is not None and globals().get("IOT_REPORT_DIALOG", False):
            iot.publish_event("dialog", user=query, reply=full, route=route)
        # [语音联动] 可选：把小乐的回复以 screen_text 镜像到书包屏幕（默认关，需 ESP32 实现显示）
        if iot is not None and full and globals().get("IOT_VOICE_MIRROR_REPLY_TO_SCREEN", False):
            iot.publish_cmd("screen_text", full)
        return interrupted

    mic = open_mic(mic_device)
    read_bytes = int(16000 * READ_MS / 1000) * MIC_CHANNELS * 2

    sleep_norm = [norm_text(w) for w in SLEEP_WORDS]

    # [打断] barge-in 配置与监听线程。仅在小乐播报时运行——此刻主线程不读麦克风，
    # 监听线程是麦克风唯一读者，无双读竞争；播报结束即停。任何异常都静默退出，回退正常播放。
    _barge_on   = bool(globals().get("BARGE_IN_ENABLED", True))
    _barge_norm = [norm_text(w) for w in globals().get("BARGE_IN_WORDS", [])]
    _barge_peak = float(globals().get("BARGE_IN_MIN_PEAK", 0.18))
    _barge_gap  = float(globals().get("BARGE_IN_DECODE_GAP", 0.45))

    def _barge_listener():
        try:
            win = np.zeros(0, dtype=np.float32)
            last_dec = 0.0
            while _barge_run.is_set() and not _barge_event.is_set():
                m = read_mono(mic, read_bytes)
                if m is None:
                    break
                if m.size:
                    win = np.concatenate([win, m])[-int(16000 * 1.4):]
                peak = float(np.max(np.abs(m))) if m.size else 0.0
                if peak < _barge_peak:          # 太轻：底噪/自身回声，不值得跑识别
                    continue
                now = time.time()
                if now - last_dec < _barge_gap or win.size < 8000:
                    continue
                last_dec = now
                txt = asr_text(win, force_local=True)   # 仅本地，快；不打云端
                nt = norm_text(txt)
                if not nt:
                    continue
                if match_wake(txt, wake_norm) or any(w and w in nt for w in _barge_norm):
                    print(f"[打断] 用户插话「{txt}」→ 停止播报")
                    _barge_event.set()
                    return
        except Exception as e:
            print(f"[打断监听异常，忽略] {e}")

    def _strip_wake(text: str) -> str:
        rest = text
        for w in WAKE_WORDS:
            rest = re.sub(re.escape(w), "", rest)
        return re.sub(r"^[\s,，。、!！?？.~…]+", "", rest).strip()

    def _on_wake(text: str, via: str = "vad"):
        nonlocal state, last
        state = "AWAKE"
        last = time.time()
        if iot is not None:
            iot.publish_event("wake", via=via)
            # [语音联动] 唤醒 → 点亮书包指示灯（best-effort，断线静默降级）
            if globals().get("IOT_VOICE_WAKE_INDICATOR", True):
                iot.publish_cmd("indicator", "listening")
        rest = _strip_wake(text)
        has_q = is_real_query(rest)
        t0 = time.time()
        if has_q:
            print(f"  ✅ 已唤醒(含问题) [{via}]")
            _intr = handle(rest, ack=True)
            if _intr:
                vad.reset()   # [打断] 不做长冷却，立刻回到聆听，接住用户接下来的话
            else:
                drain_settle(mic, vad, cooldown=REPLY_SETTLE)
        else:
            print(f"  ✅ 已唤醒 [{via}]")
            say(random.choice(WAKE_ACKS), preset=True)
            drain_settle(mic, vad, cooldown=ACK_SETTLE)
        print(f"  [唤醒耗时] {time.time() - t0:.2f}s")
        last = time.time()
        fast_wake.reset()
        vad.reset()

    if selftest:
        print(f"\n>>> 自检 {selftest}s：现在请正常说话（试试『小乐你好』）。看下面识别结果和能量值：\n")
        t_end = time.time() + selftest
        while time.time() < t_end:
            mono = read_mono(mic, read_bytes)
            if mono is None:
                break
            for seg in vad.feed(mono):
                rms = float(np.sqrt(np.mean(seg ** 2)))
                txt = asr_text(seg)
                woke = match_wake(txt, wake_norm)
                flag = " <== 命中唤醒词!" if woke else ""
                print(f"  [{len(seg)/16000:4.1f}s rms={rms:.3f}] {txt!r}{flag}")
        mic.terminate()
        print("\n>>> 自检结束。若能看到你说的话且『小乐』命中，就可以正常运行了。")
        return

    state = "SLEEP"
    last = time.time()
    last_vad_flush = 0.0

    def _process_wake_segment(seg: np.ndarray, via: str):
        nonlocal state, last
        if seg.size == 0:   # VAD 偶发切出零长段；不守卫会在下面 np.max 抛 zero-size 崩溃→服务重启
            return
        rms = float(np.sqrt(np.mean(seg ** 2)))
        peak = float(np.max(np.abs(seg)))
        if peak < SEG_MIN_PEAK:
            if state == "SLEEP":
                print(f"[底噪] peak={peak:.3f}（请靠近麦克风大声说『小乐』）")
            return
        if rms < ASR_MIN_RMS:
            if state == "SLEEP":
                print(f"[能量过低] rms={rms:.4f}")
            return
        text = asr_text(seg, force_local=True)
        woke = match_wake(text, wake_norm)
        # 本地未命中时的云端复核：默认仅在本地识别出非空文本时才复核，纯噪声/静音段
        # （本地空结果）直接跳过，省 MiMo token + 延迟。后台快速唤醒线程仍在本地持续扫描，
        # 是主唤醒路径，这里只是 VAD 整段路径的兜底。
        if not woke and asr is not None:
            require_local = globals().get("WAKE_CLOUD_RETRY_REQUIRE_LOCAL_TEXT", True)
            if (not require_local) or norm_text(text):
                text_cloud = asr_text(seg, force_local=False)
                if match_wake(text_cloud, wake_norm):
                    text, woke = text_cloud, True
        if not norm_text(text):
            return
        if _is_self_echo(text):
            print(f"[忽略回声] {text!r}")
            return
        print(f"[听到] {text!r}  (rms={rms:.3f} 状态={state} 唤醒={woke})")
        if state == "SLEEP" and woke:
            print(f"[{via}听到] {text!r}")
            _on_wake(text, via=via)

    print("\n" + "=" * 56)
    print("  💤 待唤醒 —— 请说『小乐』或『小乐你好』（后台快速识别 + VAD）")
    print("=" * 56 + "\n")

    # ===== 麦克风健康看门狗（检测两种坏相：overrun撕裂 + 恒零死流；判据见 mic_recovery.py）=====
    # 坏流确认后：停采集止血(防 overrun 刷屏 / 刷盘) → MQTT/语音告警"请拔插" → 周期探测，
    # 用户拔插后自动恢复。不再像旧逻辑那样 sys.exit(3) 触发重启风暴——本机 hub 假 ppps，
    # 重启也救不回，只会反复刷 overrun + 撑爆磁盘（曾 55GB/天）。
    _MIC_CHK_PERIOD    = float(globals().get("MIC_CHK_PERIOD", 5.0))
    _MIC_BAD_STREAK    = int(globals().get("MIC_BAD_STREAK", 3))
    _MIC_STANDBY_RECHK = float(globals().get("MIC_STANDBY_RECHECK", 30.0))
    _MIC_REALERT       = float(globals().get("MIC_REALERT", 300.0))
    _MIC_SPEAK         = bool(globals().get("MIC_HEALTH_SPEAK", True))
    _mic_buf = np.zeros(0, dtype=np.float32)
    _mic_chk_last = time.time()
    _mic_bad_streak = 0
    _mic_pause_until = 0.0   # 恢复后短暂暂停评估，等缓冲重新填满

    def _mic_standby(dead_mic):
        """坏流确认：停采集止血，每 _MIC_STANDBY_RECHK 秒探测一次；恢复后返回全新 mic（阻塞至恢复）。"""
        nonlocal _mic_buf, mic_device
        try:
            dead_mic.terminate()
        except Exception:
            pass
        print("[mic] 进入待命态：已停止采集止血（不再刷 overrun / 刷盘），等待物理拔插 ReSpeaker USB…")
        last_alert = time.time()
        while True:
            time.sleep(_MIC_STANDBY_RECHK)        # 不采集 → 不触发 overrun
            try:
                _dev, _ = find_audio_devices()
                cur_dev = _dev or mic_device
            except Exception:
                cur_dev = mic_device
            probe = open_mic(cur_dev)
            buf = np.zeros(0, dtype=np.float32)
            t_end = time.time() + 2.0
            while time.time() < t_end:
                m = read_mono(probe, read_bytes)
                if m is None:
                    break
                buf = np.concatenate([buf, m])
            try:
                probe.terminate()
            except Exception:
                pass
            bad, why, metrics = mic_recovery.assess(buf)
            if not bad and buf.size >= 16000:
                print(f"[mic] 探测到麦克风已恢复 ✓ dev={cur_dev} {metrics}")
                mic_device = cur_dev
                if iot is not None:
                    iot.publish_health("ok", detail="recovered")
                if _MIC_SPEAK:
                    try:
                        say("好了，我又能听见了")
                    except Exception:
                        pass
                _mic_buf = np.zeros(0, dtype=np.float32)
                return open_mic(cur_dev)
            if time.time() - last_alert >= _MIC_REALERT:
                print(f"[mic] 仍为坏流/无设备({why}) {metrics}，继续等待拔插…")
                if iot is not None:
                    iot.publish_health("need_physical_replug", stage=why)
                last_alert = time.time()

    try:
        while True:
            mono = read_mono(mic, read_bytes)
            if mono is None:
                print("[mic] 录音流结束"); break

            # 麦克风健康看门狗：滚动 2s，每 _MIC_CHK_PERIOD 评估一次，连续判坏 _MIC_BAD_STREAK 次才确认
            _mic_buf = np.concatenate([_mic_buf, mono])[-32000:]
            _now_chk = time.time()
            if (_now_chk >= _mic_pause_until and _now_chk - _mic_chk_last >= _MIC_CHK_PERIOD
                    and len(_mic_buf) >= 16000):
                _mic_chk_last = _now_chk
                _bad, _why, _m = mic_recovery.assess(_mic_buf)
                _mic_bad_streak = _mic_bad_streak + 1 if _bad else 0
                if _mic_bad_streak >= _MIC_BAD_STREAK:
                    print(f"[mic] ★确认麦克风坏流({_why}) {_m} — 软件无法恢复，需物理拔插 USB")
                    if iot is not None:
                        iot.publish_health("need_physical_replug", stage=_why,
                                           rms=round(_m.get("rms", 0.0), 4),
                                           uniq=_m.get("uniq"),
                                           zero_ratio=round(_m.get("zero_ratio", 0.0), 3))
                    if _MIC_SPEAK:
                        try:
                            say("麦克风好像坏了，请帮我把 U S B 拔下来再插上")
                        except Exception:
                            pass
                    mic = _mic_standby(mic)        # 阻塞到恢复，返回新 mic
                    _mic_bad_streak = 0
                    _mic_buf = np.zeros(0, dtype=np.float32)
                    _mic_pause_until = time.time() + 1.5
                    try:
                        vad.reset(); fast_wake.reset()
                    except Exception:
                        pass
                    state = "SLEEP"
                    continue

            # 朗读家长经 Web 下发的 screen_text / 模式切换确认
            # （在主线程串行播放，避免与 TTS / 扬声器竞态；播完清回声缓冲）
            if iot is not None:
                _spoke_incoming = False
                while True:
                    _pending = iot.pop_speak()
                    if not _pending:
                        break
                    print(f"[IoT] 朗读下发文本：{_pending!r}")
                    say(_pending)
                    _spoke_incoming = True
                if _spoke_incoming:
                    drain_mic(mic, vad)

            if state == "SLEEP" and FAST_WAKE:
                fast_wake.feed(mono)
                hit = fast_wake.pop_hit()
                if hit and not _is_self_echo(hit):
                    print(f"[快速听到] {hit!r}")
                    drain_mic(mic, vad)
                    _on_wake(hit, via="fast")
                    continue

            segs = list(vad.feed(mono))
            if state == "SLEEP":
                try:
                    if vad.vad.is_speech_detected():
                        now = time.time()
                        if now - last_vad_flush >= VAD_FLUSH_INTERVAL:
                            segs.extend(vad.flush_pending())
                            last_vad_flush = now
                except Exception:
                    pass
            for seg in segs:
                if seg.size == 0:   # 跳过 VAD 偶发零长段（SLEEP 与 AWAKE 两路的 np.max 都怕空段）
                    continue
                if state == "SLEEP":
                    _process_wake_segment(seg, "vad")
                    continue
                # AWAKE 对话
                rms = float(np.sqrt(np.mean(seg ** 2)))
                peak = float(np.max(np.abs(seg)))
                if peak < SEG_MIN_PEAK or rms < ASR_MIN_RMS:
                    continue
                text = asr_text(seg, force_local=False)
                nt = norm_text(text)
                if not nt or _is_self_echo(text):
                    if nt and _is_self_echo(text):
                        print(f"[忽略回声] {text!r}")
                    continue
                print(f"[听到] {text!r}  (rms={rms:.3f} 状态=AWAKE)")
                if any(w in nt for w in sleep_norm):
                    state = "SLEEP"
                    _clear_dialog_context(llm)
                    fast_wake.reset()
                    # [语音联动] 手动休眠 → 熄灭书包指示灯
                    if iot is not None and globals().get("IOT_VOICE_WAKE_INDICATOR", True):
                        iot.publish_cmd("indicator", "idle")
                    say(random.choice(SLEEP_ACKS), preset=True)
                    drain_settle(mic, vad, cooldown=ACK_SETTLE)
                    print("  💤 已休眠，需要时再叫『小乐』\n")
                    continue
                # 常用模式指令绕过 LLM。发布状态不代表控制板已执行。
                _mode = None
                if iot is not None and globals().get("IOT_VOICE_MODE_SWITCH", True):
                    _mode = match_mode_switch(nt)
                if _mode:
                    _sent = iot.publish_cmd("mode_switch", _mode)
                    print(f"  [语音联动] mode_switch={_mode} 下发{'成功' if _sent else '失败(降级)'}")
                    mode_name = "专注模式" if _mode == "focus_mode" else "普通模式"
                    say(f"已发送切换到{mode_name}的指令" if _sent else "书包暂未连接，指令没有发出")
                    drain_settle(mic, vad, cooldown=REPLY_SETTLE)
                    last = time.time()
                    continue
                last = time.time()
                _intr = handle(text)
                if _intr:
                    vad.reset()   # [打断] 立刻回到聆听，接住用户接下来的话
                else:
                    drain_settle(mic, vad, cooldown=REPLY_SETTLE)
                last = time.time()

            if state == "AWAKE" and time.time() - last > IDLE_TIMEOUT:
                state = "SLEEP"
                _clear_dialog_context(llm)
                fast_wake.reset()
                # [语音联动] 超时自动休眠 → 熄灭书包指示灯
                if iot is not None and globals().get("IOT_VOICE_WAKE_INDICATOR", True):
                    iot.publish_cmd("indicator", "idle")
                print("  💤 超时自动休眠\n")
                say(random.choice(IDLE_ACKS), preset=True)
                drain_settle(mic, vad, cooldown=ACK_SETTLE)
    except KeyboardInterrupt:
        print("\n再见！")
    finally:
        try:
            if iot is not None:
                iot.stop()
        except Exception:
            pass
        try:
            fast_wake.stop()
        except Exception:
            pass
        try:
            mic.terminate()
        except Exception:
            pass


if __name__ == "__main__":
    main()
