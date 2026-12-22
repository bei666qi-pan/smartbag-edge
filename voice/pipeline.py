#!/usr/bin/env python3
"""
Jetson 本地语音助手 — 全流程管道
ASR (SenseVoice-Small / sherpa-onnx) → LLM (Qwen3-1.7B / Ollama) → TTS (Kokoro)

内存架构说明（Jetson Orin Nano = 统一内存，CPU/GPU 共享 8GB）：
- ASR 用 sherpa-onnx (ONNX Runtime, CPU)，常驻 ~350MB
- LLM 用 Ollama，常驻 GPU(=统一内存)，keep_alive=-1 不卸载，零冷启动
- 三个模块全部常驻，不再用"子进程 + kill 归还内存"的 hack
"""

import sys
import os
import time
import subprocess
import warnings
import re
import numpy as np
import threading
import queue

# 添加项目路径
PROJECT_ROOT = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, PROJECT_ROOT)

from config import *
from audio_utils import find_audio_devices, record_audio, play_audio
from conversation_context import (
    ConversationContext,
    clean_assistant_reply,
    make_conversation_context,
    resolve_context_policy,
)

warnings.filterwarnings("ignore")


# ============================================
# 模块 1: ASR — SenseVoice-Small (sherpa-onnx)
# ============================================
class ASREngine:
    def __init__(self):
        print("[ASR] 加载 SenseVoice-Small (sherpa-onnx / ONNX Runtime, CPU)...")
        import sherpa_onnx
        model_path = os.path.join(PROJECT_ROOT, ASR_MODEL_PATH)
        tokens_path = os.path.join(PROJECT_ROOT, ASR_TOKENS_PATH)
        if not os.path.exists(model_path) or not os.path.exists(tokens_path):
            raise FileNotFoundError(
                f"ASR 模型缺失: {model_path} / {tokens_path}\n"
                f"请确认 models/asr/ 下有 model.int8.onnx 和 tokens.txt"
            )
        self.recognizer = sherpa_onnx.OfflineRecognizer.from_sense_voice(
            model=model_path,
            tokens=tokens_path,
            num_threads=ASR_NUM_THREADS,
            use_itn=ASR_USE_ITN,
            language=ASR_LANGUAGE,
            provider="cpu",
            debug=False,
        )
        print("[ASR] 模型加载完成 ✓")

    def _read_wav_mono16k(self, audio_path: str):
        """读取 wav -> (float32 单声道 samples, 16000)。录音是 2 声道，需混成单声道。"""
        import soundfile as sf
        samples, sr = sf.read(audio_path, dtype="float32", always_2d=True)
        # 多声道 -> 单声道（取平均）
        if samples.shape[1] > 1:
            samples = samples.mean(axis=1)
        else:
            samples = samples[:, 0]
        # SenseVoice 需要 16kHz；录音已是 16k，这里只做兜底重采样
        if sr != 16000:
            n = int(round(len(samples) * 16000 / sr))
            samples = np.interp(
                np.linspace(0, len(samples), n, endpoint=False),
                np.arange(len(samples)), samples
            ).astype(np.float32)
            sr = 16000
        return np.ascontiguousarray(samples), sr

    def transcribe(self, audio_path: str) -> str:
        """识别音频文件，返回纯文本"""
        samples, sr = self._read_wav_mono16k(audio_path)
        stream = self.recognizer.create_stream()
        stream.accept_waveform(sr, samples)
        self.recognizer.decode_stream(stream)
        raw = stream.result.text or ""
        # sherpa-onnx 通常已返回干净文本；保险起见再清一次 SenseVoice 标签
        return self._clean_text(raw)

    def _clean_text(self, raw_text: str) -> str:
        """清除可能残留的 <|xxx|> 特殊 token"""
        cleaned = re.sub(r'<\|[^|]+\|>', '', raw_text).strip()
        return cleaned


