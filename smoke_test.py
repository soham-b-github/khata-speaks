import asyncio
import os
import time
import wave

from dotenv import load_dotenv
from google import genai
from google.genai import types

load_dotenv()

API_KEY = os.getenv("GEMINI_API_KEY")
MODEL = os.getenv("GEMINI_LIVE_MODEL", "gemini-3.8-live")
API_VERSION = os.getenv("GEMINI_API_VERSION", "v1beta")

if not API_KEY or API_KEY == "your_key_here":
    raise SystemExit("GEMINI_API_KEY is missing. Add it to your .env file.")

client = genai.Client(
    api_key=API_KEY,
    http_options=types.HttpOptions(api_version=API_VERSION),
)


async def main():
    # Do not set thinking_level for gemini-3.8-live (not supported)
    config = {
        "response_modalities": ["AUDIO"],
        "output_audio_transcription": {},
    }
    frames = []
    transcript = []

    print(f"Connecting to {MODEL} (api {API_VERSION}) ...")
    async with client.aio.live.connect(model=MODEL, config=config) as session:
        t0 = time.perf_counter()
        await session.send_client_content(
            turns={
                "role": "user",
                "parts": [
                    {
                        "text": (
                            "Say in Bengali: Rahim bhai ke 25 bosta chal dewa hoyeche. "
                            "Then say the same thing in Hindi."
                        )
                    }
                ],
            },
            turn_complete=True,
        )
        first_audio = None
        async for r in session.receive():
            if r.data:
                if first_audio is None:
                    first_audio = time.perf_counter() - t0
                frames.append(r.data)
            sc = r.server_content
            if sc and sc.output_transcription and sc.output_transcription.text:
                transcript.append(sc.output_transcription.text)
            if sc and sc.turn_complete:
                break

    with wave.open("reply.wav", "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(24000)
        w.writeframes(b"".join(frames))

    print("Transcript:", "".join(transcript))
    if first_audio is not None:
        print(f"Time to first audio: {first_audio:.2f} s")
    print("Saved reply.wav, audio bytes:", sum(len(f) for f in frames))


if __name__ == "__main__":
    asyncio.run(main())