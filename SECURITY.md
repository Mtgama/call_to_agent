# Security Policy

## Threat Model & Built-in Safeguards

Phone Agent bridges a cellular phone line (voice & SMS) to a local AI coding agent (`agy`) and optional local desktop commands. Because compromised remote access could execute commands on your machine, the following controls are enforced by default:

1. **Fail-Closed Caller & SMS Whitelisting:**
   - `phone-agent run` refuses to start if `ALLOWED_CALLERS` is empty.
   - Calls and SMS messages from numbers outside `ALLOWED_CALLERS` are ignored and never answered.
   - Outbound `send_sms` rejects any recipient not in the configured authorized list.
2. **Optional Call PIN Gate (`CALL_PIN`):**
   - Verifies a numeric PIN via DTMF keypad tones or speech before unlocking the session, locking out and hanging up after 3 failed attempts.
3. **USB Loopback-Only SMS Bridge:**
   - The companion Android app (`com.phoneagent.smsbridge`) binds strictly to `127.0.0.1:18765` on the phone and is reachable only over USB via `adb forward` — never over Wi-Fi or cellular networks.
4. **Immediate Disconnect Teardown:**
   - When a phone call disconnects (`OFFHOOK -> IDLE`), TTS playback stops immediately and the entire active `agy` process tree is terminated (`killpg` on POSIX, `taskkill /F /T` on Windows).
5. **Opt-Out Direct System Commands:**
   - Set `ALLOW_SYSTEM_COMMANDS=false` in `.env` to disable direct shell/PowerShell commands in the Voice Concierge and restrict remote actions to Antigravity inside `AGY_WORKSPACE`.
6. **Secret Hygiene:**
   - `.env`, `*.apk`, `*.keystore`, and audio recordings are excluded in `.gitignore`.
   - CLI diagnostics (`phone-agent doctor`) mask `AVAL_AI_API_KEY` and never echo target phone numbers.

## Operator Best Practices

- Use a dedicated SIM or keep `CALL_PIN` enabled (do not rely on Caller ID alone if Caller ID spoofing is a concern for your threat model).
- Keep `AGY_WORKSPACE` initialized as a `git` repository so remote changes are always auditable and reversible.
- Review `AGY_DANGEROUSLY_SKIP_PERMISSIONS` before deploying on machines containing sensitive credentials.

## Reporting a Vulnerability

Please report security issues privately via GitHub Security Advisories instead of opening a public issue.
