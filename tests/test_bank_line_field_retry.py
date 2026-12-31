"""
Bank G/Ls whose field status hides optional fields on the bank line (new SAP A4H client 400:
24500000 has no value date and no assignment field, 24510000 no assignment field).
SAP then rejects the posting, before anything is saved, with e.g.
"Field BSEG-ZUONR. does not exist in dynpro SAPMF05A 0300" (0300 = the G/L / bank line screen).
The same posting is sent again with that field in IV_SKIP_FIELDS, so the RFC leaves it out.

Only the SOAP call to SAP is replaced (FakeSAP); the API code runs for real.
"""
import xml.etree.ElementTree as ET

import pytest

import bank_posting.posting as P
from clearing_fixtures import INVOICE, ORG, UTR, connection, run_clearing, sap_index

PERIOD_ERROR = "Posting period 009 2026 is not open"
POSTED = {"EV_STATUS": "S", "EV_BELNR": "1400000001", "EV_GJAHR": "2026", "EV_AUGBL": "1400000001",
          "EV_AUGDT": "2026-12-31", "EV_CLEARED": "1", "EV_MESSAGE": "Document 1400000001 posted"}


def sap_response(fields):
    el = ET.Element("Response")
    for k, v in fields.items():
        ET.SubElement(el, k).text = v
    return el


class FakeSAP:
    """
    SAP side of SOAP-RFC. The RFC fills the bank line with ZUONR (always), SGTXT and VALUT (when given),
    except fields in IV_SKIP_FIELDS; FB01/FB05 stops on the first one the bank G/L's screen does not have.
    """

    def __init__(self, bank_line_fields=("ZUONR", "SGTXT", "VALUT"), period_open=True, missing_screen="0300"):
        self.bank_line_fields = set(bank_line_fields)
        self.period_open = period_open
        self.missing_screen = missing_screen
        self.postings = []  # (function module, IV_SKIP_FIELDS) per posting call

    def call(self, client, fm, params):
        if fm == "RFC_GET_FUNCTION_INTERFACE":
            return sap_response({})
        skip = params.get("IV_SKIP_FIELDS")
        self.postings.append((fm, skip))
        if not self.period_open:
            return sap_response({"EV_STATUS": "E", "EV_MESSAGE": PERIOD_ERROR})
        filled = [f for f, given in (("VALUT", params.get("IV_VALUT")), ("ZUONR", True), ("SGTXT", params.get("IV_SGTXT")))
                  if given and f not in (skip or "").split(",")]
        for f in filled:
            if f not in self.bank_line_fields:
                return sap_response({"EV_STATUS": "E", "EV_MESSAGE":
                                     f"Field BSEG-{f}. does not exist in dynpro SAPMF05A {self.missing_screen}"})
        return sap_response(POSTED)


@pytest.fixture
def sap(monkeypatch):
    def _sap(**kw):
        fake = FakeSAP(**kw)
        monkeypatch.setattr(P, "load_sap_odata_config",
                            lambda: {"host": "sap", "port": 44383, "client": "400", "user": "u", "password": "p"})
        monkeypatch.setattr(P.SAPBankPostingClient, "_call", lambda client, fm, params: fake.call(client, fm, params))
        return fake
    return _sap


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
