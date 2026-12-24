"""Reading raw bank exports and invoice lists: offline rules, no network, no AI."""
from __future__ import annotations

import io
import socket
from pathlib import Path

import openpyxl
import pytest

from settlebot.importer import analyse, parse_amount, parse_date, read_tables

FILES = Path(__file__).resolve().parent / "fixtures" / "imports"
STATEMENTS = ["statement_withdrawal_deposit.xls", "statement_drcr_semicolon.csv", "statement_signed_two_sheets.xlsx",
              "statement_html_disguised.xls", "statement_unicode_text.txt", "statement_no_header.csv"]
OUT_LINES = [("2026-10-03", "RAZ*SWIGGY BLR", 1240.0), ("2026-10-07", "AWS EMEA", 18500.0),
             ("2026-10-07", "AWS EMEA", 18500.0), ("2026-10-09", "PAYTM*SHARMA TRD", 4000.0),
             ("2026-10-22", "POS CAFÉ COFFEE DAY PUNE", 860.5)]


def read(name, choices=None, known=None):
    data = (FILES / name).read_bytes()
    return analyse(read_tables(data, name), name, choices, known)


@pytest.mark.parametrize("name", STATEMENTS)
def test_every_layout_gives_the_same_money_out_lines(name):
    r = read(name)
    assert r.kind == "bank_line" and not r.problems
    assert [(ln["date"], ln["description"], ln["amount_inr"]) for ln in r.lines] == OUT_LINES
    assert r.money_in == 2                       # the salary credit and the refund are left out
    assert all(ln["source"]["file"] == name and ln["source"]["row"] >= 1 for ln in r.lines)


def test_account_details_above_and_totals_below_the_table_are_skipped():
    r = read("statement_withdrawal_deposit.xls")
    assert r.header_row == 7 and r.mapping["amount"] is None          # "Value Dt" is not an amount
    reasons = {s["reason"] for s in r.skipped}
    assert reasons == {"Opening, closing or total row"}
    assert r.lines[0]["source"]["row"] == 9 and r.lines[0]["reference"] == "0004410"


def test_the_transactions_sheet_is_chosen_over_a_summary_sheet():
    r = read("statement_signed_two_sheets.xlsx")
    assert r.sheet == "Transactions" and r.header_row == 4 and r.amount_mode == "signed"
    assert [s["name"] for s in r.sheets] == ["Summary", "Transactions"]


def test_month_first_dates_are_detected_and_unclear_order_is_flagged():
    assert read("statement_unicode_text.txt").day_first is False
    r = read("statement_ambiguous_dates.csv")
    assert r.day_first is True and r.day_first_certain is False
    assert any("day-first or month-first" in n for n in r.notes)
    us = read("statement_ambiguous_dates.csv", {"day_first": False})
    assert [ln["date"] for ln in us.lines] == ["2026-03-04", "2026-05-04", "2026-09-04"]


def test_columns_are_found_from_the_numbers_when_there_is_no_header():
    r = read("statement_no_header.csv")
    assert r.header_row is None and r.amount_mode == "signed"
    assert r.columns[r.mapping["balance"]]["letter"] == "D" and r.columns[r.mapping["amount"]]["letter"] == "C"


def test_a_persons_column_choice_is_used():
    r = read("statement_withdrawal_deposit.xls")
    m = dict(r.mapping)
    m["description"] = m["reference"]            # pick the reference column as the description
    edited = read("statement_withdrawal_deposit.xls", {"mapping": m})
    assert edited.lines[0]["description"] == "0004410"
    missing = read("statement_withdrawal_deposit.xls", {"mapping": {**m, "debit": None}})
    assert missing.problems and not missing.lines


def test_invoice_register_fills_a_missing_vendor_id_only_on_an_exact_name():
    known = {"VRL LOGISTICS": "V001", "TCI EXPRESS": "V002"}
    r = read("invoice_register.xlsx", known=known)
    assert r.kind == "invoice" and len(r.lines) == 4
    first, last = r.lines[0], r.lines[3]
    assert first["vendor_id"] == "V001" and first["bank_account"] == {
        "account_number": "50100123450001", "ifsc": "HDFC0000123", "name": None}
    assert last["vendor_id"] == "V001" and last["source"]["vendor_id_from_name"] is True
    assert read("invoice_register.xlsx").lines[3]["vendor_id"] is None    # no master: left empty, never guessed


