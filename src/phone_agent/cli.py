from __future__ import annotations

import argparse
import asyncio
import logging
import shutil
import signal
import sys
from collections.abc import Sequence
from pathlib import Path

from phone_agent.agent.agy_worker import AgyCliBackend
from phone_agent.agent.state import ConversationStateStore
from phone_agent.ai.avalai import AvalAIClient
from phone_agent.ai.concierge import (
    CANCEL_ACK_PHRASE,
    DISPATCH_ACK_PHRASE,
    VoiceConcierge,
)
from phone_agent.audio.transport import (
    LocalAudioTransport,
    PipeWireBluetoothTransport,
    create_bluetooth_transport,
    create_local_transport,
    discover_bluez_nodes,
    match_sounddevice_pair,
)
from phone_agent.audio.vad import VoiceActivityDetector, pcm_to_wav
from phone_agent.config import Settings, load_settings
from phone_agent.phone_gateway.adb_call import AdbCallController, CallState
from phone_agent.phone_gateway.sms_gateway import AdbSmsBridgeGateway
from phone_agent.security.dtmf import PinGate
from phone_agent.sms.handler import SmsAutoResponder
from phone_agent.voice.session import SESSION_STATIC_PHRASES, CallSession

_PREWARM_PHRASES = (
    *SESSION_STATIC_PHRASES,
    DISPATCH_ACK_PHRASE,
    CANCEL_ACK_PHRASE,
)

