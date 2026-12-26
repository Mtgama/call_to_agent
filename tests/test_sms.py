import asyncio
import json

import pytest

from phone_agent.agent.agy_worker import TaskSnapshot, WorkerState
from phone_agent.ai.concierge import ConciergeReply
from phone_agent.phone_gateway.sms_gateway import AdbSmsBridgeGateway, IncomingSms
from phone_agent.sms.handler import SmsAutoResponder


async def test_sms_gateway_enforces_whitelist_on_send_and_parses_poll() -> None:
    http_requests: list[tuple[str, str, dict | None]] = []

    async def fake_http(method: str, path: str, body: dict | None = None) -> dict:
        http_requests.append((method, path, body))
        if path.startswith("/health"):
            return {"ok": True}
        if path.startswith("/poll"):
            return {
                "ok": True,
                "messages": [
                    {
                        "id": "rx-1",
                        "sender": "+989120000001",
                        "body": "سلام وضعیت چطوره",
                        "timestamp": 2000,
                    },
                    {
                        "id": "rx-2",
                        "sender": "+989990001111",
                        "body": "spam message",
                        "timestamp": 2500,
                    },
                ],
            }
        if path.startswith("/send"):
            return {"ok": True, "parts": 2}
        return {"ok": False}

    async def fake_adb(args: list[str]) -> str:
        if args[:2] == ["forward", "tcp:0"]:
            return "19876\n"
        return ""

    gw = AdbSmsBridgeGateway(
        allowed_numbers=["09120000001", "09120000002"],
        adb_runner=fake_adb,
        http_requester=fake_http,
        initial_since_ms=1000,
    )
    await gw.ensure_ready()
    assert gw.local_port == 19876

    # Poll returns only messages from allowed numbers, deduped across polls
    msgs = await gw.poll_incoming()
    assert len(msgs) == 1
    assert msgs[0] == IncomingSms(
        sms_id="rx-1",
        sender="+989120000001",
        body="سلام وضعیت چطوره",
        timestamp_ms=2000,
    )
    # Second poll with same ID does not re-emit
    assert await gw.poll_incoming() == []

    # Sending to whitelisted number succeeds
    parts = await gw.send_sms("09120000002", "سلام انجام شد")
    assert parts == 2
    assert any(req[1] == "/send" and req[2] == {"to": "09120000002", "body": "سلام انجام شد"} for req in http_requests)

    # Sending to unlisted number is rejected fail-closed
    with pytest.raises(PermissionError, match="not in allowed"):
        await gw.send_sms("09120000000", "unauthorized")


async def test_sms_auto_responder_replies_and_sends_background_completion() -> None:
    sent_sms: list[tuple[str, str]] = []
    incoming_batches = [
        [
            IncomingSms(
                sms_id="m1",
                sender="09120000001",
                body="تست‌ها رو اجرا کن",
                timestamp_ms=5000,
            )
        ],
        [],
        [],
    ]

    class FakeGateway:
        async def ensure_ready(self) -> None:
            pass

        async def poll_incoming(self) -> list[IncomingSms]:
            return incoming_batches.pop(0) if incoming_batches else []

        async def send_sms(self, to: str, body: str) -> int:
            sent_sms.append((to, body))
            return 1

    class FakeBackend:
        def __init__(self) -> None:
            self.completion: TaskSnapshot | None = TaskSnapshot(
                state=WorkerState.DONE,
                instruction="run tests",
                response_text="48 passed",
            )

        async def start_task(self, instruction: str, new_conversation: bool = False) -> None:
            pass

        def get_status(self) -> TaskSnapshot:
            return TaskSnapshot(state=WorkerState.DONE)

        async def cancel(self) -> None:
            pass

        def consume_completion(self) -> TaskSnapshot | None:
            item = self.completion
            self.completion = None
            return item

    class FakeConcierge:
        async def handle_user_utterance(self, text: str) -> ConciergeReply:
            return ConciergeReply(spoken_text="باشه، سپردم به آنتی‌گرویتی.")

        async def announce_task_completion(self, snapshot: TaskSnapshot) -> ConciergeReply:
            return ConciergeReply(spoken_text="همه ۴۸ تست پاس شدند.")

    responder = SmsAutoResponder(
        gateway=FakeGateway(),  # type: ignore[arg-type]
        concierge=FakeConcierge(),  # type: ignore[arg-type]
        backend=FakeBackend(),
        poll_interval=0.01,
    )
    stop_event = asyncio.Event()

    async def stop_soon() -> None:
        await asyncio.sleep(0.08)
        stop_event.set()

    stopper = asyncio.create_task(stop_soon())
    await responder.run(stop_event)
    await stopper

    assert sent_sms == [
        ("09120000001", "باشه، سپردم به آنتی‌گرویتی."),
        ("09120000001", "همه ۴۸ تست پاس شدند."),
    ]