@pytest.mark.parametrize("text,value,marker", [
    ("₹1,23,456.00", 123456.0, None), ("Rs. 4,000", 4000.0, None), ("(500.25)", -500.25, None),
    ("500-", -500.0, None), ("-1,240.00", -1240.0, None), ("1,240.00 Dr", 1240.0, "DR"), ("75 CR", 75.0, "CR"),
    ("INR 18,500", 18500.0, None), (860.5, 860.5, None), ("", None, None), ("-", None, None), ("abc", None, None),
])
def test_amounts(text, value, marker):
    assert parse_amount(text) == (value, marker)


@pytest.mark.parametrize("text,day_first,iso", [
    ("03/10/26", True, "2026-10-03"), ("03/10/2026", False, "2026-03-10"), ("03-Oct-2026", True, "2026-10-03"),
    ("3 October 2026", True, "2026-10-03"), ("Oct 3, 2026", True, "2026-10-03"), ("2026-10-03 10:42:00", True, "2026-10-03"),
    ("03.10.2026", True, "2026-10-03"), ("20261003", True, "2026-10-03"), (46298, True, "2026-10-03"),
    ("31/02/2026", True, None), ("Total", True, None), ("", True, None),
])
def test_dates(text, day_first, iso):
    assert parse_date(text, day_first) == iso


def test_reading_files_never_touches_the_network(monkeypatch):
    def no_network(*a, **k):
        raise AssertionError("the importer must work offline")
    monkeypatch.setattr(socket, "socket", no_network)
    monkeypatch.setattr(socket, "create_connection", no_network)
    for p in FILES.iterdir():
        read(p.name)


def test_invoice_register_reads_the_vendor_gstin_column():
    csv = (b"Bill No,Supplier,Supplier GSTIN,Bill Date,Taxable Value,GST Amount,Bill Amount\n"
           b"TF-1,Tarangini Freight Private Limited,29 aaect 4821 k1z1,05/10/2026,40000,7200,47200\n"
           b"TF-2,Tarangini Freight Private Limited,,06/10/2026,1000,180,1180\n")
    r = analyse(read_tables(csv, "bills.csv"), "bills.csv", known_vendors={"TARANGINI FREIGHT": "V101"})
    assert r.kind == "invoice" and not r.problems
    assert r.mapping["gstin"] == 2 and r.mapping["amount"] == 6 and r.mapping["vendor_name"] == 1
    assert r.lines[0]["gstin"] == "29 aaect 4821 k1z1" and r.lines[0]["amount_inr"] == 47200
    assert "gstin" not in r.lines[1]                     # an empty cell adds nothing


def test_gst_amount_is_not_read_as_a_gstin():
    csv = (b"Invoice No,Vendor Code,Invoice Date,GST Amount,Invoice Amount\n"
           b"A-1,V101,05/10/2026,180,1180\n")
    r = analyse(read_tables(csv, "bills.csv"), "bills.csv")
    assert r.mapping.get("gstin") is None and r.mapping["amount"] == 4


def test_a_gstr2b_download_is_read_as_a_list_of_bills():
    """A GSTR-2B from the GST portal, the usual source of supplier GSTINs, was read as a bank statement. Its header takes
    two rows ("Invoice Details" over "Invoice number", "Invoice Date"…, with "GSTIN of supplier" and "Trade/Legal name"
    merged down), so no single row had both an invoice number and a vendor heading, and "Trade/Legal name" matched no
    vendor heading at all."""
    known = {"VRL LOGISTICS": "V001", "TCI EXPRESS": "V002"}
    r = read("gstr2b_october.xlsx", known=known)
    assert r.kind == "invoice" and r.sheet == "B2B" and r.header_row == 5 and not r.problems
    # The whole invoice value is the amount: not the taxable value, and not a tax column under "Tax Amount".
    assert {f: c for f, c in r.mapping.items() if c is not None} == {
        "gstin": 0, "vendor_name": 1, "invoice_no": 2, "date": 4, "amount": 5}
    assert [c["header"] for c in r.columns[:6]] == ["GSTIN of supplier", "Trade/Legal name", "Invoice number",
                                                    "Invoice type", "Invoice Date", "Invoice Value(₹)"]
    assert [(ln["invoice_no"], ln["vendor_id"], ln["date"], ln["amount_inr"]) for ln in r.lines] == [
        ("VRL/26-27/0412", "V001", "2026-10-05", 56640.0), ("TCI/7781", "V002", "2026-10-06", 14600.0),
        ("SGT-55", None, "2026-10-21", 23600.0)]
    assert [ln["gstin"][:2] for ln in r.lines] == ["29", "06", "27"]
    assert any("two rows (4 and 5)" in n for n in r.notes)
    # TCI/7781 is on two rows, one per tax rate, each with the whole value: one bill, and the preview says so.
    assert [(s["row"], s["reason"]) for s in r.skipped] == [(8, "Same invoice as row 7, at another tax rate")]
    assert any(n.startswith("1 invoice is listed once per tax rate") for n in r.notes)
    # A person who picks either header row gets the same reading.
    for row in (4, 5):
        again = read("gstr2b_october.xlsx", {"header_row": row}, known)
        assert again.header_row == 5 and again.lines == r.lines


