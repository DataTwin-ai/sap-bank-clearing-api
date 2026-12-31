"""
POST /api/clearing/post, update_db = true: after SAP posted the clearing, both DataTwin tables get the SAP
document - active_cnx.clearingdocid (clearing document) and active_bs.documentid (bank receipt document of
the bank row with the connection's UTR), as POST /api/bank/post already does for active_bs.

The API code runs for real; SAP (FakeSAP) and the two database writes (FakeDB) are replaced.
"""
from clearing_fixtures import CNX, INVOICE, ORG, UTR, FakeDB, connection, run_clearing

CNX_ROWS = connection([("1700500003", "446040.00")], "446040.00")
PAYMENT = {  # bank receipt already posted on account in SAP (open customer credit)
    "bukrs": "DATA", "kunnr": "1000000147", "belnr": "1400000099", "gjahr": "2026", "buzei": "002",
    "blart": "DZ", "budat": "2026-12-30", "cpudt": "2026-12-30", "shkzg": "H", "wrbtr": 446040.0,
    "waers": "INR", "xblnr": "", "zuonr": UTR, "augbl": "", "augdt": "0000-00-00", "hkont": "0024430000", "sgtxt": "",
}


def test_post_and_clear_writes_the_posting_document_to_active_bs(monkeypatch, sap):
    sap()
    db = FakeDB()

    r = run_clearing(monkeypatch, CNX_ROWS, [INVOICE], "BELNR", dry_run=False, db=db)

    assert r["result"] == "SUCCESS", r["message"]
    assert db.clearing_docs == [(ORG, CNX, "1400000001")]
    assert db.links == [([{"assignment": UTR, "document_no": "1400000001"}], ORG, False, True)]
    assert r["db_update"]["active_bs"]["bank_updated"] == 1


def test_clear_only_writes_the_earlier_payment_document_to_active_bs(monkeypatch, sap):
    sap()
    db = FakeDB()

    r = run_clearing(monkeypatch, CNX_ROWS, [INVOICE, PAYMENT], "BELNR", dry_run=False, db=db,
                     payment_doc="1400000099")

    assert r["result"] == "SUCCESS", r["message"]
    assert r["mode"] == "clear_only"
    assert db.links == [([{"assignment": UTR, "document_no": "1400000099"}], ORG, False, True)]


def test_active_bs_failure_keeps_the_sap_result_and_the_clearing_document(monkeypatch, sap):
    sap()
    db = FakeDB(link_error="connection refused")

    r = run_clearing(monkeypatch, CNX_ROWS, [INVOICE], "BELNR", dry_run=False, db=db)

    assert r["result"] == "SUCCESS"
    assert db.clearing_docs == [(ORG, CNX, "1400000001")]
    assert "connection refused" in r["db_update"]["active_bs"]["error"]


def test_nothing_is_written_when_sap_posts_nothing(monkeypatch, sap):
    sap(period_open=False)
    db = FakeDB()

    r = run_clearing(monkeypatch, CNX_ROWS, [INVOICE], "BELNR", dry_run=False, db=db)

    assert r["result"] == "ERROR"
    assert db.clearing_docs == [] and db.links == []


def test_dry_run_writes_nothing(monkeypatch, sap):
    sap()
    db = FakeDB()

    r = run_clearing(monkeypatch, CNX_ROWS, [INVOICE], "BELNR", dry_run=True, db=db)

    assert r["result"] == "VALID"
    assert db.clearing_docs == [] and db.links == []
