"""Khata Speaks - Step 3: terminal voice agent (Gemini Live + backend tools).

Speak into your mic, hear replies in your earphones. Type  a  + Enter to act as the
OWNER and approve a pending order, or  r  + Enter to reject it. Ctrl+C to quit.
"""
import asyncio
import json
import math
import os
import sys
import time
from array import array

import sounddevice as sd
from dotenv import load_dotenv
from google import genai
from google.genai import types

from backend import KhataBackend

load_dotenv()
API_KEY = os.getenv("GEMINI_API_KEY")
MODEL = os.getenv("GEMINI_LIVE_MODEL", "gemini-3.8-live")
API_VERSION = os.getenv("GEMINI_API_VERSION", "v1beta")
IN_DEV = int(os.getenv("AUDIO_IN_DEVICE")) if os.getenv("AUDIO_IN_DEVICE") else None
OUT_DEV = int(os.getenv("AUDIO_OUT_DEVICE")) if os.getenv("AUDIO_OUT_DEVICE") else None
if not API_KEY or API_KEY == "your_key_here":
    raise SystemExit("GEMINI_API_KEY is missing. Add it to your .env file.")

IN_RATE, OUT_RATE, BLOCK = 16000, 24000, 512
# Echo guard: while the agent is speaking, only send mic audio louder than this (0 = off).
MIC_GATE_RMS = float(os.getenv("MIC_GATE_RMS", "0"))
MIC_DEBUG = os.getenv("MIC_DEBUG") == "1"
USAGE_LOG = "usage_log.jsonl"


def log_event(obj):
    obj["ts"] = time.time()
    with open(USAGE_LOG, "a", encoding="utf-8") as f:
        f.write(json.dumps(obj, ensure_ascii=False, default=str) + "\n")


def rms(chunk):
    s = array("h", chunk)
    return math.sqrt(sum(x * x for x in s) / len(s)) if s else 0.0

SYSTEM = """You are Khata Speaks, a voice assistant at a wholesale counter in West Bengal.
The user is a trader or counter staff. They speak Bengali, Hindi or English, often mixed.
LANGUAGE: detect the language of the user's LAST sentence (Bengali, Hindi or English) and reply in that same language. If they speak Bengali, even if it is transcribed in Latin letters (like 'bakite likhe rakho'), answer in Bengali. Never answer a Bengali speaker in Hindi. Keep replies short and natural.

You take orders for rice (chawal), atta and sugar (chini), sold in bori (bags), to named customers, on udhaar (credit) or cash.

RULES YOU MUST FOLLOW:
1. When you hear an order, call prepare_order. Pass the customer name transliterated into English letters (e.g. Rahim, Sharma, Das), the item in English (rice, atta, sugar), quantity as a number, unit 'bori', and payment 'udhaar' or 'cash' (default udhaar if they say likh do / baki / udhaar).
2. NEVER state any amount, total, stock or credit figure that did not come from a tool result.
3. status ready_to_confirm: read the 'readback' sentence aloud and ask for a yes. Wait. Call confirm_order ONLY after the trader clearly says yes (haan, ठीक है, হ্যাঁ, yes...) AFTER the read-back; pass their exact words as user_words. If you only hear unclear noise or your own voice, do not confirm; ask again. Then confirm the invoice number aloud.
4. status needs_approval: first say the order summary (customer, quantity, total). Then explain why approval is needed: for credit_limit_exceeded say the credit limit, the outstanding amount and the headroom from credit_detail; for price_outlier say the rate is unusual. Then ask if they want it sent to the owner. If yes, call request_approval and say you are waiting for the owner. Treat that yes as their confirmation of the order.
5. status needs_clarification or blocked: say the 'message' naturally and ask them to repeat or fix it. Do not guess.
6. If the trader corrects anything (for example 'nahi nahi, 7 bori'), call prepare_order again with the corrected values.
7. When you receive a message starting with [OWNER DECISION]: tell the trader the outcome. If APPROVED, call confirm_order for that draft and announce the invoice. If REJECTED, say so and offer to change the order.
8. 'cancel last entry' / 'undo': call undo_last_entry and confirm.
9. If you are not sure you heard a name or number correctly because of noise, ask again. Never guess."""


