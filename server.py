"""Khata Speaks - web server: browser mic <-> Gemini Live <-> mock business backend."""
import asyncio
import json
import os
import time
import uuid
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
API_KEY = os.getenv("GEMINI_API_KEY")
MODEL = os.getenv("GEMINI_LIVE_MODEL", "gemini-3.8-live")
API_VERSION = os.getenv("GEMINI_API_VERSION", "v1beta")
MAX_SESSION_S = int(os.getenv("MAX_SESSION_SECONDS", "600"))
MAX_SESSIONS = int(os.getenv("MAX_SESSIONS", "6"))
if not API_KEY:
    raise RuntimeError("GEMINI_API_KEY is not set")

client = genai.Client(api_key=API_KEY, http_options=types.HttpOptions(api_version=API_VERSION))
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
            drafts.append({"id": did, "customer": c["name"], "item": b.items[d["item"]]["name"],
                           "qty": d["qty"], "amount": d["amount"], "reasons": d["reasons"],
                           "limit": c["limit"], "due": c["due"]})
    return {
        "type": "state",
        "customers": [{"name": c["name"], "limit": c["limit"], "due": c["due"]} for c in b.customers.values()],
        "stock": [{"name": i["name"], "stock": i["stock"], "rate": i["rate"]} for i in b.items.values()],
        "invoices": [{"id": v["id"], "customer": b.customers[v["customer_id"]]["name"],
                      "item": b.items[v["item"]]["name"], "qty": v["qty"], "amount": v["amount"],
                      "payment": v["payment"], "void": v["void"]} for v in b.invoices][-8:],
        "pending": drafts,
    }


@app.websocket("/ws")
async def ws_endpoint(ws: WebSocket):
    await ws.accept()
    if slots.locked():
        await ws.send_text(json.dumps({"type": "error", "message": "Server is busy. Please try again in a minute."}))
        await ws.close()
        return
    async with slots:
        await run_session(ws)


async def run_session(ws: WebSocket):
    sid = uuid.uuid4().hex[:8]
    b = KhataBackend()
    tools_map = b.tools()
    pending = []
    st = {"t_user": None, "waiting": False, "sent_trail": 0}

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
                prefix_padding_ms=100, silence_duration_ms=600)),
    )

    try:
        async with client.aio.live.connect(model=MODEL, config=config) as session:
            await send({"type": "ready", "model": MODEL})
            await send(snapshot(b, pending))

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
                        await session.send_realtime_input(
                            audio=types.Blob(data=msg["bytes"], mime_type="audio/pcm;rate=16000"))
                    elif msg.get("text"):
                        data = json.loads(msg["text"])
                        kind = data.get("type")
                        if kind == "text":
                            txt = str(data.get("text", ""))[:400]
                            st["t_user"], st["waiting"] = time.perf_counter(), True
                            await send({"type": "user", "text": txt, "typed": True})
                            await session.send_realtime_input(text=txt)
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
                                await session.send_realtime_input(text=note)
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
                        if r.tool_call:
                            await handle_tools(r.tool_call)
                        if r.data:
                            if st["waiting"] and st["t_user"]:
                                await send({"type": "latency", "seconds": round(time.perf_counter() - st["t_user"], 2)})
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
        print("SESSION_END", sid, repr(e)[:300], flush=True)
        await send({"type": "error", "message": "Connection ended. Press Start to try again."})
