"""
Bank G/Ls whose field status hides optional fields on the bank line (new SAP A4H client 400:
24500000 has no value date and no assignment field, 24510000 no assignment field).
SAP then rejects the posting, before anything is saved, with e.g.
"Field BSEG-ZUONR. does not exist in dynpro SAPMF05A 0300" (0300 = the G/L / bank line screen).
The same posting is sent again with that field in IV_SKIP_FIELDS, so the RFC leaves it out.

Only the SOAP call to SAP is replaced (FakeSAP); the API code runs for real.
"""
import pytest

import bank_posting.posting as P
from clearing_fixtures import INVOICE, ORG, PERIOD_ERROR, UTR, connection, run_clearing, sap_index

def clear_connection(monkeypatch):
    return run_clearing(monkeypatch, connection([("1700500003", "446040.00")], "446040.00"), [INVOICE], "BELNR",
                        dry_run=False)


# --- POST /api/clearing/post ------------------------------------------------------------------------

def test_clearing_skips_value_date_and_assignment_the_bank_gl_does_not_have(monkeypatch, sap):
    fake = sap(bank_line_fields={"SGTXT"})  # 24500000 in the new SAP

    r = clear_connection(monkeypatch)

    assert r["result"] == "SUCCESS", r["message"]
    assert r["document_no"] == "1400000001"
    assert r["clearing_doc"] == "1400000001"
    assert fake.postings == [("Z_BANK_POST_CLEAR_MULTI", None), ("Z_BANK_POST_CLEAR_MULTI", "VALUT"),
                             ("Z_BANK_POST_CLEAR_MULTI", "VALUT,ZUONR")]
    assert r["value_date"] is None
    note = " ".join(r.get("warnings", [])).lower()
    assert "value date" in note and "assignment" in note, r.get("warnings")


def test_clearing_posts_once_when_the_bank_gl_has_every_field(monkeypatch, sap):
    fake = sap(bank_line_fields={"ZUONR", "SGTXT", "VALUT"})

    r = clear_connection(monkeypatch)

    assert r["result"] == "SUCCESS", r["message"]
    assert fake.postings == [("Z_BANK_POST_CLEAR_MULTI", None)]
    assert r["value_date"] == "2026-12-31"


def test_clearing_other_sap_error_is_not_retried(monkeypatch, sap):
    fake = sap(period_open=False)

    r = clear_connection(monkeypatch)

    assert r["result"] == "ERROR"
    assert r["message"] == PERIOD_ERROR
    assert len(fake.postings) == 1


def test_missing_field_on_another_screen_is_not_retried(monkeypatch, sap):
    fake = sap(bank_line_fields={"SGTXT"}, missing_screen="0301")  # 0301 = customer line, not the bank line

    r = clear_connection(monkeypatch)

    assert r["result"] == "ERROR"
    assert len(fake.postings) == 1


# --- POST /api/bank/post ----------------------------------------------------------------------------

@pytest.fixture
def bank_post(monkeypatch, tmp_path):
    monkeypatch.setattr(P, "CONFIG_PATH", tmp_path / "no-config.ini")  # config defaults only
    monkeypatch.setattr(P, "OpenItemIndex", lambda tables=None: sap_index([INVOICE]))
    monkeypatch.setattr(P, "configured_sap_tables", lambda: (["BSID", "BSAD"], []))
    item = {"doc_date": "2026-12-31", "posting_date": "2026-12-31", "value_date": "2026-12-31",
            "company_code": "DATA", "customer": "1000000147", "currency": "INR", "bank_gl": "24500000",
            "amount": "446040.00", "invoice_ref": "1700500003", "utr": UTR, "item_text": "Murugan Electronics"}
    return lambda clear: P.process_bank_posting(items=[item], dry_run=False, update_db=False, clear=clear,
                                                match_by="BELNR", org_id=ORG)


def test_bank_post_and_clear_skips_fields_the_bank_gl_does_not_have(sap, bank_post):
    fake = sap(bank_line_fields={"SGTXT"})

    r = bank_post(clear=True)["results"][0]

    assert r["status"] == "SUCCESS", r["message"]
    assert r["document_no"] == "1400000001"
    assert fake.postings == [("Z_BANK_POST_CLEAR", None), ("Z_BANK_POST_CLEAR", "VALUT"),
                             ("Z_BANK_POST_CLEAR", "VALUT,ZUONR")]
    assert any("assignment" in w.lower() for w in r.get("warnings", [])), r.get("warnings")


def test_bank_post_on_account_skips_fields_the_bank_gl_does_not_have(sap, bank_post):
    fake = sap(bank_line_fields={"SGTXT"})

    r = bank_post(clear=False)["results"][0]

    assert r["status"] == "POSTED", r["message"]
    assert r["document_no"] == "1400000001"
    assert fake.postings == [("Z_BANK_POST", None), ("Z_BANK_POST", "VALUT"), ("Z_BANK_POST", "VALUT,ZUONR")]
    assert any("assignment" in w.lower() for w in r.get("warnings", [])), r.get("warnings")
