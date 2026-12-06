# Khata Speaks

Voice-driven agentic workflow for MSME wholesalers and mandi traders (Build with Google Gemini, PS 02).
Speak in Bengali, Hindi or English; the agent turns one sentence into a validated, confirmed transaction.

## How it works
Browser mic -> FastAPI WebSocket -> **Gemini Live API** (native audio, function calling) -> tools in `backend.py`.
All business rules (stock, credit limit, price outlier, duplicate, misheard quantity) live in code, not in the prompt.
Nothing is written until the trader says an explicit yes (checked in code); credit breaches need owner approval.

| File | Purpose |
|---|---|
| `server.py` | WebSocket bridge, Live API session, tool dispatch, latency events |
| `agent_config.py` | System prompt + tool declarations |
| `backend.py` | Mock inventory/ledger/invoices, rules engine, approvals, undo |
| `static/index.html` | Web UI: transcript, action trail, owner approval, ledger |
| `deploy.sh` / `kill_switch.sh` | One-command Cloud Run deploy with credit-safe limits / emergency stop |
| `data/*.csv` | Editable seed data: customers (limits, GSTIN, language) and items (rates, HSN, GST) |
| `test_backend.py` | 21 backend tests (`python test_backend.py`) |
| `cost_report.py` | Turns Gemini Live usage logs into a measured cost per turn / invoice |

## Run locally
```
pip install -r requirements.txt
cp .env.example .env      # add your GEMINI_API_KEY
python test_backend.py
uvicorn server:app --port 8080
```
Open http://localhost:8080 (use headphones).

## Deploy (Google Cloud Run)
```
gcloud run deploy khata-speaks --source . --region asia-south1 --allow-unauthenticated \
  --set-env-vars GEMINI_API_KEY=...,GEMINI_LIVE_MODEL=gemini-3.8-live,GEMINI_API_VERSION=v1beta \
  --timeout 900 --max-instances 3
```

## Notes
- Business systems are mocked with synthetic data. `backend.py` is the adapter layer to swap for a real ledger/GST API.
- Public-demo guardrails (all configurable): 3-minute sessions, 3 concurrent per instance, 8 sessions per IP per hour, 150 sessions per day per instance, Cloud Run max 2 instances.

## Features beyond the basics
- **Multi-item orders** in one sentence ("10 bori chawal aur 5 bori atta").
- **GST-ready invoices:** HSN codes, GST-inclusive rates split into taxable value + CGST/SGST, e-invoice-style JSON.
- **ERP adapter** (`MockErpAdapter` in `backend.py`): every commit/void is posted through it (swap for a real GSP/Tally/ERP client).
- **Noise test mode** (UI dropdown): injects synthetic market noise into the mic stream after browser noise suppression (worst case).
- **Safety in code:** commit needs a spoken yes (verified in code), credit breaches need owner approval, void by invoice number.
- **Session scorecard** and per-call latency (end of your speech -> first agent audio).

## Measured cost (Gemini 3.8 Live paid-tier prices, Rs 90/USD assumed)
Two 10-turn test sessions: ~Rs 14-16 each, ~Rs 1.4-1.6 per spoken turn, ~Rs 5.3 per committed invoice (incl. owner-approval detour).
Cost grows with conversation length because the context is re-billed each turn. Optional cap:
`CONTEXT_COMPRESSION_TRIGGER=4000` in `.env` (sliding-window compression; test before relying on it).

## Credentials
`.env` : `GEMINI_API_KEY` = free dev key, `GEMINI_API_KEY_COUPON` = coupon-project key (used only when you have any coupon, then set `USE_COUPON_KEY=1`).
On Cloud Run the key lives in Secret Manager; or run keyless with `USE_VERTEX=1` (service account + Vertex AI).

## Beyond the brief
- **Bonus (spoken contributions -> content):** the agent drafts reminders, restock requests and owner summaries in the *recipient's* language (Bengali/Hindi/English, WhatsApp or SMS) as **drafts** for the owner to send, and files spoken remarks (promise to pay, expected demand, complaint, price feedback) as categorized notes.
- **Data portability:** one-click CSV export (ledger, stock, invoices, messages; UTF-8 with BOM for Excel/Tally imports). Live state stays transactional in memory per session; production would use Firestore/Cloud SQL.
- **GST realism:** GSTINs carry the official mod-36 check character and are validated before an e-invoice is posted; the ERP adapter rejects invalid ones (400).
- **Production integrations (not enabled in the demo):** GST e-invoice (IRP via a GSP), e-way bill and GSTIN-verification APIs; Tally / Zoho Books / Vyapar APIs. The agent calls them as tools; Gemini is not the API.