def test_the_portals_current_gstr2b_layout_is_read_from_its_b2b_sheet():
    """On the portal's real layout the B2B sheet was never chosen: B2BA (amendments) and B2B(Rejected) have a Remarks
    column too, so each matched one more field. A month's bills were read as its amendments, or as "no lines"."""
    known = {"VRL LOGISTICS": "V001", "TCI EXPRESS": "V002"}
    r = read("gstr2b_v1_1.xlsx", known=known)
    assert r.sheet == "B2B" and r.kind == "invoice" and r.header_row == 6 and not r.problems
    assert [(ln["invoice_no"], ln["vendor_id"], ln["date"], ln["amount_inr"]) for ln in r.lines] == [
        ("VRL/26-27/0412", "V001", "2026-10-05", 56640.0), ("SGT-55", None, "2026-10-21", 35400.0)]
    assert any("Amended and rejected invoices" in n and "not read" in n for n in r.notes)
    # A person may still pick another sheet. An amendment is then the revised invoice, not the original one's number and
    # date beside the revised value.
    r = read("gstr2b_v1_1.xlsx", {"sheet": "B2BA"}, known)
    assert [(ln["invoice_no"], ln["date"], ln["amount_inr"]) for ln in r.lines] == [("TCI/7001-R", "2026-09-04", 11800.0)]
    assert len(read("gstr2b_v1_1.xlsx", {"sheet": "B2B(Rejected)"}, known).lines) == 5


def test_a_sheet_called_b2b_in_another_workbook_is_not_special():
    from settlebot.importer import Sheet
    bills = [["Invoice No", "Vendor Name", "Date", "Amount"], ["A-1", "VRL Logistics", "05/10/2026", "100"]]
    sheets = [Sheet("B2B", [["Contact", "City"], ["Asha", "Pune"]]), Sheet("Bills", bills)]
    assert analyse(sheets, "x.xlsx").sheet == "Bills"


def test_a_header_on_two_rows_is_read_as_one():
    csv = (b"Date,Narration,Amount (INR),,Balance\n"
           b",,Withdrawal,Deposit,\n"
           b"03/10/2026,RAZ*SWIGGY BLR,1240.00,,123760.00\n"
           b"05/10/2026,NEFT CR-EXAMPLE TRADERS,,50000.00,173760.00\n"
           b"07/10/2026,AWS EMEA,18500.00,,155260.00\n")
    r = analyse(read_tables(csv, "s.csv"), "s.csv")
    assert r.kind == "bank_line" and r.header_row == 2 and r.amount_mode == "debit_column" and not r.skipped
    assert [(ln["description"], ln["amount_inr"]) for ln in r.lines] == [("RAZ*SWIGGY BLR", 1240.0), ("AWS EMEA", 18500.0)]
    assert r.money_in == 1                       # the deposit column is known, so the credit is left out as money in


def bills(text, choices=None):
    return analyse(read_tables(text.encode(), "bills.csv"), "bills.csv", choices)


def paid(r):
    return [(ln["invoice_no"], ln["amount_inr"]) for ln in r.lines]


HEAD = "Bill No,Bill Date,Party Name,"


def test_debit_notes_are_told_from_bills_by_a_person():
    """The Dr or Cr on the amount was thrown away, so a debit note, which reduces what is owed, was payable as a bill.
    Bills are Cr in a supplier's account and Dr in a purchase register, so SettleBot asks which they are here."""
    ledger = (HEAD + 'Amount\nB-1,13/10/2026,VRL Logistics,"48,000.00 Cr"\nDN-7,14/10/2026,VRL Logistics,"5,000.00 Dr"\n'
              "DN-8,14/10/2026,VRL Logistics,10 Dr\n,,Total,47990 Cr\n")
    r = bills(ledger)
    assert not r.lines and "Choose which rows are the bills" in r.problems[0] and r.amount_mode == "bills_ask"
    r = bills(ledger, {"amount_mode": "bills_cr"})
    assert paid(r) == [("B-1", 48000.0)] and not r.problems
    assert [x["reason"] for x in r.skipped].count("Marked Dr, so not a bill") == 2
    # In a column of its own, in a purchase register; a row without a marker is a bill.
    register = "Voucher No,Date,Supplier,Amount,Dr/Cr\n1,13/10/2026,A,100,Dr\n2,13/10/2026,B,200,\n3,14/10/2026,B,50,Cr\n"
    assert not bills(register).lines
    assert paid(bills(register, {"amount_mode": "bills_dr"})) == [("1", 100.0), ("2", 200.0)]
    # The same marker on every bill leaves nothing to ask, whatever the total row says.
    r = bills(HEAD + "Amount\nB-1,13/10/2026,V,10 Dr\nB-2,13/10/2026,V,20 Dr\n,,Total,30 Cr\n")
    assert len(r.lines) == 2 and not r.problems and r.amount_mode is None
    # A "Type" column that says something else is not a marker.
    assert bills("Bill No,Type,Bill Date,Party Name,Amount\nB-1,Regular,13/10/2026,V,10\n").mapping["drcr"] is None


