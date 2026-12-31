"""
POST /api/clearing/post: match_by fallback.

The connection (active_cnx) holds the SAP document number (BELNR) of the invoice, but the caller
sends match_by XBLNR. The invoice must still be found in SAP by the field that really holds the
reference, instead of failing with "Customer is missing".

process_clearing runs for real (dry_run); only the database, config and the SAP read are replaced.
"""
import pytest

from clearing_fixtures import INVOICE, bsid_row, connection, run_clearing


@pytest.fixture
def run(monkeypatch):
    return lambda cnx, rows, match_by: run_clearing(monkeypatch, cnx, rows, match_by)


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
