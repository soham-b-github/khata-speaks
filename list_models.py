import os

from dotenv import load_dotenv
from google import genai

load_dotenv()
client = genai.Client(api_key=os.getenv("GEMINI_API_KEY"))

print("Models that support live (bidirectional) streaming:\n")
found = False
for m in client.models.list():
    actions = getattr(m, "supported_actions", None) or []
    name = m.name or ""
    if any("bidi" in a.lower() for a in actions) or "live" in name.lower() or "audio" in name.lower():
        print(name, "|", actions)
        found = True

if not found:
    print("No live models found. Printing all model names instead:\n")
    for m in client.models.list():
        print(m.name)