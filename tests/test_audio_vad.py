import io
import math
import struct
import wave

import pytest

from phone_agent.audio.transport import (
    PipeWireBluetoothTransport,
    discover_bluez_nodes,
    discover_bluez_pw_ports,
    parse_pw_links,
)
from phone_agent.audio.vad import VoiceActivityDetector, pcm_to_wav


def _frame(amplitude: int, sample_rate: int = 16000, frame_ms: int = 30) -> bytes:
    n = sample_rate * frame_ms // 1000
    if amplitude == 0:
        return b"\x00\x00" * n
    samples = [
        int(amplitude * math.sin(2 * math.pi * 440 * i / sample_rate)) for i in range(n)
    ]
    return struct.pack(f"<{n}h", *samples)


def test_vad_captures_utterance_with_prebuffer_and_flushes_on_silence() -> None:
    vad = VoiceActivityDetector(
        sample_rate=16000,
        frame_ms=30,
        silence_ms=900,
        max_utterance_ms=25000,
        pre_buffer_ms=300,
        energy_threshold=500.0,
    )
    silence = _frame(0)
    speech = _frame(6000)

    # 15 frames of initial silence -> fills 10-frame (300ms) pre-buffer
    for _ in range(15):
        assert vad.feed(silence) is None

    # 10 frames (300ms) of speech
    for _ in range(10):
        assert vad.feed(speech) is None

    # 29 frames (870ms) of silence -> not flushed yet
    for _ in range(29):
        assert vad.feed(silence) is None

    # 30th frame (900ms) of silence -> flushes utterance including pre-buffer
    result = vad.feed(silence)
    assert result is not None
    # At least pre-buffer (10) + speech (10) frames of 960 bytes
    assert len(result) >= 20 * len(silence)

    wav_bytes = pcm_to_wav(result, sample_rate=16000)
    assert wav_bytes[:4] == b"RIFF"
    with wave.open(io.BytesIO(wav_bytes), "rb") as wf:
        assert wf.getnchannels() == 1
        assert wf.getsampwidth() == 2
        assert wf.getframerate() == 16000


def test_vad_enforces_max_utterance_cap() -> None:
    vad = VoiceActivityDetector(
        sample_rate=16000,
        frame_ms=30,
        silence_ms=900,
        max_utterance_ms=300,  # 10 frames cap
        pre_buffer_ms=60,
        energy_threshold=500.0,
    )
    speech = _frame(5000)
    flushed = None
    for _ in range(12):
        res = vad.feed(speech)
        if res is not None:
            flushed = res
            break
    assert flushed is not None
    assert len(flushed) <= 12 * len(speech)


def test_discover_bluez_nodes_matches_mac_and_rejects_desktop_fallback() -> None:
    sources_desktop_only = (
        "54\talsa_input.pci-0000_00_1f.3.analog-stereo\tPipeWire\ts32le 2ch 48000Hz\tIDLE\n"
        "53\talsa_output.pci-0000_00_1f.3.analog-stereo.monitor\tPipeWire\ts32le 2ch 48000Hz\tIDLE\n"
    )
    sinks_desktop_only = (
        "53\talsa_output.pci-0000_00_1f.3.analog-stereo\tPipeWire\ts32le 2ch 48000Hz\tIDLE\n"
    )
    assert discover_bluez_nodes(sources_desktop_only, sinks_desktop_only) is None

    sources_with_bt = (
        sources_desktop_only
        + "70\tbluez_input.AA_BB_CC_DD_EE_FF.0\tPipeWire\ts16le 1ch 16000Hz\tRUNNING\n"
        + "71\tbluez_output.AA_BB_CC_DD_EE_FF.1.monitor\tPipeWire\ts16le 1ch 16000Hz\tIDLE\n"
    )
    sinks_with_bt = (
        sinks_desktop_only
        + "71\tbluez_output.AA_BB_CC_DD_EE_FF.1\tPipeWire\ts16le 1ch 16000Hz\tRUNNING\n"
    )
    assert discover_bluez_nodes(sources_with_bt, sinks_with_bt) == (
        "bluez_input.AA_BB_CC_DD_EE_FF.0",
        "bluez_output.AA_BB_CC_DD_EE_FF.1",
    )
    assert discover_bluez_nodes(
        sources_with_bt, sinks_with_bt, phone_bt_mac="aa:bb:cc:dd:ee:ff"
    ) == (
        "bluez_input.AA_BB_CC_DD_EE_FF.0",
        "bluez_output.AA_BB_CC_DD_EE_FF.1",
    )
    assert (
        discover_bluez_nodes(
            sources_with_bt, sinks_with_bt, phone_bt_mac="11:22:33:44:55:66"
        )
        is None
    )


