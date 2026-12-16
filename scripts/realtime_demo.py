"""Talk to a Pydantic AI realtime agent with your microphone and speakers.

A dev harness for proving realtime voice before it is wired into the editor. Run it from the repo root:

    ELEVEN_LABS_API_KEY=... uv run --with sounddevice scripts/realtime_demo.py elevenlabs
    OPENAI_API_KEY=...      uv run --with sounddevice scripts/realtime_demo.py openai

Use headphones, or the model hears itself and interrupts. Press Ctrl+C to hang up.
"""

# ruff: noqa: T201, D103

from __future__ import annotations

import argparse
import array
import asyncio
import contextlib
import os
import time
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

import sounddevice as sd  # pyright: ignore[reportMissingImports]
from pydantic_ai import Agent
from pydantic_ai.messages import FunctionToolCallEvent, PartDeltaEvent, PartEndEvent, PartStartEvent

from griptape_nodes.agents.pydantic_ai.realtime import RealtimeProviderID, build_realtime_model

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

    from pydantic_ai.realtime import RealtimeSession

_BLOCK_SECONDS = 0.02
# The same secret names the engine reads for each provider.
_API_KEY_VARIABLES = {RealtimeProviderID.ELEVENLABS: "ELEVEN_LABS_API_KEY", RealtimeProviderID.OPENAI: "OPENAI_API_KEY"}


def build_agent() -> Agent:
    agent = Agent(instructions="You are a concise voice assistant for an artist using Griptape Nodes.")

    @agent.tool_plain
    def current_time() -> str:
        """Get the current UTC time."""
        return datetime.now(tz=UTC).strftime("%H:%M:%S UTC")

    return agent


async def microphone(rate: int, loop: asyncio.AbstractEventLoop) -> AsyncIterator[bytes]:
    queue: asyncio.Queue[bytes] = asyncio.Queue()

    last_report = 0.0
    peak = 0

    def on_audio(data: Any, _frames: int, _time: Any, _status: Any) -> None:
        nonlocal last_report, peak
        chunk = bytes(data)
        peak = max(peak, *(abs(sample) for sample in array.array("h", chunk)))
        now = time.monotonic()
        if now - last_report >= 1.0:
            print(f"[mic level {peak}/32767]")
            last_report = now
            peak = 0
        loop.call_soon_threadsafe(queue.put_nowait, chunk)

    with sd.RawInputStream(
        samplerate=rate, channels=1, dtype="int16", blocksize=int(rate * _BLOCK_SECONDS), callback=on_audio
    ):
        while True:
            yield await queue.get()


async def play(session: RealtimeSession) -> None:
    with sd.RawOutputStream(samplerate=session.audio_output_sample_rate, channels=1, dtype="int16") as speaker:
        async for chunk in session.stream_audio():
            await asyncio.to_thread(speaker.write, chunk)


async def print_transcripts(session: RealtimeSession) -> None:
    async for part in session.stream_transcripts():
        print(f"{part.speaker}: {part.transcript}")


async def print_events(session: RealtimeSession) -> None:
    async for event in session:
        if isinstance(event, FunctionToolCallEvent):
            print(f"[tool] {event.part.tool_name}({event.part.args})")
        elif not isinstance(event, (PartStartEvent, PartDeltaEvent, PartEndEvent)):
            print(f"[event] {type(event).__name__}")


async def main(provider: RealtimeProviderID, model_name: str | None) -> None:
    model = build_realtime_model(provider, os.environ[_API_KEY_VARIABLES[provider]], model_name)
    loop = asyncio.get_running_loop()
    async with build_agent().realtime(model).session() as session:
        print(f"Connected to {provider.value}. Speak now. Ctrl+C to hang up.")
        mic = microphone(session.audio_input_sample_rate, loop)
        tasks = [
            asyncio.create_task(session.send_audio(mic)),
            asyncio.create_task(play(session)),
            asyncio.create_task(print_transcripts(session)),
            asyncio.create_task(print_events(session)),
        ]
        try:
            await asyncio.gather(*tasks)
        finally:
            for task in tasks:
                task.cancel()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("provider", type=RealtimeProviderID, choices=list(RealtimeProviderID))
    parser.add_argument("--model", default=None)
    args = parser.parse_args()
    with contextlib.suppress(KeyboardInterrupt):
        asyncio.run(main(args.provider, args.model))
