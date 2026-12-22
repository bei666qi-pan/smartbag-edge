"""Protocol checks without a broker, microphone or model files."""

import json
from types import SimpleNamespace
from unittest.mock import Mock

from iot_bridge import IoTBridge


def test_offline_bridge_does_not_start_or_send():
    bridge = IoTBridge()
    bridge._make_client = Mock()
    bridge.start()
    bridge._make_client.assert_not_called()
    assert not bridge.publish_cmd("mode_switch", "focus_mode")


def test_incoming_commands_queue_speech_without_acknowledging_for_esp32():
    bridge = IoTBridge()
    client = Mock()
    for payload in [
        b"bad json",
        b"[]",
        b'{"action":"screen_text","value":"Hello"}',
        b'{"action":"mode_switch","value":"focus_mode"}',
        b'{"action":"mode_switch","value":"normal_mode"}',
    ]:
        bridge._on_message(client, None, SimpleNamespace(payload=payload))
    assert bridge.pop_speak() == "Hello"
    assert bridge.pop_speak() == "已进入专注模式"
    assert bridge.pop_speak() == "已切换到普通模式"
    assert bridge.pop_speak() is None
    assert not bridge.focus_mode
    client.publish.assert_not_called()


def test_voice_control_uses_its_own_topic_and_no_web_command_id():
    bridge = IoTBridge(enabled=True)
    bridge._client = Mock()
    bridge._connected.set()
    bridge._client.publish.return_value.rc = 0
    assert bridge.publish_cmd("mode_switch", "focus_mode")
    topic, message = bridge._client.publish.call_args.args
    data = json.loads(message)
    assert topic == "v5/bag/voice/cmd"
    assert data["action"] == "mode_switch"
    assert data["value"] == "focus_mode"
    assert "id" not in data


def test_mqtt_rejection_is_not_reported_as_a_sent_command():
    bridge = IoTBridge(enabled=True)
    bridge._client = Mock()
    bridge._connected.set()
    bridge._client.publish.return_value.rc = 4
    assert not bridge.publish_cmd("mode_switch", "focus_mode")
