from backend import KhataBackend


def fresh():
    return KhataBackend()


def test_happy_path_credit_ok():
    b = fresh()
    r = b.prepare_order("Sharma ji", "chawal", 10, "bori", payment="udhaar")
    assert r["status"] == "ready_to_confirm" and r["amount"] == 19500
    c = b.confirm_order(r["draft_id"], "haan")
    assert c["status"] == "committed" and b.items["rice"]["stock"] == 170
    assert b.customers["C002"]["due"] == 39500


def test_credit_breach_needs_owner_then_commits():
    b = fresh()
    r = b.prepare_order("Rahim bhai", "rice", 25, "bori", payment="udhaar")
    assert r["status"] == "needs_approval" and "credit_limit_exceeded" in r["reasons"]
    assert r["amount"] == 48750 and r["credit_detail"]["headroom"] == 15000
    assert b.confirm_order(r["draft_id"], "haan")["status"] == "awaiting_approval"
    assert b.request_approval(r["draft_id"])["status"] == "pending_owner"
    assert b.confirm_order(r["draft_id"])["status"] == "awaiting_approval"
    assert b.owner_decision(r["draft_id"], True)["status"] == "approved"
    assert b.confirm_order(r["draft_id"])["status"] == "committed"


def test_owner_rejects():
    b = fresh()
    r = b.prepare_order("Rahim", "rice", 25)
    b.request_approval(r["draft_id"])
    b.owner_decision(r["draft_id"], False)
    assert b.confirm_order(r["draft_id"])["status"] == "rejected"
    assert b.items["rice"]["stock"] == 180


def test_spoken_correction_makes_it_fit():
    b = fresh()
    first = b.prepare_order("Rahim", "rice", 25)
    assert first["status"] == "needs_approval"
    second = b.prepare_order("Rahim", "rice", 7)       # "nahi nahi, 7 bori"
    assert second["status"] == "ready_to_confirm"


def test_bengali_and_hindi_names_and_items():
    b = fresh()
    assert b.find_customer("রহিম ভাইকে")["customer_id"] == "C001"
    assert b.find_customer("रहीम भाई")["customer_id"] == "C001"
    assert b.find_customer("शर्मा जी")["customer_id"] == "C002"
    r = b.prepare_order("দাস বাবু", "চাল", 5, "বস্তা", payment="বাকি")
    assert r["status"] == "ready_to_confirm"
    r = b.prepare_order("दास", "चावल", 5, "बोरी", payment="उधार")
    assert r["status"] == "ready_to_confirm"


def test_unknown_and_ambiguous_customer():
    b = fresh()
    assert b.find_customer("Gupta")["status"] == "not_found"
    r = b.prepare_order("Gupta", "rice", 5)
    assert r["status"] == "needs_clarification" and "customer_not_found" in r["reasons"]


def test_noise_misheard_quantity_is_reasked():
    b = fresh()
    r = b.prepare_order("Das", "rice", 2500)
    assert r["status"] == "needs_clarification" and "quantity_outlier" in r["reasons"]
    r = b.prepare_order("Das", "rice", 0)
    assert "invalid_quantity" in r["reasons"]


def test_insufficient_stock_blocked():
    b = fresh()
    r = b.prepare_order("Sharma", "rice", 190, payment="cash")
    assert r["status"] == "blocked"


def test_price_outlier_needs_approval():
    b = fresh()
    r = b.prepare_order("Das", "rice", 5, rate=1200, payment="cash")
    assert r["status"] == "needs_approval" and "price_outlier" in r["reasons"]


def test_duplicate_detection():
    b = fresh()
    r = b.prepare_order("Das", "sugar", 4, payment="cash")
    b.confirm_order(r["draft_id"], "yes")
    dup = b.prepare_order("Das", "sugar", 4, payment="cash")
    assert dup["status"] == "needs_clarification" and "possible_duplicate" in dup["reasons"]
    ok = b.prepare_order("Das", "sugar", 4, payment="cash", allow_duplicate=True)
    assert ok["status"] == "ready_to_confirm"


def test_undo_restores_stock_and_ledger():
    b = fresh()
    r = b.prepare_order("Sharma", "atta", 10)
    b.confirm_order(r["draft_id"], "হ্যাঁ")
    assert b.items["atta"]["stock"] == 80 and b.customers["C002"]["due"] == 36500
    assert b.undo_last_entry()["status"] == "undone"
    assert b.items["atta"]["stock"] == 90 and b.customers["C002"]["due"] == 20000
    assert b.undo_last_entry()["status"] == "error"