# ============================================
# 模块 2: LLM — Qwen3-1.7B (Ollama, GPU 常驻)
# ============================================
class LLMEngine:
    def __init__(self, context: ConversationContext | None = None):
        print("[LLM] 连接 ollama 服务...")
        import ollama
        self.client = ollama
        self.model = LLM_MODEL
        self.context = context if context is not None else make_conversation_context()
        self.system_prompt = SYSTEM_PROMPT
        # think=False 关闭 Qwen3 思维链（/no_think 对此版本 ollama 不生效）
        self._think = not LLM_DISABLE_THINKING  # True=开启思考, False=关闭
        try:
            models = self.client.list()
            names = [m.get('name') or m.get('model') for m in models.get('models', [])]
            print(f"[LLM] 可用模型: {names}")
            print(f"[LLM] 使用模型: {self.model}")
        except Exception as e:
            print(f"[LLM] 连接失败: {e}")
            raise
        # 预热：把模型常驻显存(keep_alive=-1)，第一句话就不冷启动
        print("[LLM] 预热模型 (keep_alive=-1, 常驻显存)...")
        t0 = time.time()
        self.client.chat(
            model=self.model,
            messages=[{"role": "system", "content": self.system_prompt},
                      {"role": "user", "content": "你好"}],
            think=self._think,
            keep_alive=LLM_KEEP_ALIVE,
            options=self._ollama_options("你好"),
        )
        print(f"[LLM] 预热完成 ✓ ({time.time() - t0:.1f}s)")

    def _num_predict_for(self, user_text: str) -> int:
        t = (user_text or "").strip()
        if len(t) <= LLM_SHORT_MAX_CHARS:
            return LLM_NUM_PREDICT_SHORT
        return LLM_NUM_PREDICT

    def _ollama_options(self, user_text: str) -> dict:
        opts = dict(LLM_OPTIONS)
        opts["num_predict"] = self._num_predict_for(user_text)
        return opts

    def clear_history(self) -> None:
        self.context.clear()

    def chat(self, user_text: str) -> str:
        """发送消息给 LLM，返回回复文本"""
        policy = resolve_context_policy(user_text, route_cloud=False)
        messages = self.context.build_messages(
            self.system_prompt, user_text, policy=policy,
        )

        try:
            response = self.client.chat(
                model=self.model,
                messages=messages,
                think=self._think,
                keep_alive=LLM_KEEP_ALIVE,
                options=self._ollama_options(user_text),
            )
            msg = response.get("message", {})
            reply = msg.get("content", "").strip()
            # 兜底：若 content 为空但 thinking 有内容（旧版 ollama 行为），用 thinking
            if not reply and msg.get("thinking"):
                reply = msg["thinking"].strip()
            reply = clean_assistant_reply(reply)
            self.context.record(user_text, reply)
            return reply or "抱歉，我暂时无法回答。"
        except Exception as e:
            print(f"[LLM] 推理错误: {e}")
            return "抱歉，我暂时无法回答。"

    def chat_stream(self, user_text: str):
        """本地 qwen3 流式：逐块 yield content，供边生成边合成。"""
        policy = resolve_context_policy(user_text, route_cloud=False)
        messages = self.context.build_messages(
            self.system_prompt, user_text, policy=policy,
        )
        full = ""
        try:
            stream = self.client.chat(
                model=self.model, messages=messages, think=self._think,
                keep_alive=LLM_KEEP_ALIVE,
                options=self._ollama_options(user_text),
                stream=True,
            )
            for chunk in stream:
                c = chunk.get("message", {}).get("content", "")
                if c:
                    full += c
                    yield c
        except Exception as e:
            print(f"[LLM] 流式错误: {e}")
        full = clean_assistant_reply(full)
        if full:
            self.context.record(user_text, full)


