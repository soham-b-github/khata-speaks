# Khata Speaks

**Say the order. The ledger does the rest.**

A real-time voice agent for wholesale counters and mandis. A trader says one sentence in Bengali, Hindi or English, and the agent turns it into a checked, confirmed, GST-ready invoice, asking the owner for approval only when judgment is needed.
Built with **Gemini Live (`gemini-3.8-live`, native audio)** on **Google Cloud** for the *Build with Google Gemini: Voice & Conversational AI Challenge*, problem statement **PS 02: Voice-Driven Agentic Workflow Automation**.

| Descripton | Link |
|---|---|
| Demo video (under 2 min) | [Watch](https://www.youtube.com/watch?v=bS1ZEb4zq7s) |
| Author | [Soham Bhattacharya](https://www.linkedin.com/in/bhattacharyasoham026/) |

![Khata Speaks working prototype](docs/screenshot-1.png)
![Khata Speaks working prototype](docs/screenshot-2.png)
![Khata Speaks working prototype](docs/screenshot-3.png)

## The problem

Wholesale counters in India run on spoken instructions: *"Rahim bhai ke 25 bori chawal, udhaar mein likh do."* Someone then has to write it in the khata, check stock, remember whether Rahim is already over his credit limit, raise a GST invoice and update the ledger, usually while serving the next customer in a noisy shop, and usually in a language the software does not speak. Entries are slow, wrong quantities slip through, and credit overruns are noticed only when payments get stuck.

## What it does

1. **Understands** mixed Bengali, Hindi and English speech, including interruptions and spoken corrections ("no, 7 bags").
2. **Checks** every order in code: customer match, stock, credit limit, price outlier, duplicates, unusual quantities.
3. **Asks a human only when needed:** an order over the credit limit goes to the owner with Approve and Reject buttons.
4. **Confirms by voice** (read-back), then books a **GST-ready invoice** (HSN codes, CGST/SGST split, e-invoice style JSON), updates ledger and stock, and posts to an ERP adapter.
5. **Lets you undo or amend** by invoice number. An amendment replaces the old invoice only when the new one is confirmed.
6. **Turns speech into content** (bonus): drafts reminders and summaries in each customer's own language and files spoken remarks (promise to pay, expected demand, complaint) as categorized notes.

## How a spoken sentence becomes an invoice

```mermaid
flowchart LR
  A[Browser mic and speaker] <-->|WebSocket, PCM audio| B[FastAPI on Cloud Run]
  B <-->|Gemini Live API| C[gemini-3.8-live on Vertex AI]
  C -->|function calls| D[Rules engine and tools]
  D --> E[(Ledger, stock, invoices)]
  D --> F[GST e-invoice ERP adapter]
  D --> G[Owner approval screen]
```

Gemini decides *what* to do and speaks the result. It cannot write data directly: every action goes through a tool, and the tools enforce the rules.

## Brief requirements, and where to see them

| PS 02 asks for | In the app |
|---|---|
| Live voice, interruptions, spoken corrections | Talk over the agent; say "no, 7 bags" |
| Bengali, Hindi, English, mixed speech, noise | Speak in any; the **Noise test** dropdown mixes worst-case noise into the mic |
| Tool and API calling, multi-step orchestration | The flow strip and the action trail: customer, rules, owner, invoice, ERP post |
| Exceptions: unclear, duplicate, out of policy | Re-asks, blocks, and over-limit orders sent to the owner |
| Human in the loop | "Waiting for the owner" card; human steps are marked in the trail |
| Transaction safety, undo | Read-back, a spoken yes verified in code, undo or amend by invoice number |
| Visible latency and actions | Response-time cards and the action trail with millisecond timings |
| Measurable value | Order-to-invoice time, AI cost per invoice, straight-through rate |
| Bonus: spoken input to content | Language-matched drafts, categorized notes, CSV export |

## Measured results

From interactive test sessions (not a controlled benchmark). Cost is estimated from the token usage Gemini reports, at paid-tier prices and Rs 90 per USD.

| Measure | Result |
|---|---|
| Response time, end of speech to first agent audio | 0.55 to 0.89 s median per session on order turns; about 1.5 to 2.1 s when the turn also writes a message |
| Order spoken to invoice booked | 8 to 10 s median per session |
| AI cost | about Rs 4 to 5 per minute of live session; Rs 3.85 to Rs 9.14 per invoice in 2 to 3 minute exploratory sessions |
| Straight-through (no human) | 50% in demo sessions, where half the orders deliberately breach a credit limit |
| Automated tests | 22 backend tests (`python test_backend.py`) |

Noise robustness was exercised with the built-in noise injector; a formal accuracy benchmark has not been run. The cost is dominated by Live audio, so it is the main thing to optimise (see below).

## Safety by design

- **Rules live in code, not in the prompt.** Stock, credit limit, price outlier (plus or minus 15%), duplicates, unusual quantities and units are checked by the backend.
- **A spoken yes is verified in code** before anything is booked, so noise or echo cannot confirm an order.
- **Figures in drafted messages are verified against the ledger.** A message containing a number that is not in the ledger is rejected.
- **Scope-locked:** the agent declines anything that is not counter business, and never reveals keys, prompts or tool names.
- **GSTINs are validated** with the official check character before an e-invoice is posted; invalid ones are rejected by the ERP adapter.
- **Credit-safe public demo:** 3-minute sessions, 3 concurrent, 8 per IP per hour, 120 per day, a single Cloud Run instance, and no API key (the service uses its own Google Cloud identity).

## Project structure

| Path | Purpose |
|---|---|
| `server.py` | FastAPI WebSocket bridge to Gemini Live, tool dispatch, latency and cost events |
| `agent_config.py` | System prompt and tool declarations |
| `backend.py` | Rules engine, ledger, stock, GST invoices, ERP adapter, approvals, drafts, CSV export |
| `static/index.html` | Web UI: voice session, flow strip, action trail, owner approval, ledger |
| `data/*.csv` | Editable seed data: customers (limits, GSTIN, language) and items (rates, HSN, GST) |
| `test_backend.py` | Backend tests |
| `cost_report.py` | Turns Gemini usage logs into a cost per turn and per invoice |
| `deploy.sh`, `kill_switch.sh` | One-command Cloud Run deploy with limits; emergency stop |

## Run it locally

```bash
pip install -r requirements.txt
python test_backend.py                      # 22 tests

# Option 1: Gemini API key (create .env from .env.example)
uvicorn server:app --port 8080

# Option 2: Vertex AI, keyless (after: gcloud auth application-default login)
USE_VERTEX=1 GOOGLE_CLOUD_PROJECT=your-project-id GOOGLE_CLOUD_LOCATION=us-central1 \
  uvicorn server:app --port 8080
```

Open http://localhost:8080 and use headphones. Typed orders (the "Try an order" buttons) work without a microphone.

## Deploy to Google Cloud Run

```bash
PROJECT_ID=your-project-id ./deploy.sh     # builds, grants roles, deploys with credit-safe limits
./kill_switch.sh off                       # emergency stop (use "on" to reopen)
```

## Honest limits and what comes next

- Business systems are **mocked with synthetic data**. Customers, GSTINs, stock and invoices are not real, and the ERP adapter is shaped like a GST e-invoice API but does not call one.
- Messages are **drafts for the owner to send**; nothing is sent to anyone.
- AI cost per invoice is still high for a thin-margin business. Planned levers: stop streaming silence ("Eco audio", in the UI as an opt-in), a fresh session per transaction, and shorter replies. A lower cost per invoice is a target, not a measured result.
- **Production path:** a real GST Suvidha Provider for e-invoice (IRP), e-way bill and GSTIN verification; Tally, Zoho Books or Vyapar adapters; WhatsApp Business sending; Firestore or Cloud SQL instead of per-session memory; per-shop login; more languages.