@pytest.mark.parametrize("columns, values, pays", [
    ("Amount,CGST,SGST,Total", "100,9,9,118", 118), ("Value,Input CGST,Input SGST,Gross Total", "100,9,9,118", 118),
    ("Sub Total,GST,Invoice Amt", "100,18,118", 118), ("Amount,GST,Total with GST", "100,18,118", 118),
    ("Taxable Value,Tax Amount,Total GST,Invoice Value", "100,18,18,118", 118),
    ("Taxable Value,IGST,Round Off,Bill Amount", "100,17.6,0.4,118", 118),
    # Not amounts, or the same amount twice.
    ("Total Items,Bill Amt", "3,118", 118), ("Bill Amt,Outstanding Days", "118,45", 118), ("Amount,Total", "118,118", 118),
    ("Invoice Amount,Paid", "118,0", 118), ("Amount with GST", "118", 118), ("Total Amount (GST Incl.)", "118", 118),
])
def test_the_whole_bill_is_paid_when_the_sums_prove_it(columns, values, pays):
    """A plain "Amount" beat "Total", so a bill was paid without its GST."""
    r = bills(f"{HEAD}{columns}\nB-1,13/10/2026,VRL Logistics,{values}\n")
    assert paid(r) == [("B-1", float(pays))] and not r.problems


@pytest.mark.parametrize("columns, values, names", [
    ("Bill Amount,TDS,Net Payable", "1000,20,980", "'Bill Amount', 'Net Payable'"),
    ("Bill Amount,TDS,Net Amount after TDS", "1000,20,980", "'Net Amount after TDS'"),
    ("Currency,Invoice Amount,Amount (INR)", "USD,1200,112015", "'Amount (INR)'"),
    ("Invoice Amount,Total Paid", "118,50", "'Total Paid'"), ("Total,Balance", "118,0", "'Balance'"),
    ("Amount,CGST,SGST,Total", "100,9,9,120", "'Total'"), ("Amount,Discount,Total", "100,10,90", "'Total'"),
    ("Taxable Value,CGST", "100,9", "'Taxable Value', is before tax"),
])
def test_a_person_chooses_when_the_file_has_several_amounts(columns, values, names):
    """TDS, part payments or two currencies: a wrong guess would pay the wrong amount, so nothing is guessed."""
    text = f"{HEAD}{columns}\nB-1,13/10/2026,VRL Logistics,{values}\n"
    r = bills(text)
    assert not r.lines and len(r.problems) == 1 and names in r.problems[0] and r.mapping["amount"] is None
    last = len(columns.split(",")) + 2
    r = bills(text, {"mapping": {"invoice_no": 0, "date": 1, "vendor_name": 2, "amount": last}})
    assert not r.problems or values.endswith(",0")     # a zero balance leaves nothing to pay


def test_a_persons_choice_of_amount_stands_with_a_note():
    text = HEAD + "Bill Amount,Net Payable\nB-1,13/10/2026,V,1000,980\nB-2,13/10/2026,V,500,500\n"
    chosen = bills(text, {"mapping": {"invoice_no": 0, "date": 1, "vendor_name": 2, "amount": 3}})
    assert paid(chosen) == [("B-1", 1000.0), ("B-2", 500.0)]
    assert any("read from 'Bill Amount'. 'Net Payable' is different on 1 row" in n for n in chosen.notes)
    # A blank in the other column is no difference; a blank in the chosen one is.
    assert len(bills(HEAD + "Bill Amount,Balance Due\nB-1,13/10/2026,V,1000,\n").lines) == 1
    assert bills(HEAD + "Bill Amount,Net Payable\nB-1,13/10/2026,V,,980\n").problems