def test_undo_specific_invoice():
    b = fresh()
    r1 = b.prepare_order("Das", "rice", 1, payment="cash")
    b.confirm_order(r1["draft_id"], "yes")
    r2 = b.prepare_order("Das", "rice", 2, payment="cash")
    b.confirm_order(r2["draft_id"], "yes")
    out = b.undo_last_entry("0001")
    assert out["status"] == "undone" and out["invoice_id"] == "INV-0001"
    assert b.items["rice"]["stock"] == 178            # only INV-0001 (1 bori) restored
    assert b.undo_last_entry("INV-0001")["status"] == "error"
    assert b.undo_last_entry("\u09e6\u09e6\u09e6\u09e8")["invoice_id"] == "INV-0002"   # Bengali digits


def test_multi_item_order_and_gst_einvoice():
    b = fresh()
    items = [{"item": "rice", "quantity": 10}, {"item": "atta", "quantity": 5}]
    r = b.prepare_order("Sharma", items=items, payment="cash")
    assert r["status"] == "ready_to_confirm" and r["amount"] == 19500 + 8250 and r["lines"] == 2
    c = b.confirm_order(r["draft_id"], "haan")
    assert c["status"] == "committed" and c["erp"]["status"] == 201
    assert b.items["rice"]["stock"] == 170 and b.items["atta"]["stock"] == 85
    inv = b.invoices[-1]
    p = b.einvoice_payload(inv)
    v = p["ValDtls"]
    assert v["TotInvVal"] == 27750 and abs(v["AssVal"] + v["CgstVal"] + v["SgstVal"] - 27750) < 0.05
    assert len(p["ItemList"]) == 2 and p["ItemList"][0]["HsnCd"] == "1006"
    it = p["ItemList"][0]
    assert abs(it["UnitPrice"] * it["Qty"] - it["AssAmt"]) < 0.1 and it["TotItemVal"] == 19500
    assert any(t["tool"] == "erp.post_invoice" for t in b.trail)


def test_multi_item_credit_breach_and_undo_restores_all_lines():
    b = fresh()
    r = b.prepare_order("Rahim", items=[{"item": "rice", "quantity": 5}, {"item": "sugar", "quantity": 5}])
    assert r["status"] == "needs_approval" and "credit_limit_exceeded" in r["reasons"]
    b.request_approval(r["draft_id"]); b.owner_decision(r["draft_id"], True)
    assert b.confirm_order(r["draft_id"])["status"] == "committed"
    assert b.items["rice"]["stock"] == 175 and b.items["sugar"]["stock"] == 55
    assert b.undo_last_entry()["status"] == "undone"
    assert b.items["rice"]["stock"] == 180 and b.items["sugar"]["stock"] == 60
    assert b.customers["C001"]["due"] == 35000


def test_stock_checked_across_lines():
    b = fresh()
    r = b.prepare_order("Sharma", items=[{"item": "rice", "quantity": 100}, {"item": "chawal", "quantity": 90}], payment="cash")
    assert r["status"] == "blocked"


def test_atomic_amend_replaces_invoice():
    b = fresh()
    r1 = b.prepare_order("Sharma", "sugar", 10)
    b.confirm_order(r1["draft_id"], "haan")                         # INV-0001, 10 bori
    r2 = b.prepare_order("Sharma", "sugar", 8)                      # old still live until new is confirmed
    assert not b.invoices[0]["void"]
    c = b.confirm_order(r2["draft_id"], "haan", replaces_invoice="INV-0001")
    assert c["status"] == "committed" and c["replaced"] == "INV-0001"
    assert b.invoices[0]["void"] and b.items["sugar"]["stock"] == 52
    assert b.customers["C002"]["due"] == 20000 + 17200
    r3 = b.prepare_order("Sharma", "sugar", 1)
    assert b.confirm_order(r3["draft_id"], "haan", replaces_invoice="INV-0099")["status"] == "error"


def test_read_tools_answer_questions():
    b = fresh()
    r = b.prepare_order("Das", items=[{"item": "rice", "quantity": 2}, {"item": "atta", "quantity": 1}], payment="cash")
    b.confirm_order(r["draft_id"], "yes")
    li = b.list_invoices()
    assert li["count"] == 1 and li["total_value"] == 5550
    assert b.list_invoices("Das")["count"] == 1 and b.list_invoices("Sharma")["count"] == 0
    cs = b.customer_status("Rahim")
    assert cs["headroom"] == 15000 and cs["orders"] == []
    g = b.gst_summary()
    assert g["total_with_gst"] == 5550 and abs(g["taxable_value"] + g["cgst"] + g["sgst"] - 5550) < 0.05
    assert "orders_needing_owner_approval" in b.get_summary()


