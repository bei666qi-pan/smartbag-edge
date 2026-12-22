"""
iot_bridge.py — 把 Jetson 语音助手「小乐」接入智能书包的 v5/bag MQTT 系统。

设计原则（与《软硬件对接文档》和 硬件传感器/ESP32 固件严格对齐，互不冲突）：

1. ESP32 固件独占 `v5/bag/status | v5/bag/sensors | v5/bag/gps`，并且独占
   `v5/bag/cmd` 的回执 `v5/bag/cmd/ack`。
   因此本桥接对 `v5/bag/cmd` **只被动订阅**（朗读 screen_text / 感知 mode_switch），
   **绝不发布 ACK**，避免与 ESP32 产生双重回执污染命令闭环。

2. Jetson 自身的在线状态与对话事件走独立命名空间 `v5/bag/voice/*`，对硬件零影响；
   Web 服务端守护进程以 `v5/bag/#` 通配订阅，可直接镜像这些主题到 Redis / 仪表盘。

3. paho-mqtt 未安装、或 broker 连不上时，整体**降级为 no-op**，绝不影响语音主流程
   （ASR/LLM/TTS 与性能围栏完全不受影响）。

线程模型：paho 在自己的网络线程里回调。本模块只把「待朗读文本」放入线程安全队列，
由 wake_assistant 主循环在**主线程**取出后调用 say()，从而与 TTS/扬声器串行，避免竞态。

依赖：pip install paho-mqtt  （未安装时自动降级）
"""

from __future__ import annotations

import json
import queue
import threading
import time
import uuid
from typing import Callable, Optional

try:  # 优雅降级：没有 paho 也不影响语音助手
    import paho.mqtt.client as mqtt  # type: ignore
    _HAS_PAHO = True
except Exception:  # pragma: no cover - 取决于运行环境
    mqtt = None  # type: ignore
    _HAS_PAHO = False


def _now_iso() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime()) + "Z"