def test_a_reversed_payment_is_money_coming_back():
    """A minus in the withdrawals column was read as another payment, so a reversed charge was booked twice over."""
    head = "Date,Narration,Withdrawal Amt.,Deposit Amt.,Closing Balance\n"
    r = bills(head + "01/10/26,RAZ*SWIGGY BLR,1240,,52000\n13/10/26,RAZ*SWIGGY BLR,-1240,,53240\n")
    assert [ln["date"] for ln in r.lines] == ["2026-10-01"] and r.money_in == 1
    r = bills("Date,Narration,Amount,Dr/Cr\n01/10/26,SWIGGY,1240,Dr\n13/10/26,SWIGGY,-1240,Dr\n14/10/26,AWS,9,Dr\n")
    assert [ln["amount_inr"] for ln in r.lines] == [1240.0, 9.0] and r.money_in == 1
    # A file that writes every payment with a minus still means payments by it, whatever its total row or a reversal says.
    r = bills(head + "01/10/26,SWIGGY,-1240,,9000\n13/10/26,AWS,-500,,8500\n14/10/26,AWS REVERSAL,500,,9000\n,Total,1740,,\n"
              "14/10/26,Total withdrawals for October 2026,1740,,\n")
    assert [ln["amount_inr"] for ln in r.lines] == [1240.0, 500.0] and r.money_in == 1


def test_a_payee_called_total_is_not_a_total_row():
    r = bills("Date,Narration,Withdrawal Amt.,Deposit Amt.\n01/10/26,TOTAL ENERGIES MUMBAI,500,\n02/10/26,BF UTILITIES,700,\n"
              "03/10/26,B/F from previous page,900,\n03/10/26,Total Debits in this statement,2100,\n03/10/26,Opening Balance,5,\n"
              ",TOTAL ENERGIES,1200,\n03/10/26,Total carried forward to next page,7,\n")
    assert [ln["description"] for ln in r.lines] == ["TOTAL ENERGIES MUMBAI", "BF UTILITIES"]
    assert len(r.skipped) == 5
    assert paid(bills(HEAD + "Amount\nB-1,13/10/2026,VRL,5\nTotal VRL,13/10/2026,VRL,5\n")) == [("B-1", 5.0)]


def test_rows_past_the_limit_stop_the_run(monkeypatch):
    """Rows past the limit were dropped without a word, so a long file looked fully checked."""
    from settlebot import importer
    monkeypatch.setattr(importer, "MAX_ROWS", 4)
    row = "01/10/26,SWIGGY,5,\n"
    head = "Date,Narration,Withdrawal Amt.,Deposit Amt.\n"
    assert not bills(head + row * 3).problems and not bills(head + row * 3 + "\n,,,\n").problems
    assert "more than 4 rows" in bills(head + row * 4).problems[0]
    book = openpyxl.Workbook()
    for i in range(5):
        book.active.append(["Date", "Narration", "Amount"] if not i else ["01/10/26", "SWIGGY", 5])
    out = io.BytesIO()
    book.save(out)
    assert read_tables(out.getvalue(), "x.xlsx")[0].cut


CARD = "Date,Transaction Details,Amount\n03/10/2026,SWIGGY,1240\n07/10/2026,AWS EMEA,18500\n09/10/2026,CAFE,4000\n15/10/2026,"
CARD += "PAYMENT RECEIVED THANK YOU,-23740\n"


def test_a_card_statement_asks_what_a_minus_means():
    """Purchases are written without a minus there, so they were left out as incoming and the bill payment was checked."""
    r = bills(CARD)
    assert not r.lines and "Some amounts have a minus" in r.problems[0] and r.amount_mode == "ask_out"
    r = analyse(read_tables(CARD.encode(), "b.csv"), "b.csv", {"amount_mode": "signed_card"}, None)
    assert [ln["description"] for ln in r.lines] == ["SWIGGY", "AWS EMEA", "CAFE"] and r.money_in == 1 and not r.problems
    r = analyse(read_tables(CARD.encode(), "b.csv"), "b.csv", {"amount_mode": "signed"}, None)
    assert [ln["amount_inr"] for ln in r.lines] == [23740.0] and r.money_in == 3      # a person's own choice stands
    # A bank account says so with its balance.
    bank = "Date,Narration,Amount,Balance\n03/10/2026,SALARY,50000,60000\n04/10/2026,REFUND,10,60010\n05/10/2026,AWS,-500,59510\n"
    assert [ln["description"] for ln in bills(bank).lines] == ["AWS"]
    assert bills(CARD.replace("Amount\n", "Amount,Balance\n")).problems, "a bill payment gives a card away, balance or not"


