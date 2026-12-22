"""
音频设备动态检测工具
在 Jetson Orin Nano 上通过 arecord/aplay 检测设备，不硬编码设备号
"""

import subprocess
import re
import sys
import time


def find_audio_devices():
    """动态检测录音和播放设备，返回 (mic_device, speaker_device) 字符串。

    若 config.SPEAKER_DEVICE_OVERRIDE 非空，则播放设备直接采用该值（绕过自动检测）。
    这是 config.py 里文档化的、用于规避 ReSpeaker XVF3800 3.5mm 路由 bug 的手动覆盖手段，
    原先从未被读取（等于失效），这里补上。
    """

    mic_device = None
    speaker_device = None

    try:
        from config import SPEAKER_DEVICE_OVERRIDE
        _speaker_override = (SPEAKER_DEVICE_OVERRIDE or "").strip()
    except Exception:
        _speaker_override = ""

    # --- 检测录音设备 ---
    try:
        result = subprocess.run(["arecord", "-l"], capture_output=True, text=True, timeout=5)
        output = result.stdout + result.stderr
    except Exception as e:
        print(f"错误：无法运行 arecord -l：{e}")
        sys.exit(1)

    # 优先找 ReSpeaker USB 麦克风
    # 格式: card X: Array [reSpeaker XVF3800...], device Y: USB Audio [USB Audio]
    match = re.search(
        r'card\s+(\d+):\s*Array\s*\[.*reSpeaker.*\].*?device\s+(\d+):\s*USB Audio',
        output, re.IGNORECASE | re.DOTALL
    )
    if match:
        card, device = match.groups()
        mic_device = f"hw:{card},{device}"
        print(f"检测到 ReSpeaker 麦克风: {mic_device}")
    else:
        # 回退：找第一个 USB 录音设备
        match = re.search(r'card\s+(\d+):.*?USB.*?device\s+(\d+):.*?USB Audio', output, re.IGNORECASE)
        if match:
            card, device = match.groups()
            mic_device = f"hw:{card},{device}"
            print(f"检测到 USB 麦克风: {mic_device}")

    if not mic_device:
        # 最后回退：找任意录音设备
        match = re.search(r'card\s+(\d+):.*?device\s+(\d+):', output)
        if match:
            card, device = match.groups()
            mic_device = f"hw:{card},{device}"
            print(f"警告：未检测到 ReSpeaker，使用第一个录音设备: {mic_device}")
        else:
            print("错误：未找到任何录音设备！请确认麦克风已连接。")
            print(f"arecord -l 输出：\n{output}")
            sys.exit(1)

    # --- 播放设备：优先采用配置覆盖 ---
    if _speaker_override:
        print(f"使用配置指定的播放设备 SPEAKER_DEVICE_OVERRIDE: {_speaker_override}")
        return mic_device, _speaker_override

    # --- 检测播放设备 ---
    try:
        result = subprocess.run(["aplay", "-l"], capture_output=True, text=True, timeout=5)
        output = result.stdout + result.stderr
    except Exception as e:
        print(f"错误：无法运行 aplay -l：{e}")
        sys.exit(1)

    # 优先找 ReSpeaker USB 播放（和麦克风同一个硬件）
    match = re.search(
        r'card\s+(\d+):\s*Array\s*\[.*reSpeaker.*\].*?device\s+(\d+):\s*USB Audio',
        output, re.IGNORECASE | re.DOTALL
    )
    if match:
        card, device = match.groups()
        speaker_device = f"plughw:{card},{device}"  # plughw 支持格式自动转换
        print(f"检测到 ReSpeaker 播放设备: {speaker_device}")

    if not speaker_device:
        # 回退：找 APE 平台音频（3.5mm 口）
        match = re.search(r'card\s+(\d+):\s*APE\s*\[.*NVIDIA.*\].*?device\s+(\d+):', output, re.IGNORECASE)
        if match:
            card, device = match.groups()
            speaker_device = f"plughw:{card},{device}"
            print(f"检测到平台音频输出 (3.5mm): {speaker_device}")

    if not speaker_device:
        # 回退：找 HDA HDMI
        match = re.search(r'card\s+(\d+):\s*HDA\s*\[.*NVIDIA.*\].*?device\s+(\d+):', output, re.IGNORECASE)
        if match:
            card, device = match.groups()
            speaker_device = f"plughw:{card},{device}"
            print(f"检测到 HDMI 音频输出: {speaker_device}")

    if not speaker_device:
        print("错误：未找到任何播放设备！请确认音箱已连接。")
        print(f"aplay -l 输出：\n{output}")
        sys.exit(1)

    return mic_device, speaker_device


def record_audio(mic_device, duration=5, sample_rate=16000, output_file="/tmp/voice_input.wav"):
    """使用 arecord 录音"""
    cmd = [
        "arecord", "-D", mic_device,
        "-f", "S16_LE",
        "-r", str(sample_rate),
        "-c", "2",
        "-d", str(duration),
        output_file
    ]
    print(f"录音中... ({duration}秒)")
    try:
        subprocess.run(cmd, check=True, capture_output=True, timeout=duration + 5)
        print(f"录音完成，保存到 {output_file}")
        return output_file
    except subprocess.CalledProcessError as e:
        print(f"录音失败: {e.stderr.decode()}")
        raise


def play_audio(speaker_device, audio_file, quiet: bool = False, stop_event=None):
    """使用 aplay 直接播放音频到指定设备。

    stop_event（threading.Event，可选）：用于 barge-in 打断。传入时改用 Popen + 轮询，
    一旦 stop_event 被置位立即终止 aplay 并返回 True（被打断）；正常播完返回 False。
    不传则保持原阻塞行为（返回 False）。
    """
    cmd = ["aplay", "-D", speaker_device, "-q", audio_file] if quiet else [
        "aplay", "-D", speaker_device, audio_file
    ]
    try:
        if stop_event is None:
            subprocess.run(cmd, check=True, capture_output=True, timeout=30)
            if not quiet:
                print(f"播放完成: {audio_file}")
            return False
        # 可打断播放：轮询 stop_event
        proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        deadline = time.time() + 30
        while proc.poll() is None:
            if stop_event.is_set():
                proc.terminate()
                try:
                    proc.wait(timeout=1)
                except Exception:
                    proc.kill()
                return True
            if time.time() > deadline:
                proc.terminate()
                break
            time.sleep(0.03)
        return False
    except subprocess.CalledProcessError as e:
        err = e.stderr.decode() if e.stderr else str(e)
        print(f"播放失败: {err}")
        # 回退到默认设备
        print("尝试默认设备...")
        subprocess.run(["aplay", audio_file], check=False)
        return False


if __name__ == "__main__":
    mic, speaker = find_audio_devices()
    print(f"\n最终配置：")
    print(f"  麦克风: {mic}")
    print(f"  音箱:   {speaker}")

    # 快速测试
    print("\n执行 3 秒测试录音...")
    record_audio(mic, duration=3);
    print("播放测试...")
    play_audio(speaker, "/tmp/voice_input.wav")
    print("音频设备测试完成！")