logger = logging.getLogger("phone_agent")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="phone-agent",
        description="Control Antigravity over a GSM phone call on Linux Mint.",
    )
    parser.add_argument(
        "--env",
        type=Path,
        default=None,
        help="Path to .env file (default: ./.env)",
    )
    parser.add_argument(
        "--verbose",
        action="store_true",
        help="Enable debug logging",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("doctor", help="Check PipeWire, Bluetooth, ADB, AvalAI, and agy.")

    p_local = sub.add_parser(
        "test-local",
        help="Run full voice loop using local microphone/speaker (no phone required).",
    )
    p_local.add_argument("--skip-pin", action="store_true", help="Skip PIN prompt in local test.")
    p_local.add_argument("--source", default=None, help="PulseAudio/PipeWire source name.")
    p_local.add_argument("--sink", default=None, help="PulseAudio/PipeWire sink name.")

    sub.add_parser(
        "test-bt",
        help="Test 2-way Bluetooth HFP audio and ADB call control on Android 8.",
    )
    sub.add_parser(
        "run",
        help="Run the GSM phone gateway daemon continuously.",
    )
    p_call = sub.add_parser(
        "call",
        help="Place an outbound call from the Android 8 phone and start a voice session.",
    )
    p_call.add_argument(
        "number",
        nargs="?",
        default=None,
        help="Phone number to dial (defaults to DEFAULT_CALL_NUMBER in .env).",
    )
    p_call.add_argument(
        "--skip-pin",
        action="store_true",
        help="Skip PIN prompt on outbound call.",
    )
    p_sms = sub.add_parser(
        "sms-send",
        help="Send an SMS to an authorized number via the Android USB SMS bridge.",
    )
    p_sms.add_argument(
        "number",
        nargs="?",
        default=None,
        help="Recipient phone number (defaults to DEFAULT_CALL_NUMBER in .env).",
    )
    p_sms.add_argument(
        "-m",
        "--message",
        required=True,
        help="SMS message body (supports Persian Unicode).",
    )
    return parser


async def _run_cmd(*args: str, timeout: float = 10.0) -> tuple[int, str]:
    proc = await asyncio.create_subprocess_exec(
        *args,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT,
    )
    try:
        out, _ = await asyncio.wait_for(proc.communicate(), timeout=timeout)
    except asyncio.TimeoutError:
        proc.kill()
        await proc.wait()
        return 124, "timed out"
    return proc.returncode or 0, out.decode("utf-8", errors="replace").strip()


async def _audio_bytes_to_wav(audio_bytes: bytes) -> bytes:
    proc = await asyncio.create_subprocess_exec(
        "ffmpeg",
        "-hide_banner",
        "-loglevel",
        "error",
        "-i",
        "pipe:0",
        "-f",
        "wav",
        "-ac",
        "1",
        "-ar",
        "16000",
        "pipe:1",
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    wav_out, _ = await proc.communicate(audio_bytes)
    return wav_out


async def _cmd_doctor(settings: Settings) -> int:
    had_failure = False

    def ok(label: str, detail: str) -> None:
        print(f"[PASS] {label}: {detail}")

    def warn(label: str, detail: str) -> None:
        print(f"[WARN] {label}: {detail}")

    def fail(label: str, detail: str) -> None:
        nonlocal had_failure
        had_failure = True
        print(f"[FAIL] {label}: {detail}")

    # 1. Config check (never print secret value)
    if settings.base_url and settings.aval_ai_api_key:
        ok("Config", f"BASE_URL={settings.base_url}, AVAL_AI_API_KEY=<set>, workspace={settings.agy_workspace}")
    else:
        fail("Config", "Missing BASE_URL or AVAL_AI_API_KEY in .env")

    if settings.allowed_callers:
        ok("Security", f"ALLOWED_CALLERS has {len(settings.allowed_callers)} number(s), CALL_PIN={'<set>' if settings.call_pin else '<empty>'}")
    else:
        warn("Security", "ALLOWED_CALLERS is empty (required before running `phone-agent run`)")

    # 2. OS Audio stack & system binaries
    if sys.platform == "linux":
        required_bins = ("pactl", "parec", "paplay", "ffmpeg", "adb", "bluetoothctl")
        missing = [b for b in required_bins if shutil.which(b) is None]
        if missing:
            fail("System Tools", f"Missing binaries: {', '.join(missing)}")
        else:
            rc, pw_info = await _run_cmd("pactl", "info")
            if rc == 0:
                server_line = next(
                    (ln for ln in pw_info.splitlines() if ln.startswith("Server Name:")),
                    "PulseAudio/PipeWire active",
                )
                ok("PipeWire", server_line)
            else:
                fail("PipeWire", f"pactl info failed: {pw_info}")

        # 3. Bluetooth & HFP nodes (Linux)
        if shutil.which("bluetoothctl"):
            rc_bt, bt_devs = await _run_cmd("bluetoothctl", "devices")
            if rc_bt == 0 and bt_devs:
                ok("Bluetooth", f"{len(bt_devs.splitlines())} paired device(s)")
            else:
                warn("Bluetooth", "No paired Bluetooth devices found yet")

        if shutil.which("pactl"):
            rc_src, sources = await _run_cmd("pactl", "list", "short", "sources")
            rc_snk, sinks = await _run_cmd("pactl", "list", "short", "sinks")
            nodes = (
                discover_bluez_nodes(sources, sinks, settings.phone_bt_mac)
                if (rc_src == 0 and rc_snk == 0)
                else None
            )
            if nodes:
                ok("Bluetooth HFP", f"source={nodes[0]}, sink={nodes[1]}")
            else:
                warn(
                    "Bluetooth HFP",
                    "No active bluez_input/bluez_output nodes right now (expected until phone is connected on HFP).",
                )
    else:
        required_bins = ("ffmpeg", "adb")
        missing = [b for b in required_bins if shutil.which(b) is None]
        if missing:
            fail("System Tools", f"Missing binaries on PATH: {', '.join(missing)}")
        else:
            ok("System Tools", f"ffmpeg & adb found ({sys.platform})")

        try:
            import sounddevice as sd  # type: ignore[import-not-found]

            devices = list(sd.query_devices())
            bt_pair = match_sounddevice_pair(
                devices,
                input_hint=settings.audio_input_device,
                output_hint=settings.audio_output_device,
                bluetooth_only=not (settings.audio_input_device or settings.audio_output_device),
            )
            if bt_pair:
                ok(
                    "Audio (PortAudio)",
                    f"in={devices[bt_pair[0]]['name']!r}, out={devices[bt_pair[1]]['name']!r}",
                )
            else:
                warn(
                    "Audio (PortAudio)",
                    f"{len(devices)} audio device(s) found; pair phone via Bluetooth HFP or set AUDIO_INPUT_DEVICE/AUDIO_OUTPUT_DEVICE in .env.",
                )
        except ImportError:
            fail("Audio (PortAudio)", "sounddevice is not installed (run `uv sync --extra audio`).")

    # 4. ADB device check
    if shutil.which("adb"):
        rc_adb, adb_out = await _run_cmd("adb", "devices")
        connected = [
            ln.split()[0]
            for ln in adb_out.splitlines()[1:]
            if len(ln.split()) >= 2 and ln.split()[1] == "device"
        ]
        if rc_adb == 0 and connected:
            ok("ADB", f"Connected device(s): {len(connected)} Android device(s)")
        else:
            warn("ADB", "No Android device attached over USB yet (enable USB debugging on Android)")
    else:
        fail("ADB", "`adb` not found in PATH")

    # 5. Live AvalAI check (Chat + TTS + STT round-trip)
    if settings.base_url and settings.aval_ai_api_key:
        ai = AvalAIClient(settings)
        try:
            msg = await ai.chat(
                [{"role": "user", "content": "فقط کلمه «سلام» را برگردان."}],
                tools=None,
            )
            reply = (getattr(msg, "content", None) or "").strip()
            ok("AvalAI Chat", f"model={settings.concierge_model} -> {reply[:40]!r}")
        except Exception as exc:
            fail("AvalAI Chat", f"{settings.concierge_model} failed: {exc}")

        tts_bytes = b""
        try:
            tts_bytes = await ai.synthesize_speech("سلام، تست صدا.")
            if tts_bytes:
                ok("AvalAI TTS", f"model={settings.tts_model}, voice={settings.tts_voice} ({len(tts_bytes)} bytes)")
            else:
                fail("AvalAI TTS", "Returned empty audio")
        except Exception as exc:
            fail("AvalAI TTS", f"{settings.tts_model} failed: {exc}")

        if tts_bytes:
            try:
                wav_bytes = await _audio_bytes_to_wav(tts_bytes)
                transcript = await ai.transcribe_wav(wav_bytes, language="fa")
                ok("AvalAI STT", f"model={settings.stt_model} -> {transcript!r}")
            except Exception as exc:
                fail("AvalAI STT", f"{settings.stt_model} failed: {exc}")

    # 6. agy CLI availability
    agy_path = shutil.which("agy")
    if agy_path:
        ok("Antigravity CLI", f"found at {agy_path} (mode={settings.agy_mode})")
    else:
        fail("Antigravity CLI", "`agy` not found in PATH")

    return 1 if had_failure else 0


def _install_signal_handlers(stop_event: asyncio.Event) -> None:
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, stop_event.set)
        except NotImplementedError:
            pass


async def _cmd_test_local(
    settings: Settings, skip_pin: bool, source: str | None, sink: str | None
) -> int:
    settings.validate_api_credentials()
    stop_event = asyncio.Event()
    _install_signal_handlers(stop_event)

    ai = AvalAIClient(settings)
    await ai.prewarm_phrases(_PREWARM_PHRASES)
    store = ConversationStateStore(settings.state_file)
    backend = AgyCliBackend(settings, store)
    concierge = VoiceConcierge(
        ai,
        backend,
        workspace=settings.agy_workspace,
        allow_system_commands=settings.allow_system_commands,
    )
    transport = create_local_transport(settings, source=source, sink=sink)
    vad = VoiceActivityDetector()
    pin_gate = None if (skip_pin or not settings.call_pin) else PinGate(settings.call_pin)

    print("Starting local voice session (speak into your mic, press Ctrl+C to stop)...")
    session = CallSession(
        transport=transport,
        vad=vad,
        ai_client=ai,
        concierge=concierge,
        backend=backend,
        pin_gate=pin_gate,
    )
    await session.run(stop_event)
    return 0


async def _cmd_test_bt(settings: Settings) -> int:
    settings.validate_for_phone_mode()
    stop_event = asyncio.Event()
    _install_signal_handlers(stop_event)

    controller = AdbCallController(
        allowed_callers=settings.allowed_callers,
        adb_serial=settings.adb_serial,
    )
    if not await controller.is_device_connected():
        print("Error: No Android device detected via `adb devices`.", file=sys.stderr)
        return 1

    snap = await controller.get_call_snapshot()
    if snap.state != CallState.OFFHOOK:
        print("Waiting for an incoming call from ALLOWED_CALLERS to test Bluetooth HFP audio...")
        await controller.wait_for_allowed_call(stop_event=stop_event)

    ai = AvalAIClient(settings)
    transport = create_bluetooth_transport(settings)
    vad = VoiceActivityDetector()

    await transport.start()
    try:
        print("Bluetooth HFP connected! Playing Persian greeting to caller...")
        audio = await ai.synthesize_speech("سلام! تست صدای بلوتوث موفق است. لطفاً یک جمله بگویید.")
        await transport.play_audio(audio)
        await transport.drain_input(0.25)
        vad.reset()

        print("Listening for one utterance from caller (up to 20s)...")
        loop = asyncio.get_running_loop()
        deadline = loop.time() + 20.0
        while not stop_event.is_set() and loop.time() < deadline:
            try:
                frame = await asyncio.wait_for(transport.read_frame(960), timeout=0.5)
            except asyncio.TimeoutError:
                continue
            if frame is None:
                print("Bluetooth audio stream closed (EOF).", file=sys.stderr)
                return 1
            if not frame:
                continue
            utt = vad.feed(frame)
            if utt is not None:
                text = (await ai.transcribe_wav(pcm_to_wav(utt), language="fa")).strip()
                if not text:
                    continue
                print(f"Transcribed caller speech: {text!r}")
                reply_audio = await ai.synthesize_speech(f"صدای شما را شنیدم: {text}")
                await transport.play_audio(reply_audio)
                return 0
        print("No utterance detected before timeout.")
        return 1
    finally:
        await transport.close()


async def _watch_disconnect(
    controller: AdbCallController,
    call_stop: asyncio.Event,
    daemon_stop: asyncio.Event,
    poll_interval: float = 0.5,
    max_consecutive_errors: int = 3,
) -> None:
    consecutive_errors = 0
    while not call_stop.is_set() and not daemon_stop.is_set():
        try:
            snap = await controller.get_call_snapshot()
            consecutive_errors = 0
        except Exception as exc:
            consecutive_errors += 1
            logger.warning("ADB disconnect poll failed (%d/%d): %s", consecutive_errors, max_consecutive_errors, exc)
            if consecutive_errors >= max_consecutive_errors:
                logger.error("Lost ADB connectivity during active call; ending session safely.")
                call_stop.set()
                return
            await asyncio.sleep(poll_interval)
            continue

        if snap.state == CallState.IDLE:
            logger.info("Remote caller disconnected (OFFHOOK -> IDLE).")
            call_stop.set()
            return
        await asyncio.sleep(poll_interval)


async def _cmd_run(settings: Settings) -> int:
    settings.validate_for_phone_mode()
    if not settings.call_pin:
        logger.warning("CALL_PIN is empty; relying only on ALLOWED_CALLERS whitelist.")

    daemon_stop = asyncio.Event()
    _install_signal_handlers(daemon_stop)

    controller = AdbCallController(
        allowed_callers=settings.allowed_callers,
        adb_serial=settings.adb_serial,
    )
    ai = AvalAIClient(settings)
    store = ConversationStateStore(settings.state_file)
    print("Pre-warming cached Persian TTS phrases...")
    await ai.prewarm_phrases(_PREWARM_PHRASES)

    sms_gateway: AdbSmsBridgeGateway | None = None
    sms_task: asyncio.Task[None] | None = None
    sms_backend: AgyCliBackend | None = None
    try:
        gw = AdbSmsBridgeGateway(
            allowed_numbers=settings.sms_allowed_numbers,
            adb_serial=settings.adb_serial,
        )
        await gw.ensure_ready()
        sms_gateway = gw
        sms_backend = AgyCliBackend(settings, store)
        sms_concierge = VoiceConcierge(
            ai,
            sms_backend,
            workspace=settings.agy_workspace,
            sms_sender=gw.send_sms,
            default_sms_recipient=settings.default_call_number or settings.allowed_callers[0],
            allow_system_commands=settings.allow_system_commands,
        )
        sms_task = asyncio.create_task(
            SmsAutoResponder(gw, sms_concierge, sms_backend).run(daemon_stop)
        )
        print(
            f"SMS auto-responder active ({len(settings.sms_allowed_numbers)} authorized number(s))."
        )
    except Exception as exc:
        logger.warning("SMS bridge unavailable (calls will still work): %s", exc)

    print(
        f"phone-agent listening for authorized calls "
        f"({len(settings.allowed_callers)} allowed number(s), workspace={settings.agy_workspace})..."
    )

    try:
        while not daemon_stop.is_set():
            try:
                await controller.wait_for_allowed_call(stop_event=daemon_stop)
            except asyncio.CancelledError:
                break

            call_stop = asyncio.Event()
            backend = AgyCliBackend(settings, store)
            concierge = VoiceConcierge(
                ai,
                backend,
                workspace=settings.agy_workspace,
                sms_sender=sms_gateway.send_sms if sms_gateway is not None else None,
                default_sms_recipient=settings.default_call_number or settings.allowed_callers[0],
                allow_system_commands=settings.allow_system_commands,
            )
            transport = create_bluetooth_transport(settings)
            vad = VoiceActivityDetector()
            pin_gate = PinGate(settings.call_pin) if settings.call_pin else None

            async def _hangup() -> None:
                call_stop.set()
                await controller.hangup_call()

            watcher = asyncio.create_task(_watch_disconnect(controller, call_stop, daemon_stop))
            daemon_watcher = asyncio.create_task(daemon_stop.wait())
            session_task = asyncio.create_task(
                CallSession(
                    transport=transport,
                    vad=vad,
                    ai_client=ai,
                    concierge=concierge,
                    backend=backend,
                    pin_gate=pin_gate,
                    on_hangup=_hangup,
                ).run(call_stop)
            )

            try:
                done, _ = await asyncio.wait(
                    {session_task, daemon_watcher},
                    return_when=asyncio.FIRST_COMPLETED,
                )
                if daemon_watcher in done:
                    call_stop.set()
                await session_task
            except Exception as exc:
                logger.error("Call session ended with error: %s", exc)
                await controller.hangup_call()
            finally:
                call_stop.set()
                watcher.cancel()
                daemon_watcher.cancel()
                for t in (watcher, daemon_watcher):
                    try:
                        await t
                    except (asyncio.CancelledError, Exception) as exc:
                        if not isinstance(exc, asyncio.CancelledError):
                            logger.warning("Background watcher exited with error: %s", exc)
    finally:
        if sms_task is not None:
            sms_task.cancel()
            try:
                await sms_task
            except asyncio.CancelledError:
                pass
        if sms_backend is not None:
            await sms_backend.cancel()

    return 0


async def _cmd_call(settings: Settings, number: str | None, skip_pin: bool) -> int:
    settings.validate_api_credentials()
    target_number = (number or settings.default_call_number or "").strip()
    if not target_number:
        raise ValueError(
            "No phone number provided and DEFAULT_CALL_NUMBER is empty in .env"
        )
    daemon_stop = asyncio.Event()
    _install_signal_handlers(daemon_stop)

    controller = AdbCallController(
        allowed_callers=settings.allowed_callers or (target_number,),
        adb_serial=settings.adb_serial,
    )
    if not await controller.is_device_connected():
        print("Error: No Android device detected via `adb devices`.", file=sys.stderr)
        return 1

    ai = AvalAIClient(settings)
    print("Pre-warming cached Persian TTS phrases...")
    await ai.prewarm_phrases(_PREWARM_PHRASES)

    print("Dialing target number via Android 8...")
    await controller.dial_call(target_number)
    print("Waiting for callee to answer (up to 45s)...")
    answered = await controller.wait_for_call_active(timeout_s=45.0, stop_event=daemon_stop)
    if not answered:
        print("Call was not answered or ended before connecting.")
        await controller.hangup_call()
        return 1

    print("Call answered! Bridging Bluetooth HFP audio and starting voice session...")
    sms_gateway: AdbSmsBridgeGateway | None = None
    try:
        gw = AdbSmsBridgeGateway(
            allowed_numbers=settings.sms_allowed_numbers or (target_number,),
            adb_serial=settings.adb_serial,
        )
        await gw.ensure_ready()
        sms_gateway = gw
    except Exception as exc:
        logger.debug("SMS bridge not ready during outbound call: %s", exc)

    call_stop = asyncio.Event()
    store = ConversationStateStore(settings.state_file)
    backend = AgyCliBackend(settings, store)
    concierge = VoiceConcierge(
        ai,
        backend,
        workspace=settings.agy_workspace,
        sms_sender=sms_gateway.send_sms if sms_gateway is not None else None,
        default_sms_recipient=target_number,
        allow_system_commands=settings.allow_system_commands,
    )
    transport = create_bluetooth_transport(settings)
    vad = VoiceActivityDetector()
    pin_gate = None if (skip_pin or not settings.call_pin) else PinGate(settings.call_pin)

    async def _hangup() -> None:
        call_stop.set()
        await controller.hangup_call()

    watcher = asyncio.create_task(_watch_disconnect(controller, call_stop, daemon_stop))
    daemon_watcher = asyncio.create_task(daemon_stop.wait())
    session_task = asyncio.create_task(
        CallSession(
            transport=transport,
            vad=vad,
            ai_client=ai,
            concierge=concierge,
            backend=backend,
            pin_gate=pin_gate,
            on_hangup=_hangup,
        ).run(call_stop)
    )
    try:
        done, _ = await asyncio.wait(
            {session_task, daemon_watcher},
            return_when=asyncio.FIRST_COMPLETED,
        )
        if daemon_watcher in done:
            call_stop.set()
        await session_task
    finally:
        call_stop.set()
        watcher.cancel()
        daemon_watcher.cancel()
        for t in (watcher, daemon_watcher):
            try:
                await t
            except (asyncio.CancelledError, Exception):
                pass
    return 0


async def _cmd_sms_send(settings: Settings, number: str | None, message: str) -> int:
    target = (number or settings.default_call_number or "").strip()
    if not target:
        raise ValueError("No recipient number provided and DEFAULT_CALL_NUMBER is empty in .env")
    allowed = settings.sms_allowed_numbers
    if not allowed:
        raise ValueError("ALLOWED_CALLERS / DEFAULT_CALL_NUMBER must be configured before sending SMS")

    gw = AdbSmsBridgeGateway(allowed_numbers=allowed, adb_serial=settings.adb_serial)
    await gw.ensure_ready()
    parts = await gw.send_sms(target, message)
    print(f"SMS sent successfully ({parts} part(s)).")
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)

    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )
    for noisy in ("httpcore2", "httpx2", "openai", "openai._base_client"):
        logging.getLogger(noisy).setLevel(logging.WARNING)

    settings = load_settings(args.env)

    try:
        if args.command == "doctor":
            return asyncio.run(_cmd_doctor(settings))
        if args.command == "test-local":
            return asyncio.run(
                _cmd_test_local(settings, args.skip_pin, args.source, args.sink)
            )
        if args.command == "test-bt":
            return asyncio.run(_cmd_test_bt(settings))
        if args.command == "run":
            return asyncio.run(_cmd_run(settings))
        if args.command == "call":
            return asyncio.run(_cmd_call(settings, args.number, args.skip_pin))
        if args.command == "sms-send":
            return asyncio.run(_cmd_sms_send(settings, args.number, args.message))
    except ValueError as exc:
        print(f"Configuration error: {exc}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        return 0
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