def test_a_column_of_payment_methods_is_not_a_dr_cr_marker():
    """CARD and CHEQUE start with C, so those payments were left out as money coming in."""
    r = bills("Date,Description,Transaction Type,Amount,Balance\n03/10/2026,SWIGGY,UPI,-1240,9\n04/10/2026,AWS,CARD,-18500,9\n"
              "05/10/2026,RENT,CHEQUE,-4000,9\n06/10/2026,CAFE,DEBIT CARD,-900,9\n07/10/2026,SALARY,NEFT,9000,9\n")
    assert [ln["amount_inr"] for ln in r.lines] == [1240.0, 18500.0, 4000.0, 900.0] and r.money_in == 1


def marked(out, inn, head="Type"):
    return bills(f"Date,Narration,Amount,{head},Balance\n03/10/2026,SWIGGY,1240,{out},8760\n05/10/2026,SALARY,50000,{inn},58760\n"
                 f"17/10/2026,AWS,18500,{out},40260\n")


@pytest.mark.parametrize("out, inn", [
    ("Dr", "Cr"), ("DB", "CR"), ("D", "C"), ("Debited", "Credited"), ("Withdrawn", "Deposited"), ("DRW", "DEP"),
    ("DEBIT_UPI", "CREDIT_UPI"), ("Transfer Dr", "Transfer Cr"), ("(Dr)", "(Cr)"), ("Debit Card", "Credit"),
    ("Debit card purchase", "Credit card refund")])
@pytest.mark.parametrize("head", ["Type", "Dr/Cr"])
def test_the_words_banks_use_for_out_and_in(out, inn, head):
    r = marked(out, inn, head)
    assert [ln["description"] for ln in r.lines] == ["SWIGGY", "AWS"] and r.money_in == 1 and not r.problems


@pytest.mark.parametrize("text", [
    "Amount,Type\n03/10/2026,SWIGGY,1240,DEBIT\n05/10/2026,SALARY,50000,CREDIT\n17/10/2026,AWS,18500,UPI\n",
    "Amount,Type,Balance\n03/10/2026,SWIGGY,1240,UPI,8760\n05/10/2026,SALARY,50000,NEFT,58760\n17/10/2026,AWS,18500,CARD,40260\n",
    "Amount,Type\n03/10/2026,SWIGGY,1240,Purchase\n05/10/2026,BILL PAID,5000,Payment\n",
    "Amount,Balance\n03/10/2026,SWIGGY,1240,8760\n05/10/2026,SALARY,50000,58760\n17/10/2026,AWS,18500,40260\n",
    "Withdrawal/Deposit,Balance\n03/10/2026,SWIGGY,1240.00 Dr,8760\n05/10/2026,SALARY,50000,58760\n",
    "Withdrawal/Deposit\n03/10/2026,SWIGGY,1240\n05/10/2026,SALARY,50000\n"])
def test_a_file_that_does_not_say_which_amounts_came_in_asks(text):
    """Never a guess: a deposit read as a payment is as wrong as a payment left out."""
    r = bills("Date,Narration," + text)
    assert not r.lines and r.amount_mode == "ask_out" and r.problems[0].startswith("Choose how money going out is shown.")
    assert not bills("Date,Narration," + text, {"amount_mode": "unsigned"}).problems     # a person's answer is taken


def test_the_dr_cr_column_is_found_beside_a_type_column():
    r = bills("Date,Narration,Type,Amount,Dr / Cr Indicator\n03/10/2026,SWIGGY,UPI,1240,D\n05/10/2026,SALARY,NEFT,50000,C\n")
    assert [ln["description"] for ln in r.lines] == ["SWIGGY"] and r.money_in == 1


@pytest.mark.parametrize("cr", ["Cr", " Cr", "(Cr)"])
@pytest.mark.parametrize("heading", ["Amount", "Withdrawal/Deposit"])
def test_only_money_in_is_marked(cr, heading):
    r = bills(f"Date,Description,{heading}\n03/10/2026,SWIGGY,1240.00\n05/10/2026,PAYMENT RECEIVED,5000.00{cr}\n17/10/2026,AWS,18500\n")
    assert [ln["description"] for ln in r.lines] == ["SWIGGY", "AWS"] and r.money_in == 1
    assert any("Only money coming in is marked" in n for n in r.notes)


