"""
POST /api/clearing/post: match_by fallback.

The connection (active_cnx) holds the SAP document number (BELNR) of the invoice, but the caller
sends match_by XBLNR. The invoice must still be found in SAP by the field that really holds the
reference, instead of failing with "Customer is missing".

process_clearing runs for real (dry_run); only the database, config and the SAP read are replaced.
"""
from decimal import Decimal

import pytest

from bank_posting import clearing as C
from bank_posting.posting import OpenItemIndex

ORG = "OM0000000002"
CNX = "2567/20261229/446040"
UTR = "AGDFCH01086920402"


def bsid_row(belnr, xblnr, amount, zuonr=""):
    """An open customer invoice line (BSID, debit) as the SAP OData read returns it."""
    return {
        "bukrs": "DATA", "kunnr": "1000000147", "belnr": belnr, "gjahr": "2026", "buzei": "001",
        "blart": "RV", "budat": "2026-12-21", "cpudt": "2026-12-21", "shkzg": "S", "wrbtr": amount,
        "waers": "INR", "xblnr": xblnr, "zuonr": zuonr, "augbl": "", "augdt": "0000-00-00",
        "hkont": "0024430000", "sgtxt": "",
    }


def sap_index(rows):
    """OpenItemIndex with these BSID rows, without reading SAP."""
    idx = OpenItemIndex.__new__(OpenItemIndex)
    idx.rows = rows
    idx.cleared = []
    idx.customers = None
    idx._x = None
    idx._house_banks = []
    idx.house_bank_error = None
    idx._gl_lines = []
    return idx


def connection(invoices, bank_amount):
    """active_cnx rows of one connection, as read_connection() returns them."""
    inv_rows = [{"source": "Invoice", "sno": str(n), "ref": ref, "amount": Decimal(amt), "status": "fully_cleared",
                 "clearing_doc": "", "customer_name": "Murugan Electronics", "customer_account": ""}
                for n, (ref, amt) in enumerate(invoices, start=1)]
    bank = [{"source": "Bank", "sno": str(len(invoices) + 1), "ref": UTR, "amount": Decimal(bank_amount),
             "status": "fully_cleared", "clearing_doc": "", "customer_name": "", "customer_account": ""}]
    return {
        "column_exists": True, "rows": inv_rows + bank, "invoices": inv_rows, "bank": bank,
        "cleared_by": [], "customer_names": ["Murugan Electronics"], "customer_accounts": [],
    }


@pytest.fixture
def run(monkeypatch):
    def _run(cnx, rows, match_by):
        monkeypatch.setattr(C, "load_bank_config", lambda: {
            "cnx_clearing_column": "clearingdocid", "clearing_match_by": "BELNR", "default_doc_type": "DZ",
            "clearing_rfc_function": "Z_BANK_POST_CLEAR_MULTI", "clear_only_rfc_function": "Z_CUST_CLEAR",
            "clearing_doc_type": "DZ",
        })
        monkeypatch.setattr(C, "read_connection", lambda org, cid, col, env=None: cnx)
        monkeypatch.setattr(C, "sap_defaults", lambda org, bukrs=None: {})
        monkeypatch.setattr(C, "sap_customer_for", lambda org, name: None)
        monkeypatch.setattr(C, "db_company_codes", lambda org, refs: {})
        monkeypatch.setattr(C, "bank_document_id", lambda org, utr, env=None: None)
        import bank_posting.invoice_post as invoice_post
        monkeypatch.setattr(invoice_post, "bt3i_document_ids", lambda org, refs: {})
        payload = {"org_id": ORG, "connection_id": CNX, "currency": "INR", "posting_date": "2026-12-31",
                   "value_date": "2026-12-31", "bank_gl": "24500000", "match_by": match_by}
        return C.process_clearing(payload, dry_run=True, update_db=True, match_by=match_by,
                                  index=sap_index(rows))
    return _run


INVOICE = bsid_row("1700500003", "F20000000001", 446040.0)


def test_xblnr_sent_but_connection_holds_belnr_is_cleared_by_belnr(run):
    r = run(connection([("1700500003", "446040.00")], "446040.00"), [INVOICE], "XBLNR")

    assert r["result"] == "VALID", r["message"]
    assert r["match_by"] == "BELNR"
    assert r["company_code"] == "DATA"
    assert r["customer"] == "1000000147"
    assert r["invoices"][0]["sap_status"] == "OPEN"
    assert r["invoices"][0]["open_items"][0]["belnr"] == "1700500003"
    assert any("XBLNR" in w and "BELNR" in w for w in r.get("warnings", [])), r.get("warnings")


def test_match_by_that_finds_the_invoice_is_kept_without_warning(run):
    r = run(connection([("1700500003", "446040.00")], "446040.00"), [INVOICE], "BELNR")

    assert r["result"] == "VALID", r["message"]
    assert r["match_by"] == "BELNR"
    assert not any("match_by" in w for w in r.get("warnings", []))


def test_reference_found_by_no_field_keeps_match_by_and_stays_invalid(run):
    r = run(connection([("9999999999", "446040.00")], "446040.00"), [INVOICE], "XBLNR")

    assert r["result"] == "INVALID"
    assert r["match_by"] == "XBLNR"


def test_invoices_found_by_different_fields_keep_match_by(run):
    second = bsid_row("1700500006", "F20000000004", 1486800.0)
    cnx = connection([("1700500003", "446040.00"), ("F20000000004", "1486800.00")], "1932840.00")

    r = run(cnx, [INVOICE, second], "ZUONR")

    assert r["result"] == "INVALID"
    assert r["match_by"] == "ZUONR"
