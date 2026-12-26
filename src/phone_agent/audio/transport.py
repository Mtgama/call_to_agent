from __future__ import annotations

import asyncio
import logging
import sys
import time
from collections.abc import Awaitable, Callable, Sequence
from typing import Any, Protocol

from phone_agent.config import Settings

logger = logging.getLogger(__name__)


class AudioTransport(Protocol):
    async def start(self) -> None: ...
    async def read_frame(self, num_bytes: int) -> bytes | None: ...
    async def play_audio(self, audio_bytes: bytes) -> None: ...
    async def stop_playback(self) -> None: ...
    async def drain_input(self, duration_s: float = 0.25) -> None: ...
    async def close(self) -> None: ...


def _parse_pactl_names(output: str) -> list[str]:
    names: list[str] = []
    for line in output.splitlines():
        parts = line.split("\t")
        if len(parts) >= 2:
            name = parts[1].strip()
            if name:
                names.append(name)
    return names


def discover_bluez_nodes(
    pactl_sources: str,
    pactl_sinks: str,
    phone_bt_mac: str = "",
) -> tuple[str, str] | None:
    """Find matching (bluez_input, bluez_output) PipeWire nodes, never falling back to ALSA."""
    sources = [
        name
        for name in _parse_pactl_names(pactl_sources)
        if name.startswith("bluez_input.") and not name.endswith(".monitor")
    ]
    sinks = [
        name
        for name in _parse_pactl_names(pactl_sinks)
        if name.startswith("bluez_output.")
    ]
    if not sources or not sinks:
        return None

    mac_norm = phone_bt_mac.strip().upper().replace(":", "_")
    if mac_norm:
        sources = [s for s in sources if mac_norm in s.upper()]
        sinks = [s for s in sinks if mac_norm in s.upper()]
        if not sources or not sinks:
            return None
        return sources[0], sinks[0]

    # Pair source and sink sharing the same Bluetooth MAC token
    for src in sources:
        src_parts = src.split(".")
        src_mac = src_parts[1] if len(src_parts) >= 2 else ""
        for snk in sinks:
            if src_mac and src_mac in snk:
                return src, snk
    return sources[0], sinks[0]


