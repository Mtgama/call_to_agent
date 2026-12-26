from __future__ import annotations

import asyncio
import logging

from phone_agent.agent.agy_worker import AgentBackend
from phone_agent.ai.concierge import VoiceConcierge
from phone_agent.phone_gateway.sms_gateway import SmsGateway

logger = logging.getLogger(__name__)


class SmsAutoResponder:
    """Polls incoming SMS from authorized numbers, processes via Concierge, and replies by SMS."""

    def __init__(
        self,
        gateway: SmsGateway,
        concierge: VoiceConcierge,
        backend: AgentBackend,
        poll_interval: float = 2.0,
    ) -> None:
        self._gateway = gateway
        self._concierge = concierge
        self._backend = backend
        self._poll_interval = poll_interval
        self._last_sender: str = ""

    async def run(self, stop_event: asyncio.Event) -> None:
        while not stop_event.is_set():
            try:
                # 1) Announce any finished background Antigravity task back to the last SMS sender
                if self._last_sender:
                    completed = self._backend.consume_completion()
                    if completed is not None:
                        summary = await self._concierge.announce_task_completion(completed)
                        if summary.spoken_text:
                            await self._gateway.send_sms(self._last_sender, summary.spoken_text)

                # 2) Poll newly received authorized SMS messages
                messages = await self._gateway.poll_incoming()
                for sms in messages:
                    self._last_sender = sms.sender
                    logger.info("Received authorized SMS (%d chars)", len(sms.body))
                    reply = await self._concierge.handle_user_utterance(sms.body)
                    if reply.spoken_text:
                        await self._gateway.send_sms(sms.sender, reply.spoken_text)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning("SMS auto-responder iteration failed: %s", exc)

            try:
                await asyncio.wait_for(stop_event.wait(), timeout=self._poll_interval)
            except asyncio.TimeoutError:
                continue