@pytest.mark.parametrize("heading", ["Withdrawal (Dr)/Deposit (Cr)", "Amount"])
@pytest.mark.parametrize("dr, cr", [("(Dr)", "(Cr)"), ("Dr", "Cr"), (" DR.", " CR."), (" (Dr)", " (Cr)")])
def test_a_marker_joined_to_the_amount_is_read(heading, dr, cr):
    r = bills(f"Date,Narration,{heading}\n03/10/2026,SWIGGY,\"1,240.00{dr}\"\n04/10/2026,SALARY,\"9,000.00{cr}\"\n")
    assert [ln["amount_inr"] for ln in r.lines] == [1240.0] and r.money_in == 1 and not r.problems


def test_a_vendor_called_total_keeps_its_bills():
    r = bills(HEAD + "Amount\nTE-1,13/10/2026,Total Environment Pvt Ltd,5000\nB-2,13/10/2026,VRL,7\n,,Total,5007\n"
              "Total VRL,13/10/2026,VRL,7\n")
    assert paid(r) == [("TE-1", 5000.0), ("B-2", 7.0)] and len(r.skipped) == 2
    rows = "Sharma,INV2,17/10/2026,700\nTotal Environment,TE-1,17/10/2026,5\nTotal Payable,1,31/10/2026,700\n"
    rows += "Total for Sharma Traders,2,31/10/2026,700\nTotal Sharma,2 bills,31/10/2026,700\n"
    for head in ("Vendor", "Vendor Name"):
        assert paid(bills(f"{head},Invoice No,Invoice Date,Amount\n" + rows)) == [("INV2", 700.0), ("TE-1", 5.0)]


def test_a_month_first_file_is_judged_on_all_its_rows():
    """Rows dated after the 12th were not looked at, so their minus signs went unseen and a deposit was a payment."""
    r = bills("Date,Narration,Amount,Balance\n10/03/2026,SALARY,50000,60000\n10/17/2026,AWS,-1240,58760\n10/18/2026,X,-60,58700\n")
    assert [ln["description"] for ln in r.lines] == ["AWS", "X"] and r.money_in == 1
    r = bills("Date,Narration,Amount\n10/13/2026,AWS,1240 Dr\n10/17/2026,SALARY,50000 Cr\n")
    assert [ln["description"] for ln in r.lines] == ["AWS"] and r.money_in == 1


@pytest.mark.parametrize("newest_first", [False, True])
def test_more_reversals_than_payments(newest_first):
    rows = ["03/10/2026,ACME,500,,9500", "04/10/2026,REV ACME,-500,,10000", "05/10/2026,REV OLD,-200,,10200"]
    head = "Date,Narration,Withdrawal,Deposit,Balance\n"
    r = bills(head + "\n".join(rows[::-1] if newest_first else rows) + "\n")
    assert [ln["description"] for ln in r.lines] == ["ACME"] and r.money_in == 2
    r = bills("Date,Narration,Withdrawal,Deposit\n03/10/2026,ACME,500,\n04/10/2026,REV ACME,-500,\n05/10/2026,REV OLD,-200,\n")
    assert [ln["description"] for ln in r.lines] == ["ACME"] and any("written both ways" in n for n in r.notes)


def test_another_choice_does_not_answer_the_question():
    text = "Date,Narration,Amount,Dr/Cr,Code\n03/10/2026,A,10,Dr,x\n04/10/2026,B,20,,x\n05/10/2026,C,30,Cr,x\n"
    first = bills(text)
    again = bills(text, {"mapping": {**first.mapping, "reference": 4}})
    assert first.problems and again.problems == first.problems and again.mapping["drcr"] == 3
    assert not bills(text, {"mapping": first.mapping, "amount_mode": "drcr"}).problems


def test_a_cr_marker_is_money_in_whatever_the_choice():
    text = "Date,Narration,{}\n03/10/2026,A,1240\n04/10/2026,BILL PAID,1000 Cr\n"
    for mode in ("signed_card", "unsigned"):
        r = bills(text.format("Amount"), {"amount_mode": mode})
        assert [ln["description"] for ln in r.lines] == ["A"] and r.money_in == 1
        assert not any("Only money coming in" in n for n in r.notes)
    r = bills(text.format("Withdrawal/Deposit"), {"mapping": {"date": 0, "description": 1, "debit": 2}})
    assert [ln["description"] for ln in r.lines] == ["A"] and r.money_in == 1


@pytest.mark.parametrize("one, two", [("Debit Card", "Credit Card"), ("Debit", "Credit Card")])
def test_a_credit_card_is_a_way_to_pay(one, two):
    assert bills(f"Date,Narration,Type,Amount\n03/10/2026,A,{one},10\n04/10/2026,B,{two},20\n").problems


