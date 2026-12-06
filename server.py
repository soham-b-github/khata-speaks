"""Khata Speaks - web server: browser mic <-> Gemini Live <-> mock business backend."""
import asyncio
import json
import math
import os
import time
import uuid
from array import array
from pathlib import Path

from dotenv import load_dotenv
from fastapi import FastAPI, WebSocket
from fastapi.responses import FileResponse
from google import genai
from google.genai import types
from starlette.websockets import WebSocketDisconnect

from agent_config import DECLS, SYSTEM
from backend import KhataBackend

load_dotenv()
USE_VERTEX = os.getenv("USE_VERTEX") == "1"
USE_COUPON_KEY = os.getenv("USE_COUPON_KEY") == "1"
API_KEY = os.getenv("GEMINI_API_KEY_COUPON") if USE_COUPON_KEY else os.getenv("GEMINI_API_KEY")
MODEL = os.getenv("GEMINI_LIVE_MODEL", "gemini-3.8-live")
API_VERSION = os.getenv("GEMINI_API_VERSION", "v1beta")
MAX_SESSION_S = int(os.getenv("MAX_SESSION_SECONDS", "180"))
MAX_SESSIONS = int(os.getenv("MAX_SESSIONS", "3"))
PER_IP_PER_HOUR = int(os.getenv("PER_IP_PER_HOUR", "8"))
DAILY_SESSION_CAP = int(os.getenv("DAILY_SESSION_CAP", "150"))   # per instance
USD_INR = float(os.getenv("USD_INR", "90"))
VOICE_RMS = float(os.getenv("VOICE_RMS", "250"))          # mic level that counts as speech (latency timing)
SILENCE_MS = int(os.getenv("SILENCE_MS", "400"))           # end-of-speech silence before the model replies
COMPRESS_TRIGGER = int(os.getenv("CONTEXT_COMPRESSION_TRIGGER", "0"))  # 0 = off; e.g. 4000 to cap context cost


def rms16(b):
    s = array("h", b)
    return math.sqrt(sum(x * x for x in s) / len(s)) if s else 0.0
if USE_VERTEX:
    client = genai.Client(vertexai=True, project=os.environ["GOOGLE_CLOUD_PROJECT"],
                          location=os.getenv("GOOGLE_CLOUD_LOCATION", "us-central1"))
else:
    if not API_KEY:
        raise RuntimeError("API key missing: set GEMINI_API_KEY (or GEMINI_API_KEY_COUPON with USE_COUPON_KEY=1)")
    client = genai.Client(api_key=API_KEY, http_options=types.HttpOptions(api_version=API_VERSION))
print("AUTH_MODE", "vertex" if USE_VERTEX else ("coupon-key" if USE_COUPON_KEY else "dev-key"), flush=True)
recent_ip = {}
daily = {"day": time.strftime("%Y-%m-%d"), "n": 0}


def usage_cost_usd(u):
    """Estimated cost of one model call (gemini-3.8-live paid tier). Assumes the full context is billed each call."""
    if not isinstance(u, dict):
        return 0.0
    pd = {d.get("modality"): d.get("token_count", 0) for d in (u.get("prompt_tokens_details") or [])}
    rd = {d.get("modality"): d.get("token_count", 0) for d in (u.get("response_tokens_details") or [])}
    prompt, a_in = u.get("prompt_token_count") or 0, pd.get("AUDIO", 0)
    resp, a_out = u.get("response_token_count") or 0, rd.get("AUDIO", 0)
    thoughts = u.get("thoughts_token_count") or 0
    return (max(prompt - a_in, 0) * 0.75 + a_in * 3.0 + a_out * 12.0 + max(resp - a_out, 0) * 4.5 + thoughts * 4.5) / 1e6
slots = asyncio.Semaphore(MAX_SESSIONS)
BASE = Path(__file__).parent
app = FastAPI(title="Khata Speaks")


@app.get("/")
async def index():
    return FileResponse(BASE / "static" / "index.html")


@app.get("/health")
async def health():
    return {"ok": True, "model": MODEL}


