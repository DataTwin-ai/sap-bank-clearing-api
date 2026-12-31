"""
House bank accounts (T012K) in the new SAP (S/4, A4H client 400): T012K is replaced by the CDS view
V_T012K_DDL and ZGENERIC_DATA_SRV cannot read either ("Use the associated entity V_T012K_DDL" /
'"." is invalid here' for the view's .NODE1 field). RFC_READ_TABLE over SOAP-RFC reads T012K fine.
"""
import xml.etree.ElementTree as ET

import bank_posting.posting as P
from clearing_fixtures import sap_index

NS = "urn:sap-com:document:sap:rfc:functions"

# RFC_READ_TABLE response as the new SAP sends it (fixed-width WA, offsets in FIELDS)
T012K_RESPONSE = f"""
<urn:RFC_READ_TABLE.Response xmlns:urn="{NS}">
  <ET_DATA></ET_DATA>
  <DATA>
    <item><WA>1810INBK1INAC179621000007622    INR  0011001000</WA></item>
    <item><WA>1810INBK1USDAC79621000007626    USD  0011001000</WA></item>
    <item><WA>TR021000 1000 123456789         INR  0000130000</WA></item>
  </DATA>
  <FIELDS>
    <item><FIELDNAME>BUKRS</FIELDNAME><OFFSET>000000</OFFSET><LENGTH>000004</LENGTH><TYPE>C</TYPE></item>
    <item><FIELDNAME>HBKID</FIELDNAME><OFFSET>000004</OFFSET><LENGTH>000005</LENGTH><TYPE>C</TYPE></item>
    <item><FIELDNAME>HKTID</FIELDNAME><OFFSET>000009</OFFSET><LENGTH>000005</LENGTH><TYPE>C</TYPE></item>
    <item><FIELDNAME>BANKN</FIELDNAME><OFFSET>000014</OFFSET><LENGTH>000018</LENGTH><TYPE>C</TYPE></item>
    <item><FIELDNAME>WAERS</FIELDNAME><OFFSET>000032</OFFSET><LENGTH>000005</LENGTH><TYPE>C</TYPE></item>
    <item><FIELDNAME>HKONT</FIELDNAME><OFFSET>000037</OFFSET><LENGTH>000010</LENGTH><TYPE>C</TYPE></item>
  </FIELDS>
  <OPTIONS></OPTIONS>
</urn:RFC_READ_TABLE.Response>"""

ODATA_T012K_ERROR = ('SAP HTTP 500 on TableDataSet: {"error":{"code":"CX_SY_DYNAMIC_OSQL_SEMANTICS",'
                     '"message":{"value":"The parser produced the error: Use the associated entity \\"V_T012K_DDL\\"."}}}')


class _ODataT012K:
    """OData read of T012K: fails as in the new SAP, or returns `rows` (ECC)."""
    def __init__(self, rows=None):
        self.rows, self.calls = rows, []

    def fetch_table_data(self, table):
        import pandas as pd
        self.calls.append(table)
        if self.rows is None:
            raise RuntimeError(ODATA_T012K_ERROR)
        return pd.DataFrame(self.rows)


def _fake_rfc(monkeypatch, response=T012K_RESPONSE, error=None):
    sent = []

    def _post(client, fm, body):
        sent.append((fm, body))
        if error:
            raise RuntimeError(error)
        return ET.fromstring(response)

    monkeypatch.setattr(P, "load_sap_odata_config",
                        lambda: {"host": "sap", "port": 44383, "client": "400", "user": "u", "password": "p"})
    monkeypatch.setattr(P.SAPBankPostingClient, "_post", _post)
    return sent


def _index(odata_rows=None):
    idx = sap_index([])
    idx._x = _ODataT012K(odata_rows)
    idx._house_banks = None
    return idx


def test_read_table_parses_fixed_width_rows(monkeypatch):
    sent = _fake_rfc(monkeypatch)
    rows = P.SAPBankPostingClient().read_table("T012K", ["BUKRS", "HBKID", "HKTID", "BANKN", "WAERS", "HKONT"])

    assert rows[0] == {"bukrs": "1810", "hbkid": "INBK1", "hktid": "INAC1", "bankn": "79621000007622",
                       "waers": "INR", "hkont": "0011001000"}
    assert rows[2]["hbkid"] == "1000" and rows[2]["bankn"] == "123456789"
    fm, body = sent[0]
    assert fm == "RFC_READ_TABLE"
    assert "<QUERY_TABLE>T012K</QUERY_TABLE>" in body
    assert "<item><FIELDNAME>HKONT</FIELDNAME></item>" in body
    assert "<DATA/>" in body   # tables are only returned when they are sent


def test_house_banks_are_read_via_rfc_without_trying_odata(monkeypatch):
    # OData T012K fails in S/4 after its retries (~15 s): RFC_READ_TABLE is read first
    sent = _fake_rfc(monkeypatch)
    idx = _index()

    accounts = idx.house_bank_accounts("1810")

    assert idx.house_bank_error is None
    assert idx._x.calls == [] and [fm for fm, _ in sent] == ["RFC_READ_TABLE"]
    assert [(a["hbkid"], a["hktid"], a["waers"], a["hkont"]) for a in accounts] == [
        ("INBK1", "INAC1", "INR", "0011001000"), ("INBK1", "USDAC", "USD", "0011001000")]
    assert idx.house_bank_accounts("DATA") == []   # DATA has no house bank account in the new SAP


def test_bank_gl_from_rfc_house_bank_by_account_number(monkeypatch):
    _fake_rfc(monkeypatch)
    gl, note, err = P.sap_bank_gl(_index(), "1810", "USD", bank_account="79621000007626")

    assert err is None and gl == "0011001000"
    assert "INBK1/USDAC" in note


def test_odata_is_the_fallback_when_rfc_read_table_fails(monkeypatch):
    _fake_rfc(monkeypatch, error="SOAP-RFC RFC_READ_TABLE failed (HTTP 500): no authorization")
    idx = _index(odata_rows=[{"bukrs": "1810", "hbkid": "INBK1", "hktid": "INAC1", "bankn": "79621000007622",
                              "waers": "INR", "hkont": "0011001000"}])

    accounts = idx.house_bank_accounts("1810")

    assert idx.house_bank_error is None and idx._x.calls == ["T012K"]
    assert [a["hkont"] for a in accounts] == ["0011001000"]


def test_both_reads_fail_keeps_the_error(monkeypatch):
    _fake_rfc(monkeypatch, error="SOAP-RFC RFC_READ_TABLE failed (HTTP 500): no authorization")
    idx = _index()

    assert idx.house_bank_accounts("1810") == []
    assert "V_T012K_DDL" in idx.house_bank_error and "RFC_READ_TABLE" in idx.house_bank_error
