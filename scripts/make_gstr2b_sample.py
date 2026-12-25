"""Rebuild the invented GSTR-2B and purchase register in data/check_samples/gstr2b.

  python scripts/make_gstr2b_sample.py

Every company, GSTIN and invoice is made up. The PANs start with ZZZ, and the workbook copies only the column names and
positions of the GST portal's Excel download.
"""
import csv
import sys
from pathlib import Path

import openpyxl

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from settlebot.registry_ids import gstin_check_char  # noqa: E402

OUT = ROOT / "data" / "check_samples" / "gstr2b"


def gstin(state: str, pan: str) -> str:
    first = f"{state}{pan}1Z"
    return first + gstin_check_char(first)


ROADLINES = ("Namuna Roadlines Pvt Ltd", gstin("27", "ZZZCN1001A"), "Maharashtra")
CARRIERS = ("Udaharan Carriers", gstin("24", "ZZZFU1002B"), "Gujarat")
KALPIT = ("Kalpit Transport Co", gstin("27", "ZZZFK1003C"), "Maharashtra")
WAREHOUSE = ("Misaal Warehousing Pvt Ltd", gstin("27", "ZZZCM1004D"), "Maharashtra")
TYRES = ("Dikhava Tyres and Spares", gstin("27", "ZZZPD1005E"), "Maharashtra")
SOFTWARE = ("Farzi Software Pvt Ltd", gstin("29", "ZZZCF1006F"), "Karnataka")
VENUE = ("Nakli Convention Centre LLP", gstin("29", "ZZZFN1007G"), "Karnataka")
POWER = ("Kaalpanik Power Backup", gstin("27", "ZZZPK1008H"), "Maharashtra")
UNKNOWN = ("Anjaan Trading Co", gstin("07", "ZZZFA1009J"), "Delhi")

# (vendor, register's number, portal's number, date, taxable, register's tax, portal's tax, reverse charge, available, reason, unpaid)
# A number of None leaves the invoice out of that paper.
ROWS = [
    (ROADLINES, "NR/1160", "NR/1160", "05-11-2026", 120000, 21600, 21600, False, True, "", 0),
    (ROADLINES, "NR/1174", "NR/1174", "21-11-2026", 98500, 17730, 17730, False, True, "", 116230),
    (CARRIERS, "UC-0391", "UC-0391", "07-11-2026", 145000, 26100, 26100, False, True, "", 0),
    (CARRIERS, "UC-0398", "UC-0398", "18-11-2026", 80000, 14400, 1440, False, True, "", 94400),
    (WAREHOUSE, "MW/26-27/081", None, "01-11-2026", 250000, 45000, 0, False, True, "", 295000),
    (TYRES, "DT-5512", None, "12-11-2026", 64000, 11520, 0, False, True, "", 0),
    (TYRES, "DT-5530", None, "24-11-2026", 21000, 3780, 0, False, True, "", 24780),
    (TYRES, "DT-4120", "DT-4120", "20-05-2026", 38000, 6840, 6840, False, True, "", 44840),
    (SOFTWARE, "FS-2211", "FS/2026/2211", "10-11-2026", 50000, 9000, 9000, False, True, "", 0),
    (VENUE, "NCC-77", "NCC-77", "14-11-2026", 40000, 7200, 7200, False, False,
     "POS and supplier state are same but recipient state is different", 0),
    (POWER, "KPB-19", "KPB-19", "09-11-2026", 30000, 5400, 5400, False, True, "", 0),
    (POWER, "KPB-19", "KPB-19", "09-11-2026", 30000, 5400, None, False, True, "", 0),   # entered twice in the register
    (KALPIT, "KTC/79", "KTC/79", "30-11-2026", 74250, 3712.50, 3712.50, True, True, "", 0),
    (POWER, None, "KPB-23", "26-11-2026", 25000, 0, 4500, False, True, "", 0),
    (UNKNOWN, None, "ATC/900", "27-11-2026", 32000, 0, 5760, False, True, "", 0),
]
CREDIT_NOTE = (ROADLINES, "NR/CN/44", "25-11-2026", 20000, 3600)


