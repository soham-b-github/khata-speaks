"""Khata Speaks - mock business backend + rules engine (no voice, no network).

Gemini will call these functions as tools. All business rules live HERE in code,
not in the prompt. Writes only happen in confirm_order() / undo_last_entry().
"""
import difflib
import functools
import itertools
import time
import unicodedata

HONORIFICS = {
    "bhai", "bhaiya", "ji", "babu", "sahab", "sahib", "da", "ko", "ke", "ka",
    "ভাই", "ভাইকে", "ভাইয়া", "ভাইয়ের", "জি", "বাবু", "দা", "কে",
    "भाई", "भैया", "जी", "बाबू", "साहब", "को", "के", "का",
}
BORI_WORDS = {"bori", "bosta", "bag", "bags", "sack", "sacks",
              "বস্তা", "বোরা", "बोरी", "बोरा", "बस्ता"}
YES_TOKENS = {
    "yes", "yeah", "yep", "y", "ok", "okay", "haan", "han", "haa", "ha", "haanji", "theek", "thik",
    "sahi", "correct", "confirm", "confirmed", "kardo", "karo", "kor", "koro", "thikache",
    "হ্যাঁ", "হ্যা", "হাঁ", "হা", "জি", "ঠিক", "ঠিকাছে", "করো", "কর", "কনফার্ম",
    "हाँ", "हां", "हा", "जी", "ठीक", "सही", "करो", "कर", "कन्फर्म",
}
YES_PHRASES = {"kar do", "theek hai", "thik hai", "thik ache", "ঠিক আছে", "কর দাও", "করে দাও", "कर दो", "ठीक है"}
NO_TOKENS = {"no", "nahi", "nahin", "na", "mat", "cancel", "stop", "না", "নয়", "নেই", "নাহ", "नहीं", "नही", "ना", "मत"}
OWNER_TOKEN = "owner_approved"
FUZZY_MIN = 0.75
AMBIGUOUS_GAP = 0.10
PRICE_TOLERANCE = 0.15       # +/-15% of standard rate needs owner approval
QUANTITY_SANITY_CAP = 200    # above this we re-ask (likely mishearing)
DUPLICATE_WINDOW_S = 120


def _norm(text):
    words = [w for w in str(text).lower().replace(".", " ").split() if w not in HONORIFICS]
    return " ".join(words).strip()


def is_yes(text):
    """True only if the words contain an explicit yes and no negation."""
    t = str(text or "").lower()
    for ch in ",.!?;:\"'।":
        t = t.replace(ch, " ")
    tokens = set(t.split())
    if tokens & NO_TOKENS:
        return False
    return bool(tokens & YES_TOKENS) or any(p in t for p in YES_PHRASES)


def seed_customers():
    return {
        "C001": {"name": "Rahim Traders", "limit": 50000, "due": 35000,
                 "aliases": ["rahim", "rahim traders", "রহিম", "रहीम"]},
        "C002": {"name": "Sharma Kirana", "limit": 100000, "due": 20000,
                 "aliases": ["sharma", "sharma kirana", "শর্মা", "शर्मा"]},
        "C003": {"name": "Das Stores", "limit": 60000, "due": 5000,
                 "aliases": ["das", "das stores", "দাস", "दास"]},
        "C004": {"name": "Rahman Stores", "limit": 40000, "due": 10000,
                 "aliases": ["rahman", "rahman stores", "রহমান", "रहमान"]},
    }


def seed_items():
    return {
        "rice": {"name": "Rice", "rate": 1950, "stock": 180,
                 "aliases": ["rice", "chawal", "chal", "chaal", "চাল", "चावल"]},
        "atta": {"name": "Atta", "rate": 1650, "stock": 90,
                 "aliases": ["atta", "aata", "আটা", "आटा"]},
        "sugar": {"name": "Sugar", "rate": 2150, "stock": 60,
                  "aliases": ["sugar", "chini", "চিনি", "चीनी"]},
    }