async def test_pipewire_bt_transport_raises_when_nodes_missing() -> None:
    calls = 0

    async def fake_pactl(_kind: str) -> str:
        nonlocal calls
        calls += 1
        return "53\talsa_output.pci-0000_00_1f.3.analog-stereo\tPipeWire\ts32le\tIDLE\n"

    transport = PipeWireBluetoothTransport(
        phone_bt_mac="AA:BB:CC:DD:EE:FF",
        discovery_timeout_s=0.15,
        discovery_interval_s=0.05,
        pactl_runner=fake_pactl,
    )
    with pytest.raises(RuntimeError, match="Bluetooth HFP"):
        await transport.start()
    assert calls >= 2


async def test_pulse_transport_play_audio_cancel_kills_subprocess(monkeypatch: pytest.MonkeyPatch) -> None:
    import asyncio
    import sys
    from phone_agent.audio.transport import LocalAudioTransport

    spawned: list[asyncio.subprocess.Process] = []
    real_exec = asyncio.create_subprocess_exec

    async def fake_exec(*args, **kwargs):
        # Spawn a real sleeping python subprocess instead of ffmpeg/paplay
        proc = await real_exec(
            sys.executable,
            "-c",
            "import time; time.sleep(30)",
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        spawned.append(proc)
        return proc

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_exec)

    transport = LocalAudioTransport()
    task = asyncio.create_task(transport.play_audio(b"FAKE_AUDIO"))
    for _ in range(50):
        if spawned:
            break
        await asyncio.sleep(0.01)
    assert spawned

    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert spawned[0].returncode is not None


def test_discover_bluez_pw_ports_and_parse_pw_links() -> None:
    pw_out = (
        "alsa_input.pci-0000_00_1f.3.analog-stereo:capture_FL\n"
        "bluez_input.AA_BB_CC_DD_EE_FF.0:output_MONO\n"
    )
    pw_in = (
        "alsa_output.pci-0000_00_1f.3.analog-stereo:playback_FL\n"
        "bluez_output.AA_BB_CC_DD_EE_FF.1:input_MONO\n"
    )
    found = discover_bluez_pw_ports(pw_out, pw_in, phone_bt_mac="AA:BB:CC:DD:EE:FF")
    assert found == (
        ["bluez_input.AA_BB_CC_DD_EE_FF.0:output_MONO"],
        ["bluez_output.AA_BB_CC_DD_EE_FF.1:input_MONO"],
    )
    assert discover_bluez_pw_ports(pw_out, pw_in, phone_bt_mac="11:22:33:44:55:66") is None

    links_text = (
        "bluez_input.AA_BB_CC_DD_EE_FF.0:output_MONO\n"
        "  |-> alsa_output.pci-0000_00_1f.3.analog-stereo:playback_FL\n"
        "bluez_output.AA_BB_CC_DD_EE_FF.1:input_MONO\n"
        "  |<- alsa_input.pci-0000_00_1f.3.analog-stereo:capture_FL\n"
    )
    links = parse_pw_links(links_text)
    assert (
        "bluez_input.AA_BB_CC_DD_EE_FF.0:output_MONO",
        "alsa_output.pci-0000_00_1f.3.analog-stereo:playback_FL",
    ) in links
    assert (
        "alsa_input.pci-0000_00_1f.3.analog-stereo:capture_FL",
        "bluez_output.AA_BB_CC_DD_EE_FF.1:input_MONO",
    ) in links


async def test_pipewire_bt_transport_bridges_hfp_streams_via_null_sinks() -> None:
    commands: list[list[str]] = []
    module_counter = 100

    async def fake_cmd(args: list[str]) -> str:
        nonlocal module_counter
        commands.append(args)
        if args[:3] == ["pactl", "list", "short"]:
            return "53\talsa_output.pci.analog-stereo\tPipeWire\ts32le\tIDLE\n"
        if args == ["pw-link", "-o"]:
            return "bluez_input.AA_BB_CC_DD_EE_FF.0:output_MONO\n"
        if args == ["pw-link", "-i"]:
            return "bluez_output.AA_BB_CC_DD_EE_FF.1:input_MONO\n"
        if args == ["pw-link", "-l"]:
            return (
                "bluez_input.AA_BB_CC_DD_EE_FF.0:output_MONO\n"
                "  |-> alsa_output.pci.analog-stereo:playback_FL\n"
                "bluez_output.AA_BB_CC_DD_EE_FF.1:input_MONO\n"
                "  |<- alsa_input.pci.analog-stereo:capture_FL\n"
            )
        if args[:2] == ["pactl", "load-module"]:
            module_counter += 1
            return f"{module_counter}\n"
        return ""

    transport = PipeWireBluetoothTransport(
        phone_bt_mac="AA:BB:CC:DD:EE:FF",
        discovery_timeout_s=0.2,
        discovery_interval_s=0.05,
        cmd_runner=fake_cmd,
    )

    started_recording = False

    async def fake_start_rec() -> None:
        nonlocal started_recording
        started_recording = True

    transport._start_recording = fake_start_rec  # type: ignore[method-assign]

    await transport.start()
    assert started_recording is True
    assert transport._source_device == "phone_agent_rx.monitor"
    assert transport._sink_device == "phone_agent_tx"
    assert [
        "pw-link",
        "-d",
        "bluez_input.AA_BB_CC_DD_EE_FF.0:output_MONO",
        "alsa_output.pci.analog-stereo:playback_FL",
    ] in commands
    assert [
        "pw-link",
        "-d",
        "alsa_input.pci.analog-stereo:capture_FL",
        "bluez_output.AA_BB_CC_DD_EE_FF.1:input_MONO",
    ] in commands
    assert [
        "pw-link",
        "bluez_input.AA_BB_CC_DD_EE_FF.0:output_MONO",
        "phone_agent_rx:playback_MONO",
    ] in commands
    assert [
        "pw-link",
        "phone_agent_tx:monitor_MONO",
        "bluez_output.AA_BB_CC_DD_EE_FF.1:input_MONO",
    ] in commands

    await transport.close()
    assert ["pactl", "unload-module", "101"] in commands
    assert ["pactl", "unload-module", "102"] in commands


