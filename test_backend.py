from backend import KhataBackend


def fresh():
    return KhataBackend()


def test_happy_path_credit_ok():
    b = fresh()
    r = b.prepare_order("Sharma ji", "chawal", 10, "bori", payment="udhaar")
    assert r["status"] == "ready_to_confirm" and r["amount"] == 19500
    c = b.confirm_order(r["draft_id"], "haan")
    assert c["status"] == "committed" and c["stock_left"] == 170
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