def schema(props, required):
    return types.Schema(
        type=types.Type.OBJECT,
        properties={k: types.Schema(type=t, description=d) for k, (t, d) in props.items()},
        required=required,
    )


S, N, B = types.Type.STRING, types.Type.NUMBER, types.Type.BOOLEAN
DECLS = [
    types.FunctionDeclaration(
        name="find_customer", description="Look up a customer by name (any language).",
        parameters=schema({"name": (S, "Customer name as heard")}, ["name"])),
    types.FunctionDeclaration(
        name="prepare_order",
        description="Validate an order and create a draft. Applies stock, credit, price and duplicate rules. Writes nothing.",
        parameters=schema({
            "customer": (S, "Customer name, English letters"),
            "item": (S, "rice, atta or sugar"),
            "quantity": (N, "Number of bori"),
            "unit": (S, "Always 'bori'"),
            "rate": (N, "Rate per bori ONLY if the trader states one; otherwise omit"),
            "payment": (S, "'udhaar' or 'cash'"),
            "allow_duplicate": (B, "True only if trader confirms re-entering a duplicate order"),
        }, ["customer", "item", "quantity"])),
    types.FunctionDeclaration(
        name="request_approval", description="Send a draft that needs approval to the owner.",
        parameters=schema({"draft_id": (S, "Draft id")}, ["draft_id"])),
    types.FunctionDeclaration(
        name="check_approval", description="Check owner approval status of a draft.",
        parameters=schema({"draft_id": (S, "Draft id")}, ["draft_id"])),
    types.FunctionDeclaration(
        name="confirm_order",
        description="Commit a draft AFTER the trader clearly said yes to the read-back, or after owner approval.",
        parameters=schema({"draft_id": (S, "Draft id"),
                           "user_words": (S, "The trader's exact spoken yes. For owner-approved drafts pass 'owner_approved'")},
                          ["draft_id", "user_words"])),
    types.FunctionDeclaration(name="undo_last_entry", description="Reverse the most recent invoice."),
    types.FunctionDeclaration(name="get_summary", description="Today's totals, pending approvals and stock."),
]

backend = KhataBackend()
tools_map = backend.tools()
pending = []            # draft ids waiting for the owner
state = {"t_user": None, "waiting_audio": False, "usage": None, "last_play": 0.0, "dbg": 0.0}


async def send_mic(session, mic_q):
    while True:
        chunk = await mic_q.get()
        level = rms(chunk)
        agent_speaking = (time.perf_counter() - state["last_play"]) < 0.7
        gated = bool(MIC_GATE_RMS) and agent_speaking and level < MIC_GATE_RMS
        if MIC_DEBUG and time.perf_counter() - state["dbg"] > 0.4:
            state["dbg"] = time.perf_counter()
            print(f"   [mic] rms={level:.0f} agent_speaking={agent_speaking} {'GATED' if gated else ''}")
        if gated:
            chunk = bytes(len(chunk))          # silence keeps the stream continuous
        await session.send_realtime_input(audio=types.Blob(data=chunk, mime_type=f"audio/pcm;rate={IN_RATE}"))


async def play_audio(play_q, out):
    loop = asyncio.get_running_loop()
    while True:
        chunk = await play_q.get()
        await loop.run_in_executor(None, out.write, chunk)
        state["last_play"] = time.perf_counter()


async def handle_tool_calls(session, tool_call):
    responses = []
    for fc in tool_call.function_calls:
        args = dict(fc.args or {})
        fn = tools_map.get(fc.name)
        try:
            result = fn(**args) if fn else {"status": "error", "message": f"unknown tool {fc.name}"}
        except TypeError as e:
            result = {"status": "error", "message": f"bad arguments: {e}"}
        ms = backend.trail[-1]["ms"] if backend.trail else 0
        print(f"   [tool] {fc.name}({args}) -> {result.get('status')}  ({ms} ms)")
        log_event({"event": "tool", "name": fc.name, "status": result.get("status"), "ms": ms})
        if fc.name == "request_approval" and result.get("status") == "pending_owner":
            pending.append(args["draft_id"])
            print(f"\n   >>> OWNER: draft {args['draft_id']} awaiting approval. Type  a  (approve) or  r  (reject) + Enter\n")
        responses.append(types.FunctionResponse(id=fc.id, name=fc.name, response={"result": result}))
    await session.send_tool_response(function_responses=responses)