# ============================================
# 模块 3: TTS — Kokoro (流式合成 + 峰值归一化)
# ============================================
class TTSEngine:
    """
    TTS 引擎（config.TTS_ENGINE）：
    - kokoro：sherpa-onnx Kokoro-82M 神经中文（加载失败回退 espeak）
    - vits：vits-melo（本机已知糊，仅显式选用）
    - espeak：兜底，清晰机械音
    """
    VITS_DIR = os.path.join(
        os.path.dirname(os.path.abspath(__file__)),
        "models/tts/vits-melo-tts-zh_en"
    )
    # 中文句子切分标点
    _SENT_SPLIT = re.compile(r'([。！？；\n])')

    def __init__(self):
        print("[TTS] 初始化 TTS...")
        self._tts_type = None  # "kokoro" | "vits" | "espeak"
        self._vits = None
        self._kokoro = None
        self._kokoro_sr = 24000
        self._kokoro_sid = 0
        # sherpa-onnx OfflineTts 非线程安全；wake_assistant._speak_stream 用 4 线程并发合成，
        # 必须串行化 generate()（对照 ASR 的 _decode_lock），否则同一对象并发调用可能崩溃/串数据。
        self._tts_lock = threading.Lock()

        engine = globals().get("TTS_ENGINE", "espeak")
        if engine == "kokoro" and self._try_kokoro():
            self._tts_type = "kokoro"
            print(f"[TTS] Kokoro 加载完成 (sid={self._kokoro_sid}, speed={KOKORO_SPEED}, "
                  f"sr={self._kokoro_sr}, threads={TTS_NUM_THREADS}) ✓")
        elif engine == "vits" and self._try_vits():
            self._tts_type = "vits"
            print(f"[TTS] vits-melo-tts 加载完成 (sr={self._vits_sr}, threads={TTS_NUM_THREADS})")
        else:
            self._tts_type = "espeak"
            if engine == "kokoro":
                print("[TTS] Kokoro 不可用，回退 espeak-ng")
            print(f"[TTS] 使用 espeak-ng (voice={TTS_ESPEAK_VOICE} speed={TTS_ESPEAK_SPEED} pitch={TTS_ESPEAK_PITCH}) ✓")

    def _try_vits(self) -> bool:
        model_path = os.path.join(self.VITS_DIR, "model.onnx")
        if not os.path.exists(model_path):
            print("[TTS] vits 模型不存在，跳过")
            return False
        try:
            import sherpa_onnx
            c = sherpa_onnx.OfflineTtsConfig()
            c.model.vits.model   = model_path
            c.model.vits.tokens  = os.path.join(self.VITS_DIR, "tokens.txt")
            c.model.vits.lexicon = os.path.join(self.VITS_DIR, "lexicon.txt")
            c.model.vits.dict_dir = os.path.join(self.VITS_DIR, "dict")
            c.model.vits.data_dir = self.VITS_DIR
            c.model.num_threads  = TTS_NUM_THREADS
            c.model.provider     = "cpu"
            c.max_num_sentences  = 2
            tts = sherpa_onnx.OfflineTts(c)
            # 快速验证
            audio = tts.generate("你好", sid=0, speed=1.0)
            if audio.samples is None or len(audio.samples) < 100:
                return False
            self._vits = tts
            self._vits_sr = audio.sample_rate
            return True
        except Exception as e:
            print(f"[TTS] vits 加载失败: {e}")
            return False

    def _kokoro_dir(self) -> str:
        return os.path.join(PROJECT_ROOT, globals().get("KOKORO_DIR", "models/tts/kokoro-int8-multi-lang-v1_1"))

    def _try_kokoro(self) -> bool:
        d = self._kokoro_dir()
        model_name = globals().get("KOKORO_MODEL", "model.int8.onnx")
        model_path = os.path.join(d, model_name)
        if not os.path.isfile(model_path):
            alt = os.path.join(d, "model.onnx")
            if os.path.isfile(alt):
                model_path = alt
            else:
                print(f"[TTS] Kokoro 模型缺失: {model_path}")
                return False
        voices = os.path.join(d, "voices.bin")
        tokens = os.path.join(d, "tokens.txt")
        data_dir = os.path.join(d, "espeak-ng-data")
        if not all(os.path.exists(p) for p in (voices, tokens, data_dir)):
            print(f"[TTS] Kokoro 资源不完整: {d}")
            return False
        lex_us = os.path.join(d, "lexicon-us-en.txt")
        lex_zh = os.path.join(d, "lexicon-zh.txt")
        lexicon = f"{lex_us},{lex_zh}" if os.path.isfile(lex_us) and os.path.isfile(lex_zh) else ""
        dict_dir = os.path.join(d, "dict")
        try:
            import sherpa_onnx
            if not hasattr(sherpa_onnx.OfflineTtsConfig, "model"):
                raise RuntimeError("sherpa-onnx 无 Kokoro 支持")
            c = sherpa_onnx.OfflineTtsConfig()
            c.model.kokoro.model = model_path
            c.model.kokoro.voices = voices
            c.model.kokoro.tokens = tokens
            c.model.kokoro.data_dir = data_dir
            if os.path.isdir(dict_dir):
                c.model.kokoro.dict_dir = dict_dir
            if lexicon:
                c.model.kokoro.lexicon = lexicon
            c.model.num_threads = TTS_NUM_THREADS
            c.model.provider = "cpu"
            c.max_num_sentences = 1   # Kokoro 仅支持 1
            tts = sherpa_onnx.OfflineTts(c)
            sid = int(globals().get("KOKORO_SID", 3))
            speed = float(globals().get("KOKORO_SPEED", 1.0))
            audio = tts.generate("你好", sid=sid, speed=speed)
            if audio.samples is None or len(audio.samples) < 100:
                return False
            self._kokoro = tts
            self._kokoro_sr = audio.sample_rate
            self._kokoro_sid = sid
            return True
        except Exception as e:
            print(f"[TTS] Kokoro 加载失败: {e}")
            return False

    def _clean_text(self, text: str) -> str:
        """去掉 emoji 和特殊符号（TTS 读不了）"""
        text = re.sub(r'[^一-鿿　-〿＀-￯ -~，。！？、；：（）【】…—～\s]', '', text).strip()
        return text

    def _peak_normalize(self, samples, target_peak=None):
        """峰值归一化：缩放到目标峰值，永不超过 1.0，不削波"""
        if target_peak is None:
            target_peak = TTS_PEAK_NORM
        peak = float(np.max(np.abs(samples)))
        if peak > 1e-6 and peak < target_peak:
            samples = samples * (target_peak / peak)
        elif peak > target_peak:
            # 已超过目标但不超过 1.0，只在超过 1.0 时压缩
            if peak > 1.0:
                samples = samples / peak * target_peak
        return samples

    def _synthesize_espeak(self, text: str, output_path: str) -> str:
        """espeak 已彻底移除（用户要求去掉机器声）。
        在线一切走 MiMo（HybridTTS）；固定短句走预生成 canned(MiMo声)；
        本地无可用神经合成时返回空字符串=不发声，绝不再发 espeak 机器音。"""
        print(f"[TTS] 本地无 MiMo/canned 可用，跳过(不发 espeak): {text!r}")
        return ""

    def synthesize(self, text: str, output_path: str = TEMP_TTS_OUTPUT) -> str:
        """离线合成整段文本到 wav 文件（兼容旧接口）"""
        if not text or not text.strip():
            return ""
        text = self._clean_text(text)
        if not text:
            return ""

        if self._tts_type == "kokoro":
            try:
                speed = float(globals().get("KOKORO_SPEED", 1.0))
                with self._tts_lock:
                    audio = self._kokoro.generate(text, sid=self._kokoro_sid, speed=speed)
                import soundfile as sf
                samples = np.array(audio.samples, dtype=np.float32)
                # Kokoro 对某些短词/含特殊符号(如"在呢""嗯？")会合成出静音(peak≈0)且不报错，
                # 此时回退 espeak，避免唤醒词/提示音"没发声"。
                if samples.size == 0 or float(np.max(np.abs(samples))) < 0.02:
                    print(f"[TTS] Kokoro 输出静音 {text!r}，本地无回退引擎，跳过(不发声)")
                else:
                    samples = self._peak_normalize(samples)
                    sf.write(output_path, samples, audio.sample_rate)
                    return output_path
            except Exception as e:
                print(f"[TTS] Kokoro 合成失败: {e}，本地无回退引擎，跳过(不发声)")

        if self._tts_type == "vits":
            try:
                with self._tts_lock:
                    audio = self._vits.generate(text, sid=0, speed=TTS_SPEED)
                import soundfile as sf
                samples = np.array(audio.samples, dtype=np.float32)
                samples = self._peak_normalize(samples)
                sf.write(output_path, samples, audio.sample_rate)
                return output_path
            except Exception as e:
                print(f"[TTS] vits 合成失败: {e}，本地无回退引擎，跳过(不发声)")

        return self._synthesize_espeak(text, output_path)

    def _split_sentences(self, text: str) -> list:
        """按中文标点切句，保留标点在句尾"""
        parts = self._SENT_SPLIT.split(text)
        sentences = []
        i = 0
        while i < len(parts):
            s = parts[i]
            # 下一个 part 是标点的话拼上来
            if i + 1 < len(parts) and self._SENT_SPLIT.fullmatch(parts[i + 1]):
                s += parts[i + 1]
                i += 2
            else:
                i += 1
            s = s.strip()
            if s:
                sentences.append(s)
        return sentences

    def synthesize_streaming(self, text: str, speaker_device: str):
        """流式合成+播放：按句切分，逐句合成并立即播放，播放时后台合成下一句"""
        import soundfile as sf

        if not text or not text.strip():
            return
        text = self._clean_text(text)
        if not text:
            return

        sentences = self._split_sentences(text)
        if not sentences:
            return

        if self._tts_type not in ("vits",):
            # kokoro/espeak 不支持 vits 式流式，走离线整段
            wav = self.synthesize(text)
            if wav:
                from audio_utils import play_audio
                play_audio(speaker_device, wav)
            return

        # 流式：用 aplay stdin 管道播放 raw PCM
        # 先合成第一句，启动 aplay，然后边播放边合成后续句子
        import io

        # 预合成第一句
        with self._tts_lock:
            first_audio = self._vits.generate(sentences[0], sid=0, speed=TTS_SPEED)
        # 强制 float32 连续内存：aplay 按 FLOAT_LE 读取，dtype/布局不对会糊成噪音
        first_samples = np.ascontiguousarray(
            self._peak_normalize(np.array(first_audio.samples, dtype=np.float32)),
            dtype=np.float32)
        sr = first_audio.sample_rate

        # 启动 aplay 进程（raw float32 LE）
        try:
            aplay_proc = subprocess.Popen(
                ["aplay", "-D", speaker_device, "-t", "raw", "-f", "FLOAT_LE",
                 "-r", str(sr), "-c", "1", "-q", "-"],
                stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL
            )
        except Exception as e:
            print(f"[TTS] aplay 启动失败: {e}")
            return

        # 用后台线程合成后续句子，放入队列
        import queue
        q = queue.Queue(maxsize=2)

        def _synthesize_remaining():
            for s in sentences[1:]:
                try:
                    with self._tts_lock:
                        audio = self._vits.generate(s, sid=0, speed=TTS_SPEED)
                    samples = np.ascontiguousarray(
                        self._peak_normalize(np.array(audio.samples, dtype=np.float32)),
                        dtype=np.float32)
                    q.put(samples)
                except Exception as e:
                    print(f"[TTS] 流式合成失败: {e}")
                    q.put(None)
            q.put(None)  # 哨兵

        if len(sentences) > 1:
            threading.Thread(target=_synthesize_remaining, daemon=True).start()

        # 写入第一句
        try:
            aplay_proc.stdin.write(first_samples.tobytes())
        except BrokenPipeError:
            return

        # 从队列取后续句子并写入
        for _ in range(len(sentences) - 1):
            samples = q.get()
            if samples is None:
                break
            try:
                aplay_proc.stdin.write(samples.tobytes())
            except BrokenPipeError:
                break

        try:
            aplay_proc.stdin.close()
            aplay_proc.wait(timeout=30)
        except Exception:
            try:
                aplay_proc.kill()
            except Exception:
                pass