def snapshot(b, pending):
    drafts = []
    for did in pending:
        d = b.drafts.get(did)
        if d and d["approval"] == "pending":
            c = b.customers[d["customer_id"]]
            drafts.append({"id": did, "customer": c["name"], "summary": b._summary(d["lines"]),
                           "amount": d["amount"], "reasons": d["reasons"], "limit": c["limit"], "due": c["due"]})
    live = [v for v in b.invoices if not v["void"]]
    return {
        "type": "state",
        "customers": [{"name": c["name"], "limit": c["limit"], "due": c["due"]} for c in b.customers.values()],
        "stock": [{"name": i["name"], "stock": i["stock"], "rate": i["rate"]} for i in b.items.values()],
        "invoices": [{"id": v["id"], "customer": b.customers[v["customer_id"]]["name"],
                      "summary": ", ".join(f"{l['qty']:g} {b.items[l['item']]['name']}" for l in v["lines"]),
                      "amount": v["amount"], "gst": round(v["cgst"] + v["sgst"], 2), "payment": v["payment"],
                      "void": v["void"], "ack": (v.get("erp") or {}).get("ack_no")} for v in b.invoices][-8:],
        "pending": drafts,
        "outbox": b.outbox[-6:],
        "notes": b.notes[-6:],
        "einvoice": b.einvoice_payload(live[-1]) if live else None,
    }


@app.websocket("/ws")
async def ws_endpoint(ws: WebSocket):
    await ws.accept()
    if slots.locked():
        await ws.send_text(json.dumps({"type": "error", "message": "Server is busy. Please try again in a minute."}))
        await ws.close()
        return
    ip = (ws.headers.get("x-forwarded-for", "") or "").split(",")[0].strip() or (ws.client.host if ws.client else "?")
    now = time.time()
    day = time.strftime("%Y-%m-%d")
    if daily["day"] != day:
        daily["day"], daily["n"] = day, 0
    hist = [t for t in recent_ip.get(ip, []) if now - t < 3600]
    if daily["n"] >= DAILY_SESSION_CAP or len(hist) >= PER_IP_PER_HOUR:
        await ws.send_text(json.dumps({"type": "error", "message": "Demo limit reached for now. Please try again later."}))
        await ws.close()
        return
    hist.append(now)
    recent_ip[ip] = hist
    daily["n"] += 1
    async with slots:
        await run_session(ws)