async def receive(session, play_q):
    while True:
        async for r in session.receive():
            if r.usage_metadata:
                state["usage"] = r.usage_metadata
                try:
                    log_event({"event": "usage", "usage": r.usage_metadata.model_dump(mode="json")})
                except Exception:
                    log_event({"event": "usage", "usage": str(r.usage_metadata)})
            if r.tool_call:
                await handle_tool_calls(session, r.tool_call)
            if r.data:
                if state["waiting_audio"] and state["t_user"]:
                    print(f"   [latency] ~{time.perf_counter() - state['t_user']:.2f} s from last heard words to first audio")
                    state["waiting_audio"] = False
                play_q.put_nowait(r.data)
            sc = r.server_content
            if not sc:
                continue
            if sc.interrupted:
                while not play_q.empty():
                    play_q.get_nowait()
                print("   [interrupted] playback stopped")
            if sc.input_transcription and sc.input_transcription.text:
                state["t_user"] = time.perf_counter()
                state["waiting_audio"] = True
                print(f"YOU  : {sc.input_transcription.text.strip()}")
            if sc.output_transcription and sc.output_transcription.text:
                print(f"AGENT: {sc.output_transcription.text.strip()}")


async def owner_console(session):
    loop = asyncio.get_running_loop()
    while True:
        line = await loop.run_in_executor(None, sys.stdin.readline)
        cmd = line.strip().lower()
        if cmd in ("a", "r") and pending:
            did = pending.pop(0)
            approve = cmd == "a"
            backend.owner_decision(did, approve)
            word = "APPROVED" if approve else "REJECTED"
            print(f"   [owner] {did} {word}")
            msg = (f"[OWNER DECISION] Draft {did} was {word} by the owner. "
                   + ("Tell the trader and call confirm_order now with user_words='owner_approved'." if approve else "Tell the trader."))
            await session.send_client_content(
                turns=types.Content(role="user", parts=[types.Part(text=msg)]), turn_complete=True)
        elif cmd in ("a", "r"):
            print("   [owner] nothing pending")


async def main():
    client = genai.Client(api_key=API_KEY, http_options=types.HttpOptions(api_version=API_VERSION))
    config = types.LiveConnectConfig(
        response_modalities=["AUDIO"],
        system_instruction=SYSTEM,
        tools=[types.Tool(function_declarations=DECLS)],
        input_audio_transcription=types.AudioTranscriptionConfig(),
        output_audio_transcription=types.AudioTranscriptionConfig(),
        realtime_input_config=types.RealtimeInputConfig(
            automatic_activity_detection=types.AutomaticActivityDetection(
                start_of_speech_sensitivity=types.StartSensitivity.START_SENSITIVITY_LOW,
                prefix_padding_ms=100,
                silence_duration_ms=600,
            )
        ),
    )
    loop = asyncio.get_running_loop()
    mic_q, play_q = asyncio.Queue(), asyncio.Queue()

    def mic_cb(indata, frames, time_info, status):
        loop.call_soon_threadsafe(mic_q.put_nowait, bytes(indata))

    mic = sd.RawInputStream(samplerate=IN_RATE, channels=1, dtype="int16", blocksize=BLOCK,
                            device=IN_DEV, callback=mic_cb)
    out = sd.RawOutputStream(samplerate=OUT_RATE, channels=1, dtype="int16", device=OUT_DEV)
    print(f"Connecting to {MODEL} ...")
    async with client.aio.live.connect(model=MODEL, config=config) as session:
        print("Connected. Speak! (use earphones). Owner: type a/r + Enter. Ctrl+C to quit.\n")
        with mic, out:
            out.start()
            try:
                async with asyncio.TaskGroup() as tg:
                    tg.create_task(send_mic(session, mic_q))
                    tg.create_task(receive(session, play_q))
                    tg.create_task(play_audio(play_q, out))
                    tg.create_task(owner_console(session))
            except* asyncio.CancelledError:
                pass


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        pass
    finally:
        print("\n--- Session summary ---")
        print("Summary:", backend.get_summary())
        print("Actions:", len(backend.trail))
        print("Usage events logged to", USAGE_LOG, "(used to compute real cost per transaction)")
        sys.stdout.flush()
        os._exit(0)   # do not wait for the blocking stdin thread