def test_gstin_validation_and_erp_rejection():
    from backend import valid_gstin, seed_customers, SELLER
    assert valid_gstin("27AAPFU0939F1ZV")                       # published sample
    assert not valid_gstin("27AAPFU0939F1ZX") and not valid_gstin("hello")
    assert all(valid_gstin(c["gstin"]) for c in seed_customers().values()) and valid_gstin(SELLER["Gstin"])
    b = fresh()
    b.customers["C002"]["gstin"] = "19AAACS2222B1Z0"          # corrupt the buyer GSTIN
    r = b.prepare_order("Sharma", "rice", 1, payment="cash")
    c = b.confirm_order(r["draft_id"], "yes")
    assert c["status"] == "committed" and c["erp"]["status"] == 400
    assert any(t["tool"] == "erp.post_invoice" and "Rejected" in t["status"] for t in b.trail)


def test_csv_seed_messages_notes_and_export():
    b = fresh()
    assert b.customers["C001"]["name"] == "Rahim Traders" and b.customers["C001"]["language"] == "Bengali"
    assert b.items["rice"]["stock"] == 180 and b.items["rice"]["hsn"] == "1006"
    d = b.draft_message("Rahim", "নমস্কার, আপনার বকেয়া ₹35,000।", purpose="payment reminder")
    assert d["status"] == "drafted" and d["language"] == "Bengali" and b.outbox[0]["status"] == "draft"
    assert b.draft_message("owner", "Today's summary", language="English")["to"] == "Owner"
    assert b.draft_message("Nobody Ltd", "hi")["status"] == "not_found"
    n = b.log_note("Das", "demand signal", "Needs 40 bori rice next week")
    assert n["category"] == "demand_signal" and b.log_note("Das", "weird", "x")["category"] == "other"
    r = b.prepare_order("Das", "rice", 1, payment="cash"); b.confirm_order(r["draft_id"], "yes")
    files = b.export_csv()
    assert set(files) == {"ledger.csv", "stock.csv", "invoices.csv", "messages.csv"}
    assert "INV-0001" in files["invoices.csv"] and "Das Stores" in files["invoices.csv"] and files["ledger.csv"].startswith("\ufeff")


def test_draft_figures_are_verified_against_ledger():
    b = fresh()
    ok = b.draft_message("Rahim", "নমস্কার, আপনার বকেয়া ৩৫,০০০ টাকা। অনুগ্রহ করে পরিশোধ করুন।")
    assert ok["status"] == "drafted"
    ok2 = b.draft_message("Rahim", "आपका बकाया ₹35,000 है, लिमिट ₹50,000 है।")
    assert ok2["status"] == "drafted"
    bad = b.draft_message("Rahim", "Your outstanding is Rs 36,000.")
    assert bad["status"] == "needs_correction" and len(b.outbox) == 2
    assert b.draft_message("Rahim", "Please pay Rs 20,000 by Friday.", trader_figures=[20000])["status"] == "drafted"
    assert b.draft_message("supplier", "Please send 250 bori rice.")["status"] == "drafted"
    assert b.draft_message("Rahim", "Meeting on 12 December 2026, dues 35,000.")["status"] == "drafted"


def test_garbage_or_echo_cannot_commit():
    b = fresh()
    r = b.prepare_order("Sharma", "rice", 10)
    for words in ["", "Sharma Kirana, Dasbodi Chhap", "Sharma Kirana", "nahi nahi", "haan nahi", "না"]:
        assert b.confirm_order(r["draft_id"], words)["status"] == "needs_yes", words
    assert b.items["rice"]["stock"] == 180
    for words in ["haan", "Haan ji", "हाँ", "ठीक है", "হ্যাঁ", "ঠিক আছে", "yes please"]:
        b2 = fresh()
        r2 = b2.prepare_order("Sharma", "rice", 10)
        assert b2.confirm_order(r2["draft_id"], words)["status"] == "committed", words


def test_trail_records_every_call_with_latency():
    b = fresh()
    b.prepare_order("Das", "rice", 1)
    assert b.trail and all("ms" in t for t in b.trail)


if __name__ == "__main__":
    import traceback
    tests = [(n, f) for n, f in sorted(globals().items()) if n.startswith("test_") and callable(f)]
    failed = 0
    for name, fn in tests:
        try:
            fn()
            print(f"PASS  {name}")
        except Exception:
            failed += 1
            print(f"FAIL  {name}")
            traceback.print_exc()
    print(f"\n{len(tests) - failed}/{len(tests)} passed")
    raise SystemExit(1 if failed else 0)