async def run_session(ws: WebSocket):
    sid = uuid.uuid4().hex[:8]
    b = KhataBackend()
    tools_map = b.tools()
    pending = []
    st = {"t_user": None, "waiting": False, "sent_trail": 0, "last_voice": None, "usd": 0.0}

    async def send(obj):
        try:
            await ws.send_text(json.dumps(obj, ensure_ascii=False, default=str))
        except Exception:
            pass

    async def push_trail():
        while st["sent_trail"] < len(b.trail):
            await send({"type": "tool", **b.trail[st["sent_trail"]]})
            st["sent_trail"] += 1
        await send(snapshot(b, pending))

    config = types.LiveConnectConfig(
        response_modalities=["AUDIO"],
        system_instruction=SYSTEM,
        tools=[types.Tool(function_declarations=DECLS)],
        input_audio_transcription=types.AudioTranscriptionConfig(),
        output_audio_transcription=types.AudioTranscriptionConfig(),
        realtime_input_config=types.RealtimeInputConfig(
            automatic_activity_detection=types.AutomaticActivityDetection(
                start_of_speech_sensitivity=types.StartSensitivity.START_SENSITIVITY_LOW,
                prefix_padding_ms=100, silence_duration_ms=SILENCE_MS)),
    )
    if COMPRESS_TRIGGER:
        try:
            config.context_window_compression = types.ContextWindowCompressionConfig(
                trigger_tokens=COMPRESS_TRIGGER, sliding_window=types.SlidingWindow())
        except Exception as e:
            print("COMPRESSION_UNAVAILABLE", repr(e), flush=True)

    try:
        async with client.aio.live.connect(model=MODEL, config=config) as session:
            await send({"type": "ready", "model": MODEL, "limit": MAX_SESSION_S})
            await send(snapshot(b, pending))

            async def say(text):
                try:
                    await session.send_realtime_input(text=text)
                except Exception:
                    await session.send_client_content(
                        turns=types.Content(role="user", parts=[types.Part(text=text)]), turn_complete=True)

            async def handle_tools(tool_call):
                responses = []
                for fc in tool_call.function_calls:
                    args = dict(fc.args or {})
                    fn = tools_map.get(fc.name)
                    try:
                        result = fn(**args) if fn else {"status": "error", "message": f"unknown tool {fc.name}"}
                    except TypeError as e:
                        result = {"status": "error", "message": f"bad arguments: {e}"}
                    if fc.name == "request_approval" and result.get("status") == "pending_owner":
                        pending.append(args["draft_id"])
                    responses.append(types.FunctionResponse(id=fc.id, name=fc.name, response={"result": result}))
                await push_trail()
                await session.send_tool_response(function_responses=responses)

            async def from_browser():
                while True:
                    msg = await ws.receive()
                    if msg["type"] == "websocket.disconnect":
                        raise WebSocketDisconnect()
                    if msg.get("bytes") is not None:
                        if rms16(msg["bytes"]) > VOICE_RMS:
                            st["last_voice"] = time.perf_counter()
                        await session.send_realtime_input(
                            audio=types.Blob(data=msg["bytes"], mime_type="audio/pcm;rate=16000"))
                    elif msg.get("text"):
                        data = json.loads(msg["text"])
                        kind = data.get("type")
                        if kind == "text":
                            txt = str(data.get("text", ""))[:400]
                            st["t_user"], st["waiting"] = time.perf_counter(), True
                            st["last_voice"] = st["t_user"]
                            await send({"type": "user", "text": txt, "typed": True})
                            await say(txt)
                        elif kind == "owner":
                            did, approve = data.get("draft_id"), bool(data.get("approve"))
                            if did in pending:
                                pending.remove(did)
                                b.owner_decision(did, approve)
                                await push_trail()
                                word = "APPROVED" if approve else "REJECTED"
                                note = (f"[OWNER DECISION] Draft {did} was {word} by the owner. "
                                        + ("Tell the trader and call confirm_order now with user_words='owner_approved'."
                                           if approve else "Tell the trader."))
                                await say(note)
                        elif kind == "export":
                            await send({"type": "export", "files": b.export_csv()})
                        elif kind == "audio_end":
                            await session.send_realtime_input(audio_stream_end=True)
                        elif kind == "reset":
                            b.reset()
                            pending.clear()
                            st["sent_trail"] = 0
                            await send({"type": "reset"})
                            await send(snapshot(b, pending))

            async def from_gemini():
                while True:
                    async for r in session.receive():
                        if r.usage_metadata:
                            try:
                                u = r.usage_metadata.model_dump(mode="json")
                            except Exception:
                                u = str(r.usage_metadata)
                            print("USAGE", json.dumps({"sid": sid, "ts": time.time(), "usage": u}, default=str), flush=True)
                            st["usd"] += usage_cost_usd(u)
                            await send({"type": "cost", "inr": round(st["usd"] * USD_INR, 2)})
                        if r.tool_call:
                            await handle_tools(r.tool_call)
                        if r.data:
                            if st["waiting"]:
                                base = st["last_voice"] or st["t_user"]
                                lat = time.perf_counter() - base if base else None
                                if lat is not None and 0.05 < lat < 8:   # end of your speech -> first agent audio
                                    await send({"type": "latency", "seconds": round(lat, 2)})
                                st["waiting"] = False
                            await ws.send_bytes(r.data)
                        sc = r.server_content
                        if not sc:
                            continue
                        if sc.interrupted:
                            await send({"type": "interrupted"})
                        if sc.input_transcription and sc.input_transcription.text:
                            st["t_user"], st["waiting"] = time.perf_counter(), True
                            await send({"type": "user", "text": sc.input_transcription.text})
                        if sc.output_transcription and sc.output_transcription.text:
                            await send({"type": "agent", "text": sc.output_transcription.text})
                        if sc.turn_complete:
                            await send({"type": "turn_complete"})

            try:
                async with asyncio.timeout(MAX_SESSION_S):
                    async with asyncio.TaskGroup() as tg:
                        tg.create_task(from_browser())
                        tg.create_task(from_gemini())
            except TimeoutError:
                await send({"type": "info", "message": "Session time limit reached. Press Start to begin again."})
    except Exception as e:  # session ends on disconnect or upstream error
        print("SESSION_END", sid, "est_cost_inr", round(st["usd"] * USD_INR, 2), repr(e)[:200], flush=True)
        await send({"type": "error", "message": "Connection ended. Press Start to try again."})
