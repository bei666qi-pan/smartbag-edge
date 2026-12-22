#!/usr/bin/env python3
"""Cloud routing: MiMo ASR/TTS (token plan) + DeepSeek for complex queries when online."""
from __future__ import annotations

import base64
import io
import os
import re
import socket
import threading
import time
from typing import Optional

import numpy as np

PROJECT_ROOT = os.path.dirname(os.path.abspath(__file__))

# --- 可调参数（从 config.py 读取，缺省给安全默认；避免在热路径反复阻塞探测/无限等待）---
try:
    from config import (
        ONLINE_PROBE_TTL as _ONLINE_PROBE_TTL,
        ONLINE_PROBE_TIMEOUT as _ONLINE_PROBE_TIMEOUT,
        CLOUD_REQUEST_TIMEOUT as _CLOUD_REQUEST_TIMEOUT,
    )
except Exception:  # pragma: no cover - 配置缺失时的兜底
    _ONLINE_PROBE_TTL = 8.0
    _ONLINE_PROBE_TIMEOUT = 2.0
    _CLOUD_REQUEST_TIMEOUT = 20.0


_SECRET_KEYS = (
    "DEEPSEEK_API_KEY",
    "DEEPSEEK_BASE_URL",
    "DEEPSEEK_MODEL",
    "MIMO_API_KEY",
    "MIMO_BASE_URL",
    "MIMO_ASR_MODEL",
    "MIMO_TTS_MODEL",
    "MIMO_TTS_VOICE",
)