class IoTBridge:
    """智能书包 IoT 桥接（语音子系统侧）。"""

    def __init__(
        self,
        *,
        host: str = "127.0.0.1",
        port: int = 1883,
        username: Optional[str] = None,
        password: Optional[str] = None,
        enabled: bool = False,
        speak_incoming: bool = True,
        announce_mode_switch: bool = True,
        client_id: Optional[str] = None,
        cmd_topic: str = "v5/bag/cmd",
        voice_status_topic: str = "v5/bag/voice/status",
        voice_event_topic: str = "v5/bag/voice/event",
        voice_cmd_topic: str = "v5/bag/voice/cmd",  # [语音联动] Jetson→ESP32 控制下行
        voice_health_topic: str = "v5/bag/voice/health",  # 麦克风/语音健康（retain）
        send_cmd_enabled: bool = True,               # [语音联动] 是否允许下发控制
        keepalive: int = 60,
        logger: Callable[[str], None] = print,
    ) -> None:
        self.host = host
        self.port = port
        self.username = username
        self.password = password
        self.enabled = enabled and _HAS_PAHO and bool(host)
        self.speak_incoming = speak_incoming
        self.announce_mode_switch = announce_mode_switch
        self.client_id = client_id or f"jetson_voice_{uuid.uuid4().hex[:8]}"
        self.cmd_topic = cmd_topic
        self.voice_status_topic = voice_status_topic
        self.voice_event_topic = voice_event_topic
        self.voice_cmd_topic = voice_cmd_topic       # [语音联动] 发布目标主题（Jetson 不订阅它）
        self.voice_health_topic = voice_health_topic  # 麦克风/语音健康"当前态"（retain）
        self.send_cmd_enabled = send_cmd_enabled      # [语音联动] 控制下发总开关
        self.keepalive = keepalive
        self._log = logger

        # 主线程消费的「待朗读」队列（家长 screen_text / 模式确认语）
        self._speak_q: "queue.Queue[str]" = queue.Queue(maxsize=16)
        self._client = None
        self._connected = threading.Event()
        self.focus_mode = False
        self._started = False

        if enabled and not _HAS_PAHO:
            self._log("[IoT] paho-mqtt 未安装，语音子系统不接入 MQTT（pip install paho-mqtt 可启用）")

    # ----------------------------------------------------------------- 生命周期
    def start(self) -> None:
        if not self.enabled or self._started:
            if not self.enabled:
                self._log("[IoT] 桥接已禁用，跳过 MQTT 接入")
            return
        self._started = True
        try:
            self._client = self._make_client()
            if self.username:
                # broker 已开启鉴权：必须在 connect 前设置凭据
                # （jetson 账号仅可写 v5/bag/voice/#、读 v5/bag/cmd）
                self._client.username_pw_set(self.username, self.password)
            self._client.will_set(
                self.voice_status_topic,
                json.dumps({"status": "offline"}),
                qos=1,
                retain=True,
            )
            self._client.on_connect = self._on_connect
            self._client.on_disconnect = self._on_disconnect
            self._client.on_message = self._on_message
            self._client.connect_async(self.host, self.port, self.keepalive)
            self._client.loop_start()
            self._log(f"[IoT] 正在连接 broker {self.host}:{self.port} (client_id={self.client_id})")
        except Exception as e:  # pragma: no cover - 网络/环境相关
            self._log(f"[IoT] 启动失败，降级为 no-op：{e}")
            self.enabled = False

    def stop(self) -> None:
        if not self._client:
            return
        try:
            self._client.publish(
                self.voice_status_topic, json.dumps({"status": "offline"}), qos=1, retain=True
            )
            self._client.loop_stop()
            self._client.disconnect()
        except Exception:
            pass
        finally:
            self._connected.clear()

    def _make_client(self):
        # 兼容 paho-mqtt 1.x 与 2.x：显式用 VERSION1 回调签名 (client, userdata, flags, rc)
        try:
            return mqtt.Client(
                client_id=self.client_id,
                clean_session=True,
                callback_api_version=mqtt.CallbackAPIVersion.VERSION1,  # type: ignore[attr-defined]
            )
        except (AttributeError, TypeError):
            return mqtt.Client(client_id=self.client_id, clean_session=True)  # type: ignore[call-arg]

    # ----------------------------------------------------------------- 回调
    def _on_connect(self, client, userdata, flags, rc, *args) -> None:
        if rc != 0:
            self._log(f"[IoT] 连接被拒绝 rc={rc}")
            return
        self._connected.set()
        self._log("[IoT] 已连接 broker")
        try:
            client.publish(
                self.voice_status_topic, json.dumps({"status": "online"}), qos=1, retain=True
            )
            # 首连补发健康基线（运行中看门狗会按实际坏流/恢复更新/纠正）
            client.publish(
                self.voice_health_topic,
                json.dumps({"status": "ok", "detail": "startup", "ts": _now_iso()}),
                qos=1, retain=True,
            )
            client.subscribe(self.cmd_topic, qos=1)
            self._log(f"[IoT] 订阅 {self.cmd_topic}（只读，不发 ACK）")
        except Exception as e:
            self._log(f"[IoT] 连接后初始化失败：{e}")

    def _on_disconnect(self, client, userdata, rc, *args) -> None:
        self._connected.clear()
        if rc != 0:
            self._log(f"[IoT] 连接断开 rc={rc}，paho 将自动重连")

    def _on_message(self, client, userdata, msg) -> None:
        # 仅处理 v5/bag/cmd：朗读 screen_text、感知 mode_switch；不发 ACK（ESP32 负责）
        try:
            data = json.loads(msg.payload.decode("utf-8", "ignore"))
        except Exception:
            return
        if not isinstance(data, dict):
            return
        action = str(data.get("action", "")).strip()
        value = str(data.get("value", "")).strip()

        if action == "screen_text":
            if self.speak_incoming and value:
                self._enqueue_speak(value)
        elif action == "mode_switch":
            self._apply_mode_switch(value)

    # ----------------------------------------------------------------- 朗读队列
    def _enqueue_speak(self, text: str) -> None:
        try:
            self._speak_q.put_nowait(text)
        except queue.Full:
            # 丢弃最旧的一条，保留最新（家长消息以最新为准）
            try:
                self._speak_q.get_nowait()
                self._speak_q.put_nowait(text)
            except Exception:
                pass

    def pop_speak(self) -> Optional[str]:
        """主循环调用：取一条待朗读文本（无则返回 None，非阻塞）。"""
        try:
            return self._speak_q.get_nowait()
        except queue.Empty:
            return None

    def _apply_mode_switch(self, value: str) -> None:
        if value == "focus_mode":
            self.focus_mode = True
            self._log("[IoT] 收到 mode_switch=focus_mode")
            if self.announce_mode_switch:
                self._enqueue_speak("已进入专注模式")
        elif value == "normal_mode":
            self.focus_mode = False
            self._log("[IoT] 收到 mode_switch=normal_mode")
            if self.announce_mode_switch:
                self._enqueue_speak("已切换到普通模式")

    # ----------------------------------------------------------------- 上报
    def publish_event(self, kind: str, **fields) -> None:
        """上报语音事件到 v5/bag/voice/event（best-effort，断线时静默丢弃）。"""
        if not self.enabled or not self._client or not self._connected.is_set():
            return
        payload = {"type": kind, "ts": _now_iso()}
        for k, v in fields.items():
            if v is None:
                continue
            payload[k] = v
        try:
            self._client.publish(self.voice_event_topic, json.dumps(payload, ensure_ascii=False), qos=0)
        except Exception:
            pass

    def publish_health(self, status: str, *, stage=None, detail=None, rms=None, uniq=None, zero_ratio=None) -> None:
        """发布麦克风/语音健康"当前态"到 voice/health（retain=True，仪表盘读最新值）。
        status ∈ {ok, degraded, need_physical_replug, recovering, recovered}。断线/未启用静默丢弃。"""
        if not self.enabled or not self._client or not self._connected.is_set():
            return
        payload = {"status": status, "ts": _now_iso()}
        for k, v in (("stage", stage), ("detail", detail), ("rms", rms),
                     ("uniq", uniq), ("zero_ratio", zero_ratio)):
            if v is not None:
                payload[k] = v
        try:
            self._client.publish(
                self.voice_health_topic, json.dumps(payload, ensure_ascii=False), qos=1, retain=True
            )
        except Exception:
            pass

    # --------------------------------------------------------- [语音联动] 控制下行 Jetson→ESP32
    def publish_cmd(self, action: str, value: str = "", *, qos: int = 1) -> bool:
        """[语音联动] 由语音侧向 ESP32 下发一条控制命令（Jetson→ESP32 单向）。

        发布到 self.voice_cmd_topic（默认 v5/bag/voice/cmd），ESP32 额外订阅该主题。
        payload 故意**不含 id 字段**，配合 ESP32 固件按 topic 跳过 ACK —— 既不污染浏览器的
        cmd/ack 命令闭环，Jetson 自己也不订阅该主题，故不会自回声。best-effort：未启用/断线时静默丢弃。

        action ∈ {"mode_switch"(value=focus_mode|normal_mode),
                   "indicator"(value=listening|thinking|idle),
                   "screen_text"(value=要显示的文字)}
        返回是否实际发出。
        """
        if not self.send_cmd_enabled:
            return False
        if not self.enabled or not self._client or not self._connected.is_set():
            return False
        action = str(action or "").strip()
        if not action:
            return False
        # 注意：绝不放入 "id" 字段（ESP32 的 ACK 由 if(id!="") 触发；不带 id = 结构上不回 ACK）
        payload = {"action": action, "value": str(value or ""), "ts": _now_iso(), "src": "jetson_voice"}
        try:
            result = self._client.publish(
                self.voice_cmd_topic, json.dumps(payload, ensure_ascii=False), qos=qos
            )
            if result.rc != mqtt.MQTT_ERR_SUCCESS:
                return False
            self._log(f"[IoT] 已提交 {action} → {self.voice_cmd_topic}")
            return True
        except Exception:
            return False

    @property
    def connected(self) -> bool:
        return self._connected.is_set()


