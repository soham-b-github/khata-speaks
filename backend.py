"""Khata Speaks - mock business backend + rules engine (no voice, no network).

Gemini will call these functions as tools. All business rules live HERE in code,
not in the prompt. Writes only happen in confirm_order() / undo_last_entry().
"""
import difflib
import hashlib
import itertools
import json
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


_GS = "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZ"


def gstin_with_check(body14):
    """Append the official GSTIN check character (mod-36) to a 14-character body."""
    total = 0
    for i, ch in enumerate(body14):
        p = _GS.index(ch) * (1 if i % 2 == 0 else 2)
        total += p // 36 + p % 36
    return body14 + _GS[(36 - total % 36) % 36]


def valid_gstin(g):
    import re
    g = str(g or "").upper()
    return bool(re.fullmatch(r"\d{2}[A-Z]{5}\d{4}[A-Z][1-9A-Z]Z[0-9A-Z]", g)) and gstin_with_check(g[:14]) == g


def _read_csv(name):
    import csv, os
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data", name)
    with open(path, encoding="utf-8", newline="") as f:
        return list(csv.DictReader(f))


def seed_customers():
    """Seed data lives in data/customers.csv (editable). GSTINs get their official check character here."""
    return {r["id"]: {"name": r["name"], "limit": int(r["limit"]), "due": int(r["due"]),
                      "gstin": gstin_with_check(r["gstin_body"]), "language": r["language"],
                      "aliases": r["aliases"].split("|")} for r in _read_csv("customers.csv")}


def seed_items():
    """Rates are GST-inclusive. HSN codes / GST rates come from data/items.csv (demo values: verify before real use)."""
    return {r["key"]: {"name": r["name"], "rate": float(r["rate"]), "stock": float(r["stock"]), "hsn": r["hsn"],
                       "gst": float(r["gst"]), "aliases": r["aliases"].split("|")} for r in _read_csv("items.csv")}


SELLER = {"Gstin": gstin_with_check("19AAACK0000K1Z"), "LglNm": "Demo Wholesale Traders", "Addr1": "Burrabazar",
          "Loc": "Kolkata", "Pin": 700007, "Stcd": "19"}


class MockErpAdapter:
    """Stand-in for a GST e-invoice / ERP / Tally API. Swap this class for a real client (same two methods)."""

    def __init__(self):
        self.posted = {}

    def post_invoice(self, payload):
        for who in ("SellerDtls", "BuyerDtls"):
            if not valid_gstin(payload[who]["Gstin"]):
                return {"status": 400, "error": f"Invalid {who[:-4].lower()} GSTIN", "ack_no": None, "irn": None}
        irn = hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()[:32]
        self.posted[irn] = payload
        return {"status": 201, "irn": irn, "ack_no": f"ACK{len(self.posted):06d}"}

    def cancel_invoice(self, irn):
        return {"status": 200, "irn": irn, "cancelled": irn in self.posted}