@pytest.mark.parametrize("words, head", [("CASHBACK", "Balance"), ("UPI PAYMENT", "Balance"), ("NEFT", "Outstanding Balance")])
def test_a_card_statement_with_a_balance_asks(words, head):
    assert bills(f"Date,Narration,Amount,{head}\n03/10/2026,A,1240,1240\n04/10/2026,{words},-1000,240\n").problems


def test_vendors_whose_names_look_like_totals():
    head = "Vendor,Invoice No,Invoice Date,Amount\n"
    rows = "Total Cash Solutions,1A,17/10/2026,500\nTotal Net Services,2A,17/10/2026,600\nVRL,3A,17/10/2026,700\n"
    assert len(bills(head + rows).lines) == 3
    r = bills(head + "Total Energies,1A,17/10/2026,500\nEnergies India,2A,17/10/2026,600\n")
    assert len(r.lines) == 1 and any("'Total Energies', was left out as another vendor's total" in n for n in r.notes)


@pytest.mark.parametrize("dr", ["", " Dr"])
def test_an_overdraft_with_one_reversal_keeps_its_payments(dr):
    """Its balance shows money owed, so it rises with each payment, as a file that writes payments with a minus would."""
    rows = [("A", 500, 1500), ("B", 200, 1700), ("C", 300, 2000), ("D", 100, 2100), ("REV", -200, 1900)]
    r = bills("Date,Narration,Withdrawal,Deposit,Balance\n" + "".join(
        f"{13 + i}/10/2026,{n},{a},,{b}{dr}\n" for i, (n, a, b) in enumerate(rows)))
    assert [ln["description"] for ln in r.lines] == ["A", "B", "C", "D"] and any("written both ways" in n for n in r.notes)


def test_an_opening_balance_row_helps_to_tell_a_reversal():
    head = "Date,Narration,Withdrawal,Deposit,Balance\n12/10/2026,OPENING BALANCE,,,10000\n"
    r = bills(head + "13/10/2026,A,-500,,9500\n14/10/2026,B,-20,,9480\n15/10/2026,REV A,500,,9980\n")
    assert [ln["description"] for ln in r.lines] == ["A", "B"]
    r = bills(head + "13/10/2026,A,500,,9500\n14/10/2026,REV A,-500,,10000\n")
    assert [ln["description"] for ln in r.lines] == ["A"]


def test_a_cr_amount_among_withdrawals_is_not_counted_as_a_payment():
    r = bills("Date,Narration,Withdrawal,Deposit\n03/10/2026,A,-500,\n04/10/2026,B,500 Cr,\n05/10/2026,C,-30,\n")
    assert [ln["description"] for ln in r.lines] == ["A", "C"] and r.money_in == 1


@pytest.mark.parametrize("cell, value", [
    ("I8", 18), ("I8", None),                                 # the same rate again, or none given
    ("F8", 14601), ("E8", "07-10-2026"), ("C8", "TCI/7782"),  # another value, date or number
    ("A8", "29AAACV7310K1Z5")])                               # another supplier
def test_gstr2b_rows_that_are_not_one_invoice_split_by_rate_stay_apart(cell, value):
    """Only rows that agree on supplier, number, date and value, at different rates, are one bill. The rest are left as
    lines of their own, so a real duplicate is still held for a person."""
    book = openpyxl.load_workbook(FILES / "gstr2b_october.xlsx")
    book["B2B"][cell] = value
    out = io.BytesIO()
    book.save(out)
    r = analyse(read_tables(out.getvalue(), "g.xlsx"), "g.xlsx", None, {})
    assert len(r.lines) == 4 and not r.skipped


def test_rows_of_any_other_list_are_never_joined_by_rate():
    csv = ("GSTIN,Vendor Name,Invoice No,Invoice Date,Rate,Amount\n"
           "06AAACT5528L1Z5,TCI EXPRESS,T-1,06-10-2026,5,1000\n06AAACT5528L1Z5,TCI EXPRESS,T-1,06-10-2026,18,1000\n")
    assert len(analyse(read_tables(csv.encode(), "r.csv"), "r.csv", None, {}).lines) == 2


def test_an_ifsc_without_an_account_number_is_kept():
    csv = "Vendor Code,Vendor Name,Invoice No,Invoice Date,Amount,Account No,IFSC\nV001,VRL,V-1,06-10-2026,1000,,hdfc0000060\n"
    (line,) = analyse(read_tables(csv.encode(), "r.csv"), "r.csv", None, {}).lines
    assert line["bank_account"]["ifsc"] == "HDFC0000060"
