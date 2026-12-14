"""Smart Import parser tests. Messages are synthetic, written to mimic common bank / UPI SMS styles."""
from datetime import date

from backend.importer import parse_messages

TODAY = date(2025, 12, 20)


def one(text, custom=None):
    r = parse_messages(text, custom, today=TODAY)
    assert len(r["items"]) == 1, r
    return r["items"][0]


def test_sbi_style_debit():
    t = one("Dear UPI user A/C X1234 debited by 450.00 on date 12Dec25 trf to SWIGGY Refno 534512345678. If not u? call 1800111109 for other services-call 1800112211-SBI")
    assert (t["kind"], t["amount"], t["date"], t["desc"], t["cat"], t["ref"]) == ("expense", 450.0, "2025-12-12", "Swiggy", "Dining", "534512345678")
    assert t["date_guessed"] is False


def test_icici_style_debit_merchant_after_semicolon():
    t = one("ICICI Bank Acct XX123 debited for Rs 1,250.00 on 12-Dec-25; ZOMATO credited. UPI:534512345679. Call 18002662 for dispute.")
    assert (t["kind"], t["amount"], t["date"], t["desc"], t["cat"]) == ("expense", 1250.0, "2025-12-12", "Zomato", "Dining")


def test_hdfc_style_multiline_message():
    t = one("Sent Rs.320.00\nFrom HDFC Bank A/C *1234\nTo UBER INDIA\nOn 12/12/25\nRef 534512345680")
    assert (t["kind"], t["amount"], t["date"], t["desc"], t["cat"]) == ("expense", 320.0, "2025-12-12", "Uber India", "Transport")


def test_vpa_handle_becomes_readable_name():
    t = one("Rs.89.00 debited from a/c **1234 on 03-12-25 to VPA bigbasket@okaxis (UPI Ref No 534512345681). Not you? Call 1800.")
    assert (t["desc"], t["cat"], t["date"]) == ("Bigbasket", "Groceries", "2025-12-03")


def test_credit_from_person_is_income():
    t = one("ICICI Bank Acct XX123 is credited with Rs 25,000.00 on 05-Dec-25 from RAHUL SHARMA. UPI:123456789012.")
    assert (t["kind"], t["amount"], t["desc"], t["cat"]) == ("income", 25000.0, "Rahul Sharma", "Other")


def test_salary_credit_with_by_wording():
    t = one("Rs 50000.00 credited to A/c XX1234 on 01-Dec-25 by ACME CORP SALARY. UPI Ref 123456789012")
    assert (t["kind"], t["amount"], t["desc"], t["date"]) == ("income", 50000.0, "Acme Corp Salary", "2025-12-01")


def test_balance_figure_is_never_the_amount():
    t = one("Rs 200.00 debited from A/c XX1234 on 03-12-25 to VPA chaicorner@ybl. Avl Bal Rs 12,345.00")
    assert t["amount"] == 200.0 and t["desc"] == "Chaicorner"
    t2 = one("Your A/c XX1234 Avl Bal Rs 9,999.00. Rs 75.00 debited on 04-12-25 to metro.")
    assert t2["amount"] == 75.0


def test_otp_and_noise_are_skipped_and_reported():
    r = parse_messages("Your OTP is 482910. Do not share it with anyone.\n\nGet 20% off on loans! Visit our branch today.", today=TODAY)
    assert r["items"] == [] and len(r["skipped"]) == 2


def test_multiple_messages_and_batch_duplicates():
    text = ("Rs 100.00 debited from A/c XX1 on 10-12-25 to VPA amazon@apl. UPI Ref 111111111111\n\n"
            "Rs 100.00 debited from A/c XX1 on 10-12-25 to VPA amazon@apl. UPI Ref 111111111111\n\n"
            "Rs 55.50 debited from A/c XX1 on 11-12-25 to VPA netflix@ybl. UPI Ref 222222222222")
    r = parse_messages(text, today=TODAY)
    assert [(i["desc"], i["amount"], i["cat"]) for i in r["items"]] == [("Amazon", 100.0, "Shopping"), ("Netflix", 55.5, "Entertainment")]
    assert len(r["skipped"]) == 1 and "Duplicate" in r["skipped"][0]["reason"]


def test_one_message_per_line_without_blank_lines():
    text = ("Rs 10.00 debited from A/c XX1 on 10-12-25 to VPA a1@ybl. UPI Ref 333333333331\n"
            "Rs 20.00 debited from A/c XX1 on 11-12-25 to VPA b2@ybl. UPI Ref 333333333332")
    assert [i["amount"] for i in parse_messages(text, today=TODAY)["items"]] == [10.0, 20.0]


def test_missing_date_defaults_to_today_and_is_flagged():
    t = one("Rs 60.00 debited from A/c XX1 to VPA tea@ybl. UPI Ref 444444444444")
    assert t["date"] == "2025-12-20" and t["date_guessed"] is True


def test_users_custom_category_is_suggested():
    t = one("Rs 640.00 debited from A/c XX1 on 10-12-25 to VPA petsworld@ybl. UPI Ref 555555555555", custom=["Pets"])
    assert t["cat"] == "Pets"


def test_amount_formats():
    assert one("INR 1,234.50 debited from A/c XX1 on 10-12-25 to shop. Ref 666666666666")["amount"] == 1234.5
    assert one("₹99 paid to Chai Point on 10/12/2025 UPI Ref 777777777777")["amount"] == 99.0


def test_limits_and_empty_input():
    assert parse_messages("", today=TODAY) == {"items": [], "skipped": []}
    many = "\n\n".join(f"Rs {i + 1}.00 debited to shop{i}. Ref 9{i:011d}" for i in range(300))
    assert len(parse_messages(many, today=TODAY)["items"]) <= 200


def test_real_hdfc_multiline_with_helpline_footer():
    """Real-world HDFC format (account digits and ref masked): the 'UPI to <helpline number>' footer must not become the merchant."""
    msg = "Sent Rs.479.86\nFrom HDFC Bank A/C *0000\nTo Ploar Bear Madhapur\nOn 14/12/26\nRef 600000000000\nNot You?\nCall 18002586161/SMS BLOCK UPI to 7308080808"
    r = parse_messages(msg, today=date(2026, 12, 14))
    assert len(r["items"]) == 1 and r["skipped"] == []
    t = r["items"][0]
    assert (t["kind"], t["amount"], t["date"], t["desc"], t["cat"], t["ref"]) == ("expense", 479.86, "2026-12-14", "Ploar Bear Madhapur", "Other", "600000000000")