"""
The delta poller reads SAP two ways:
  * full read      ZGENERIC_DATA_SRV (OData)  BSID/BSAD: MANDT '', empty dates '0000-00-00'
  * watermark read Z_DT_DELTA_READ (RFC)      MANDT '400', empty dates ''
MANDT and AUGDT are key fields of BSID/BSAD, so without alignment one SAP line got two key hashes,
two passports and two BT3H rows; the full compare then marked the watermark copy REMOVED while the
invoice was still open.
"""
import os
import sys
from datetime import datetime

SYNC_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "sap-extraction-api")
# the sync service has its own modules with the bank API's names: load delta against those,
# then give the bank API tests their modules back
_SHARED = ("db_manager", "logger_setup", "main", "sap_odata_extractor")
_bank_modules = {name: sys.modules.pop(name) for name in _SHARED if name in sys.modules}
sys.path.insert(0, SYNC_DIR)
try:
    import delta  # noqa: E402
    import sap_rfc  # noqa: E402,F401  (imported by delta._read_sap)
finally:
    sys.path.remove(SYNC_DIR)
    sys.path.append(SYNC_DIR)   # delta / sap_rfc import more sync modules lazily
    for name in _SHARED:
        sys.modules.pop(name, None)
    sys.modules.update(_bank_modules)

META = [
    {"column_name": "MANDT", "position": 1, "data_type": "CLNT", "length": 3, "is_key": True},
    {"column_name": "BUKRS", "position": 2, "data_type": "CHAR", "length": 4, "is_key": True},
    {"column_name": "AUGDT", "position": 3, "data_type": "DATS", "length": 8, "is_key": True},
    {"column_name": "BELNR", "position": 4, "data_type": "CHAR", "length": 10, "is_key": True},
    {"column_name": "BUZEI", "position": 5, "data_type": "NUMC", "length": 3, "is_key": True},
    {"column_name": "BUDAT", "position": 6, "data_type": "DATS", "length": 8, "is_key": False},
    {"column_name": "MADAT", "position": 7, "data_type": "DATS", "length": 8, "is_key": False},
]

# the same open item as each read returns it (values seen in the new SAP, client 400)
FULL_READ = {"mandt": "", "bukrs": "DATA", "augdt": "0000-00-00", "belnr": "1700500006", "buzei": "001",
             "budat": "2026-12-23", "madat": "0000-00-00"}
WATERMARK_READ = {"mandt": "400", "bukrs": "DATA", "augdt": "", "belnr": "1700500006", "buzei": 1,
                  "budat": "2026-12-23", "madat": ""}


def _keys_and_hashes(rows):
    spec = delta.build_spec(META)
    return delta.normalise_rows("BSID", spec, rows)


def test_watermark_row_gets_the_key_of_the_full_read():
    full = _keys_and_hashes([FULL_READ])
    aligned = delta.align_watermark_rows(META, [dict(WATERMARK_READ)], sample=FULL_READ)
    watermark = _keys_and_hashes(aligned)

    assert set(watermark) == set(full)                       # same key hash -> same passport
    assert list(watermark.values()) == list(full.values())  # same values -> not seen as CHANGED


def test_client_follows_the_full_read_of_the_table():
    # VBRK is a real table: there the full read does return the client
    aligned = delta.align_watermark_rows(META, [dict(WATERMARK_READ)], sample={**FULL_READ, "mandt": "400"})
    assert aligned[0]["mandt"] == "400"


def test_dates_are_aligned_without_a_sample():
    aligned = delta.align_watermark_rows(META, [dict(WATERMARK_READ)], sample=None)
    assert aligned[0]["augdt"] == "0000-00-00"
    assert aligned[0]["madat"] == "0000-00-00"
    assert aligned[0]["budat"] == "2026-12-23"
    assert aligned[0]["mandt"] == "400"   # no sample: client left as SAP sent it


def test_columns_the_full_read_does_not_have_are_dropped():
    # VBRP: CWM_MENGE / CWM_MEINS come only from the watermark read
    row = dict(WATERMARK_READ, cwm_menge=0.0, cwm_meins="")
    aligned = delta.align_watermark_rows(META, [row], sample=FULL_READ)
    assert "cwm_menge" not in aligned[0] and "cwm_meins" not in aligned[0]
    assert aligned[0]["belnr"] == "1700500006"


class _Cursor:
    """state row: watermark known, full compare not due -> watermark pull"""
    def execute(self, sql, params=None):
        pass

    def fetchone(self):
        return datetime(2026, 12, 31, 9, 0, 0), False


class _OData:
    config = {}

    def __init__(self):
        self.sampled = []

    def get_table_metadata(self, table):
        return META

    def sample_row(self, table):
        self.sampled.append(table)
        return dict(FULL_READ)


class _Rfc:
    def __init__(self, config):
        pass

    def changed_rows(self, table, since):
        return [dict(WATERMARK_READ)], datetime(2026, 12, 31, 9, 20, 0)


def test_watermark_poll_returns_rows_in_the_full_read_format(monkeypatch):
    import sap_rfc
    monkeypatch.setattr(sap_rfc, "SAPRfcClient", _Rfc)
    odata = _OData()
    cfg = {"mode": "watermark", "full_compare_minutes": 1440, "overlap_minutes": 10}

    snap, mode, _clock = delta._read_sap(_Cursor(), "BSID", "active_bsid", cfg, odata)

    assert mode == "watermark"
    assert odata.sampled == ["BSID"]
    assert snap["rows"] == [FULL_READ | {"buzei": 1}]


def test_no_rows_no_sample_call(monkeypatch):
    import sap_rfc

    class _NoRows(_Rfc):
        def changed_rows(self, table, since):
            return [], datetime(2026, 12, 31, 9, 20, 0)

    monkeypatch.setattr(sap_rfc, "SAPRfcClient", _NoRows)
    odata = _OData()
    cfg = {"mode": "watermark", "full_compare_minutes": 1440, "overlap_minutes": 10}

    snap, mode, _clock = delta._read_sap(_Cursor(), "BSID", "active_bsid", cfg, odata)

    assert mode == "watermark" and snap["rows"] == [] and odata.sampled == []