def build_bridge_from_config(logger: Callable[[str], None] = print) -> IoTBridge:
    """读取 config.py 的 IOT_* 配置构造桥接；缺配置时给出安全默认。"""
    import config as cfg

    return IoTBridge(
        host=getattr(cfg, "IOT_MQTT_HOST", "127.0.0.1"),
        port=int(getattr(cfg, "IOT_MQTT_PORT", 1883)),
        username=getattr(cfg, "IOT_MQTT_USERNAME", None),
        password=getattr(cfg, "IOT_MQTT_PASSWORD", None),
        enabled=bool(getattr(cfg, "IOT_ENABLED", False)),
        speak_incoming=bool(getattr(cfg, "IOT_SPEAK_INCOMING_SCREEN_TEXT", True)),
        announce_mode_switch=bool(getattr(cfg, "IOT_ANNOUNCE_MODE_SWITCH", True)),
        client_id=getattr(cfg, "IOT_CLIENT_ID", None),
        cmd_topic=getattr(cfg, "IOT_TOPIC_CMD", "v5/bag/cmd"),
        voice_status_topic=getattr(cfg, "IOT_TOPIC_VOICE_STATUS", "v5/bag/voice/status"),
        voice_event_topic=getattr(cfg, "IOT_TOPIC_VOICE_EVENT", "v5/bag/voice/event"),
        voice_cmd_topic=getattr(cfg, "IOT_TOPIC_VOICE_CMD", "v5/bag/voice/cmd"),  # [语音联动]
        voice_health_topic=getattr(cfg, "IOT_TOPIC_VOICE_HEALTH", "v5/bag/voice/health"),
        send_cmd_enabled=bool(getattr(cfg, "IOT_SEND_VOICE_CMD", True)),           # [语音联动]
        logger=logger,
    )
