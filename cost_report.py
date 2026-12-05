"""Turn Gemini Live usage events into a real cost per transaction.

Usage:  python cost_report.py usage.json committed_invoices [fx]
  usage.json = list of events from the server's USAGE log lines (see README) or built-in demo data.
Prices (USD per 1M tokens, Gemini 3.8 Live paid tier): text in 0.75, audio in 3.00, text out 4.50, audio out 12.00.
"""
import sys

P_TEXT_IN, P_AUDIO_IN, P_TEXT_OUT, P_AUDIO_OUT = 0.75, 3.00, 4.50, 12.00


def event_cost(prompt, audio_prompt, resp, resp_audio, thoughts):
    text_prompt = prompt - audio_prompt
    usd = text_prompt * P_TEXT_IN + audio_prompt * P_AUDIO_IN
    usd += resp_audio * P_AUDIO_OUT + (resp - resp_audio) * P_TEXT_OUT + thoughts * P_TEXT_OUT
    return usd / 1e6


def session_cost(events):
    return sum(event_cost(*e) for e in events)


# (prompt_tokens, audio_prompt_tokens, response_tokens, response_audio_tokens, thought_tokens)
S1 = [(1853,301,38,0,69),(2007,301,400,400,195),(2552,719,17,0,75),(2600,719,105,105,63),(2776,824,27,0,76),
      (2860,824,161,161,56),(3274,1172,38,0,69),(3393,1172,188,188,0),(3713,1416,38,0,83),(3832,1416,174,174,102),
      (4110,1623,33,0,62),(4198,1623,113,113,69),(4434,1814,47,47,67),(4548,1899,39,0,107),(4668,1899,220,220,129),
      (5030,2188,36,0,71),(5123,2188,119,119,0),(5461,2465,21,0,80),(5532,2465,108,108,81),(5747,2632,98,98,50)]
S2 = [(2097,526,39,0,166),(2217,526,203,203,190),(2501,748,26,0,42),(2584,748,180,180,82),(2998,1090,38,0,114),
      (3115,1090,214,214,70),(3460,1363,38,0,55),(3576,1363,196,196,101),(3853,1577,27,0,203),(3936,1577,181,181,0),
      (4176,1767,27,27,124),(4408,1964,39,0,189),(4563,1964,468,468,143),(5185,2445,17,0,68),(5233,2445,107,107,0),
      (5404,2552,169,169,52),(5734,2825,38,0,196),(5852,2825,225,225,79),(6162,3072,25,0,49),(6244,3072,162,162,0)]

if __name__ == "__main__":
    fx = 90.0
    for name, ev, commits in [("Session 1", S1, None), ("Session 2", S2, 3)]:
        usd = session_cost(ev)
        turns = len(ev) // 2
        print(f"{name}: {len(ev)} model calls, ~{turns} spoken turns, cost ${usd:.4f} = Rs {usd*fx:.2f}"
              f"  (per turn Rs {usd*fx/turns:.2f})" + (f", per committed invoice Rs {usd*fx/commits:.2f}" if commits else ""))
    p_total = sum(e[0] for e in S2); out_total = sum(e[2] + e[4] for e in S2)
    print(f"Session 2 tokens: prompt (summed over calls) {p_total}, output+thoughts {out_total}")