class KhataBackend:
    def __init__(self):
        self.reset()

    def reset(self):
        self.customers = seed_customers()
        self.items = seed_items()
        self.drafts = {}
        self.invoices = []          # committed (incl. voided)
        self.trail = []             # action trail shown on screen
        self._inv = itertools.count(1)
        self._drf = itertools.count(1)

    # ---------- trail ----------
    def _log(self, tool, status, detail, ms):
        self.trail.append({"t": time.strftime("%H:%M:%S"), "tool": tool,
                           "status": status, "detail": detail, "ms": round(ms, 1)})

    # ---------- lookups ----------
    def _match(self, query, table):
        q = _norm(query)
        if not q:
            return []
        scored = []
        for key, rec in table.items():
            best = 0.0
            for alias in rec["aliases"] + [rec["name"].lower()]:
                a = _norm(alias)
                score = 1.0 if a == q else difflib.SequenceMatcher(None, q, a).ratio()
                best = max(best, score)
            if best >= FUZZY_MIN:
                scored.append((best, key))
        scored.sort(reverse=True)
        return scored

    def find_customer(self, name):
        t0 = time.perf_counter()
        hits = self._match(name, self.customers)
        if not hits:
            res = {"status": "not_found", "message": f"No customer matches '{name}'."}
        elif len(hits) > 1 and hits[0][0] - hits[1][0] < AMBIGUOUS_GAP and hits[0][0] < 1.0:
            res = {"status": "ambiguous",
                   "candidates": [self.customers[k]["name"] for _, k in hits[:3]]}
        else:
            k = hits[0][1]
            c = self.customers[k]
            res = {"status": "found", "customer_id": k, "name": c["name"],
                   "credit_limit": c["limit"], "outstanding": c["due"]}
        self._log("find_customer", res["status"], res.get("name", name), (time.perf_counter() - t0) * 1000)
        return res

    def _find_item(self, name):
        hits = self._match(name, self.items)
        return hits[0][1] if hits else None

    # ---------- core: prepare ----------
    def prepare_order(self, customer, item, quantity, unit="bori", rate=None,
                      payment="udhaar", allow_duplicate=False):
        """Validate an order and return a draft. Does NOT write anything."""
        t0 = time.perf_counter()
        res = self._prepare(customer, item, quantity, unit, rate, payment, allow_duplicate)
        self._log("prepare_order", res["status"], res.get("readback") or res.get("message", ""),
                  (time.perf_counter() - t0) * 1000)
        return res

    def _prepare(self, customer, item, quantity, unit, rate, payment, allow_duplicate):
        c = self.find_customer(customer)
        if c["status"] == "not_found":
            return {"status": "needs_clarification", "reasons": ["customer_not_found"],
                    "message": f"I could not find a customer named '{customer}'. Please repeat the name."}
        if c["status"] == "ambiguous":
            return {"status": "needs_clarification", "reasons": ["customer_ambiguous"],
                    "message": "More than one customer matches. Which one: " + " or ".join(c["candidates"]) + "?"}
        ik = self._find_item(item)
        if ik is None:
            return {"status": "needs_clarification", "reasons": ["item_not_found"],
                    "message": f"I could not find the item '{item}'. Please repeat it."}
        try:
            qty = float(quantity)
        except (TypeError, ValueError):
            qty = 0
        if qty <= 0:
            return {"status": "needs_clarification", "reasons": ["invalid_quantity"],
                    "message": "I did not catch a valid quantity. How many bori?"}
        if _norm(unit) not in BORI_WORDS:
            return {"status": "needs_clarification", "reasons": ["unsupported_unit"],
                    "message": "I can only take orders in bori (bags) right now."}
        if qty > QUANTITY_SANITY_CAP:
            return {"status": "needs_clarification", "reasons": ["quantity_outlier"],
                    "message": f"{qty:g} bori is unusually large. Please confirm the quantity."}

        it = self.items[ik]
        cust = self.customers[c["customer_id"]]
        std = it["rate"]
        use_rate = float(rate) if rate else std
        amount = round(qty * use_rate, 2)
        payment = "udhaar" if _norm(payment) in {"udhaar", "udhar", "credit", "baki", "বাকি", "बाकी", "उधार", "ধার"} else "cash"

        if qty > it["stock"]:
            return {"status": "blocked", "reasons": ["insufficient_stock"],
                    "message": f"Only {it['stock']:g} bori of {it['name']} in stock; you asked for {qty:g}."}

        reasons = []
        if abs(use_rate - std) / std > PRICE_TOLERANCE:
            reasons.append("price_outlier")
        if payment == "udhaar" and cust["due"] + amount > cust["limit"]:
            reasons.append("credit_limit_exceeded")

        if not allow_duplicate:
            now = time.time()
            for inv in self.invoices:
                if (not inv["void"] and inv["customer_id"] == c["customer_id"] and inv["item"] == ik
                        and inv["qty"] == qty and now - inv["ts"] < DUPLICATE_WINDOW_S):
                    return {"status": "needs_clarification", "reasons": ["possible_duplicate"],
                            "message": f"The same order for {cust['name']} was entered a moment ago ({inv['id']}). Enter it again?"}

        draft_id = f"D{next(self._drf):03d}"
        readback = (f"{cust['name']}, {qty:g} bori {it['name']}, rate {use_rate:g}, "
                    f"total {amount:g} rupees, {payment}.")
        status = "needs_approval" if reasons else "ready_to_confirm"
        self.drafts[draft_id] = {"id": draft_id, "customer_id": c["customer_id"], "item": ik,
                                 "qty": qty, "rate": use_rate, "amount": amount, "payment": payment,
                                 "reasons": reasons, "status": status, "approval": None}
        out = {"status": status, "draft_id": draft_id, "readback": readback, "amount": amount,
               "reasons": reasons}
        if "credit_limit_exceeded" in reasons:
            out["credit_detail"] = {"limit": cust["limit"], "outstanding": cust["due"],
                                    "headroom": cust["limit"] - cust["due"]}
        return out

    # ---------- approval ----------
    def request_approval(self, draft_id):
        t0 = time.perf_counter()
        d = self.drafts.get(draft_id)
        if not d or d["status"] != "needs_approval":
            res = {"status": "error", "message": "Draft not found or does not need approval."}
        else:
            d["approval"] = "pending"
            res = {"status": "pending_owner", "draft_id": draft_id}
        self._log("request_approval", res["status"], draft_id, (time.perf_counter() - t0) * 1000)
        return res

    def owner_decision(self, draft_id, approve):
        """Called by the owner's screen, NOT by Gemini."""
        t0 = time.perf_counter()
        d = self.drafts.get(draft_id)
        if not d or d["approval"] != "pending":
            res = {"status": "error", "message": "No pending approval for this draft."}
        else:
            d["approval"] = "approved" if approve else "rejected"
            res = {"status": d["approval"], "draft_id": draft_id}
        self._log("owner_decision", res["status"], draft_id, (time.perf_counter() - t0) * 1000)
        return res

    def check_approval(self, draft_id):
        d = self.drafts.get(draft_id)
        return {"status": d["approval"] if d else "error", "draft_id": draft_id}

    # ---------- commit ----------
    def confirm_order(self, draft_id, user_words=""):
        """Commit a draft. Needs the trader's explicit yes (user_words), unless the owner approved it."""
        t0 = time.perf_counter()
        res = self._confirm(draft_id, user_words)
        self._log("confirm_order", res["status"], res.get("invoice_id", res.get("message", draft_id)),
                  (time.perf_counter() - t0) * 1000)
        return res

    def _confirm(self, draft_id, user_words=""):
        d = self.drafts.get(draft_id)
        if not d:
            return {"status": "error", "message": "Draft not found."}
        if d["status"] == "committed":
            return {"status": "error", "message": "Already committed."}
        if d["status"] == "needs_approval":
            if d["approval"] is None:
                return {"status": "awaiting_approval", "message": "Owner approval is required first."}
            if d["approval"] == "pending":
                return {"status": "awaiting_approval", "message": "Still waiting for the owner."}
            if d["approval"] == "rejected":
                return {"status": "rejected", "message": "The owner rejected this order."}
        owner_ok = d["status"] == "needs_approval" and d["approval"] == "approved"
        if not owner_ok and not is_yes(user_words):
            return {"status": "needs_yes",
                    "message": "I did not hear a clear yes. Read the order back and ask the trader to say yes."}
        it = self.items[d["item"]]
        cust = self.customers[d["customer_id"]]
        if d["qty"] > it["stock"]:
            return {"status": "blocked", "message": "Stock changed; not enough now."}
        it["stock"] -= d["qty"]
        if d["payment"] == "udhaar":
            cust["due"] += d["amount"]
        inv = {"id": f"INV-{next(self._inv):04d}", "customer_id": d["customer_id"], "item": d["item"],
               "qty": d["qty"], "rate": d["rate"], "amount": d["amount"], "payment": d["payment"],
               "ts": time.time(), "void": False}
        self.invoices.append(inv)
        d["status"] = "committed"
        return {"status": "committed", "invoice_id": inv["id"], "customer": cust["name"],
                "new_outstanding": cust["due"], "stock_left": it["stock"]}

    def undo_last_entry(self, invoice_id=None):
        """Void the last invoice, or a specific one if the trader names it (e.g. 'INV-0001' or '1')."""
        t0 = time.perf_counter()
        live = [i for i in self.invoices if not i["void"]]
        target = None
        if invoice_id:
            digits = "".join(ch for ch in str(invoice_id) if ch.isdigit())
            # also accept Bengali / Devanagari digits
            digits = "".join(str(unicodedata.digit(ch)) if ch.isdigit() else "" for ch in str(invoice_id))
            if digits:
                want = f"INV-{int(digits):04d}"
                target = next((i for i in live if i["id"] == want), None)
                if target is None:
                    res = {"status": "error", "message": f"{want} not found or already cancelled."}
        elif live:
            target = live[-1]
        if target is not None:
            self.items[target["item"]]["stock"] += target["qty"]
            if target["payment"] == "udhaar":
                self.customers[target["customer_id"]]["due"] -= target["amount"]
            target["void"] = True
            res = {"status": "undone", "invoice_id": target["id"],
                   "customer": self.customers[target["customer_id"]]["name"], "amount": target["amount"]}
        elif not invoice_id:
            res = {"status": "error", "message": "Nothing to undo."}
        self._log("undo_last_entry", res["status"], res.get("invoice_id", res.get("message", "")),
                  (time.perf_counter() - t0) * 1000)
        return res

    def get_summary(self):
        live = [i for i in self.invoices if not i["void"]]
        return {"invoices": len(live), "total_value": sum(i["amount"] for i in live),
                "pending_approvals": [d["id"] for d in self.drafts.values() if d["approval"] == "pending"],
                "stock": {v["name"]: v["stock"] for v in self.items.values()}}

    # ---------- tool registry for Gemini (next step) ----------
    def tools(self):
        return {"find_customer": self.find_customer, "prepare_order": self.prepare_order,
                "request_approval": self.request_approval, "check_approval": self.check_approval,
                "confirm_order": self.confirm_order, "undo_last_entry": self.undo_last_entry,
                "get_summary": self.get_summary}