def split(vendor: tuple[str, str, str], tax: float) -> list[float]:
    """IGST from another state; CGST and SGST in halves from Maharashtra, where the invented buyer is."""
    return [0, tax / 2, tax / 2, 0] if vendor[2] == "Maharashtra" else [tax, 0, 0, 0]


def head(ws, *rows: list[str]) -> None:
    ws.append(["Goods and Services Tax - GSTR-2B"])
    for r in rows:
        ws.append(r)


wb = openpyxl.Workbook()
about = wb.active
about.title = "Read me"
head(about, ["INVENTED SAMPLE. Every company, GSTIN and invoice here is made up."], ["Financial Year 2026-27"], ["Tax period: November"])
summary = wb.create_sheet("ITC Available")
head(summary, ["FORM SUMMARY - ITC Available"])
b2b = wb.create_sheet("B2B")
head(b2b, ["Taxable inward supplies received from registered persons"], [], [],
     ["GSTIN of supplier", "Trade/Legal name", "Invoice Details", "", "", "", "Place of supply", "Supply Attract Reverse Charge",
      "Taxable Value (₹)", "Tax Amount", "", "", "", "GSTR-1/IFF/GSTR-5 Period", "GSTR-1/IFF/GSTR-5 Filing Date", "ITC Availability",
      "Reason", "Applicable % of Tax Rate", "Source", "IRN", "IRN Date"],
     ["", "", "Invoice number", "Invoice type", "Invoice Date", "Invoice Value(₹)", "", "", "", "Integrated Tax(₹)", "Central Tax(₹)",
      "State/UT Tax(₹)", "Cess(₹)"])
for v, _, number, day, taxable, _, tax, rcm, ok, why, _ in ROWS:
    if number and tax is not None:
        place = v[2] if why else "Maharashtra"
        b2b.append([v[1], v[0].upper(), number, "Regular", day.replace("-", "/"), taxable + (0 if rcm else tax), place, "Yes" if rcm else "No",
                    taxable, *split(v, tax), "Nov'26", "11/12/2026", "Yes" if ok else "No", why, "100%"])
cdnr = wb.create_sheet("B2B-CDNR")
head(cdnr, ["Debit/Credit notes (Original)"], [], [],
     ["GSTIN of supplier", "Trade/Legal name", "Credit note/Debit note details", "", "", "", "", "Place of supply",
      "Supply Attract Reverse Charge", "Taxable Value (₹)", "Tax Amount", "", "", "", "GSTR-1/IFF/GSTR-5 Period",
      "GSTR-1/IFF/GSTR-5 Filing Date", "ITC Availability", "Reason"],
     ["", "", "Note number", "Note type", "Note Supply type", "Note date", "Note Value (₹)", "", "", "", "Integrated Tax(₹)",
      "Central Tax(₹)", "State/UT Tax(₹)", "Cess(₹)"])
v, number, day, taxable, tax = CREDIT_NOTE
cdnr.append([v[1], v[0].upper(), number, "Credit Note", "Regular", day.replace("-", "/"), taxable + tax, "Maharashtra", "No", taxable,
             *split(v, tax), "Nov'26", "11/12/2026", "Yes"])
OUT.mkdir(parents=True, exist_ok=True)
wb.save(OUT / "gstr2b_november.xlsx")

with open(OUT / "purchase_register.csv", "w", newline="", encoding="utf-8") as f:
    out = csv.writer(f, lineterminator="\n")
    out.writerow(["Vendor", "GSTIN", "Invoice No", "Invoice Date", "Taxable value", "IGST", "CGST", "SGST", "Reverse charge", "Still unpaid"])
    for v, number, _, day, taxable, tax, _, rcm, _, _, unpaid in ROWS:
        if number:
            out.writerow([v[0], v[1], number, day, taxable, *(f"{x:g}" if x == int(x) else f"{x:.2f}" for x in split(v, tax)[:3]),
                          "Yes" if rcm else "No", unpaid])
print("written:", ", ".join(p.name for p in sorted(OUT.iterdir())))
