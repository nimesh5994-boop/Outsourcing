"""Small builders for Xero API responses (trial balance report, journals), shared by the API and route tests."""

def make_tb_report(rows_by_section: dict[str, list[tuple]], header=("Account", "Debit", "Credit", "YTD Debit", "YTD Credit")) -> dict:
    """rows: (label, account_id, ytd_debit, ytd_credit); the monthly Debit/
    Credit columns are filled with deliberately different junk so a parser
    that reads the wrong pair fails."""
    sections = []
    for title, rows in rows_by_section.items():
        sections.append({"RowType": "Section", "Title": title, "Rows": [
            {"RowType": "Row", "Cells": [
                {"Value": label, "Attributes": [{"Value": acc_id, "Id": "account"}] if acc_id else []},
                {"Value": "999.00"}, {"Value": "888.00"},
                {"Value": f"{ytd_dr:.2f}"}, {"Value": f"{ytd_cr:.2f}"},
            ]} for label, acc_id, ytd_dr, ytd_cr in rows
        ]})
    return {"Reports": [{"ReportID": "TrialBalance", "Rows": [
        {"RowType": "Header", "Cells": [{"Value": h} for h in header]}, *sections,
        {"RowType": "Section", "Title": "", "Rows": [{"RowType": "SummaryRow", "Cells": [{"Value": "Total"}, {"Value": "1"}, {"Value": "1"}, {"Value": "1"}, {"Value": "1"}]}]},
    ]}]}


# ---------- journals ----------

def make_journal(date_ms, source, lines, ref="REF"):
    return {"JournalID": "j", "JournalDate": f"/Date({date_ms}+0000)/", "SourceType": source, "SourceID": "inv-1", "Reference": ref, "JournalLines": lines}


def make_journal_line(code, name, net, tax=0.0, desc="d"):
    return {"AccountCode": code, "AccountName": name, "NetAmount": net, "TaxAmount": tax, "Description": desc}


MS_2025_06_15 = 1749945600000  # 2025-06-15 UTC
