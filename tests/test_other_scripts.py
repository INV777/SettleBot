"""Vendors named in Hindi, Tamil or another script are told apart, like any other vendors."""
from __future__ import annotations

from datetime import date

import pytest

from settlebot.checks import all_checks, run_check
from settlebot.checks.files import Upload
from settlebot.entities import canonical
from settlebot.importer import analyse, read_tables
from settlebot.lookalike import compare_names, core_name
from settlebot.models import Decision, LineItem, Status
from settlebot.vendors import check_invoice, vendors_by_name

SHARMA, GUPTA, TAMIL = "शर्मा ट्रेडर्स", "गुप्ता एंड संस", "நமுனா டிரேடர்ஸ்"


@pytest.mark.parametrize("key", [canonical, core_name])
def test_names_in_another_script_are_different_names(key):
    keys = [key(n) for n in (SHARMA, GUPTA, TAMIL, "Sharma", f"Sharma {GUPTA}", "ООО Ромашка")]
    assert "" not in keys and len(set(keys)) == len(keys)
    assert key(SHARMA) == key(f"  {SHARMA}. ")
    assert key("Société Namuna Pvt Ltd") == key("SOCIÉTÉ NAMUNA PRIVATE LIMITED")


def test_legal_forms_still_come_off_a_mixed_name():
    assert core_name(f"{SHARMA} Pvt Ltd") == core_name(SHARMA)


def test_a_near_copy_of_a_hindi_name_is_caught():
    assert compare_names(SHARMA, GUPTA) is None
    assert compare_names(SHARMA, SHARMA[:-1])                      # the last letter is missing
    assert compare_names("Swiggy Limited", "Sw\u0456ggy Limited")     # a Cyrillic letter that looks like an i


def _decided(payee):
    d = Decision(status=Status.VERIFIED, payee=payee, explanation="")
    line = LineItem(line_no=1, kind="invoice", date="2026-10-05", raw={}, description=payee, amount_inr=100, vendor_id="V1",
                    bank_account={"account_number": "0001", "ifsc": "ABCD0000001"})
    master = {"V1": {"vendor_id": "V1", "legal_name": SHARMA, "bank_account": {"account_number": "0001", "ifsc": "ABCD0000001"}}}
    return check_invoice(line, d, master)


def test_a_source_naming_another_hindi_company_does_not_match_the_vendor_on_file():
    assert _decided(SHARMA).status == Status.VERIFIED
    assert _decided(GUPTA).status == Status.CANNOT_VERIFY


def test_an_invoice_list_without_ids_finds_the_right_hindi_vendor():
    master = {"V1": {"legal_name": SHARMA}, "V2": {"legal_name": GUPTA}, "V3": {"legal_name": "Namuna Pvt Ltd"},
              "V4": {"legal_name": "Namuna LLP"}, "V5": {"legal_name": "Private Limited"}}
    names = vendors_by_name(master)
    rows = "".join(f"{no},{name},05/10/2026,1200\n" for no, name in enumerate([GUPTA, SHARMA, TAMIL, "Namuna", "Pvt Ltd"], 1))
    r = analyse(read_tables(("Bill No,Supplier,Bill Date,Bill Amount\n" + rows).encode(), "bills.csv"), "bills.csv", known_vendors=names)
    # The Tamil name isn't on file, "Namuna" is two companies, and the last has no name at all: none of them is guessed.
    assert [ln["vendor_id"] for ln in r.lines] == ["V2", "V1", None, None, None]


def test_each_hindi_named_contractor_keeps_its_own_tax_details():
    bills = "Contractor,Bill No,Booked on,Type of work,Value before GST,Bill total\n" + "\n".join(
        f"{name},{no},10-12-2026,Freight,50000,50000" for no, name in enumerate([SHARMA, GUPTA, TAMIL], 1))
    vendors = ("Contractor,PAN,PAN inoperative,\"10 or fewer trucks, declared\",Declaration for tax year\n"
               f"{SHARMA},ZZZFU1002B,No,No,\n{GUPTA},ZZZFU1003C,No,Yes,2026-27")
    res = run_check(all_checks()["tds"], {"bills": Upload("b.csv", bills.encode()), "vendors": Upload("v.csv", vendors.encode())},
                    date(2026, 12, 21))
    # 2% for a firm with a PAN, nothing for the small transporter who declared, 20% for the one with no PAN on file.
    assert {ln.cells[0].value: (ln.cells[3].value or 0) // 100 for ln in res.lines} == {"1": 1000, "2": 0, "3": 10000}