async def _default_cmd_runner(args: list[str]) -> str:
    proc = await asyncio.create_subprocess_exec(
        *args,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    stdout, _ = await proc.communicate()
    return stdout.decode("utf-8", errors="replace")


def discover_bluez_pw_ports(
    pw_outputs: str,
    pw_inputs: str,
    phone_bt_mac: str = "",
) -> tuple[list[str], list[str]] | None:
    """Find PipeWire HFP stream ports (bluez_input outputs, bluez_output inputs) via pw-link."""
    out_ports = [
        line.strip()
        for line in pw_outputs.splitlines()
        if line.strip().startswith("bluez_input.")
    ]
    in_ports = [
        line.strip()
        for line in pw_inputs.splitlines()
        if line.strip().startswith("bluez_output.")
    ]
    if not out_ports or not in_ports:
        return None

    mac_norm = phone_bt_mac.strip().upper().replace(":", "_").replace("-", "_")
    if mac_norm:
        out_ports = [p for p in out_ports if mac_norm in p.upper()]
        in_ports = [p for p in in_ports if mac_norm in p.upper()]
        if not out_ports or not in_ports:
            return None
        return out_ports, in_ports

    # Match ports belonging to the same Bluetooth MAC token
    for op in out_ports:
        node_name = op.split(":", 1)[0]
        parts = node_name.split(".")
        mac_token = parts[1] if len(parts) >= 2 else ""
        if mac_token:
            matched_out = [p for p in out_ports if mac_token in p]
            matched_in = [p for p in in_ports if mac_token in p]
            if matched_out and matched_in:
                return matched_out, matched_in
    return out_ports, in_ports


def parse_pw_links(pw_links_output: str) -> set[tuple[str, str]]:
    """Parse `pw-link -l` output into a set of (output_port, input_port) tuples."""
    links: set[tuple[str, str]] = set()
    current_port = ""
    for raw_line in pw_links_output.splitlines():
        if not raw_line.strip():
            continue
        if not raw_line[0].isspace():
            current_port = raw_line.strip()
            continue
        stripped = raw_line.strip()
        if current_port and stripped.startswith("|->"):
            target = stripped[3:].strip()
            if target:
                links.add((current_port, target))
        elif current_port and stripped.startswith("|<-"):
            source = stripped[3:].strip()
            if source:
                links.add((source, current_port))
    return links


class _PulseProcessTransport:
    """Shared PipeWire/PulseAudio subprocess transport using parec + ffmpeg + paplay."""

    def __init__(
        self,
        source_device: str | None = None,
        sink_device: str | None = None,
        sample_rate: int = 16000,
    ) -> None:
        self._source_device = source_device
        self._sink_device = sink_device
        self._sample_rate = sample_rate
        self._record_proc: asyncio.subprocess.Process | None = None
        self._play_procs: list[asyncio.subprocess.Process] = []

    async def _start_recording(self) -> None:
        cmd = [
            "parec",
            "--format=s16le",
            f"--rate={self._sample_rate}",
            "--channels=1",
            "--raw",
        ]
        if self._source_device:
            cmd.append(f"--device={self._source_device}")
        self._record_proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
        )

    async def start(self) -> None:
        await self._start_recording()

    async def read_frame(self, num_bytes: int) -> bytes | None:
        if self._record_proc is None or self._record_proc.stdout is None:
            return None
        try:
            data = await self._record_proc.stdout.readexactly(num_bytes)
            return data
        except asyncio.IncompleteReadError as exc:
            return exc.partial if exc.partial else None

    async def play_audio(self, audio_bytes: bytes) -> None:
        if not audio_bytes:
            return
        await self.stop_playback()

        ffmpeg_proc = await asyncio.create_subprocess_exec(
            "ffmpeg",
            "-hide_banner",
            "-loglevel",
            "error",
            "-i",
            "pipe:0",
            "-f",
            "s16le",
            "-acodec",
            "pcm_s16le",
            "-ac",
            "1",
            "-ar",
            str(self._sample_rate),
            "pipe:1",
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        self._play_procs = [ffmpeg_proc]
        try:
            pcm_out, _ = await ffmpeg_proc.communicate(audio_bytes)
            if not pcm_out or ffmpeg_proc.returncode not in (0, None):
                return

            paplay_cmd = [
                "paplay",
                "--raw",
                "--format=s16le",
                f"--rate={self._sample_rate}",
                "--channels=1",
            ]
            if self._sink_device:
                paplay_cmd.append(f"--device={self._sink_device}")
            paplay_proc = await asyncio.create_subprocess_exec(
                *paplay_cmd,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.DEVNULL,
            )
            self._play_procs = [paplay_proc]
            await paplay_proc.communicate(pcm_out)
        except BaseException:
            await asyncio.shield(self.stop_playback())
            raise
        finally:
            await self.stop_playback()

    async def stop_playback(self) -> None:
        procs = list(self._play_procs)
        self._play_procs = []
        for proc in procs:
            if proc.returncode is None:
                try:
                    proc.terminate()
                except ProcessLookupError:
                    pass
                try:
                    await asyncio.wait_for(proc.wait(), timeout=1.0)
                except asyncio.TimeoutError:
                    try:
                        proc.kill()
                    except ProcessLookupError:
                        pass
                    try:
                        await asyncio.wait_for(proc.wait(), timeout=1.0)
                    except asyncio.TimeoutError:
                        pass

    async def drain_input(self, duration_s: float = 0.25) -> None:
        if self._record_proc is None or self._record_proc.stdout is None:
            await asyncio.sleep(duration_s)
            return
        deadline = time.monotonic() + duration_s
        chunk_bytes = self._sample_rate * 2 * 30 // 1000
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            try:
                await asyncio.wait_for(
                    self._record_proc.stdout.read(chunk_bytes),
                    timeout=min(0.05, remaining),
                )
            except asyncio.TimeoutError:
                continue

    async def close(self) -> None:
        await self.stop_playback()
        proc = self._record_proc
        self._record_proc = None
        if proc is not None and proc.returncode is None:
            try:
                proc.terminate()
            except ProcessLookupError:
                pass
            try:
                await asyncio.wait_for(proc.wait(), timeout=1.0)
            except asyncio.TimeoutError:
                try:
                    proc.kill()
                except ProcessLookupError:
                    pass


class LocalAudioTransport(_PulseProcessTransport):
    """Local microphone/speaker (or USB soundcard) PipeWire transport."""

    def __init__(
        self,
        source_device: str | None = None,
        sink_device: str | None = None,
        sample_rate: int = 16000,
    ) -> None:
        super().__init__(
            source_device=source_device,
            sink_device=sink_device,
            sample_rate=sample_rate,
        )


class PipeWireBluetoothTransport(_PulseProcessTransport):
    """PipeWire Bluetooth HFP transport targeting strictly bluez_input / bluez_output.

    Supports both:
    - Direct PulseAudio Audio/Source & Audio/Sink bluez nodes (`pactl list short`), and
    - PipeWire `headset-audio-gateway` (`hfp_hf`) Stream nodes, bridged through isolated
      virtual null sinks (`phone_agent_rx` / `phone_agent_tx`) with desktop speaker/mic
      auto-links cleanly disconnected via `pw-link`.
    """

    def __init__(
        self,
        phone_bt_mac: str = "",
        sample_rate: int = 16000,
        discovery_timeout_s: float = 8.0,
        discovery_interval_s: float = 0.5,
        pactl_runner: Callable[[str], Awaitable[str]] | None = None,
        cmd_runner: Callable[[list[str]], Awaitable[str]] | None = None,
    ) -> None:
        super().__init__(source_device=None, sink_device=None, sample_rate=sample_rate)
        self._phone_bt_mac = phone_bt_mac
        self._discovery_timeout_s = discovery_timeout_s
        self._discovery_interval_s = discovery_interval_s
        self._pactl_runner = pactl_runner
        self._cmd_runner = cmd_runner or _default_cmd_runner
        self._null_sink_modules: list[str] = []
        self._bluez_in_ports: list[str] = []
        self._bluez_out_ports: list[str] = []
        self._link_guard_task: asyncio.Task[None] | None = None

    async def _list_pactl(self, kind: str) -> str:
        if self._pactl_runner is not None:
            return await self._pactl_runner(kind)
        return await self._cmd_runner(["pactl", "list", "short", kind])

    async def _prune_stray_links(self) -> None:
        if not self._bluez_in_ports and not self._bluez_out_ports:
            return
        links_out = await self._cmd_runner(["pw-link", "-l"])
        links = parse_pw_links(links_out)
        in_set = set(self._bluez_in_ports)
        out_set = set(self._bluez_out_ports)

        for src, dst in links:
            if src in in_set and not dst.startswith("phone_agent_rx:"):
                await self._cmd_runner(["pw-link", "-d", src, dst])
            elif dst in out_set and not src.startswith("phone_agent_tx:"):
                await self._cmd_runner(["pw-link", "-d", src, dst])

    async def _link_guard_loop(self) -> None:
        try:
            while True:
                await asyncio.sleep(0.4)
                await self._prune_stray_links()
        except asyncio.CancelledError:
            raise
        except Exception:
            pass

    async def _setup_stream_bridge(
        self, bluez_in_ports: list[str], bluez_out_ports: list[str]
    ) -> None:
        self._bluez_in_ports = list(bluez_in_ports)
        self._bluez_out_ports = list(bluez_out_ports)

        rx_mod = (
            await self._cmd_runner(
                [
                    "pactl",
                    "load-module",
                    "module-null-sink",
                    "sink_name=phone_agent_rx",
                    "channels=1",
                    f"rate={self._sample_rate}",
                    "channel_map=mono",
                ]
            )
        ).strip()
        tx_mod = (
            await self._cmd_runner(
                [
                    "pactl",
                    "load-module",
                    "module-null-sink",
                    "sink_name=phone_agent_tx",
                    "channels=1",
                    f"rate={self._sample_rate}",
                    "channel_map=mono",
                ]
            )
        ).strip()
        self._null_sink_modules = [m for m in (rx_mod, tx_mod) if m]
        await asyncio.sleep(0.15)

        await self._prune_stray_links()

        # Link single mono channel from bluez_input to avoid +6dB stereo summing distortion
        await self._cmd_runner(["pw-link", bluez_in_ports[0], "phone_agent_rx:playback_MONO"])
        for port in bluez_out_ports:
            await self._cmd_runner(["pw-link", "phone_agent_tx:monitor_MONO", port])

        # Second prune pass after linking in case WirePlumber auto-linked late
        await self._prune_stray_links()
        self._link_guard_task = asyncio.create_task(self._link_guard_loop())

        self._source_device = "phone_agent_rx.monitor"
        self._sink_device = "phone_agent_tx"
        logger.info(
            "Bridged PipeWire HFP streams %s / %s via phone_agent_rx & phone_agent_tx",
            bluez_in_ports,
            bluez_out_ports,
        )

    async def start(self) -> None:
        deadline = time.monotonic() + self._discovery_timeout_s
        last_pw_out = ""
        last_pw_in = ""
        while True:
            sources_out = await self._list_pactl("sources")
            sinks_out = await self._list_pactl("sinks")
            found = discover_bluez_nodes(sources_out, sinks_out, self._phone_bt_mac)
            if found is not None:
                self._source_device, self._sink_device = found
                await self._start_recording()
                return

            if self._pactl_runner is None:
                last_pw_out = await self._cmd_runner(["pw-link", "-o"])
                last_pw_in = await self._cmd_runner(["pw-link", "-i"])
                pw_found = discover_bluez_pw_ports(
                    last_pw_out, last_pw_in, self._phone_bt_mac
                )
                if pw_found is not None:
                    await self._setup_stream_bridge(pw_found[0], pw_found[1])
                    await self._start_recording()
                    return

            if time.monotonic() >= deadline:
                logger.debug("Last pw-link -o:\n%s\nLast pw-link -i:\n%s", last_pw_out, last_pw_in)
                raise RuntimeError(
                    "Bluetooth HFP audio nodes (bluez_input / bluez_output) were not found in PipeWire. "
                    "Ensure the Android phone is paired/connected over Bluetooth HFP (headset-head-unit) "
                    "and not routed to desktop speakers."
                )
            await asyncio.sleep(self._discovery_interval_s)

    async def close(self) -> None:
        guard = self._link_guard_task
        self._link_guard_task = None
        if guard is not None:
            guard.cancel()
            try:
                await guard
            except asyncio.CancelledError:
                pass
        try:
            await super().close()
        finally:
            self._bluez_in_ports = []
            self._bluez_out_ports = []
            modules = list(self._null_sink_modules)
            self._null_sink_modules = []
            for mod_id in modules:
                try:
                    await self._cmd_runner(["pactl", "unload-module", mod_id])
                except Exception:
                    pass


_BT_DEVICE_KEYWORDS = ("hands-free", "handsfree", "hfp", "bluetooth", "ag audio")


def match_sounddevice_pair(
    devices: Sequence[dict[str, Any]],
    input_hint: str = "",
    output_hint: str = "",
    bluetooth_only: bool = False,
) -> tuple[int, int] | None:
    """Select (input_index, output_index) from sounddevice.query_devices() records."""
    in_hint = input_hint.strip().lower()
    out_hint = output_hint.strip().lower()

    def _matches(dev: dict[str, Any], hint: str, need_input: bool) -> bool:
        channels = int(dev.get("max_input_channels" if need_input else "max_output_channels", 0))
        if channels <= 0:
            return False
        name = str(dev.get("name", "")).lower()
        if hint:
            return hint in name
        if bluetooth_only:
            return any(kw in name for kw in _BT_DEVICE_KEYWORDS)
        return True

    in_idx: int | None = None
    out_idx: int | None = None
    for idx, dev in enumerate(devices):
        if in_idx is None and _matches(dev, in_hint, need_input=True):
            in_idx = idx
        if out_idx is None and _matches(dev, out_hint, need_input=False):
            out_idx = idx
    if in_idx is None or out_idx is None:
        return None
    return in_idx, out_idx


class SoundDeviceTransport:
    """Cross-platform PortAudio transport (Windows 10/11 Bluetooth HFP & local mic/speaker)."""

    def __init__(
        self,
        input_device: str = "",
        output_device: str = "",
        sample_rate: int = 16000,
        bluetooth_only: bool = False,
    ) -> None:
        self._input_hint = input_device
        self._output_hint = output_device
        self._sample_rate = sample_rate
        self._bluetooth_only = bluetooth_only
        self._sd: Any = None
        self._in_dev: int | None = None
        self._out_dev: int | None = None
        self._in_stream: Any = None
        self._frame_queue: asyncio.Queue[bytes] = asyncio.Queue(maxsize=200)
        self._loop: asyncio.AbstractEventLoop | None = None
        self._stop_play_flag = False
        self._ffmpeg_proc: asyncio.subprocess.Process | None = None

    async def start(self) -> None:
        try:
            import sounddevice as sd  # type: ignore[import-not-found]
        except ImportError as exc:
            raise RuntimeError(
                "The `sounddevice` package is required for Windows/PortAudio audio. "
                "Install it with `uv sync --extra audio` (installed automatically on Windows)."
            ) from exc

        self._sd = sd
        devices = list(sd.query_devices())
        if self._input_hint or self._output_hint or self._bluetooth_only:
            pair = match_sounddevice_pair(
                devices,
                input_hint=self._input_hint,
                output_hint=self._output_hint,
                bluetooth_only=self._bluetooth_only,
            )
            if pair is None:
                raise RuntimeError(
                    "Matching Bluetooth Hands-Free / configured audio devices were not found. "
                    "Set AUDIO_INPUT_DEVICE and AUDIO_OUTPUT_DEVICE in .env (run `phone-agent doctor` to list device names)."
                )
            self._in_dev, self._out_dev = pair
        else:
            default_in, default_out = sd.default.device
            self._in_dev = int(default_in) if default_in is not None and default_in >= 0 else None
            self._out_dev = int(default_out) if default_out is not None and default_out >= 0 else None

        self._loop = asyncio.get_running_loop()
        blocksize = self._sample_rate * 30 // 1000  # 30ms frames

        def _callback(indata: Any, frames: int, time_info: Any, status: Any) -> None:
            raw = bytes(indata)
            if self._loop is not None:
                def _push() -> None:
                    if self._frame_queue.full():
                        try:
                            self._frame_queue.get_nowait()
                        except asyncio.QueueEmpty:
                            pass
                    try:
                        self._frame_queue.put_nowait(raw)
                    except asyncio.QueueFull:
                        pass

                self._loop.call_soon_threadsafe(_push)

        self._in_stream = sd.RawInputStream(
            samplerate=self._sample_rate,
            channels=1,
            dtype="int16",
            blocksize=blocksize,
            device=self._in_dev,
            callback=_callback,
        )
        self._in_stream.start()

    async def read_frame(self, num_bytes: int) -> bytes | None:
        if self._in_stream is None:
            return None
        buf = bytearray()
        while len(buf) < num_bytes:
            chunk = await self._frame_queue.get()
            if not chunk:
                return bytes(buf) if buf else None
            buf.extend(chunk)
        return bytes(buf[:num_bytes])

    async def play_audio(self, audio_bytes: bytes) -> None:
        if not audio_bytes or self._sd is None:
            return
        await self.stop_playback()
        self._stop_play_flag = False

        proc = await asyncio.create_subprocess_exec(
            "ffmpeg",
            "-hide_banner",
            "-loglevel",
            "error",
            "-i",
            "pipe:0",
            "-f",
            "s16le",
            "-acodec",
            "pcm_s16le",
            "-ac",
            "1",
            "-ar",
            str(self._sample_rate),
            "pipe:1",
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        self._ffmpeg_proc = proc
        try:
            pcm_out, _ = await proc.communicate(audio_bytes)
        finally:
            self._ffmpeg_proc = None

        if not pcm_out or proc.returncode not in (0, None) or self._stop_play_flag:
            return

        sd = self._sd
        out_dev = self._out_dev
        sr = self._sample_rate

        def _play_sync() -> None:
            chunk_size = sr * 2 * 50 // 1000  # 50ms chunks for fast stop_playback
            with sd.RawOutputStream(
                samplerate=sr,
                channels=1,
                dtype="int16",
                device=out_dev,
            ) as stream:
                for offset in range(0, len(pcm_out), chunk_size):
                    if self._stop_play_flag:
                        break
                    stream.write(pcm_out[offset : offset + chunk_size])

        await asyncio.to_thread(_play_sync)

    async def stop_playback(self) -> None:
        self._stop_play_flag = True
        proc = self._ffmpeg_proc
        self._ffmpeg_proc = None
        if proc is not None and proc.returncode is None:
            try:
                proc.kill()
            except ProcessLookupError:
                pass
            try:
                await asyncio.wait_for(proc.wait(), timeout=1.0)
            except asyncio.TimeoutError:
                pass

    async def drain_input(self, duration_s: float = 0.15) -> None:
        await asyncio.sleep(duration_s)
        while not self._frame_queue.empty():
            try:
                self._frame_queue.get_nowait()
            except asyncio.QueueEmpty:
                break

    async def close(self) -> None:
        await self.stop_playback()
        stream = self._in_stream
        self._in_stream = None
        if stream is not None:
            try:
                stream.stop()
                stream.close()
            except Exception:
                pass


def _use_sounddevice(settings: Settings) -> bool:
    if settings.audio_backend == "sounddevice":
        return True
    if settings.audio_backend == "pipewire":
        return False
    return sys.platform != "linux"


def create_local_transport(
    settings: Settings,
    source: str | None = None,
    sink: str | None = None,
) -> AudioTransport:
    if _use_sounddevice(settings):
        return SoundDeviceTransport(
            input_device=source or settings.audio_input_device,
            output_device=sink or settings.audio_output_device,
            bluetooth_only=False,
        )
    return LocalAudioTransport(
        source_device=source or settings.audio_input_device or None,
        sink_device=sink or settings.audio_output_device or None,
    )


def create_bluetooth_transport(settings: Settings) -> AudioTransport:
    if _use_sounddevice(settings):
        return SoundDeviceTransport(
            input_device=settings.audio_input_device,
            output_device=settings.audio_output_device,
            bluetooth_only=not (settings.audio_input_device or settings.audio_output_device),
        )
    return PipeWireBluetoothTransport(phone_bt_mac=settings.phone_bt_mac)
