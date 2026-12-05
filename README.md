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
| `test_backend.py` | 14 backend tests (`python test_backend.py`) |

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
- Session limit 10 min, max 6 concurrent sessions (configurable in `.env`).