async def test_pipewire_bt_transport_prunes_reattached_alsa_links_and_uses_single_mono_input() -> None:
    commands: list[list[str]] = []
    link_calls = 0

    async def fake_cmd(args: list[str]) -> str:
        nonlocal link_calls
        commands.append(args)
        if args[:3] == ["pactl", "list", "short"]:
            return ""
        if args == ["pw-link", "-o"]:
            return (
                "bluez_input.AA_BB_CC_DD_EE_FF.0:output_FL\n"
                "bluez_input.AA_BB_CC_DD_EE_FF.0:output_FR\n"
            )
        if args == ["pw-link", "-i"]:
            return (
                "bluez_output.AA_BB_CC_DD_EE_FF.1:input_FL\n"
                "bluez_output.AA_BB_CC_DD_EE_FF.1:input_FR\n"
            )
        if args == ["pw-link", "-l"]:
            link_calls += 1
            return (
                "bluez_input.AA_BB_CC_DD_EE_FF.0:output_FL\n"
                "  |-> alsa_output.pci.analog-stereo:playback_FL\n"
                "  |-> phone_agent_rx:playback_MONO\n"
                "bluez_output.AA_BB_CC_DD_EE_FF.1:input_FL\n"
                "  |<- alsa_input.pci.analog-stereo:capture_FL\n"
                "  |<- phone_agent_tx:monitor_MONO\n"
            )
        if args[:2] == ["pactl", "load-module"]:
            return "201\n"
        return ""

    transport = PipeWireBluetoothTransport(
        phone_bt_mac="AA:BB:CC:DD:EE:FF",
        discovery_timeout_s=0.2,
        discovery_interval_s=0.05,
        cmd_runner=fake_cmd,
    )

    async def fake_start_rec() -> None:
        pass

    transport._start_recording = fake_start_rec  # type: ignore[method-assign]
    await transport.start()
    await transport._prune_stray_links()
    await transport.close()

    # Only first bluez_input channel linked to mono sink (avoids +6dB stereo-sum distortion)
    assert [
        "pw-link",
        "bluez_input.AA_BB_CC_DD_EE_FF.0:output_FL",
        "phone_agent_rx:playback_MONO",
    ] in commands
    assert [
        "pw-link",
        "bluez_input.AA_BB_CC_DD_EE_FF.0:output_FR",
        "phone_agent_rx:playback_MONO",
    ] not in commands
    # Stray ALSA links pruned, while our own phone_agent_rx/tx links are preserved
    assert [
        "pw-link",
        "-d",
        "bluez_input.AA_BB_CC_DD_EE_FF.0:output_FL",
        "alsa_output.pci.analog-stereo:playback_FL",
    ] in commands
    assert [
        "pw-link",
        "-d",
        "bluez_input.AA_BB_CC_DD_EE_FF.0:output_FL",
        "phone_agent_rx:playback_MONO",
    ] not in commands


def test_match_sounddevice_pair_windows_bluetooth() -> None:
    from phone_agent.audio.transport import match_sounddevice_pair

    devices = [
        {"name": "Microphone Array (Realtek)", "max_input_channels": 2, "max_output_channels": 0},
        {"name": "Speakers (Realtek)", "max_input_channels": 0, "max_output_channels": 2},
        {"name": "Phone Hands-Free AG Audio", "max_input_channels": 1, "max_output_channels": 0},
        {"name": "Phone Hands-Free AG Audio", "max_input_channels": 0, "max_output_channels": 1},
    ]
    assert match_sounddevice_pair(devices, bluetooth_only=True) == (2, 3)
    assert match_sounddevice_pair(devices, input_hint="Realtek", output_hint="Realtek") == (0, 1)
    assert match_sounddevice_pair(devices[:2], bluetooth_only=True) is None
