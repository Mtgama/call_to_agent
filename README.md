# Phone Agent — Control Antigravity & Your Desktop via GSM Phone Calls & SMS

Turn any **unrooted Android phone (Android 7+)** connected to your **Linux** or **Windows** computer into a private, secure **GSM voice & SMS gateway** that lets you control **Google Antigravity (`agy`)** and your desktop remotely over regular cellular phone calls and text messages — with natural Persian (and multilingual) voice powered by any OpenAI-compatible API such as **AvalAI**.

---

## Architecture

```text
Incoming / Outgoing GSM Call & SMS (Your Unrooted Android Phone)
  ├── USB (ADB) ───────────► Call Control (Caller ID Whitelist, Auto-Answer, Outbound Dial, Hangup)
  ├── USB (ADB Forward) ───► Local Android SMS Bridge (127.0.0.1 loopback-only, Persian Multipart SMS)
  └── Bluetooth HFP ───────► Isolated Audio Transport
                               • Linux: PipeWire + WirePlumber virtual null-sink bridge (zero speaker bleed / echo)
                               • Windows: PortAudio (`sounddevice`) Bluetooth Hands-Free AG Audio
                                    │
                                    ▼
                        Half-Duplex CallSession (VAD + Goertzel DTMF / Spoken PIN Gate)
                          ├── STT: AvalAI / OpenAI-compatible `/v1/audio/transcriptions`
                          ├── TTS: Pre-warmed cached `/v1/audio/speech` (`eleven_v4_turbo` default)
                          └── VoiceConcierge (`gpt-4.1-mini` default)
                                ├── Instant OS/Desktop commands (volume, browser, apps, files)
                                ├── `send_sms` tool (whitelisted numbers only)
                                └── Antigravity Worker (`agy --output-format stream-json`)
                                      • Persistent conversation across calls
                                      • Immediate process-tree cancel on hangup
```

---

## Features

- **No Root Required:** Works with any stock Android 7 / 8 / 13+ phone connected over USB + Bluetooth.
- **Cross-Platform (Linux & Windows 10/11):**
  - **Linux (Mint / Ubuntu / PipeWire):** Isolates Bluetooth HFP call audio with dedicated PipeWire virtual sinks (`phone_agent_rx` / `phone_agent_tx`) and an active anti-echo link guard so calls never bleed into your desktop speakers or echo back to the caller.
  - **Windows 10/11:** Uses `sounddevice` (PortAudio) for Bluetooth Hands-Free / local audio, PowerShell for quick desktop actions, and `taskkill /F /T` for clean process-tree teardown.
- **Two-Way GSM Voice & SMS:**
  - Auto-answers calls strictly from `ALLOWED_CALLERS`.
  - Outbound calls via `phone-agent call` (uses private `DEFAULT_CALL_NUMBER` without printing digits).
  - Automatic SMS replies + voice-triggered `send_sms` over a tiny, zero-dependency, USB-only Android SMS Bridge APK (`android/sms_bridge`).
- **Low-Latency Voice UX:**
  - Pre-warms static Persian voice prompts on startup (0ms TTS delay for greetings and dispatch acks).
  - Executes quick desktop actions (volume, browser, apps, folder checks) in ~50ms while delegating deep coding tasks to Antigravity in the background.
- **Defense-in-Depth Security:**
  - Fail-closed Caller ID whitelist (`phone-agent run` refuses to start if `ALLOWED_CALLERS` is empty).
  - Optional numeric `CALL_PIN` verified by keypad DTMF tones (Goertzel) or speech, with 3-attempt lockout.
  - Immediate cancellation of in-flight `agy` tasks if the phone call disconnects.
  - Opt-out switch (`ALLOW_SYSTEM_COMMANDS=false`) if you want Antigravity-only mode.

---

## Prerequisites

