import pytest

from phone_agent.phone_gateway.adb_call import (
    AdbCallController,
    CallSnapshot,
    CallState,
    parse_telecom_call_active,
    parse_telephony_registry,
)


def test_parse_android8_telephony_registry_idle_ringing_offhook() -> None:
    dual_sim_ringing = """
last known state:
  Phone Id=0
    mCallState=0
    mCallIncomingNumber=
  Phone Id=1
    mCallState=1
    mCallIncomingNumber=+989123456789
"""
    snap = parse_telephony_registry(dual_sim_ringing)
    assert snap == CallSnapshot(state=CallState.RINGING, incoming_number="+989123456789")

    offhook_dump = """
  Phone Id=0
    mCallState=2
    mCallIncomingNumber=+989123456789
"""
    assert parse_telephony_registry(offhook_dump) == CallSnapshot(
        state=CallState.OFFHOOK, incoming_number="+989123456789"
    )

    idle_dump = """
  Phone Id=0
    mCallState=0
    mCallIncomingNumber=
"""
    assert parse_telephony_registry(idle_dump) == CallSnapshot(
        state=CallState.IDLE, incoming_number=""
    )


async def test_wait_for_allowed_call_ignores_unlisted_and_answers_whitelisted() -> None:
    snapshots = [
        CallSnapshot(CallState.IDLE, ""),
        CallSnapshot(CallState.RINGING, "09120000000"),
        CallSnapshot(CallState.RINGING, "09120000000"),
        CallSnapshot(CallState.IDLE, ""),
        CallSnapshot(CallState.RINGING, "09123456789"),
    ]
    answered = 0

    controller = AdbCallController(
        allowed_callers=["+989123456789"],
        poll_interval=0.01,
    )

    async def fake_snapshot() -> CallSnapshot:
        return snapshots.pop(0) if snapshots else CallSnapshot(CallState.OFFHOOK, "09123456789")

    async def fake_answer() -> None:
        nonlocal answered
        answered += 1

    controller.get_call_snapshot = fake_snapshot  # type: ignore[method-assign]
    controller.answer_call = fake_answer  # type: ignore[method-assign]

    accepted = await controller.wait_for_allowed_call()
    assert accepted.incoming_number == "09123456789"
    assert answered == 1


async def test_answer_and_hangup_issue_expected_adb_keyevents() -> None:
    issued: list[list[str]] = []

    async def fake_adb(args: list[str]) -> str:
        issued.append(args)
        if args[-1] == "telephony.registry":
            return "  mCallState=2\n  mCallIncomingNumber=+989123456789\n"
        return ""

    controller = AdbCallController(
        allowed_callers=["+989123456789"],
        adb_serial="EMU1234",
        poll_interval=0.01,
        adb_runner=fake_adb,
        answer_verify_delay=0.01,
    )
    await controller.answer_call()
    await controller.hangup_call()

    assert ["-s", "EMU1234", "shell", "input", "keyevent", "KEYCODE_HEADSETHOOK"] in issued
    assert ["-s", "EMU1234", "shell", "input", "keyevent", "KEYCODE_ENDCALL"] in issued


async def test_default_adb_runner_times_out_hung_process(monkeypatch: pytest.MonkeyPatch) -> None:
    import asyncio
    import sys
    from phone_agent.phone_gateway import adb_call

    real_exec = asyncio.create_subprocess_exec
    spawned: list[asyncio.subprocess.Process] = []

    async def fake_exec(*args, **kwargs):
        proc = await real_exec(
            sys.executable,
            "-c",
            "import time; time.sleep(30)",
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        spawned.append(proc)
        return proc

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_exec)
    monkeypatch.setattr(adb_call, "_ADB_TIMEOUT_S", 0.1)

    with pytest.raises(TimeoutError):
        await adb_call._default_adb_runner(["devices"])
    assert spawned and spawned[0].returncode is not None


async def test_dial_call_and_parse_telecom_active() -> None:
    dialing_dump = """
  mCalls:
    All calls:
      [Call id=TC@1, state=DIALING, handle=tel:09120000001]
    Active dialing, or connecting calls:
      [Call id=TC@1, state=DIALING]
"""
    active_dump = """
  mCalls:
    All calls:
      [TC@14, ACTIVE, com.android.phone/com.lge.services.telephony.TelephonyConnectionServiceEx, tel:***********, A, childs(0), has_parent(false)]
    Active dialing, or connecting calls:
      [TC@14, ACTIVE, com.android.phone/com.lge.services.telephony.TelephonyConnectionServiceEx]
"""
    dialing_lg_dump = """
  mCalls:
    All calls:
      [TC@14, DIALING, com.android.phone/com.lge.services.telephony.TelephonyConnectionServiceEx]
    Active dialing, or connecting calls:
      [TC@14, DIALING, com.android.phone/com.lge.services.telephony.TelephonyConnectionServiceEx]
"""
    assert parse_telecom_call_active(dialing_dump) is False
    assert parse_telecom_call_active(dialing_lg_dump) is False
    assert parse_telecom_call_active(active_dump) is True

    issued: list[list[str]] = []

    async def fake_adb(args: list[str]) -> str:
        issued.append(args)
        if args[-1] == "telecom":
            return active_dump
        return ""

    controller = AdbCallController(
        allowed_callers=["+989120000001"],
        poll_interval=0.01,
        adb_runner=fake_adb,
    )
    await controller.dial_call("09120000001")
    assert [
        "shell",
        "am",
        "start",
        "-a",
        "android.intent.action.CALL",
        "-d",
        "tel:09120000001",
    ] in issued
    assert await controller.wait_for_call_active(timeout_s=0.5) is True