class KhataBackend:
    def __init__(self):
        self.reset()

    def reset(self):
        self.customers = seed_customers()
        self.items = seed_items()
        self.erp = MockErpAdapter()
        self.drafts = {}
        self.outbox = []
        self.notes = []
        self._msg = itertools.count(1)
        self.invoices = []
        self.trail = []
        self._inv = itertools.count(1)
        self._drf = itertools.count(1)

    def _log(self, tool, status, detail, ms):
        self.trail.append({"t": time.strftime("%H:%M:%S"), "tool": tool, "status": status,
                           "detail": detail, "ms": round(ms, 1)})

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
            res = {"status": "ambiguous", "candidates": [self.customers[k]["name"] for _, k in hits[:3]]}
        else:
            k = hits[0][1]
            c = self.customers[k]
            res = {"status": "found", "customer_id": k, "name": c["name"],
                   "credit_limit": c["limit"], "outstanding": c["due"], "language": c["language"]}
        self._log("find_customer", res["status"], res.get("name", name), (time.perf_counter() - t0) * 1000)
        return res

    def _find_item(self, name):
        hits = self._match(name, self.items)
        return hits[0][1] if hits else None

    # ---------- prepare (single or multi-item) ----------
    def prepare_order(self, customer, item=None, quantity=None, unit="bori", rate=None,
                      payment="udhaar", allow_duplicate=False, items=None):
        """Validate an order (one or several items) and return a draft. Writes nothing."""
        t0 = time.perf_counter()
        res = self._prepare(customer, item, quantity, unit, rate, payment, allow_duplicate, items)
        self._log("prepare_order", res["status"], res.get("readback") or res.get("message", ""),
                  (time.perf_counter() - t0) * 1000)
        return res

    def _prepare(self, customer, item, quantity, unit, rate, payment, allow_duplicate, items):
        c = self.find_customer(customer)
        if c["status"] == "not_found":
            return {"status": "needs_clarification", "reasons": ["customer_not_found"],
                    "message": f"I could not find a customer named '{customer}'. Please repeat the name."}
        if c["status"] == "ambiguous":
            return {"status": "needs_clarification", "reasons": ["customer_ambiguous"],
                    "message": "More than one customer matches. Which one: " + " or ".join(c["candidates"]) + "?"}
        raw = list(items) if items else [{"item": item, "quantity": quantity, "unit": unit, "rate": rate}]
        merged = {}
        for ln in raw:
            ln = dict(ln or {})
            ik = self._find_item(ln.get("item"))
            if ik is None:
                return {"status": "needs_clarification", "reasons": ["item_not_found"],
                        "message": f"I could not find the item '{ln.get('item')}'. Please repeat it."}
            name = self.items[ik]["name"]
            try:
                qty = float(ln.get("quantity"))
            except (TypeError, ValueError):
                qty = 0
            if qty <= 0:
                return {"status": "needs_clarification", "reasons": ["invalid_quantity"],
                        "message": f"I did not catch a valid quantity for {name}. How many bori?"}
            if _norm(ln.get("unit") or unit or "bori") not in BORI_WORDS:
                return {"status": "needs_clarification", "reasons": ["unsupported_unit"],
                        "message": "I can only take orders in bori (bags) right now."}
            if qty > QUANTITY_SANITY_CAP:
                return {"status": "needs_clarification", "reasons": ["quantity_outlier"],
                        "message": f"{qty:g} bori of {name} is unusually large. Please confirm the quantity."}
            r = ln.get("rate") or rate
            use_rate = float(r) if r else self.items[ik]["rate"]
            merged[(ik, use_rate)] = merged.get((ik, use_rate), 0) + qty
        lines = [{"item": ik, "qty": q, "rate": r, "amount": round(q * r, 2)} for (ik, r), q in merged.items()]

        need = {}
        for l in lines:
            need[l["item"]] = need.get(l["item"], 0) + l["qty"]
        for ik, q in need.items():
            if q > self.items[ik]["stock"]:
                return {"status": "blocked", "reasons": ["insufficient_stock"],
                        "message": f"Only {self.items[ik]['stock']:g} bori of {self.items[ik]['name']} in stock; you asked for {q:g}."}

        cust = self.customers[c["customer_id"]]
        total = round(sum(l["amount"] for l in lines), 2)
        payment = "udhaar" if _norm(payment) in {"udhaar", "udhar", "credit", "baki", "বাকি", "बाकी", "उधार", "ধার"} else "cash"
        reasons = []
        if any(abs(l["rate"] - self.items[l["item"]]["rate"]) / self.items[l["item"]]["rate"] > PRICE_TOLERANCE for l in lines):
            reasons.append("price_outlier")
        if payment == "udhaar" and cust["due"] + total > cust["limit"]:
            reasons.append("credit_limit_exceeded")

        sig = tuple(sorted((l["item"], l["qty"]) for l in lines))
        if not allow_duplicate:
            now = time.time()
            for inv in self.invoices:
                if (not inv["void"] and inv["customer_id"] == c["customer_id"] and inv["sig"] == sig
                        and now - inv["ts"] < DUPLICATE_WINDOW_S):
                    return {"status": "needs_clarification", "reasons": ["possible_duplicate"],
                            "message": f"The same order for {cust['name']} was entered a moment ago ({inv['id']}). Enter it again?"}

        draft_id = f"D{next(self._drf):03d}"
        summary = self._summary(lines)
        readback = f"{cust['name']}: {summary}. Total {total:g} rupees, {payment}."
        status = "needs_approval" if reasons else "ready_to_confirm"
        self.drafts[draft_id] = {"id": draft_id, "customer_id": c["customer_id"], "lines": lines, "sig": sig,
                                 "amount": total, "payment": payment, "reasons": reasons,
                                 "status": status, "approval": None}
        out = {"status": status, "draft_id": draft_id, "readback": readback, "amount": total,
               "reasons": reasons, "lines": len(lines)}
        if "credit_limit_exceeded" in reasons:
            out["credit_detail"] = {"limit": cust["limit"], "outstanding": cust["due"],
                                    "headroom": cust["limit"] - cust["due"]}
        return out

    def _summary(self, lines):
        return ", ".join(f"{l['qty']:g} bori {self.items[l['item']]['name']} at {l['rate']:g}" for l in lines)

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

    # ---------- GST invoice + ERP ----------
    def _gst_lines(self, lines):
        out = []
        for l in lines:
            it = self.items[l["item"]]
            taxable = round(l["amount"] / (1 + it["gst"] / 100), 2)
            tax = round(l["amount"] - taxable, 2)
            out.append({**l, "hsn": it["hsn"], "gst_rate": it["gst"], "taxable": taxable,
                        "cgst": round(tax / 2, 2), "sgst": round(tax - round(tax / 2, 2), 2)})
        return out

    def einvoice_payload(self, inv):
        """e-invoice style JSON (subset of the NIC e-invoice schema) ready for a GSP/ERP API."""
        cust = self.customers[inv["customer_id"]]
        items = []
        for n, l in enumerate(inv["lines"], 1):
            items.append({"SlNo": str(n), "PrdDesc": self.items[l["item"]]["name"], "IsServc": "N",
                          "HsnCd": l["hsn"], "Qty": l["qty"], "Unit": "BAG",
                          "UnitPrice": round(l["taxable"] / l["qty"], 2),      # pre-tax unit price
                          "TotAmt": l["taxable"], "AssAmt": l["taxable"], "GstRt": l["gst_rate"],
                          "CgstAmt": l["cgst"], "SgstAmt": l["sgst"], "IgstAmt": 0, "TotItemVal": l["amount"]})
        return {"Version": "1.1", "TranDtls": {"TaxSch": "GST", "SupTyp": "B2B"},
                "DocDtls": {"Typ": "INV", "No": inv["id"], "Dt": time.strftime("%d/%m/%Y", time.localtime(inv["ts"]))},
                "SellerDtls": SELLER,
                "BuyerDtls": {"Gstin": cust["gstin"], "LglNm": cust["name"], "Pos": "19", "Stcd": "19",
                              "Loc": "West Bengal"},
                "ItemList": items,
                "ValDtls": {"AssVal": round(sum(l["taxable"] for l in inv["lines"]), 2),
                            "CgstVal": round(sum(l["cgst"] for l in inv["lines"]), 2),
                            "SgstVal": round(sum(l["sgst"] for l in inv["lines"]), 2),
                            "TotInvVal": inv["amount"]},
                "PayDtls": {"Mode": "CREDIT" if inv["payment"] == "udhaar" else "CASH"}}

    # ---------- commit ----------
    def confirm_order(self, draft_id, user_words="", replaces_invoice=None):
        """Commit a draft. Needs the trader's explicit yes (user_words), unless the owner approved it."""
        t0 = time.perf_counter()
        res = self._confirm(draft_id, user_words, replaces_invoice)
        self._log("confirm_order", res["status"], res.get("invoice_id", res.get("message", draft_id)),
                  (time.perf_counter() - t0) * 1000)
        if res["status"] == "committed":
            t1 = time.perf_counter()
            inv = self.invoices[-1]
            ack = self.erp.post_invoice(self.einvoice_payload(inv))
            inv["erp"] = ack if ack["status"] == 201 else None
            res["erp"] = {"status": ack["status"], "ack_no": ack.get("ack_no")}
            if ack["status"] == 201:
                self._log("erp.post_invoice", "201 Created", f"{inv['id']} IRN {ack['irn'][:10]}…",
                          (time.perf_counter() - t1) * 1000)
            else:
                self._log("erp.post_invoice", f"{ack['status']} Rejected", ack.get("error", ""),
                          (time.perf_counter() - t1) * 1000)
        return res

    def _confirm(self, draft_id, user_words="", replaces_invoice=None):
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
        need = {}
        for l in d["lines"]:
            need[l["item"]] = need.get(l["item"], 0) + l["qty"]
        old = None
        if replaces_invoice:
            old = self._find_live_invoice(replaces_invoice)
            if old is None:
                return {"status": "error", "message": f"Invoice {replaces_invoice} to replace was not found or is already cancelled."}
        freed = {}
        for l in (old["lines"] if old else []):
            freed[l["item"]] = freed.get(l["item"], 0) + l["qty"]
        if any(q > self.items[ik]["stock"] + freed.get(ik, 0) for ik, q in need.items()):
            return {"status": "blocked", "message": "Stock changed; not enough now."}
        if old is not None:
            self._void(old)          # atomic swap: old invoice is cancelled only now, as the new one commits
        cust = self.customers[d["customer_id"]]
        for ik, q in need.items():
            self.items[ik]["stock"] -= q
        if d["payment"] == "udhaar":
            cust["due"] += d["amount"]
        glines = self._gst_lines(d["lines"])
        inv = {"id": f"INV-{next(self._inv):04d}", "customer_id": d["customer_id"], "lines": glines,
               "sig": d["sig"], "amount": d["amount"], "taxable": round(sum(l["taxable"] for l in glines), 2),
               "cgst": round(sum(l["cgst"] for l in glines), 2), "sgst": round(sum(l["sgst"] for l in glines), 2),
               "payment": d["payment"], "ts": time.time(), "void": False, "erp": None}
        self.invoices.append(inv)
        d["status"] = "committed"
        return {"status": "committed", "invoice_id": inv["id"], "customer": cust["name"],
                "total": inv["amount"], "gst_total": round(inv["cgst"] + inv["sgst"], 2),
                "new_outstanding": cust["due"], **({"replaced": old["id"]} if old else {})}

    def _void(self, inv):
        for l in inv["lines"]:
            self.items[l["item"]]["stock"] += l["qty"]
        if inv["payment"] == "udhaar":
            self.customers[inv["customer_id"]]["due"] -= inv["amount"]
        inv["void"] = True
        if inv.get("erp"):
            c = self.erp.cancel_invoice(inv["erp"]["irn"])
            self._log("erp.cancel_invoice", f"{c['status']} OK", inv["id"], 0.0)

    def _find_live_invoice(self, invoice_id):
        digits = "".join(str(unicodedata.digit(ch)) if ch.isdigit() else "" for ch in str(invoice_id))
        if not digits:
            return None
        want = f"INV-{int(digits):04d}"
        return next((i for i in self.invoices if not i["void"] and i["id"] == want), None)

    def undo_last_entry(self, invoice_id=None):
        """Void the last invoice, or a specific one if the trader names it (e.g. 'INV-0001' or '1')."""
        t0 = time.perf_counter()
        live = [i for i in self.invoices if not i["void"]]
        target, res = None, None
        if invoice_id:
            digits = "".join(str(unicodedata.digit(ch)) if ch.isdigit() else "" for ch in str(invoice_id))
            if digits:
                want = f"INV-{int(digits):04d}"
                target = next((i for i in live if i["id"] == want), None)
                if target is None:
                    res = {"status": "error", "message": f"{want} not found or already cancelled."}
            else:
                res = {"status": "error", "message": "I could not read the invoice number."}
        elif live:
            target = live[-1]
        else:
            res = {"status": "error", "message": "Nothing to undo."}
        if target is not None:
            self._void(target)
            res = {"status": "undone", "invoice_id": target["id"],
                   "customer": self.customers[target["customer_id"]]["name"], "amount": target["amount"]}
        self._log("undo_last_entry", res["status"], res.get("invoice_id", res.get("message", "")),
                  (time.perf_counter() - t0) * 1000)
        return res

    def _inv_row(self, i):
        return {"invoice_id": i["id"], "customer": self.customers[i["customer_id"]]["name"],
                "items": ", ".join(f"{l['qty']:g} bori {self.items[l['item']]['name']}" for l in i["lines"]),
                "total": i["amount"], "gst": round(i["cgst"] + i["sgst"], 2), "payment": i["payment"],
                "cancelled": i["void"]}

    def list_invoices(self, customer=None):
        """Invoices booked this session, optionally for one customer."""
        t0 = time.perf_counter()
        cid = None
        if customer:
            c = self.find_customer(customer)
            if c["status"] != "found":
                res = {"status": c["status"], "message": c.get("message", "Ask which customer.")}
                self._log("list_invoices", res["status"], str(customer), (time.perf_counter() - t0) * 1000)
                return res
            cid = c["customer_id"]
        rows = [self._inv_row(i) for i in self.invoices if cid is None or i["customer_id"] == cid]
        live = [r for r in rows if not r["cancelled"]]
        res = {"status": "ok", "count": len(rows), "invoices": rows, "total_value": sum(r["total"] for r in live)}
        self._log("list_invoices", "ok", f"{len(rows)} invoices", (time.perf_counter() - t0) * 1000)
        return res

    def customer_status(self, name):
        """Credit limit, outstanding, headroom and this session's orders for one customer."""
        t0 = time.perf_counter()
        c = self.find_customer(name)
        if c["status"] != "found":
            res = {"status": c["status"], "message": c.get("message", "Ask which customer.")}
        else:
            k = c["customer_id"]
            cu = self.customers[k]
            rows = [self._inv_row(i) for i in self.invoices if i["customer_id"] == k and not i["void"]]
            res = {"status": "ok", "customer": cu["name"], "language": cu["language"], "credit_limit": cu["limit"], "outstanding": cu["due"],
                   "headroom": cu["limit"] - cu["due"], "orders": rows}
        self._log("customer_status", res["status"], res.get("customer", str(name)), (time.perf_counter() - t0) * 1000)
        return res

    def gst_summary(self):
        """GST totals (taxable value, CGST, SGST) for live invoices, plus per-invoice GST."""
        t0 = time.perf_counter()
        live = [i for i in self.invoices if not i["void"]]
        res = {"status": "ok", "invoices": len(live),
               "taxable_value": round(sum(i["taxable"] for i in live), 2),
               "cgst": round(sum(i["cgst"] for i in live), 2), "sgst": round(sum(i["sgst"] for i in live), 2),
               "total_with_gst": round(sum(i["amount"] for i in live), 2),
               "per_invoice": [{"invoice_id": i["id"], "customer": self.customers[i["customer_id"]]["name"],
                                "total": i["amount"], "gst": round(i["cgst"] + i["sgst"], 2)} for i in live]}
        self._log("gst_summary", "ok", f"{len(live)} invoices", (time.perf_counter() - t0) * 1000)
        return res

    # ---------- bonus: spoken contributions -> structured notes and shareable drafts ----------
    NOTE_CATEGORIES = ("demand_signal", "complaint", "price_feedback", "payment_promise", "other")

    @staticmethod
    def _figures(text):
        """All whole-rupee figures >= 100 in a text (Latin, Bengali or Devanagari digits, any comma style)."""
        import re
        t = "".join(str(unicodedata.digit(ch, 0)) if ch.isdigit() else ch for ch in str(text))
        out = set()
        for m in re.finditer(r"\d[\d,]*(?:\.\d+)?", t):
            try:
                v = float(m.group().replace(",", ""))
            except ValueError:
                continue
            if v >= 100 and not 1900 <= v <= 2100:      # ignore small counts and years
                out.add(round(v))
        return out

    def _ledger_figures(self):
        s = set()
        live = [i for i in self.invoices if not i["void"]]
        for k, c in self.customers.items():
            s |= {c["limit"], c["due"], c["limit"] - c["due"], round(sum(i["amount"] for i in live if i["customer_id"] == k))}
        for i in self.invoices:
            s |= {round(i["amount"]), round(i["taxable"]), round(i["cgst"]), round(i["sgst"]), round(i["cgst"] + i["sgst"])}
        s |= {round(sum(i["amount"] for i in live)), round(sum(i["cgst"] + i["sgst"] for i in live))}
        for it in self.items.values():
            s |= {round(it["rate"]), round(it["stock"])}
        s |= {round(d["amount"]) for d in self.drafts.values()}
        return s

    def draft_message(self, customer, text, language=None, channel="whatsapp", purpose="reminder", trader_figures=None):
        """Save a message (composed by the agent in the recipient's language) as a DRAFT for the owner to send."""
        t0 = time.perf_counter()
        who = str(customer or "").strip()
        if who.lower() in ("owner", "supplier"):
            to, lang = who.title(), language or "Bengali"
        else:
            c = self.find_customer(who)
            if c["status"] != "found":
                res = {"status": c["status"], "message": c.get("message", "Ask which customer.")}
                self._log("draft_message", res["status"], who, (time.perf_counter() - t0) * 1000)
                return res
            to, lang = c["name"], language or c["language"]
        if to != "Supplier":                         # every figure in a customer/owner message must come from the ledger
            allowed = self._ledger_figures() | {round(float(x)) for x in (trader_figures or []) if str(x).replace(".", "", 1).isdigit()}
            bad = sorted(n for n in self._figures(text) if n not in allowed)
            if bad:
                res = {"status": "needs_correction",
                       "message": f"These figures are not in the ledger: {bad}. Rewrite using only exact figures from customer_status, "
                                  "list_invoices or gst_summary (or amounts the trader stated)."}
                self._log("draft_message", "needs_correction", f"unverified figures {bad}", (time.perf_counter() - t0) * 1000)
                return res
        msg = {"id": f"MSG-{next(self._msg):03d}", "to": to, "language": lang, "channel": str(channel or "whatsapp").lower(),
               "purpose": str(purpose or "message").lower(), "text": str(text or "")[:600], "status": "draft"}
        self.outbox.append(msg)
        res = {"status": "drafted", "id": msg["id"], "to": to, "language": lang, "channel": msg["channel"]}
        self._log("draft_message", "drafted", f"{msg['id']} to {to} ({lang})", (time.perf_counter() - t0) * 1000)
        return res

    def log_note(self, customer, category, text):
        """Capture a spoken remark (promise to pay, expected demand, complaint, price feedback) as a structured note."""
        t0 = time.perf_counter()
        cat = str(category or "other").lower().replace(" ", "_")
        cat = cat if cat in self.NOTE_CATEGORIES else "other"
        c = self.find_customer(customer) if customer else {"status": "none"}
        who = c["name"] if c["status"] == "found" else (str(customer) if customer else "General")
        note = {"id": f"NOTE-{len(self.notes) + 1:03d}", "customer": who, "category": cat, "text": str(text or "")[:300]}
        self.notes.append(note)
        self._log("log_note", "saved", f"{cat}: {who}", (time.perf_counter() - t0) * 1000)
        return {"status": "saved", "id": note["id"], "category": cat, "customer": who}

    def export_csv(self):
        """CSV exports of the ledger, stock, invoices and messages (accountant / Tally-import friendly, UTF-8 with BOM)."""
        import csv, io

        def make(header, rows):
            buf = io.StringIO()
            w = csv.writer(buf)
            w.writerow(header)
            w.writerows(rows)
            return "\ufeff" + buf.getvalue()
        led = [[c["name"], c["gstin"], c["language"], c["limit"], c["due"], c["limit"] - c["due"]] for c in self.customers.values()]
        stock = [[i["name"], i["hsn"], i["rate"], i["gst"], i["stock"]] for i in self.items.values()]
        inv = [[i["id"], time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(i["ts"])), self.customers[i["customer_id"]]["name"],
                self.customers[i["customer_id"]]["gstin"],
                "; ".join(f"{l['qty']:g} bori {self.items[l['item']]['name']} @{l['rate']:g}" for l in i["lines"]),
                i["taxable"], i["cgst"], i["sgst"], i["amount"], i["payment"], "cancelled" if i["void"] else "active",
                (i.get("erp") or {}).get("ack_no", ""), (i.get("erp") or {}).get("irn", "")] for i in self.invoices]
        msgs = [[m["id"], m["to"], m["language"], m["channel"], m["purpose"], m["status"], m["text"]] for m in self.outbox]
        return {"ledger.csv": make(["customer", "gstin", "language", "credit_limit", "outstanding", "headroom"], led),
                "stock.csv": make(["item", "hsn", "rate_incl_gst", "gst_percent", "stock_bori"], stock),
                "invoices.csv": make(["invoice_id", "date", "customer", "buyer_gstin", "items", "taxable_value", "cgst", "sgst", "total", "payment", "status", "erp_ack", "irn"], inv),
                "messages.csv": make(["id", "to", "language", "channel", "purpose", "status", "text"], msgs)}

    def get_summary(self):
        live = [i for i in self.invoices if not i["void"]]
        return {"invoices": len(live), "total_value": sum(i["amount"] for i in live),
                "pending_approvals": [d["id"] for d in self.drafts.values() if d["approval"] == "pending"],
                "orders_needing_owner_approval": sum(1 for d in self.drafts.values() if d["approval"] is not None),
                "stock": {v["name"]: v["stock"] for v in self.items.values()}}

    def tools(self):
        return {"find_customer": self.find_customer, "prepare_order": self.prepare_order,
                "request_approval": self.request_approval, "check_approval": self.check_approval,
                "confirm_order": self.confirm_order, "undo_last_entry": self.undo_last_entry,
                "list_invoices": self.list_invoices, "customer_status": self.customer_status,
                "gst_summary": self.gst_summary, "draft_message": self.draft_message, "log_note": self.log_note,
                "get_summary": self.get_summary}