# ============================================
# 内存监控
# ============================================
def report_memory():
    """打印当前内存使用"""
    try:
        import psutil
        mem = psutil.virtual_memory()
        print(f"[内存] 使用: {mem.used / 1024**3:.1f}GB / {mem.total / 1024**3:.1f}GB "
              f"({mem.percent:.1f}%)")
    except ImportError:
        try:
            result = subprocess.run(["free", "-h"], capture_output=True, text=True)
            for line in result.stdout.split('\n'):
                if 'Mem:' in line or '内存' in line:
                    print(f"[内存] {line.strip()}")
        except Exception:
            pass


# ============================================
# 主循环
# ============================================
def main():
    print("=" * 60)
    print("    Jetson 本地语音助手 — 启动中...")
    print("=" * 60)

    # 1. 检测音频设备
    print("\n>>> 检测音频设备...")
    mic_device, speaker_device = find_audio_devices()

    # 2. 初始化各模块
    print("\n>>> 初始化 ASR...")
    asr = ASREngine()

    print("\n>>> 初始化 LLM...")
    llm = LLMEngine()

    print("\n>>> 初始化 TTS...")
    tts = TTSEngine()

    if REPORT_MEMORY:
        report_memory()

    print("\n" + "=" * 60)
    print("    🎤 语音助手就绪！按 Enter 开始说话...")
    print("    输入 'quit' 或 'exit' 退出")
    print("=" * 60 + "\n")

    # 3. 主循环
    round_num = 0
    while True:
        try:
            user_input = input(f"\n[第{round_num + 1}轮] 按 Enter 开始录音 (q=退出): ").strip()
            if user_input.lower() in ("q", "quit", "exit"):
                print("再见！")
                break

            # --- 录音 ---
            audio_file = record_audio(
                mic_device,
                duration=RECORD_DURATION,
                sample_rate=SAMPLE_RATE,
                output_file=TEMP_AUDIO_INPUT,
            )

            # --- ASR 识别 ---
            print("\n[ASR] 识别中...")
            t_asr = time.time()
            recognized_text = asr.transcribe(audio_file)
            if not recognized_text:
                print("[ASR] 未检测到语音，请重试")
                continue
            print(f"你说：{recognized_text}  ([ASR] {time.time() - t_asr:.2f}s)")

            # --- LLM 推理 ---
            print("\n[LLM] 思考中...")
            t0 = time.time()
            reply_text = llm.chat(recognized_text)
            t1 = time.time()
            print(f"助手：{reply_text}")
            print(f"[LLM] 推理耗时: {t1 - t0:.1f}s")

            # --- TTS 合成 ---
            print("\n[TTS] 合成语音...")
            t_tts = time.time()
            tts_file = tts.synthesize(reply_text)
            print(f"[TTS] 合成耗时: {time.time() - t_tts:.2f}s")
            if tts_file:
                # --- 播放 ---
                print("[播放] 播放中...")
                play_audio(speaker_device, tts_file)

            round_num += 1

            if REPORT_MEMORY:
                report_memory()

        except KeyboardInterrupt:
            print("\n\n用户中断，再见！")
            break
        except Exception as e:
            print(f"\n[错误] {e}")
            import traceback
            traceback.print_exc()
            print("继续下一轮...")
            continue


if __name__ == "__main__":
    main()
