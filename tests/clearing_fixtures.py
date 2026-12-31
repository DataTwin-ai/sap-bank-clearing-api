"""Shared test data: SAP open items and active_cnx rows of connection 2567/20261229/446040."""
import xml.etree.ElementTree as ET
from decimal import Decimal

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


INVOICE = bsid_row("1700500003", "F20000000001", 446040.0)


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


BANK_CONFIG = {
    "cnx_clearing_column": "clearingdocid", "clearing_match_by": "BELNR", "default_doc_type": "DZ",
    "clearing_rfc_function": "Z_BANK_POST_CLEAR_MULTI", "clear_only_rfc_function": "Z_CUST_CLEAR",
    "clearing_doc_type": "DZ", "rfc_function": "Z_BANK_POST_CLEAR",
}


class FakeDB:
    """The two DataTwin writes after a clearing: active_cnx.clearingdocid and active_bs.documentid."""

    def __init__(self, link_error=None):
        self.link_error = link_error
        self.clearing_docs = []  # (org_id, connection_id, clearing document)
        self.links = []          # (posted, org_id, invoices, bank) per link_document_ids call

    def write_clearing_doc(self, org, cid, doc, column, env=None):
        self.clearing_docs.append((org, cid, doc))
        return {"table": "active_cnx", "column": column, "value": doc, "rows_updated": 2}

    def link_document_ids(self, posted, env=None, invoices=True, bank=True, org_id=None):
        self.links.append((posted, org_id, invoices, bank))
        if self.link_error:
            raise RuntimeError(self.link_error)
        return {"invoices_updated": 0, "bank_updated": 1}


def run_clearing(monkeypatch, cnx, rows, match_by, dry_run=True, db=None, payment_doc=None):
    """
    process_clearing for connection CNX; the database and config are replaced, SAP reads come from rows.
    db (FakeDB): update_db = true and the DataTwin writes go to it; without db: update_db = false.
    """
    if db is not None:
        import bank_posting.document_link as document_link
        monkeypatch.setattr(C, "write_clearing_doc", db.write_clearing_doc)
        monkeypatch.setattr(document_link, "link_document_ids", db.link_document_ids)
    monkeypatch.setattr(C, "load_bank_config", lambda: dict(BANK_CONFIG))
    monkeypatch.setattr(C, "read_connection", lambda org, cid, col, env=None: cnx)
    monkeypatch.setattr(C, "sap_defaults", lambda org, bukrs=None: {})
    monkeypatch.setattr(C, "sap_customer_for", lambda org, name: None)
    monkeypatch.setattr(C, "db_company_codes", lambda org, refs: {})
    monkeypatch.setattr(C, "bank_document_id", lambda org, utr, env=None: None)
    import bank_posting.invoice_post as invoice_post
    monkeypatch.setattr(invoice_post, "bt3i_document_ids", lambda org, refs: {})
    payload = {"org_id": ORG, "connection_id": CNX, "currency": "INR", "posting_date": "2026-12-31",
               "value_date": "2026-12-31", "bank_gl": "24500000", "match_by": match_by}
    if payment_doc:
        payload["payment_doc"] = payment_doc
    return C.process_clearing(payload, dry_run=dry_run, update_db=db is not None, match_by=match_by,
                              index=sap_index(rows))


# --- SAP SOAP-RFC replaced by FakeSAP ---------------------------------------------------------------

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
