"""Classification regression tests.

Each case is a documented failure mode of real Indian SMS expense trackers: money recorded that never moved,
money moved that was not spending, or the wrong figure picked out of a message holding several. Messages are
synthetic, written to match the published shapes; account numbers and references are made up.
"""
from datetime import date

import pytest

from backend.importer import classify, parse_messages

TODAY = date(2026, 12, 20)


def parse(msg):
    return parse_messages(msg, today=TODAY)


def one(msg):
    r = parse(msg)
    assert len(r["items"]) == 1, r
    return r["items"][0]


def skipped(msg):
    r = parse(msg)
    assert r["items"] == [], r["items"]
    assert r["skipped"], "a skipped message must always say why"
    return r["skipped"][0]["reason"]


# ---------- money that never moved ----------
@pytest.mark.parametrize("msg", [
    "Rs 500.00 will be debited on 01-01-27 towards your NETFLIX mandate. Ref 700000000001",
    "Your SIP of Rs 5,000 is due on 05-Jan-27 for AXIS BLUECHIP FUND",
    "An e-mandate of Rs 1,199 is scheduled on your A/c XX1234 on 02-Jan-27",
])
def test_upcoming_payment_notices_never_become_transactions(msg):
    """A pre-notification is a warning about a future debit. Recording it invents an expense, and recording it
    again when the real debit arrives double-counts it."""
    assert "upcoming payment" in skipped(msg)


@pytest.mark.parametrize("msg", [
    "Txn of Rs 450.00 at SWIGGY failed. Any amount debited will be reversed within 3 working days.",
    "Your payment of Rs 1,200 to AMAZON was declined due to insufficient balance.",
    "UPI txn of Rs 99 could not be processed. Ref 700000000002",
])
def test_failed_payments_never_become_transactions(msg):
    assert "failed or cancelled" in skipped(msg)


def test_collect_requests_and_promos_and_otps_are_refused():
    assert "payment request" in skipped("RAHUL has requested Rs 500 via UPI collect request. Approve in your app.")
    assert "promotional" in skipped("Congratulations! You are pre-approved for an instant loan of Rs 5,00,000. Apply now!")
    assert "one-time password" in skipped("Your OTP is 482910 for a txn of Rs 2,000. Do not share it with anyone.")


# ---------- money that moved, but is not spending ----------
def test_atm_withdrawal_is_a_transfer_not_spending():
    """Cash out of your own account is not a purchase; counting it as one double-counts whatever the cash buys."""
    t = one("Rs 2,000.00 withdrawn at ATM SBI MADHAPUR on 12-12-26. Avl Bal Rs 15,000.00")
    assert (t["kind"], t["amount"], t["desc"]) == ("transfer", 2000.0, "ATM cash withdrawal")


@pytest.mark.parametrize("msg", [
    "Payment of Rs 12,500 received towards your Credit Card ending 4821 on 10-12-26",
    "Rs 12500.00 debited from A/c XX1234 on 10-12-26 towards Credit Card Payment. Ref 700000000003",
])
def test_credit_card_bill_payment_is_a_transfer(msg):
    """The card purchases were already recorded; counting the bill payment too doubles the month's spending."""
    t = one(msg)
    assert (t["kind"], t["amount"], t["desc"]) == ("transfer", 12500.0, "Credit card bill payment")


def test_transfers_are_excluded_from_spending_and_income():
    """A transfer must not be an expense or an income, so every total that filters on those two stays correct."""
    assert one("Rs 2,000 withdrawn at ATM on 12-12-26")["kind"] not in ("expense", "income")


# ---------- the right figure out of several ----------
def test_available_limit_on_a_card_message_is_not_the_amount():
    """Card messages carry 'Avl Lmt' (the remaining credit limit). Mistaking it for the amount records a
    huge phantom purchase."""
    t = one("INR 1,249.50 spent on HDFC Card **4821 at SWIGGY on 05-Dec-2026. Avl Lmt: INR 84,250.00")
    assert (t["amount"], t["kind"], t["desc"], t["cat"]) == (1249.5, "expense", "Swiggy", "Dining")


def test_available_balance_is_not_the_amount():
    t = one("Rs.349.00 debited from A/c XX4821 on 02-12-2026 to VPA swiggy@icici. Avl Bal Rs.18,240.55")
    assert t["amount"] == 349.0


def test_outstanding_figure_is_not_the_amount():
    t = one("INR 899.00 spent on ICICI Card XX1234 at BOOKMYSHOW on 03-Dec-2026. Total O/S INR 45,120.00")
    assert t["amount"] == 899.0


# ---------- direction ----------
def test_counterparty_credited_inside_a_debit_message_stays_a_debit():
    """ICICI writes 'A/c debited ...; MERCHANT credited.' A parser that just looks for 'credited' records
    the user's spending as income."""
    t = one("ICICI Bank Acct XX123 debited for Rs 250.00 on 15-Dec-26; SWIGGY credited. UPI:700000000004")
    assert (t["kind"], t["desc"]) == ("expense", "Swiggy")


def test_amount_without_a_currency_word_is_still_found():
    """SBI writes 'debited by 150.0' with no Rs/INR. Requiring a currency token loses the message silently."""
    t = one("Dear UPI user A/C X1234 debited by 150.0 on date 05Dec26 trf to CHAI POINT Refno 700000000005")
    assert (t["amount"], t["kind"], t["desc"]) == (150.0, "expense", "Chai Point")


def test_indian_lakh_grouping_is_read_correctly():
    t = one("Rs 1,23,456.78 debited from A/c XX1234 on 10-12-26 to VPA builder@ybl. Ref 700000000006")
    assert t["amount"] == 123456.78


# ---------- refunds ----------
def test_refund_is_income_with_a_clean_merchant_name():
    t = one("Refund of INR 599.00 from FLIPKART credited to HDFC Card xx4821 on 11-Dec-2026")
    assert (t["kind"], t["amount"], t["desc"]) == ("income", 599.0, "Flipkart")


def test_settled_reversal_is_not_treated_as_a_failure():
    t = one("Your txn of Rs 250.00 at ZOMATO has been reversed and credited to A/c XX1234 on 12-12-26")
    assert t["kind"] == "income" and t["amount"] == 250.0


# ---------- the classifier on its own ----------
def test_classify_returns_a_reason_for_everything_it_refuses():
    for msg in ["Rs 10 will be debited tomorrow", "payment failed", "Your OTP is 1234", "Pre-approved loan! Apply now"]:
        kind, label = classify(msg)
        assert kind not in ("payment", "transfer", "refund") and label, (msg, kind, label)


def test_a_plain_purchase_is_still_a_plain_purchase():
    assert classify("Sent Rs.479.86 From HDFC Bank A/C *0000 To Ploar Bear Madhapur On 14/12/26") == ("payment", "")