def _parse_dotenv(path):
    """极简 .env 解析（KEY=VALUE，支持 # 注释与引号），避免引入额外依赖。"""
    cfg = {}
    try:
        with open(path, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                key, _, value = line.partition("=")
                key = key.strip()
                value = value.strip().strip('"').strip("'")
                if key in _SECRET_KEYS and value:
                    cfg[key] = value
    except OSError:
        pass
    return cfg


def _load_secrets():
    """密钥加载优先级：环境变量 > .env 文件。

    安全注意：不要把密钥写进任何 .py 源文件（历史上的 secrets.local.py 已废弃），
    .env 已列入 .gitignore，绝不能提交到仓库。
    """
    cfg = _parse_dotenv(os.path.join(PROJECT_ROOT, ".env"))
    for k in _SECRET_KEYS:
        if os.environ.get(k):
            cfg[k] = os.environ[k]
    return cfg


_SECRETS = _load_secrets()

# --- config overrides from secrets ---
DEEPSEEK_API_KEY = _SECRETS.get("DEEPSEEK_API_KEY", "")
DEEPSEEK_BASE_URL = _SECRETS.get("DEEPSEEK_BASE_URL", "https://api.deepseek.com")
DEEPSEEK_MODEL = _SECRETS.get("DEEPSEEK_MODEL", "deepseek-v4-flash")
MIMO_API_KEY = _SECRETS.get("MIMO_API_KEY", "")
MIMO_BASE_URL = _SECRETS.get("MIMO_BASE_URL", "https://token-plan-cn.xiaomimimo.com/v1")
MIMO_ASR_MODEL = _SECRETS.get("MIMO_ASR_MODEL", "mimo-v2.5-asr")
MIMO_TTS_MODEL = _SECRETS.get("MIMO_TTS_MODEL", "mimo-v2.5-tts")
MIMO_TTS_VOICE = _SECRETS.get("MIMO_TTS_VOICE", "冰糖")

COMPLEX_MIN_CHARS = 20
COMPLEX_KEYWORDS = (
    "为什么", "为何", "怎么", "如何", "怎样", "分析", "解释", "详细", "比较",
    "区别", "原理", "步骤", "方案", "计划", "总结", "介绍", "是什么", "有哪些",
    "帮我写", "写一篇", "推理", "计算", "证明", "优缺点", "利弊", "建议",
    "天气", "新闻", "最新", "今天", "明天", "搜索", "查一下", "联网",
)


_ONLINE_CACHE = {"value": False, "ts": -1e9}
_ONLINE_LOCK = threading.Lock()


def is_online(timeout: float = None, *, ttl: float = None, force: bool = False) -> bool:
    """Quick connectivity check (DNS + TCP), cached with a short TTL.

    单轮对话里 ASR / LLM / 每个 TTS 子句都会探测一次；原实现每次同步 connect（最多阻塞 ~4s），
    现用 TTL 缓存把一轮内的重复探测压成最多一次。另外**不再调用 socket.setdefaulttimeout**——
    那是进程级副作用，会污染 OpenAI SDK / paho-mqtt 等所有 socket；超时只传给 create_connection。
    """
    if timeout is None:
        timeout = _ONLINE_PROBE_TIMEOUT
    if ttl is None:
        ttl = _ONLINE_PROBE_TTL
    now = time.monotonic()
    if not force and ttl > 0:
        with _ONLINE_LOCK:
            if now - _ONLINE_CACHE["ts"] < ttl:
                return _ONLINE_CACHE["value"]
    ok = False
    for host, port in (("api.deepseek.com", 443), ("token-plan-cn.xiaomimimo.com", 443)):
        try:
            conn = socket.create_connection((host, port), timeout=timeout)
            conn.close()  # 原实现泄漏了 socket，这里显式关闭
            ok = True
            break
        except OSError:
            continue
    with _ONLINE_LOCK:
        _ONLINE_CACHE["value"] = ok
        _ONLINE_CACHE["ts"] = now
    return ok


def mimo_ready() -> bool:
    """MiMo ASR/TTS 可用（只需 MiMo key）。"""
    return bool(MIMO_API_KEY)


def deepseek_ready() -> bool:
    """DeepSeek 云端 LLM 可用（只需 DeepSeek key）。"""
    return bool(DEEPSEEK_API_KEY)


def cloud_ready() -> bool:
    """兼容旧调用：两者都就绪才算「完整云端」。
    新代码请用 mimo_ready() / deepseek_ready() 独立判断，
    以支持「只配 DeepSeek（云 LLM + 本地 ASR/TTS）」这类部分配置。"""
    return mimo_ready() and deepseek_ready()


def is_complex_query(text: str) -> bool:
    t = (text or "").strip()
    if len(t) >= COMPLEX_MIN_CHARS:
        return True
    return any(k in t for k in COMPLEX_KEYWORDS)


_MIMO_CLIENT = None
_DEEPSEEK_CLIENT = None


def _mimo_client():
    global _MIMO_CLIENT
    if _MIMO_CLIENT is None:
        from openai import OpenAI
        # timeout 防止云端连接挂起时无限等待（否则会卡在网络上远超 2s 探测，再叠加本地兜底延迟）
        _MIMO_CLIENT = OpenAI(
            api_key=MIMO_API_KEY, base_url=MIMO_BASE_URL, timeout=_CLOUD_REQUEST_TIMEOUT
        )
    return _MIMO_CLIENT


def _deepseek_client():
    global _DEEPSEEK_CLIENT
    if _DEEPSEEK_CLIENT is None:
        from openai import OpenAI
        _DEEPSEEK_CLIENT = OpenAI(
            api_key=DEEPSEEK_API_KEY, base_url=DEEPSEEK_BASE_URL, timeout=_CLOUD_REQUEST_TIMEOUT
        )
    return _DEEPSEEK_CLIENT


class MimoASRClient:
    def transcribe_file(self, wav_path: str, language: str = "zh") -> str:
        import soundfile as sf
        samples, sr = sf.read(wav_path, dtype="float32")
        if samples.ndim > 1:
            samples = samples.mean(axis=1)
        return self.transcribe_samples(np.ascontiguousarray(samples), sr, language=language)

    def transcribe_samples(
        self, samples: np.ndarray, sample_rate: int = 16000, language: str = "zh"
    ) -> str:
        import soundfile as sf
        if samples.ndim > 1:
            samples = samples.mean(axis=1)
        # 写到内存缓冲而非临时文件：去掉热路径上的磁盘写+读往返与 /tmp 磨损
        buf = io.BytesIO()
        sf.write(buf, samples, sample_rate, format="WAV")
        b64 = base64.b64encode(buf.getvalue()).decode("ascii")
        client = _mimo_client()
        completion = client.chat.completions.create(
            model=MIMO_ASR_MODEL,
            messages=[{
                "role": "user",
                "content": [{
                    "type": "input_audio",
                    "input_audio": {"data": f"data:audio/wav;base64,{b64}"},
                }],
            }],
            extra_body={"asr_options": {"language": language}},
        )
        msg = completion.choices[0].message
        text = (msg.content or "").strip()
        if isinstance(text, list):
            parts = []
            for p in text:
                if isinstance(p, dict) and p.get("type") == "text":
                    parts.append(p.get("text", ""))
            text = "".join(parts).strip()
        return text


class MimoTTSClient:
    def synthesize(self, text: str, output_path: str, style_hint: str = "") -> str:
        if not text or not text.strip():
            return ""
        user_msg = style_hint or "口语化，自然，1-2句话，适合语音助手播报。"
        client = _mimo_client()
        completion = client.chat.completions.create(
            model=MIMO_TTS_MODEL,
            messages=[
                {"role": "user", "content": user_msg},
                {"role": "assistant", "content": text},
            ],
            extra_body={
                "audio": {"format": "wav", "voice": MIMO_TTS_VOICE},
            },
        )
        msg = completion.choices[0].message
        audio_obj = getattr(msg, "audio", None)
        if audio_obj is None:
            raise RuntimeError("MiMo TTS: no audio in response")
        data = audio_obj.data if hasattr(audio_obj, "data") else audio_obj.get("data")
        if not data:
            raise RuntimeError("MiMo TTS: empty audio data")
        raw = base64.b64decode(data)
        with open(output_path, "wb") as f:
            f.write(raw)
        return output_path


class DeepSeekLLM:
    def __init__(self, system_prompt: str, context=None):
        from conversation_context import clean_assistant_reply, make_conversation_context

        self.system_prompt = system_prompt
        self.context = context if context is not None else make_conversation_context()
        self._clean = clean_assistant_reply

    def chat(self, user_text: str, max_tokens: int = 320) -> str:
        from conversation_context import resolve_context_policy

        policy = resolve_context_policy(user_text, route_cloud=True)
        messages = self.context.build_messages(
            self.system_prompt, user_text, policy=policy,
        )
        try:
            client = _deepseek_client()
            resp = client.chat.completions.create(
                model=DEEPSEEK_MODEL,
                messages=messages,
                max_tokens=max_tokens,
            )
            reply = self._clean((resp.choices[0].message.content or "").strip())
            if reply:
                self.context.record(user_text, reply)
            return reply  # 可能为空；由 HybridLLM 回退本地，不再返回"云端暂时…"话术
        except Exception as e:
            print(f"[LLM/DeepSeek] 错误: {e}")
            raise

    def chat_stream(self, user_text: str, max_tokens: int = 320):
        """流式生成：逐块 yield 回复正文(只 content，跳过思考)，供边生成边合成。"""
        from conversation_context import resolve_context_policy

        policy = resolve_context_policy(user_text, route_cloud=True)
        messages = self.context.build_messages(
            self.system_prompt, user_text, policy=policy,
        )
        client = _deepseek_client()
        stream = client.chat.completions.create(
            model=DEEPSEEK_MODEL, messages=messages, max_tokens=max_tokens, stream=True,
        )
        full = ""
        for chunk in stream:
            if not chunk.choices:
                continue
            c = getattr(chunk.choices[0].delta, "content", None)
            if c:
                full += c
                yield c
        full = self._clean(full)
        if full:
            self.context.record(user_text, full)

    def clear_history(self):
        self.context.clear()


class HybridLLM:
    """Simple → local Ollama; complex + online → DeepSeek."""

    def __init__(self, local_llm, cloud_llm: Optional[DeepSeekLLM]):
        self.local = local_llm
        self.cloud = cloud_llm
        self.last_route = "local"

    def clear_history(self) -> None:
        ctx = getattr(self.local, "context", None)
        if ctx is not None:
            ctx.clear()
        elif hasattr(self.local, "clear_history"):
            self.local.clear_history()
        if self.cloud is not None:
            self.cloud.clear_history()

    def chat(self, user_text: str) -> str:
        # 提速：简单/寒暄问题走本地 qwen3:1.7b(~0.5s)；复杂问题(需联网/推理)才走 DeepSeek(~2.5s)。
        # 兼顾响应速度与云端能力。
        use_cloud = (
            self.cloud is not None
            and is_online()
            and is_complex_query(user_text)
        )
        if use_cloud:
            try:
                reply = self.cloud.chat(user_text)
                if reply:
                    print("  [LLM] 复杂 → DeepSeek 云端")
                    self.last_route = "deepseek"
                    return reply
                print("  [LLM] DeepSeek 空回复，回退本地")
            except Exception as e:
                print(f"  [LLM] DeepSeek 失败，回退本地: {e}")
        print("  [LLM] 本地 Ollama")
        self.last_route = "local"
        return self.local.chat(user_text)

    def chat_stream(self, user_text: str):
        """流式版：复杂+在线走 DeepSeek 流式，否则本地 qwen3 流式；失败回退本地流式。"""
        use_cloud = (
            self.cloud is not None
            and is_online()
            and is_complex_query(user_text)
        )
        if use_cloud:
            try:
                got = False
                for piece in self.cloud.chat_stream(user_text):
                    got = True
                    yield piece
                if got:
                    self.last_route = "deepseek"
                    return
                print("  [LLM] DeepSeek 流式空，回退本地")
            except Exception as e:
                print(f"  [LLM] DeepSeek 流式失败，回退本地: {e}")
        self.last_route = "local"
        for piece in self.local.chat_stream(user_text):
            yield piece


class HybridASR:
    """Online: MiMo ASR for utterances; wake fast-scan stays on local engine."""

    def __init__(self, local_asr, mimo: Optional[MimoASRClient]):
        self.local = local_asr
        self.mimo = mimo

    def transcribe_segment(
        self, samples: np.ndarray, sample_rate: int = 16000, force_local: bool = False,
    ) -> str:
        if self.mimo is not None and is_online() and not force_local:
            try:
                t0 = time.time()
                text = (self.mimo.transcribe_samples(samples, sample_rate) or "").strip()
                print(f"  [ASR/MiMo] {time.time() - t0:.2f}s")
                if text:
                    return text
                print("  [ASR/MiMo] 空结果，回退本地 SenseVoice")
            except Exception as e:
                print(f"  [ASR/MiMo] 失败，回退本地: {e}")
        lock = getattr(self.local, "_decode_lock", None)
        if lock:
            with lock:
                st = self.local.recognizer.create_stream()
                st.accept_waveform(sample_rate, samples)
                self.local.recognizer.decode_stream(st)
                return self.local._clean_text(st.result.text or "")
        st = self.local.recognizer.create_stream()
        st.accept_waveform(sample_rate, samples)
        self.local.recognizer.decode_stream(st)
        return self.local._clean_text(st.result.text or "")


class HybridTTS:
    """Online: MiMo TTS for synthesized replies; preset canned stays local wav."""

    def __init__(self, local_tts, mimo: Optional[MimoTTSClient]):
        self.local = local_tts
        self.mimo = mimo

    def synthesize(self, text: str, output_path: str = None) -> str:
        if os.environ.get("PERF_FORCE_LOCAL_TTS", "").strip() in ("1", "true", "yes"):
            if output_path is None:
                try:
                    from config import TEMP_TTS_OUTPUT
                    output_path = TEMP_TTS_OUTPUT
                except Exception:
                    output_path = "/tmp/voice_output.wav"
            return self.local.synthesize(text, output_path)
        # output_path 默认值：say() 调用时不传，会用本地引擎的默认输出路径
        if output_path is None:
            try:
                from config import TEMP_TTS_OUTPUT
                output_path = TEMP_TTS_OUTPUT
            except Exception:
                output_path = "/tmp/voice_output.wav"
        if self.mimo is not None and is_online():
            try:
                t0 = time.time()
                out = self.mimo.synthesize(text, output_path)
                print(f"  [TTS/MiMo] {time.time() - t0:.2f}s")
                return out
            except Exception as e:
                print(f"  [TTS/MiMo] 失败，回退本地 Kokoro: {e}")
        return self.local.synthesize(text, output_path)

    def synthesize_streaming(self, text: str, speaker_device: str):
        return self.local.synthesize_streaming(text, speaker_device)


def build_hybrid_stack(local_asr, local_llm, local_tts, use_cloud: bool = True):
    """Return (asr, llm, tts) with cloud wrappers when keys + network available.

    MiMo(ASR/TTS) 与 DeepSeek(LLM) 独立判断可用性：只配其中一个 key 也能启用对应云能力，
    不再因为缺另一个 key 而把已配置的云能力一并静默关掉。
    """
    try:
        from config import USE_CLOUD_WHEN_ONLINE
        use_cloud = use_cloud and USE_CLOUD_WHEN_ONLINE
    except ImportError:
        pass
    mimo_ok = mimo_ready() and use_cloud
    deepseek_ok = deepseek_ready() and use_cloud
    online = is_online() if (mimo_ok or deepseek_ok) else False
    mimo_asr = MimoASRClient() if mimo_ok else None
    mimo_tts = MimoTTSClient() if mimo_ok else None

    parts = []
    if mimo_ok:
        parts.append("ASR/TTS→MiMo")
    if deepseek_ok:
        parts.append("复杂问题→DeepSeek")
    if parts and online:
        print(f"[云端] 联网可用：{'，'.join(parts)}")
    elif parts:
        print(f"[云端] 已配置密钥但当前离线，使用本地引擎（已就绪：{'，'.join(parts)}）")
    else:
        print("[云端] 未配置 .env 密钥（参考 .env.example），纯本地模式")

    from config import SYSTEM_PROMPT, SYSTEM_PROMPT_CLOUD
    from conversation_context import make_conversation_context

    shared_ctx = getattr(local_llm, "context", None) or make_conversation_context()
    local_llm.context = shared_ctx
    cloud_llm = DeepSeekLLM(SYSTEM_PROMPT_CLOUD, context=shared_ctx) if deepseek_ok else None
    llm = HybridLLM(local_llm, cloud_llm)
    asr = HybridASR(local_asr, mimo_asr)
    tts = HybridTTS(local_tts, mimo_tts)
    return asr, llm, tts