### Common (Linux & Windows)
1. **Python 3.10+** and **[`uv`](https://docs.astral.sh/uv/)**
2. **`ffmpeg`** on your `PATH`
3. **Android Platform Tools (`adb`)** on your `PATH`
4. **Google Antigravity CLI (`agy`)** installed and signed in
5. An OpenAI-compatible API key (e.g. **[AvalAI](https://avalai.ir)**) supporting Chat, STT, and TTS
6. An Android phone (Android 7+) with **Developer Options → USB Debugging** enabled and paired via Bluetooth to your PC

### Linux Additional Setup (Ubuntu 24.04 / Linux Mint 22 with PipeWire)
```bash
sudo apt update
sudo apt install -y ffmpeg android-tools-adb pipewire-audio wireplumber pulseaudio-utils bluez xdotool
```
To prevent WirePlumber from auto-routing incoming phone HFP audio to your laptop speakers (which causes caller echo), add `~/.config/wireplumber/bluetooth.lua.d/51-phone-agent-hfp.lua`:
```lua
table.insert(bluez_monitor.rules, {
  matches = {
    { { "api.bluez5.profile", "equals", "headset-audio-gateway" } },
  },
  apply_properties = {
    ["node.autoconnect"] = false,
  },
})
```
Then reload WirePlumber:
```bash
systemctl --user restart wireplumber
```

### Windows 10/11 Additional Setup
1. Install `uv`, `ffmpeg`, and `adb` (e.g. with `winget`):
   ```powershell
   winget install astral-sh.uv Gyan.FFmpeg Google.PlatformTools
   ```
2. Pair your Android phone via **Windows Bluetooth Settings** and ensure it appears as a **Hands-Free AG Audio** device (Windows **Phone Link** or **Bluetooth Audio Receiver** helps keep HFP active).
3. `uv sync` automatically installs `sounddevice` (with bundled PortAudio DLLs) on Windows.
4. Run `uv run phone-agent doctor` to see your detected audio device names; if needed, set `AUDIO_INPUT_DEVICE` and `AUDIO_OUTPUT_DEVICE` in `.env`.

---

## Quick Start

### 1. Clone and Install
```bash
git clone https://github.com/Mtgama/call_to_agent.git
cd call_to_agent
uv sync --extra dev
```

### 2. Configure `.env`
Copy the template and edit your private values (`.env` is git-ignored):
```bash
cp .env.example .env
```
Minimum required keys in `.env`:
```dotenv
BASE_URL=https://api.avalai.ir/v1
AVAL_AI_API_KEY=your_api_key_here
ALLOWED_CALLERS=+989120000001
CALL_PIN=1234
AGY_WORKSPACE=.
```

### 3. Verify Your Environment
```bash
uv run phone-agent doctor
```
This checks your config (masking secrets), audio stack, Bluetooth, ADB, live Chat/TTS/STT round-trip, and `agy`.

### 4. Test Without a Phone First (Local Mic & Speakers)
```bash
uv run phone-agent test-local --skip-pin
```

### 5. Optional: Build & Install the USB Android SMS Bridge
Requires JDK (`javac`/`keytool`) and Android SDK (`ANDROID_HOME`).
- **Linux / macOS:**
  ```bash
  ./scripts/build_sms_bridge.sh
  adb install -r -g android/sms_bridge/build/sms-bridge.apk
  ```
- **Windows (PowerShell):**
  ```powershell
  .\scripts\build_sms_bridge.ps1
  adb install -r -g android\sms_bridge\build\sms-bridge.apk
  ```

### 6. Run the Gateway!
- **Start continuous incoming call + SMS daemon:**
  ```bash
  uv run phone-agent run
  ```
- **Test 2-way Bluetooth HFP audio on a live call:**
  ```bash
  uv run phone-agent test-bt
  ```
- **Place an outbound call (uses `DEFAULT_CALL_NUMBER` if omitted):**
  ```bash
  uv run phone-agent call --skip-pin
  ```
- **Send an SMS to a whitelisted number:**
  ```bash
  uv run phone-agent sms-send -m "Hello from Phone Agent!"
  ```

---

## Security

Because Phone Agent can invoke Antigravity and local OS commands remotely, read [SECURITY.md](SECURITY.md) before exposing it on an active SIM card. Key rules:
- **Never commit `.env`** or share real phone numbers/API keys in logs.
- Always set a strict `ALLOWED_CALLERS` list and a numeric `CALL_PIN`.
- Set `ALLOW_SYSTEM_COMMANDS=false` if you want to restrict execution exclusively to `AGY_WORKSPACE` via Antigravity.
- Keep `AGY_WORKSPACE` under `git` version control so any remote edit can be reviewed or reverted easily.

---

## Development & Tests

```bash
uv run pytest -v
```

---

## License

MIT — see [LICENSE](LICENSE).
