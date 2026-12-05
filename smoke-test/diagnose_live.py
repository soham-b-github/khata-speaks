import asyncio
import os

from dotenv import load_dotenv
from google import genai
from google.genai import types

load_dotenv()
KEY = os.getenv("GEMINI_API_KEY")
print("google-genai version:", genai.__version__)

MODELS = [
    "gemini-3.8-live",
    "models/gemini-3.8-live",
    "gemini-3.8-live-extended-thinking",
    "gemini-3.1-flash-live-preview",
    "gemini-2.5-flash-native-audio-preview-12-2025",
]
VERSIONS = [None, "v1alpha", "v1beta"]


async def try_one(model, version):
    kwargs = {}
    if version:
        kwargs["http_options"] = types.HttpOptions(api_version=version)
    client = genai.Client(api_key=KEY, **kwargs)
    try:
        async with asyncio.timeout(15):
            async with client.aio.live.connect(
                model=model, config={"response_modalities": ["AUDIO"]}
            ):
                return "CONNECTED"
    except Exception as e:
        return f"{type(e).__name__}: {str(e)[:80]}"


async def main():
    for model in MODELS:
        for version in VERSIONS:
            result = await try_one(model, version)
            print(f"{model:50} api={str(version):8} -> {result}")


asyncio.run(main())