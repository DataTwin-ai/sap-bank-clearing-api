"""
SAP RFC calls over SOAP (/sap/bc/soap/rfc) for the watermark pull.

Z_DT_DELTA_READ (function group ZDT_DELTA, see sap_abap/Z_DT_DELTA_READ.abap) returns the rows of a
delta table created or changed since a watermark, serialized like ZGENERIC_DATA_SRV, plus SAP's clock.
Uses the same SAP connection settings and login guard as the OData extractor.
"""

import json
import xml.etree.ElementTree as ET
from datetime import datetime
from typing import Any, Dict, List, Optional, Tuple
from xml.sax.saxutils import escape as xml_escape

import requests
import urllib3
from requests.auth import HTTPBasicAuth

import sap_guard
import settings
from logger_setup import get_logger
from sap_odata_extractor import SAPODataError, clean_table_name, load_sap_odata_config

urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)
logger = get_logger("SAP_Pipeline.RFC")

NS = "urn:sap-com:document:sap:rfc:functions"


def delta_function() -> str:
    return settings.get("delta", "watermark_function", "DELTA_WATERMARK_FUNCTION", "Z_DT_DELTA_READ")


class SAPRfcClient:
    def __init__(self, config: Optional[Dict[str, Any]] = None):
        self.config = config or load_sap_odata_config()
        scheme = "https" if self.config.get("use_https", True) else "http"
        self.url = f"{scheme}://{self.config['host']}:{self.config['port']}/sap/bc/soap/rfc"
        self.timeout = int(self.config.get("timeout", 90))
        self.session = requests.Session()
        self.session.auth = HTTPBasicAuth(self.config["user"], self.config["password"])
        self.session.verify = bool(self.config.get("verify_ssl", False))

    def call(self, fm: str, params: Dict[str, Any]) -> Dict[str, str]:
        """Calls an RFC function; returns its export parameters as strings."""
        sap_guard.check(self.config)
        body = "".join(f"<{k}>{xml_escape(str(v))}</{k}>" for k, v in params.items() if v not in (None, ""))
        env = ('<?xml version="1.0" encoding="utf-8"?>'
               '<soapenv:Envelope xmlns:soapenv="http://schemas.xmlsoap.org/soap/envelope/" '
               f'xmlns:urn="{NS}"><soapenv:Body><urn:{fm}>{body}</urn:{fm}></soapenv:Body></soapenv:Envelope>')
        resp = self.session.post(
            self.url, params={"sap-client": str(self.config.get("client", "200"))}, data=env.encode("utf-8"),
            timeout=self.timeout, headers={"Content-Type": "text/xml; charset=utf-8", "SOAPAction": f"{NS}:{fm}"},
        )
        if resp.status_code == 401:
            sap_guard.record_auth_failure(self.config, resp.text[:200])
            raise SAPODataError(f"SAP login failed (401) as '{self.config.get('user')}'")
        root = ET.fromstring(resp.content) if resp.content.strip().startswith(b"<") else None
        fault = root.find(".//faultstring") if root is not None else None
        if resp.status_code != 200 or fault is not None:
            detail = fault.text if fault is not None else resp.text[:300]
            raise SAPODataError(f"SOAP-RFC {fm} failed (HTTP {resp.status_code}): {detail}")
        sap_guard.record_success(self.config)
        out = root.find(f".//{{{NS}}}{fm}.Response")
        if out is None:
            raise SAPODataError(f"SOAP-RFC {fm}: unexpected response {resp.text[:300]}")
        return {child.tag.split("}")[-1]: (child.text or "") for child in out}

    def sap_clock(self) -> datetime:
        """SAP server date + time (the watermark source; never the local clock)."""
        out = self.call(delta_function(), {"IV_TABLE": "BKPF", "IV_FROM_DATE": "2000-01-01",
                                           "IV_FROM_TIME": "00:00:00", "IV_ONLY_TIME": "X"})
        return _parse_sap_ts(out["EV_SNAPSHOT_DATE"], out["EV_SNAPSHOT_TIME"])

    def changed_rows(self, table: str, since: datetime) -> Tuple[List[Dict[str, Any]], datetime]:
        """Rows of `table` created or changed since `since` (SAP time) and SAP's clock at the start."""
        table = clean_table_name(table)
        out = self.call(delta_function(), {"IV_TABLE": table, "IV_FROM_DATE": since.strftime("%Y-%m-%d"),
                                           "IV_FROM_TIME": since.strftime("%H:%M:%S")})
        if out.get("EV_MESSAGE"):
            raise SAPODataError(f"{delta_function()} {table}: {out['EV_MESSAGE']}")
        rows = json.loads(out.get("EV_ROWS_JSON") or "[]")
        rows = [{str(k).lower(): v for k, v in r.items()} for r in rows]
        return rows, _parse_sap_ts(out["EV_SNAPSHOT_DATE"], out["EV_SNAPSHOT_TIME"])


def _parse_sap_ts(d: str, t: str) -> datetime:
    d = d.replace("-", "")
    t = t.replace(":", "")
    return datetime.strptime(d + t, "%Y%m%d%H%M%S")
