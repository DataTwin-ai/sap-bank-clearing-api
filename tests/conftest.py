import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


@pytest.fixture
def sap(monkeypatch):
    """sap(**FakeSAP options) -> FakeSAP; the SOAP-RFC calls of SAPBankPostingClient go to it."""
    def _sap(**kw):
        import bank_posting.posting as P
        from clearing_fixtures import FakeSAP

        fake = FakeSAP(**kw)
        monkeypatch.setattr(P, "load_sap_odata_config",
                            lambda: {"host": "sap", "port": 44383, "client": "400", "user": "u", "password": "p"})
        monkeypatch.setattr(P.SAPBankPostingClient, "_call", lambda client, fm, params: fake.call(client, fm, params))
        return fake
    return _sap
