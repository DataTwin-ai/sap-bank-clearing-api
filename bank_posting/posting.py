"""
=============================================================================
Bank Receipt Posting with Clearing (F-30 replacement) - API backend
=============================================================================
Input  : Excel file (same layout as ZFI_BANK_PROGRAM / BANK EXCEL SHEET.xlsx)
         or a JSON list of items.
Steps  : 1. Read + normalise rows (dates, amounts, customer ALPHA format)
         2. Validate (mandatory fields, Dr = Cr, duplicates in the batch)
         3. Check the invoice is an OPEN item in live SAP BSID
            (via ZGENERIC_DATA_SRV, read-only)
         4. If not dry_run: call RFC function Z_BANK_POST_CLEAR for each valid row
            via SOAP-RFC (/sap/bc/soap/rfc). The ABAP side calls
            POSTING_INTERFACE_CLEARING and returns posting + clearing document.
Output : JSON with a result per row.
=============================================================================
"""

import configparser
import os
import re
import uuid
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path, PureWindowsPath
from typing import Any, Dict, List, Optional, Tuple

import sys

import xml.etree.ElementTree as ET
from xml.sax.saxutils import escape as xml_escape

import requests
from requests.auth import HTTPBasicAuth

# Shared project modules (logger, SAP OData client, config.ini) live in the parent folder
PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from logger_setup import get_logger
from sap_odata_extractor import SAPODataExtractor, load_sap_odata_config

logger = get_logger("SAP_Pipeline.BankPosting")

CONFIG_PATH = PROJECT_ROOT / "config.ini"
MATCH_FIELDS = ("XBLNR", "ZUONR", "BELNR")

# Excel header -> internal field. Same 17 columns as ZFI_BANK_PROGRAM.
EXCEL_COLUMNS = {
    "BLDAT": "doc_date",
    "BLART": "doc_type",
    "BUKRS": "company_code",
    "BUDAT": "posting_date",
    "MONAT": "period",
    "WAERS": "currency",
    "NEWBS_1": "cust_posting_key",
    "NEWKO_1": "customer",
    "WRBTR_1": "cust_amount",
    "ZFBDT": "baseline_date",
    "ZUONR_1": "invoice_ref",
    "SGTXT_1": "cust_text",
    "NEWBS_2": "bank_posting_key",
    "NEWKO_2": "bank_gl",
    "WRBTR_2": "amount",
    "ZUONR_2": "bank_assignment",
    "SGTXT_2": "item_text",
    # optional: account number the money came into (SAP T012K-BANKN) -> bank G/L from SAP
    "BANKN": "bank_account",
}


# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------
def load_bank_config() -> Dict[str, str]:
    cfg = configparser.ConfigParser()
    cfg.read(CONFIG_PATH, encoding="utf-8")
    sec = cfg["bank_posting"] if cfg.has_section("bank_posting") else {}
    return {
        "rfc_function": sec.get("rfc_function", "Z_BANK_POST_CLEAR"),
        # connection clearing (POST /api/clearing/post): one bank receipt, several invoices
        "clearing_rfc_function": sec.get("clearing_rfc_function", "Z_BANK_POST_CLEAR_MULTI"),
        # two-step flow: bank receipt posted on account (clear = false), cleared later after the match
        "post_only_rfc_function": sec.get("post_only_rfc_function", "Z_BANK_POST"),
        "clear_only_rfc_function": sec.get("clear_only_rfc_function", "Z_CUST_CLEAR"),
        "clearing_doc_type": sec.get("clearing_doc_type", "DZ").strip().upper(),
        "cnx_clearing_column": sec.get("cnx_clearing_column", "clearingdocid").strip().lower(),
        # BELNR = SAP document number from active_bt3i.documentid (set by /api/invoice/post)
        "clearing_match_by": sec.get("clearing_match_by", "BELNR").strip().upper(),
        # new customer invoices (POST /api/invoice/post)
        "invoice_rfc_function": sec.get("invoice_rfc_function", "Z_INVOICE_POST"),
        "invoice_doc_type": sec.get("invoice_doc_type", "DR").strip().upper(),
        # bank receipts without a currency (POST /api/clearing/match), after [org:<org_id>] currency
        "bank_currency": sec.get("bank_currency", "INR").strip().upper(),
        "default_doc_type": sec.get("default_doc_type", "DZ"),
        "default_match_by": sec.get("default_match_by", "XBLNR").upper(),
        "check_open_items": sec.get("check_open_items", "true").lower()
        in ("true", "1", "yes"),
        # Tenant files in S3: {tenant_id} lower-cased, {suffix_s3} from the active env section
        "s3_bucket_template": sec.get(
            "s3_bucket_template", "dt-{tenant_id}{suffix_s3}"
        ),
        "s3_key_template": sec.get("s3_key_template", "{dir}/{org_id}/{name}"),
    }


def _plain_config() -> configparser.ConfigParser:
    """config.ini without interpolation (customer names may contain %); keys: lower case, single spaces."""
    cfg = configparser.ConfigParser(interpolation=None)
    cfg.optionxform = lambda s: " ".join(str(s).split()).lower()  # type: ignore[method-assign]
    cfg.read(CONFIG_PATH, encoding="utf-8")
    return cfg


def _org_section(cfg: configparser.ConfigParser, prefix: str, org_id: Optional[str]) -> Optional[str]:
    want = f"{prefix}:{(org_id or '').strip()}".lower()
    return next((s for s in cfg.sections() if s.strip().lower() == want), None) if org_id else None


def org_settings(org_id: Optional[str]) -> Dict[str, str]:
    """
    [org:<org_id>] in config.ini: SAP values for one organisation, used when the request
    (and the Excel file) leave them out. Keys: company_code, currency, customer, gl_account,
    tax_code, doc_type, bank_gl, value_date_required, house_bank, house_bank_account.
    """
    cfg = _plain_config()
    sec = _org_section(cfg, "org", org_id)
    return {k: v.strip() for k, v in cfg[sec].items() if v.strip()} if sec else {}


def sap_customer_for(org_id: Optional[str], name: Optional[str]) -> Optional[str]:
    """
    [customers:<org_id>] in config.ini: DataTwin customer name (active_bt3i.sendername /
    active_cnx.customername) = SAP customer number. Case and extra spaces are ignored.
    """
    key = " ".join(str(name or "").split()).lower()
    if not key:
        return None
    cfg = _plain_config()
    sec = _org_section(cfg, "customers", org_id)
    value = cfg[sec].get(key, "").strip() if sec else ""
    return value or None


def is_true(value: Any) -> bool:
    return str(value or "").strip().lower() in ("true", "1", "yes", "x", "on")


# Values that belong to an SAP company code: [company:<bukrs>] in config.ini
COMPANY_KEYS = ("currency", "gl_account", "tax_code", "doc_type", "bank_gl",
                "house_bank", "house_bank_account", "value_date_required")


def company_settings(bukrs: Optional[str]) -> Dict[str, str]:
    """[company:<bukrs>] in config.ini: bank G/L, house bank, revenue G/L, tax code ... of one company code."""
    cfg = _plain_config()
    sec = _org_section(cfg, "company", (bukrs or "").strip().upper())
    return {k: v.strip() for k, v in cfg[sec].items() if v.strip()} if sec else {}


def sap_defaults(org_id: Optional[str], bukrs: Optional[str]) -> Dict[str, str]:
    """
    Fallback values for one row, used only where the request / Excel leave a field empty:
      company_code (and customer) from [org:<org_id>];
      company keys from [company:<bukrs>], else from [org:<org_id>] when that org's
      company_code is this company (an org can have items in several company codes).
    """
    org = org_settings(org_id)
    org_company = org.get("company_code", "").strip().upper()
    bukrs = (bukrs or org_company or "").strip().upper()
    out = {k: v for k, v in org.items() if k not in COMPANY_KEYS}
    if not org_company or org_company == bukrs:
        out.update({k: v for k, v in org.items() if k in COMPANY_KEYS})
    out.update({k: v for k, v in company_settings(bukrs).items() if k in COMPANY_KEYS})
    return out


def db_company_codes(org_id: Optional[str], refs: List[str], env: Optional[str] = None) -> Dict[str, List[str]]:
    """
    Company codes stored with these document numbers in DataTwin (SAP extraction fills bukrs):
    active_bt3i.documentnumber, active_bt3h.documentnumber / documentref. Key: upper-cased number.
    """
    refs = sorted({r.strip().upper() for r in refs if r and r.strip()})
    if not refs or not org_id:
        return {}
    import psycopg2
    from db_manager import get_db_credentials

    c = get_db_credentials(env)
    conn = psycopg2.connect(host=c["host"], port=c["port"], user=c["user"],
                            password=c["password"], dbname=c["database"])
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT ref, array_agg(DISTINCT b) FROM ("
                "  SELECT upper(trim(documentnumber)) AS ref, nullif(trim(bukrs::text), '') AS b"
                "    FROM public.active_bt3i WHERE orgid = %s AND upper(trim(documentnumber)) = ANY(%s)"
                "  UNION ALL SELECT upper(trim(documentnumber)), nullif(trim(bukrs::text), '')"
                "    FROM public.active_bt3h WHERE orgid = %s AND upper(trim(documentnumber)) = ANY(%s)"
                "  UNION ALL SELECT upper(trim(documentref)), nullif(trim(bukrs::text), '')"
                "    FROM public.active_bt3h WHERE orgid = %s AND upper(trim(documentref)) = ANY(%s)"
                ") x WHERE b IS NOT NULL GROUP BY ref",
                (org_id, refs) * 3,
            )
            return {r[0]: sorted(r[1]) for r in cur.fetchall()}
    finally:
        conn.close()


# SAP tables the validation can use. List them in [sap] tables (config.ini).
# BSID is always read; each other table adds its check when listed.
SAP_TABLE_RULES = {
    "BSID": "open customer items: the invoice must be open",
    "BSAD": "cleared customer items: say when the invoice is already cleared",
    "KNA1": "customer master: customer exists, not blocked / flagged for deletion",
    "KNB1": "customer per company code: customer is created for the company code",
}


def configured_sap_tables() -> Tuple[List[str], List[str]]:
    """Read [sap] tables. Returns (tables with a validation rule, tables without one)."""
    cfg = configparser.ConfigParser()
    cfg.read(CONFIG_PATH, encoding="utf-8")
    raw = cfg.get("sap", "tables", fallback="BSID")
    names: List[str] = []
    for t in re.split(r"[,\s;]+", raw):
        t = t.strip().upper()
        if t and t not in names:
            names.append(t)
    used = ["BSID"] + [t for t in names if t in SAP_TABLE_RULES and t != "BSID"]
    ignored = [t for t in names if t not in SAP_TABLE_RULES]
    if ignored:
        logger.warning(
            f"[sap] tables: no validation rule for {', '.join(ignored)} - not read "
            f"(supported: {', '.join(SAP_TABLE_RULES)})"
        )
    return used, ignored


def _s3_suffix() -> str:
    cfg = configparser.ConfigParser()
    cfg.read(CONFIG_PATH, encoding="utf-8")
    env = (
        os.getenv("APP_ENV")
        or os.getenv("DB_ENV")
        or cfg.get("environment", "current_env", fallback="development")
    ).strip()
    return (
        cfg.get(env, "suffix_s3", fallback="-dev") if cfg.has_section(env) else "-dev"
    )


def tenant_s3_location(
    file_path: str, tenant_id: str, org_id: Optional[str] = None
) -> Tuple[str, str]:
    r"""
    Map a client path to the tenant's S3 object, e.g.
    C:\SAP\BANK.xlsx + DM00005 / OM0000000001 -> (dt-dm00005-dev, SAP/OM0000000001/BANK.xlsx)

    Key template placeholders: {path} = full path without drive (SAP/BANK.xlsx),
    {dir} = folder part (SAP), {name} = file name (BANK.xlsx), {org_id}, {tenant_id}.
    """
    cfg = load_bank_config()
    win = PureWindowsPath(file_path.strip())
    parts = [p for p in win.parts if p not in (win.anchor, "\\", "/")]
    rel = "/".join(parts).lstrip("/")
    if not rel:
        raise ValueError("file_path is empty")
    bucket = cfg["s3_bucket_template"].format(
        tenant_id=tenant_id.strip().lower(),
        org_id=(org_id or "").strip(),
        suffix_s3=_s3_suffix(),
    )
    key = file_path
    key = re.sub(r"/{2,}", "/", key)
    return bucket, key


# ---------------------------------------------------------------------------
# Normalisation helpers
# ---------------------------------------------------------------------------
def _blank(v: Any) -> bool:
    return v is None or str(v).strip() in ("", "nan", "None")


def parse_date(v: Any) -> Optional[date]:
    if _blank(v):
        return None
    if isinstance(v, datetime):
        return v.date()
    if isinstance(v, date):
        return v
    s = str(v).strip()
    for fmt in ("%d.%m.%Y", "%Y-%m-%d", "%d/%m/%Y", "%d-%m-%Y", "%Y%m%d"):
        try:
            return datetime.strptime(s[:10], fmt).date()
        except ValueError:
            pass
    return None


def parse_amount(v: Any) -> Optional[Decimal]:
    """Accepts 15000 / 15000.00 / 8250,50 / 8,250.50 / 8.250,50."""
    if _blank(v):
        return None
    if isinstance(v, (int, float, Decimal)):
        return Decimal(str(v)).quantize(Decimal("0.01"))
    s = str(v).strip().replace(" ", "")
    if "," in s and "." in s:
        dec = "," if s.rfind(",") > s.rfind(".") else "."
        s = s.replace("." if dec == "," else ",", "").replace(dec, ".")
    elif "," in s:
        # single comma not followed by exactly 3 digits -> decimal comma (8250,50)
        # otherwise thousands separators (1,234,567)
        tail = s.rpartition(",")[2]
        s = (
            s.replace(",", ".")
            if s.count(",") == 1 and len(tail) != 3
            else s.replace(",", "")
        )
    try:
        return Decimal(s).quantize(Decimal("0.01"))
    except InvalidOperation:
        return None


def alpha(v: Any, length: int = 10) -> str:
    """SAP ALPHA conversion: numeric keys are left-padded with zeros."""
    s = "" if _blank(v) else str(v).strip().upper()
    if s.endswith(".0") and s[:-2].isdigit():
        s = s[:-2]
    return s.zfill(length) if s.isdigit() else s


def _text(v: Any) -> str:
    if _blank(v):
        return ""
    s = str(v).strip()
    return s[:-2] if s.endswith(".0") and s[:-2].isdigit() else s


# ---------------------------------------------------------------------------
# Input readers
# ---------------------------------------------------------------------------
def data_dir() -> Path:
    """Folder for uploaded / dropped Excel files: DATA_DIR env var or ./data (cwd)."""
    raw = os.environ.get("DATA_DIR") or "data"
    path = Path(raw).expanduser()
    return path if path.is_absolute() else Path.cwd() / path


_S3_HTTP_PATTERNS = (
    # https://<bucket>.s3.<region>.amazonaws.com/<key>  or  https://<bucket>.s3.amazonaws.com/<key>
    re.compile(
        r"^https?://(?P<bucket>[^./]+(?:\.[^./]+)*?)\.s3[.-](?:[a-z0-9-]+\.)?amazonaws\.com/(?P<key>.+)$",
        re.I,
    ),
    # https://s3.<region>.amazonaws.com/<bucket>/<key>
    re.compile(
        r"^https?://s3[.-](?:[a-z0-9-]+\.)?amazonaws\.com/(?P<bucket>[^/]+)/(?P<key>.+)$",
        re.I,
    ),
)


def parse_s3_uri(file_path: str) -> Optional[Tuple[str, str]]:
    """Return (bucket, key) for s3://bucket/key or an S3 https URL, else None."""
    from urllib.parse import unquote

    fp = (file_path or "").strip()
    if fp.lower().startswith("s3://"):
        bucket, _, key = fp[5:].partition("/")
        return (bucket, key) if bucket and key else None
    for pat in _S3_HTTP_PATTERNS:
        m = pat.match(fp.split("?", 1)[0])
        if m:
            return m.group("bucket"), unquote(m.group("key"))
    return None


def download_from_s3(bucket: str, key: str) -> Path:
    """Download s3://bucket/key into <data>/s3/ and return the local path."""
    import boto3
    from botocore.exceptions import BotoCoreError, ClientError

    name = re.sub(r"[^A-Za-z0-9._ -]", "_", PureWindowsPath(key).name) or "file.xlsx"
    folder = data_dir() / "s3"
    folder.mkdir(parents=True, exist_ok=True)
    target = folder / f"{datetime.now():%Y%m%d_%H%M%S}_{name}"
    region = (
        os.environ.get("AWS_REGION")
        or os.environ.get("AWS_DEFAULT_REGION")
        or "us-east-1"
    )
    try:
        boto3.client("s3", region_name=region).download_file(bucket, key, str(target))
    except ClientError as e:
        code = e.response.get("Error", {}).get("Code", "")
        if code in ("404", "NoSuchKey", "NoSuchBucket"):
            raise FileNotFoundError(f"S3 file not found: s3://{bucket}/{key}") from e
        raise RuntimeError(
            f"Could not download s3://{bucket}/{key}: {code or e}"
        ) from e
    except BotoCoreError as e:
        raise RuntimeError(f"Could not download s3://{bucket}/{key}: {e}") from e
    logger.info(f"[BANK POST] downloaded s3://{bucket}/{key} -> {target}")
    return target


def resolve_excel_path(file_path: str) -> Path:
    """
    s3://bucket/key (or an S3 https URL) is downloaded from S3 first.
    Otherwise use file_path as given if it exists on this server. Otherwise look for a file
    with the same name in the data folder, so a client can send a Windows path
    such as 'C:/SAP/log/BANK.xlsx' (or with backslashes) and the server
    uses data/BANK.xlsx.
    """
    s3 = parse_s3_uri(file_path)
    if s3:
        return download_from_s3(*s3)
    path = Path(file_path)
    if path.is_file():
        return path
    name = PureWindowsPath(file_path).name  # splits on both back- and forward slashes
    candidate = data_dir() / name
    if name and candidate.is_file():
        logger.info(f"[BANK POST] '{file_path}' not on server; using {candidate}")
        return candidate
    raise FileNotFoundError(
        f"Excel file not found on API server: '{file_path}'. "
        f"Upload it with POST /api/bank/upload or copy it to the server data folder ({data_dir()})."
    )


def load_sheet_rows(
    file_path: str,
    sheet: Optional[str] = None,
    tenant_id: Optional[str] = None,
    org_id: Optional[str] = None,
) -> List[tuple]:
    import openpyxl

    if tenant_id and not parse_s3_uri(file_path):
        bucket, key = tenant_s3_location(file_path, tenant_id, org_id)
        logger.info(
            f"[BANK POST] tenant {tenant_id}: '{file_path}' -> s3://{bucket}/{key}"
        )
        path = download_from_s3(bucket, key)
    else:
        path = resolve_excel_path(file_path)

    wb = openpyxl.load_workbook(path, data_only=True, read_only=True)
    if not sheet:
        ws = wb.worksheets[0]
    elif sheet in wb.sheetnames:
        ws = wb[sheet]
    elif len(wb.sheetnames) == 1:
        logger.warning(
            f"[BANK POST] sheet '{sheet}' not found; using the only sheet '{wb.sheetnames[0]}'"
        )
        ws = wb.worksheets[0]
    else:
        names = ", ".join(wb.sheetnames)
        wb.close()
        raise ValueError(
            f"Sheet '{sheet}' not found in {path.name}. Available sheets: {names}"
        )
    rows = list(ws.iter_rows(values_only=True))
    wb.close()
    return rows


def header_of(rows: List[tuple]) -> List[str]:
    return [
        re.sub(r"[^A-Z0-9_]", "", str(h or "").upper())
        for h in (rows[0] if rows else ())
    ]


FILE_TYPES = ("bank", "invoice")
# bank rows: fields that fall back to config.ini [org:<org_id>] when the row leaves them empty
BANK_ORG_KEYS = ("company_code", "currency", "bank_gl", "house_bank", "house_bank_account")


def detect_file_type(rows: List[tuple]) -> Optional[str]:
    """bank = F-30 layout (NEWBS_2 / NEWKO_2), invoice = FB70 layout (BUSCS / ACCNT / HKONT)."""
    header = set(header_of(rows))
    if {"NEWKO_2", "WRBTR_2"} <= header:
        return "bank"
    if {"ACCNT", "HKONT"} <= header:
        return "invoice"
    return None


def read_excel(
    file_path: str,
    sheet: Optional[str] = None,
    tenant_id: Optional[str] = None,
    org_id: Optional[str] = None,
) -> List[Dict[str, Any]]:
    return bank_items_from_rows(load_sheet_rows(file_path, sheet, tenant_id, org_id))


def bank_items_from_rows(rows: List[tuple]) -> List[Dict[str, Any]]:
    if not rows:
        return []

    header = [re.sub(r"[^A-Z0-9_]", "", str(h or "").upper()) for h in rows[0]]
    header_set = set(header)

    # Detect layout:
    # 1. AR Inbox / F-30 ERP format (contains HKONT / ACCNT / KKBER)
    # 2. Legacy ZFI_BANK_PROGRAM (17 columns with NEWKO_1 / NEWKO_2 / WRBTR_1)
    is_ar_inbox = (
        "HKONT" in header_set or "ACCNT" in header_set
    ) and "NEWKO_1" not in header_set

    if is_ar_inbox:
        missing = [
            h for h in ("BLDAT", "BUDAT", "WAERS", "HKONT") if h not in header_set
        ]
        if "KKBER" not in header_set and "BUKRS" not in header_set:
            missing.append("KKBER/BUKRS")
        if "ACCNT" not in header_set and "NEWKO_1" not in header_set:
            missing.append("ACCNT")
        if "WRBTR" not in header_set and "WRBTR1" not in header_set:
            missing.append("WRBTR/WRBTR1")
        if "ZUONR" not in header_set and "XBLNR" not in header_set:
            missing.append("ZUONR/XBLNR")
        if missing:
            raise ValueError(f"Excel header is missing columns: {', '.join(missing)}")

        inferred_match_by = (
            "ZUONR" if "ZUONR" in header_set and "XBLNR" not in header_set else None
        )

        items = []
        for excel_row, values in enumerate(rows[1:], start=2):
            if all(_blank(v) for v in values):
                continue
            row_dict = {
                header[i]: values[i] for i in range(min(len(header), len(values)))
            }
            amt = (
                row_dict.get("WRBTR1")
                if not _blank(row_dict.get("WRBTR1"))
                else row_dict.get("WRBTR")
            )
            cust_amt = (
                row_dict.get("WRBTR") if not _blank(row_dict.get("WRBTR")) else amt
            )
            buscs = str(row_dict.get("BUSCS", "")).strip()
            doc_type = "DZ" if buscs.lower() in ("invoice", "dz", "") else buscs

            raw = {
                "row": excel_row,
                "doc_date": row_dict.get("BLDAT"),
                "posting_date": row_dict.get("BUDAT"),
                "currency": row_dict.get("WAERS"),
                "company_code": row_dict.get("KKBER") or row_dict.get("BUKRS"),
                "customer": row_dict.get("ACCNT"),
                "bank_gl": row_dict.get("HKONT"),
                "bank_account": row_dict.get("BANKN"),
                "amount": amt,
                "cust_amount": cust_amt,
                "invoice_ref": row_dict.get("ZUONR") or row_dict.get("XBLNR"),
                "bank_assignment": row_dict.get("ZUONR"),
                "item_text": row_dict.get("SGTXT"),
                "cust_text": row_dict.get("SGTXT"),
                "doc_type": doc_type,
                "_inferred_match_by": inferred_match_by,
            }
            items.append(raw)
        return items

    col_idx = {EXCEL_COLUMNS[h]: i for i, h in enumerate(header) if h in EXCEL_COLUMNS}
    missing = [
        h
        for h, f in EXCEL_COLUMNS.items()
        if f not in col_idx and h not in ("ZFBDT", "ZUONR_2", "SGTXT_1", "MONAT", "BANKN")
    ]
    if missing:
        raise ValueError(f"Excel header is missing columns: {', '.join(missing)}")

    items = []
    for excel_row, values in enumerate(rows[1:], start=2):
        if all(_blank(v) for v in values):
            continue
        raw = {f: (values[i] if i < len(values) else None) for f, i in col_idx.items()}
        raw["row"] = excel_row
        # ZUONR_2 (assignment on the bank line) is the bank reference / UTR:
        # SAP duplicate check (BKPF-XBLNR) and active_bs.transactionref match
        raw["utr"] = raw.get("bank_assignment")
        items.append(raw)
    return items


def normalise(raw: Dict[str, Any], defaults: Dict[str, str]) -> Dict[str, Any]:
    return {
        "row": raw.get("row"),
        "doc_date_raw": raw.get("doc_date"),
        "posting_date_raw": raw.get("posting_date"),
        "doc_date": parse_date(raw.get("doc_date")),
        "posting_date": parse_date(raw.get("posting_date")),
        "doc_type": _text(raw.get("doc_type")).upper() or defaults["default_doc_type"],
        "company_code": _text(raw.get("company_code")).upper(),
        "period": _text(raw.get("period")),
        "currency": _text(raw.get("currency")).upper(),
        "customer": alpha(raw.get("customer")),
        "bank_gl": alpha(raw.get("bank_gl")),
        "bank_account": _text(raw.get("bank_account")),
        "amount_raw": raw.get("amount"),
        "amount": parse_amount(raw.get("amount")),
        "cust_amount_raw": raw.get("cust_amount"),
        "cust_amount": parse_amount(raw.get("cust_amount"))
        if "cust_amount" in raw
        else None,
        "cust_posting_key": _text(raw.get("cust_posting_key")),
        "bank_posting_key": _text(raw.get("bank_posting_key")),
        "invoice_ref": _text(raw.get("invoice_ref")),
        "utr": _text(raw.get("utr")),
        # only sent when explicitly given: BSEG-VALUT may be hidden for the bank G/L
        "value_date": parse_date(raw.get("value_date")),
        "item_text": _text(raw.get("item_text"))[:50],
        # house bank / account ID: needed by bank G/Ls whose field status requires them
        "house_bank": _text(raw.get("house_bank")).upper(),
        "house_bank_account": _text(raw.get("house_bank_account")).upper(),
    }


# ---------------------------------------------------------------------------
# Validation
# ---------------------------------------------------------------------------
def validate(item: Dict[str, Any], clear: bool = True) -> List[str]:
    """clear = False (post on account): no invoice needed, the UTR is (it links active_bs)."""
    errs = []
    if item["doc_date"] is None:
        errs.append(f"Invalid/missing document date: '{_text(item['doc_date_raw'])}'")
    if item["posting_date"] is None:
        errs.append(
            f"Invalid/missing posting date: '{_text(item['posting_date_raw'])}'"
        )
    if not re.fullmatch(r"[A-Z0-9]{4}", item["company_code"]):
        errs.append(f"Invalid company code: '{item['company_code']}'")
    if not re.fullmatch(r"[A-Z]{3}", item["currency"]):
        errs.append(f"Invalid currency: '{item['currency']}'")
    if not item["customer"]:
        errs.append("Customer is missing")
    if not item["bank_gl"]:
        errs.append("Bank G/L account is missing")
    if item["amount"] is None or item["amount"] <= 0:
        errs.append(f"Invalid bank amount: '{_text(item['amount_raw'])}'")
    if (
        item["cust_amount"] is not None
        and item["amount"] is not None
        and item["cust_amount"] != item["amount"]
    ):
        errs.append(
            f"Customer amount {item['cust_amount']} != bank amount {item['amount']} (Dr must equal Cr)"
        )
    if item["cust_amount_raw"] is not None and item["cust_amount"] is None:
        errs.append(f"Invalid customer amount: '{_text(item['cust_amount_raw'])}'")
    if clear and not item["invoice_ref"]:
        errs.append("Invoice reference is missing - nothing to clear")
    if not clear and not item["utr"]:
        errs.append("UTR / bank reference is missing: it links the SAP document to active_bs")
    # SAP header reference (XBLNR) holds 16 characters. A 17-18 character UTR (e.g. PHDFCH01086920604)
    # is not sent to SAP as reference (no SAP duplicate check by UTR) but still links active_bs.transactionref.
    if len(item["utr"]) > 18:
        errs.append(
            f"UTR '{item['utr']}' is {len(item['utr'])} characters; at most 18 are supported"
        )
    if item["period"] and not (
        item["period"].isdigit() and 1 <= int(item["period"]) <= 16
    ):
        errs.append(f"Invalid posting period: '{item['period']}'")
    if item["bank_posting_key"] and item["bank_posting_key"] != "40":
        errs.append(
            f"Bank line posting key must be 40 (debit G/L), got '{item['bank_posting_key']}'"
        )
    return errs


# T012K fields used for the bank G/L (RFC_READ_TABLE reads only these; its rows hold 512 characters)
HOUSE_BANK_FIELDS = ["BUKRS", "HBKID", "HKTID", "BANKN", "WAERS", "HKONT"]


def _records(extractor: SAPODataExtractor, table: str) -> List[Dict[str, Any]]:
    df = extractor.fetch_table_data(table)
    return df.to_dict("records") if not df.empty else []


class CustomerIndex:
    """Customer master (KNA1) and company-code data (KNB1) from SAP."""

    def __init__(self, extractor: SAPODataExtractor, kna1: bool = True, knb1: bool = True):
        self.kna1 = (
            {alpha(r.get("kunnr")): r for r in _records(extractor, "KNA1")} if kna1 else None
        )
        self.knb1 = (
            {
                (str(r.get("bukrs", "")).upper(), alpha(r.get("kunnr"))): r
                for r in _records(extractor, "KNB1")
            }
            if knb1
            else None
        )

    def check(self, kunnr: str, bukrs: str) -> List[str]:
        errs: List[str] = []
        if self.kna1 is not None:
            cust = self.kna1.get(kunnr)
            if not cust:
                return [f"Customer {kunnr} does not exist in SAP (KNA1)"]
            if _text(cust.get("loevm")):
                errs.append(f"Customer {kunnr} is flagged for deletion in SAP")
            if _text(cust.get("sperr")):
                errs.append(f"Customer {kunnr} is blocked for posting in SAP")
        if self.knb1 is not None and bukrs:
            cc = self.knb1.get((bukrs, kunnr))
            if not cc:
                errs.append(f"Customer {kunnr} is not created for company code {bukrs} (KNB1)")
            elif _text(cc.get("sperr")):
                errs.append(f"Customer {kunnr} is blocked for posting in company code {bukrs}")
        return errs


class OpenItemIndex:
    """
    Customer items from SAP, fetched once per request.
    tables: BSID (open, always), BSAD (cleared), KNA1 / KNB1 (customer checks).
    """

    def __init__(self, tables: Optional[List[str]] = None):
        tables = tables or ["BSID"]
        x = SAPODataExtractor()
        self.rows = _records(x, "BSID")
        self.cleared = _records(x, "BSAD") if "BSAD" in tables else None
        self.customers = (
            CustomerIndex(x, kna1="KNA1" in tables, knb1="KNB1" in tables)
            if "KNA1" in tables or "KNB1" in tables
            else None
        )
        self._x = x
        self._house_banks: Optional[List[Dict[str, Any]]] = None
        self.house_bank_error: Optional[str] = None

    def house_bank_accounts(self, bukrs: str) -> List[Dict[str, Any]]:
        """
        SAP house bank accounts (T012K) of one company code. Read once; [] if T012K cannot be read.
        Read via RFC_READ_TABLE (SOAP-RFC) first: in S/4 (new SAP) T012K is the CDS view V_T012K_DDL,
        which ZGENERIC_DATA_SRV cannot read (HTTP 500 after its retries, ~15 s). OData is the fallback.
        """
        if self._house_banks is None:
            try:
                self._house_banks = SAPBankPostingClient().read_table("T012K", HOUSE_BANK_FIELDS)
            except Exception as rfc_err:
                logger.warning(f"[BANK] T012K via RFC_READ_TABLE failed ({rfc_err}); trying OData")
                try:
                    self._house_banks = _records(self._x, "T012K")
                except Exception as odata_err:
                    self.house_bank_error = f"RFC_READ_TABLE: {rfc_err}; OData: {odata_err}"
                    logger.warning(f"[BANK] house bank accounts (T012K) could not be read from SAP: "
                                   f"{self.house_bank_error}")
                    self._house_banks = []
        return [r for r in self._house_banks if str(r.get("bukrs", "")).upper() == bukrs]

    def gl_lines(self) -> List[Dict[str, Any]]:
        """G/L line items (BSIS) from SAP. Read once; [] if BSIS cannot be read."""
        if getattr(self, "_gl_lines", None) is None:
            try:
                self._gl_lines = _records(self._x, "BSIS")
            except Exception as e:
                logger.warning(f"[BANK] G/L line items (BSIS) could not be read from SAP: {e}")
                self._gl_lines = []
        return self._gl_lines

    def bank_gl_history(self, bukrs: str, kunnr: str, doc_type: str = "DZ") -> Tuple[Optional[str], Optional[str]]:
        """
        Bank G/L of the latest earlier bank receipt in SAP (document type doc_type, bank line = debit,
        posting key 40): the customer's own receipts first, then any receipt of the company code.
        Returns (gl, note); the bank line itself is kept in self.last_bank_line (house bank etc.).
        """
        self.last_bank_line = None
        lines = [r for r in self.gl_lines()
                 if str(r.get("bukrs", "")).upper() == bukrs and _text(r.get("blart")).upper() == doc_type
                 and str(r.get("shkzg")) == "S" and _text(r.get("bschl")) == "40" and _text(r.get("hkont"))]
        if not lines:
            return None, None
        paid_by = {(alpha(r.get("belnr")), _text(r.get("gjahr"))) for r in self.rows + (self.cleared or [])
                   if str(r.get("bukrs", "")).upper() == bukrs and alpha(r.get("kunnr")) == kunnr
                   and str(r.get("shkzg")) == "H"}
        own = [r for r in lines if (alpha(r.get("belnr")), _text(r.get("gjahr"))) in paid_by]
        for scope, cands in ((f"customer {kunnr.lstrip('0')}", own), (f"company {bukrs}", lines)):
            if cands:
                r = max(cands, key=lambda x: (_text(x.get("budat")), alpha(x.get("belnr"))))
                gl = alpha(r.get("hkont"))
                self.last_bank_line = r
                return gl, (f"bank G/L {gl.lstrip('0')} from SAP: latest bank receipt of {scope} "
                            f"({alpha(r.get('belnr'))}/{_text(r.get('gjahr'))}, posted {_text(r.get('budat'))})")
        return None, None

    def gl_uses_value_date(self, bukrs: str, gl: str) -> Optional[bool]:
        """Whether the latest debit posting on this G/L in SAP carried a value date (None = no posting yet)."""
        lines = [r for r in self.gl_lines()
                 if str(r.get("bukrs", "")).upper() == bukrs and alpha(r.get("hkont")) == gl
                 and str(r.get("shkzg")) == "S"]
        if not lines:
            return None
        r = max(lines, key=lambda x: (_text(x.get("budat")), alpha(x.get("belnr"))))
        v = _text(r.get("valut"))
        return bool(v) and not v.startswith("0000")

    def docs_by(self, field: str, value: str, kunnr: Optional[str] = None, bukrs: Optional[str] = None,
                cleared: bool = False) -> set:
        """(bukrs, belnr, gjahr) of the debit customer lines whose <field> = value (open, or cleared)."""
        key = field.lower()
        val = alpha(value) if field == "BELNR" else _text(value).upper()
        out = set()
        if not val:
            return out
        for r in (self.cleared or []) if cleared else self.rows:
            if str(r.get("shkzg")) != "S":
                continue
            if kunnr and alpha(r.get("kunnr")) != kunnr:
                continue
            if bukrs and str(r.get("bukrs", "")).upper() != bukrs:
                continue
            cand = alpha(r.get(key)) if field == "BELNR" else str(r.get(key) or "").strip().upper()
            if cand and cand == val:
                out.add((str(r.get("bukrs", "")).upper(), alpha(r.get("belnr")), _text(r.get("gjahr"))))
        return out

    def invoice_currency(self, bukrs: str, kunnr: Optional[str], field: str, refs: List[str]) -> Optional[str]:
        """Currency (WAERS) of the open invoice(s) in SAP; None when not found or mixed."""
        key = field.lower()
        wanted = {alpha(v) if field == "BELNR" else _text(v).upper() for v in refs if _text(v)}
        found = set()
        for r in self.rows:
            if str(r.get("bukrs", "")).upper() != bukrs or (kunnr and alpha(r.get("kunnr")) != kunnr):
                continue
            cand = alpha(r.get(key)) if field == "BELNR" else str(r.get(key) or "").strip().upper()
            if cand and cand in wanted and _text(r.get("waers")):
                found.add(_text(r.get("waers")).upper())
        return found.pop() if len(found) == 1 else None

    @staticmethod
    def _match(
        rows: List[Dict[str, Any]], bukrs: str, kunnr: str, field: str, value: str
    ) -> List[Dict[str, Any]]:
        key = field.lower()
        val = alpha(value) if field == "BELNR" else value.strip().upper()
        out = []
        for r in rows:
            if (
                str(r.get("bukrs", "")).upper() != bukrs
                or alpha(r.get("kunnr")) != kunnr
            ):
                continue
            cand = (
                alpha(r.get(key))
                if field == "BELNR"
                else str(r.get(key) or "").strip().upper()
            )
            if cand and cand == val:
                out.append(r)
        return out

    def find(
        self, bukrs: str, kunnr: str, field: str, value: str
    ) -> List[Dict[str, Any]]:
        return self._match(self.rows, bukrs, kunnr, field, value)

    def find_cleared(
        self, bukrs: str, kunnr: str, field: str, value: str
    ) -> List[Dict[str, Any]]:
        """Cleared invoice lines (BSAD, debit) - empty when BSAD is not configured."""
        if not self.cleared:
            return []
        rows = [r for r in self.cleared if str(r.get("shkzg")) == "S"]
        return self._match(rows, bukrs, kunnr, field, value)

    def locate(self, field: str, value: str, kunnr: Optional[str] = None) -> Dict[Tuple[str, str], Dict[str, Any]]:
        """Open invoice lines (BSID, debit) with this reference in ANY company code:
        (bukrs, kunnr) -> {"amount": open amount, "currency": {...}}."""
        key = field.lower()
        val = alpha(value) if field == "BELNR" else str(value or "").strip().upper()
        out: Dict[Tuple[str, str], Dict[str, Any]] = {}
        if not val:
            return out
        for r in self.rows:
            if str(r.get("shkzg")) != "S":
                continue
            k = alpha(r.get("kunnr"))
            if kunnr and k != kunnr:
                continue
            cand = alpha(r.get(key)) if field == "BELNR" else str(r.get(key) or "").strip().upper()
            if cand and cand == val:
                e = out.setdefault((str(r.get("bukrs", "")).upper(), k), {"amount": Decimal("0"), "currency": set()})
                e["amount"] += Decimal(str(r.get("wrbtr") or 0))
                e["currency"].add(str(r.get("waers", "")).upper())
        return out


def resolve_company(
    index: OpenItemIndex, invoices: List[Tuple[str, Optional[Decimal]]], match_by: str,
    kunnr: Optional[str] = None, bukrs: Optional[str] = None,
) -> Tuple[Optional[str], Optional[str], Optional[str]]:
    """
    The one SAP company code (and customer) where every invoice is open with its amount.
    kunnr / bukrs narrow the search when already known.
    Returns (bukrs, kunnr, note); bukrs is None when no company or more than one fits.
    """
    candidates: Optional[set] = None
    for ref, amount in invoices:
        found = index.locate(match_by, ref, kunnr)
        fits = {p for p, e in found.items()
                if (not bukrs or p[0] == bukrs)
                and (amount is None or e["amount"].quantize(Decimal("0.01")) == amount)}
        candidates = fits if candidates is None else candidates & fits
    candidates = candidates or set()
    if len(candidates) == 1:
        b, k = next(iter(candidates))
        return b, k, f"open in SAP company {b}, customer {k}"
    if not candidates:
        return None, None, None
    return None, None, ("open in several SAP company codes ("
                        + ", ".join(f"{b} / {k}" for b, k in sorted(candidates)) + "): send company_code")


def _bank_no(v: Any) -> str:
    """Bank account number for comparing: letters and digits only, no leading zeros."""
    return re.sub(r"[^A-Z0-9]", "", _text(v).upper()).lstrip("0")


def sap_bank_gl(
    index: OpenItemIndex, bukrs: str, currency: str = "", bank_account: Any = None
) -> Tuple[Optional[str], Optional[str], Optional[str]]:
    """
    Bank G/L from the SAP house bank accounts (T012K) of the company code.
      bank_account given (the account the money came into): the account with that number (BANKN).
      no bank_account: the company's only account in this currency (or its only account).
    Returns (bank_gl, note, error); error only when bank_account is given and SAP has no such account.
    """
    accounts = index.house_bank_accounts(bukrs)
    if index.house_bank_error:
        return None, None, None
    if not _blank(bank_account):
        hits = [a for a in accounts if _bank_no(a.get("bankn")) == _bank_no(bank_account)]
        if not hits:
            return None, None, (f"Bank account '{_text(bank_account)}' is not a house bank account of "
                                f"company {bukrs} in SAP (T012K)")
    else:
        hits = [a for a in accounts if currency and _text(a.get("waers")).upper() == currency] or accounts
    gls = {alpha(a.get("hkont")) for a in hits if _text(a.get("hkont"))}
    if len(gls) != 1:
        return None, None, None
    a = hits[0]
    gl = gls.pop()
    return gl, (f"bank G/L {gl.lstrip('0')} from SAP house bank {_text(a.get('hbkid'))}/"
                f"{_text(a.get('hktid'))} (account {_text(a.get('bankn'))})"), None


def fill_bank_values_from_sap(
    index: Optional[OpenItemIndex], row: Dict[str, Any], match_by: str, refs: List[str],
    notes: List[str], after_config: bool = False,
) -> Optional[str]:
    """
    Fills the empty currency / bank_gl / value_date of a row (keys company_code, customer, currency,
    bank_gl, bank_account, value_date, posting_date, doc_type) from SAP, so nothing has to be kept in
    config.ini:
      currency   = currency of the open invoice(s)
      bank_gl    = the house bank account with the number in bank_account (T012K)
                   > the bank G/L of the latest earlier bank receipt of the customer, else of the company
                   > the company's only house bank account (T012K)
      value_date = posting date, when the latest posting on that bank G/L had a value date
    Called before config.ini (after_config=False) and after it (after_config=True: only the value date
    for a bank G/L that came from config). Returns an error message, or None.
    """
    bukrs = _text(row.get("company_code")).upper()
    if index is None or not bukrs:
        return None
    err = None
    if not after_config:
        if _blank(row.get("currency")) and refs:
            cur = index.invoice_currency(bukrs, alpha(row.get("customer")) or None, match_by, refs)
            if cur:
                row["currency"] = cur
                notes.append(f"currency {cur} from the SAP invoice")
        if _blank(row.get("bank_gl")):
            gl = note = None
            if not _blank(row.get("bank_account")):
                gl, note, err = sap_bank_gl(index, bukrs, _text(row.get("currency")).upper(), row.get("bank_account"))
            else:
                gl, note = index.bank_gl_history(bukrs, alpha(row.get("customer")),
                                                 _text(row.get("doc_type")).upper() or "DZ")
                line = getattr(index, "last_bank_line", None) if gl else None
                # house bank / account ID: as on that bank line (bank G/Ls whose field status needs them)
                for key, field in (("house_bank", "hbkid"), ("house_bank_account", "hktid")):
                    if line and _blank(row.get(key)) and _text(line.get(field)):
                        row[key] = _text(line.get(field)).upper()
                        notes.append(f"{key} {row[key]} from the same SAP bank line")
                if not gl:
                    gl, note, _ = sap_bank_gl(index, bukrs, _text(row.get("currency")).upper(), None)
            if gl:
                row["bank_gl"] = gl
                notes.append(note)
    if _blank(row.get("value_date")) and not _blank(row.get("bank_gl")) and row.get("posting_date"):
        gl = alpha(row.get("bank_gl"))
        if index.gl_uses_value_date(bukrs, gl):
            row["value_date"] = row["posting_date"]
            notes.append(f"value date = posting date: the latest SAP posting on bank G/L {gl.lstrip('0')} has one")
    return err


def detect_match_by(index: OpenItemIndex, ref: str, kunnr: Optional[str] = None,
                    bukrs: Optional[str] = None) -> Tuple[Optional[str], Optional[str], Optional[str]]:
    """
    Which SAP field the invoice reference is (match_by not sent): XBLNR, BELNR or ZUONR, whichever
    finds the open invoice in SAP (BSID); if none, whichever finds it cleared (BSAD) so the answer says so.
    Returns (field, note, error); error when the fields point to different invoices.
    """
    for cleared in (False, True):
        found = {f: index.docs_by(f, ref, kunnr, bukrs, cleared) for f in ("XBLNR", "BELNR", "ZUONR")}
        found = {f: d for f, d in found.items() if d}
        if not found:
            continue
        if len({frozenset(d) for d in found.values()}) > 1:
            return None, None, (f"'{ref}' matches different SAP invoices by "
                                + ", ".join(f"{f} ({', '.join(sorted(b for _, b, _ in d))})" for f, d in found.items())
                                + ": send match_by")
        f = next(x for x in ("XBLNR", "BELNR", "ZUONR") if x in found)
        docs = ", ".join(sorted(f"{b}/{d}" for b, d, _ in next(iter(found.values()))))
        return f, f"match_by {f}: '{ref}' is the SAP {f} of {'cleared' if cleared else 'open'} invoice {docs}", None
    return None, None, None


def check_open_items(
    item: Dict[str, Any], index: OpenItemIndex, match_by: str
) -> Tuple[List[str], Dict[str, Any]]:
    errs: List[str] = []
    if index.customers is not None:
        errs.extend(index.customers.check(item["customer"], item["company_code"]))

    matches = index.find(
        item["company_code"], item["customer"], match_by, item["invoice_ref"]
    )
    if not matches:
        cleared = index.find_cleared(
            item["company_code"], item["customer"], match_by, item["invoice_ref"]
        )
        if cleared:
            docs = sorted(
                {
                    (str(m.get("belnr")), str(m.get("gjahr")),
                     _text(m.get("augbl")), _text(m.get("augdt")))
                    for m in cleared
                }
            )
            errs.append(
                f"Invoice '{item['invoice_ref']}' is already cleared in SAP: "
                + ", ".join(f"document {b}/{y} cleared by {c} on {d}" for b, y, c, d in docs)
            )
            return errs, {
                "cleared_items": [
                    {"belnr": b, "gjahr": y, "augbl": c, "augdt": d} for b, y, c, d in docs
                ]
            }
        elsewhere = index.locate(match_by, item["invoice_ref"])
        hint = ("; this reference is open in SAP for " + ", ".join(
            f"company {b} / customer {k} ({e['amount']} {'/'.join(sorted(e['currency']))})"
            for (b, k), e in sorted(elsewhere.items()))) if elsewhere else ""
        errs.append(
            f"No open item in SAP for company {item['company_code']}, customer {item['customer']} "
            f"with {match_by} = '{item['invoice_ref']}'{hint}"
        )
        return errs, {}

    currencies = {str(m.get("waers", "")).upper() for m in matches}
    if currencies != {item["currency"]}:
        errs.append(
            f"Currency mismatch: bank {item['currency']} vs open item {', '.join(sorted(currencies))}"
        )

    open_amt = sum(
        (
            Decimal(str(m.get("wrbtr") or 0))
            * (1 if str(m.get("shkzg")) == "S" else -1)
            for m in matches
        ),
        Decimal("0"),
    ).quantize(Decimal("0.01"))
    if item["amount"] is not None and open_amt != item["amount"]:
        errs.append(
            f"Amount mismatch: bank {item['amount']} vs open item(s) {open_amt} "
            f"(difference {item['amount'] - open_amt})"
        )

    info = {
        "open_items": [
            {
                "belnr": m.get("belnr"),
                "gjahr": str(m.get("gjahr")),
                "buzei": str(m.get("buzei")),
                "xblnr": m.get("xblnr"),
                "amount": float(m.get("wrbtr") or 0),
                "dc": m.get("shkzg"),
            }
            for m in matches
        ],
        "open_amount": float(open_amt),
    }
    return errs, info


# Optional bank line fields the RFCs leave out when listed in IV_SKIP_FIELDS (BSEG field -> name)
BANK_LINE_OPTIONAL_FIELDS = {"VALUT": "value date", "ZUONR": "assignment", "SGTXT": "text",
                             "HBKID": "house bank", "HKTID": "account ID"}
# SAPMF05A 0300 = the G/L (bank) line screen of FB01 / FB05
_BANK_LINE_FIELD_MISSING = re.compile(r"Field BSEG-(\w+)\.? does not exist in dynpro SAPMF05A 0300", re.I)


def bank_fields_skipped_note(bank_gl: Any, fields: List[str]) -> str:
    """Warning for bank line fields left out because the bank G/L's field status has no such field in SAP."""
    names = ", ".join(f"{BANK_LINE_OPTIONAL_FIELDS[f]} ({f})" for f in fields)
    return (f"left out on the bank line: {names} - SAP has no such field for bank G/L "
            f"{alpha(bank_gl).lstrip('0')} (field status), so the posting was sent again without it")


# ---------------------------------------------------------------------------
# SAP posting client (RFC Z_BANK_POST_CLEAR via SOAP)
# ---------------------------------------------------------------------------
def _xml_text(el: ET.Element, tag: str, strip: bool = True) -> str:
    """Text of the child `tag` of a SOAP-RFC response element ('' when missing)."""
    t = el.findtext(tag) or ""
    return t.strip() if strip else t


class SAPBankPostingClient:
    """Calls RFC function module Z_BANK_POST_CLEAR via SAP SOAP-RFC (/sap/bc/soap/rfc)."""

    NS = "urn:sap-com:document:sap:rfc:functions"

    def __init__(self, bank_cfg: Optional[Dict[str, str]] = None):
        sap = load_sap_odata_config()
        scheme = "https" if sap.get("use_https", True) else "http"
        self.url = f"{scheme}://{sap['host']}:{sap['port']}/sap/bc/soap/rfc"
        self.fm = (bank_cfg or {}).get("rfc_function", "")
        self.params = {"sap-client": str(sap.get("client", "200"))}
        self.timeout = int(sap.get("timeout", 90))
        self.s = requests.Session()
        self.s.auth = HTTPBasicAuth(sap["user"], sap["password"])
        self.s.verify = bool(sap.get("verify_ssl", False))

    def _call(self, fm: str, params: Dict[str, Any]) -> ET.Element:
        body = "".join(
            f"<{k}>{xml_escape(str(v))}</{k}>"
            for k, v in params.items()
            if v not in (None, "")
        )
        return self._post(fm, body)

    def read_table(self, table: str, fields: List[str], where: str = "") -> List[Dict[str, str]]:
        """
        Rows of a SAP table via RFC_READ_TABLE (for tables ZGENERIC_DATA_SRV cannot read, e.g. T012K
        in S/4). fields: SAP field names; where: optional ABAP WHERE clause. Keys lower case, values
        stripped (same shape as the OData rows).
        """
        fields_xml = "".join(f"<item><FIELDNAME>{xml_escape(f)}</FIELDNAME></item>" for f in fields)
        # OPTIONS lines hold 72 characters
        options = "".join(f"<item><TEXT>{xml_escape(where[i:i + 72])}</TEXT></item>"
                          for i in range(0, len(where), 72))
        body = (f"<QUERY_TABLE>{xml_escape(table)}</QUERY_TABLE><FIELDS>{fields_xml}</FIELDS>"
                f"<OPTIONS>{options}</OPTIONS><DATA/>")
        resp = self._post("RFC_READ_TABLE", body)
        layout = [(_xml_text(it, "FIELDNAME").lower(), int(_xml_text(it, "OFFSET") or 0),
                   int(_xml_text(it, "LENGTH") or 0)) for it in resp.findall("./FIELDS/item")]
        rows = []
        for it in resp.findall("./DATA/item"):
            wa = _xml_text(it, "WA", strip=False)
            rows.append({name: wa[off:off + length].strip() for name, off, length in layout})
        return rows

    def _post(self, fm: str, body: str) -> ET.Element:
        env = (
            '<?xml version="1.0" encoding="utf-8"?>'
            '<soapenv:Envelope xmlns:soapenv="http://schemas.xmlsoap.org/soap/envelope/" '
            f'xmlns:urn="{self.NS}"><soapenv:Body><urn:{fm}>{body}</urn:{fm}></soapenv:Body></soapenv:Envelope>'
        )
        started = datetime.now()
        try:
            r = self.s.post(
                self.url,
                params=self.params,
                data=env.encode("utf-8"),
                timeout=self.timeout,
                headers={
                    "Content-Type": "text/xml; charset=utf-8",
                    "SOAPAction": f"{self.NS}:{fm}",
                },
            )
        except requests.RequestException as e:
            logger.error(f"[SAP RFC] {fm}: no response after {(datetime.now() - started).total_seconds():.1f}s: {e}")
            raise
        secs = (datetime.now() - started).total_seconds()
        root = ET.fromstring(r.content) if r.content.strip().startswith(b"<") else None
        fault = root.find(".//faultstring") if root is not None else None
        if r.status_code != 200 or fault is not None:
            detail = fault.text if fault is not None else r.text[:300]
            logger.warning(f"[SAP RFC] {fm}: HTTP {r.status_code} in {secs:.1f}s: {detail}")
            raise RuntimeError(f"SOAP-RFC {fm} failed (HTTP {r.status_code}): {detail}")
        logger.info(f"[SAP RFC] {fm}: HTTP 200 in {secs:.1f}s")
        resp = root.find(f".//{{{self.NS}}}{fm}.Response")
        if resp is None:
            raise RuntimeError(f"SOAP-RFC {fm}: unexpected response {r.text[:300]}")
        return resp

    def _call_posting(self, fm: str, params: Dict[str, Any]) -> Tuple[Dict[str, str], List[str]]:
        """
        Posting RFC -> (EV_* output, bank line fields left out). A bank G/L whose field status hides an
        optional field (new SAP: assignment on every bank G/L, value date on G001) makes SAP stop with
        "Field BSEG-<field>. does not exist in dynpro SAPMF05A 0300" before anything is posted; the same
        posting is then sent again with that field in IV_SKIP_FIELDS, so the RFC leaves it out.
        """
        skipped: List[str] = []
        while True:
            call = {**params, "IV_SKIP_FIELDS": ",".join(skipped) or None}
            out = {el.tag: (el.text or "").strip() for el in self._call(fm, call)}
            m = _BANK_LINE_FIELD_MISSING.search(out.get("EV_MESSAGE") or "")
            if out.get("EV_STATUS") in ("S", "W", "D", "V") or not m:
                return out, skipped
            field = m.group(1).upper()
            if field not in BANK_LINE_OPTIONAL_FIELDS or field in skipped:
                return out, skipped
            logger.info(f"[SAP RFC] {fm}: {out.get('EV_MESSAGE')} - posting again without {field} on the bank line")
            skipped.append(field)

    def available(self) -> Tuple[bool, str]:
        try:
            self._call("RFC_GET_FUNCTION_INTERFACE", {"FUNCNAME": self.fm})
            return True, "ok"
        except Exception as e:
            return False, f"SAP function {self.fm} not available: {e}"

    def post_only(self, item: Dict[str, Any], fm: str, simulate: bool = False) -> Dict[str, Any]:
        """Bank receipt posted on account (RFC Z_BANK_POST): the customer credit stays open, nothing cleared."""
        def d(v: Optional[date]) -> Optional[str]:
            return v.isoformat() if v else None

        params = {
            "IV_BUKRS": item["company_code"],
            "IV_KUNNR": item["customer"],
            "IV_BLDAT": d(item["doc_date"]),
            "IV_BUDAT": d(item["posting_date"]),
            "IV_VALUT": d(item["value_date"]),
            "IV_BLART": item["doc_type"],
            "IV_MONAT": item["period"],
            "IV_WAERS": item["currency"],
            "IV_HKONT": item["bank_gl"],
            "IV_WRBTR": str(item["amount"]),
            "IV_UTR": item["utr"] if len(item["utr"]) <= 16 else None,
            # assignment: the UTR when it does not fit the reference (XBLNR, 16), else the expected
            # invoice, else the UTR - so the clearing step finds the payment in SAP by UTR
            "IV_ZUONR": ((item["utr"] if len(item["utr"]) > 16 else item["invoice_ref"]) or item["utr"])[:18] or None,
            "IV_SGTXT": item["item_text"],
            "IV_HBKID": item.get("house_bank") or None,
            "IV_HKTID": item.get("house_bank_account") or None,
            "IV_SIMULATE": "X" if simulate else None,
        }
        try:
            out, skipped = self._call_posting(fm, params)
        except Exception as e:
            return {"Status": "E", "Message": str(e)}
        return {
            "Status": out.get("EV_STATUS"),
            "Belnr": out.get("EV_BELNR") or None,
            "Gjahr": out.get("EV_GJAHR") if out.get("EV_GJAHR") not in ("", "0000") else None,
            "Message": out.get("EV_MESSAGE"),
            "SkippedFields": skipped,
        }

    def post(self, item_id: str, item: Dict[str, Any], match_by: str) -> Dict[str, Any]:
        def d(v: Optional[date]) -> Optional[str]:
            return v.isoformat() if v else None

        params = {
            "IV_BUKRS": item["company_code"],
            "IV_KUNNR": item["customer"],
            "IV_BLDAT": d(item["doc_date"]),
            "IV_BUDAT": d(item["posting_date"]),
            "IV_VALUT": d(item["value_date"]),
            "IV_BLART": item["doc_type"],
            "IV_MONAT": item["period"],
            "IV_WAERS": item["currency"],
            "IV_HKONT": item["bank_gl"],
            "IV_WRBTR": str(item["amount"]),
            "IV_MATCH_BY": match_by,
            "IV_INVOICE_REF": item["invoice_ref"],
            "IV_UTR": item["utr"] if len(item["utr"]) <= 16 else None,
            "IV_SGTXT": item["item_text"],
            "IV_HBKID": item.get("house_bank") or None,
            "IV_HKTID": item.get("house_bank_account") or None,
        }
        try:
            out, skipped = self._call_posting(self.fm, params)
        except Exception as e:
            return {"Status": "E", "Message": str(e)}
        augdt = out.get("EV_AUGDT", "")
        return {
            "Status": out.get("EV_STATUS"),
            "Belnr": out.get("EV_BELNR"),
            "Gjahr": out.get("EV_GJAHR") if out.get("EV_GJAHR") != "0000" else None,
            "Augbl": out.get("EV_AUGBL"),
            "Augdt": augdt if augdt and not augdt.startswith("0000") else None,
            "Message": out.get("EV_MESSAGE"),
            "SkippedFields": skipped,
        }


# ---------------------------------------------------------------------------
# Main entry
# ---------------------------------------------------------------------------
def process_bank_posting(
    file_path: Optional[str] = None,
    items: Optional[List[Dict[str, Any]]] = None,
    sheet: Optional[str] = None,
    dry_run: bool = False,
    match_by: Optional[str] = None,
    check_sap_open_items: Optional[bool] = None,
    update_db: bool = True,
    tenant_id: Optional[str] = None,
    org_id: Optional[str] = None,
    sheet_rows: Optional[List[tuple]] = None,
    clear: bool = True,
) -> Dict[str, Any]:
    """
    clear = True : post the bank receipt and clear the invoice in one SAP document (Z_BANK_POST_CLEAR).
    clear = False: post the bank receipt on account only (Z_BANK_POST); the invoice stays open and is
                   cleared later by POST /api/clearing/post once the match is complete.
    """
    cfg = load_bank_config()
    do_check = (
        cfg["check_open_items"]
        if check_sap_open_items is None
        else check_sap_open_items
    )

    if sheet_rows is not None:
        raw_items = bank_items_from_rows(sheet_rows)
    elif file_path:
        raw_items = read_excel(file_path, sheet, tenant_id=tenant_id, org_id=org_id)
    elif items:
        raw_items = [
            {**it, "row": it.get("row", i)} for i, it in enumerate(items, start=1)
        ]
    else:
        raise ValueError("Provide either 'file_path' or 'items'")

    inferred_match_by = raw_items[0].get("_inferred_match_by") if raw_items else None
    # match_by not sent (or empty): found per row in SAP (XBLNR / BELNR / ZUONR, see detect_match_by)
    auto_match = not _text(match_by) and not inferred_match_by and do_check
    match_by = (_text(match_by) or inferred_match_by or cfg["default_match_by"]).upper()
    if match_by not in MATCH_FIELDS:
        raise ValueError(f"match_by must be one of {MATCH_FIELDS}")

    batch_id = f"BNK{datetime.now():%Y%m%d%H%M%S}-{uuid.uuid4().hex[:4].upper()}"
    logger.info(
        f"[BANK POST] {batch_id}: {len(raw_items)} row(s), dry_run={dry_run}, "
        f"match_by={'AUTO' if auto_match else match_by}, clear={clear}"
    )

    sap_tables, ignored_tables = configured_sap_tables()
    index = None
    if do_check:
        try:
            index = OpenItemIndex(sap_tables)
        except Exception as e:
            raise RuntimeError(
                f"Could not read {', '.join(sap_tables)} from SAP: {e}"
            ) from e
    else:
        sap_tables = []

    results: List[Dict[str, Any]] = []
    prepared: List[Tuple[Dict[str, Any], Dict[str, Any]]] = []
    seen = set()

    # Company code: row (request / Excel) > SAP open item of the invoice (same amount)
    #   > DataTwin table (bukrs from SAP extraction) > config.ini [org:<org_id>].
    # SAP comes before the DataTwin table: document numbers repeat across company codes
    # (1800000003 is in 01AB, ITC3 and SGG1), and only SAP knows which one is open with this amount.
    # Currency: row > SAP open invoice > config. Bank G/L: row > SAP house bank account with the
    # bank_account number (T012K) > SAP: bank G/L of the latest earlier receipt of the customer, else
    # of the company > the company's only SAP house bank account > config.
    # Value date: row > posting date when SAP's latest posting on that bank G/L has one > config.
    # House bank, value date: row > [company:<bukrs>] > [org:<org_id>].
    need_db = [_text(r.get("invoice_ref")) for r in raw_items
               if _blank(r.get("company_code")) and not _blank(r.get("invoice_ref"))]
    db_codes: Dict[str, List[str]] = {}
    if need_db:
        try:
            db_codes = db_company_codes(org_id, need_db)
        except Exception as e:
            logger.warning(f"[BANK POST] {batch_id}: company code lookup in DataTwin tables failed: {e}")
    from_config: List[str] = []
    for raw in raw_items:
        raw = dict(raw)
        resolved: List[str] = []
        ref = _text(raw.get("invoice_ref"))
        row_mb, mb_err = match_by, None
        if auto_match and ref and index is not None:
            f, note, mb_err = detect_match_by(index, ref, alpha(raw.get("customer")) or None,
                                              _text(raw.get("company_code")).upper() or None)
            if f:
                row_mb = f
                resolved.append(note)
        if _blank(raw.get("company_code")) and ref:
            b = k = note = None
            if index is not None:
                b, k, note = resolve_company(index, [(ref, parse_amount(raw.get("amount")) if clear else None)], row_mb,
                                             alpha(raw.get("customer")) or None)
            if b:
                raw["company_code"] = b
                resolved.append(f"company code {b} from SAP ({note})")
                if _blank(raw.get("customer")) and k:
                    raw["customer"] = k
                    resolved.append(f"customer {k} from SAP")
            else:
                codes = db_codes.get(ref.upper(), [])
                if len(codes) == 1:
                    raw["company_code"] = codes[0]
                    resolved.append(f"company code {codes[0]} from DataTwin table (not open in SAP)")
                elif note:
                    resolved.append(note)
        defaults = sap_defaults(org_id, _text(raw.get("company_code")))
        if _blank(raw.get("company_code")) and defaults.get("company_code"):
            raw["company_code"] = defaults["company_code"]
            if "company_code" not in from_config:
                from_config.append("company_code")
            defaults = sap_defaults(org_id, _text(raw.get("company_code")))
        # currency / bank G/L: SAP first, config.ini only where SAP does not tell
        row_errs: List[str] = [mb_err] if mb_err else []
        err = fill_bank_values_from_sap(index, raw, row_mb, [ref], resolved)
        if err:
            row_errs.append(err)
        for k in BANK_ORG_KEYS:
            if _blank(raw.get(k)) and defaults.get(k):
                raw[k] = defaults[k]
                if k not in from_config:
                    from_config.append(k)
        if not row_errs:
            fill_bank_values_from_sap(index, raw, row_mb, [ref], resolved, after_config=True)
        if _blank(raw.get("value_date")) and is_true(defaults.get("value_date_required")):
            raw["value_date"] = raw.get("posting_date")
            if "value_date (= posting_date)" not in from_config:
                from_config.append("value_date (= posting_date)")
        if resolved:
            logger.info(f"[BANK POST] {batch_id} row {raw.get('row')}: " + "; ".join(resolved))
        item = normalise(raw, cfg)
        item["match_by"] = row_mb
        errs = row_errs + validate(item, clear)
        key = (item["company_code"], item["customer"],
               item["invoice_ref"].upper() if clear else "UTR:" + item["utr"].upper())
        if not errs and key in seen:
            errs.append(
                "Duplicate row in this batch for the same company/customer/invoice"
            )
        seen.add(key)

        extra: Dict[str, Any] = {}
        if not errs and index is not None and clear:
            oi_errs, extra = check_open_items(item, index, row_mb)
            errs.extend(oi_errs)

        res = {
            "row": item["row"],
            "status": "INVALID" if errs else "VALID",
            "company_code": item["company_code"],
            "customer": item["customer"],
            "invoice_ref": item["invoice_ref"],
            "match_by": item["match_by"],
            "utr": item["utr"] or None,
            "amount": float(item["amount"]) if item["amount"] is not None else None,
            "currency": item["currency"],
            "document_no": None,
            "fiscal_year": None,
            "clearing_doc": None,
            "clearing_date": None,
            "message": "; ".join(errs) if errs else "Validation passed",
            **extra,
        }
        if 16 < len(item["utr"]) <= 18:
            res["warnings"] = [
                f"UTR '{item['utr']}' is longer than 16 characters: not sent as SAP reference (XBLNR), "
                f"SAP's duplicate check by UTR is skipped; active_bs is still linked by this UTR"
            ]
        if resolved:
            res["resolved"] = resolved
        results.append(res)
        if not errs:
            prepared.append((item, res))

    sap_status = "skipped (dry_run)" if dry_run else None
    if dry_run and not clear and prepared:
        # SAP checks the posting (FB01 simulation): nothing is saved
        client = SAPBankPostingClient(cfg)
        client.fm = cfg["post_only_rfc_function"]
        ok, msg = client.available()
        sap_status = "simulated (nothing posted)" if ok else f"not simulated: {msg}"
        for item, res in (prepared if ok else []):
            d = client.post_only(item, client.fm, simulate=True)
            if d.get("SkippedFields"):
                res.setdefault("warnings", []).append(bank_fields_skipped_note(item["bank_gl"], d["SkippedFields"]))
            res["sap_simulation"] = d.get("Message")
            if d.get("Status") not in ("V", "D"):
                res["status"] = "INVALID"
                res["message"] = f"SAP simulation: {d.get('Message')}"
            elif d.get("Status") == "D":
                res.setdefault("warnings", []).append(d.get("Message"))
    if not dry_run and prepared:
        client = SAPBankPostingClient(cfg)
        if not clear:
            client.fm = cfg["post_only_rfc_function"]
        ok, msg = client.available()
        if not ok:
            sap_status = msg
            for _, res in prepared:
                res["status"] = "NOT_POSTED"
                res["message"] = msg
        elif not clear:
            sap_status = "ok"
            for item, res in prepared:
                d = client.post_only(item, client.fm)
                if d.get("SkippedFields"):
                    res.setdefault("warnings", []).append(bank_fields_skipped_note(item["bank_gl"], d["SkippedFields"]))
                st = d.get("Status")
                res.update({
                    # D: this UTR is already posted in SAP; its document is returned (and linked) again
                    "status": {"S": "POSTED", "D": "ALREADY_POSTED"}.get(st, "ERROR"),
                    "document_no": d.get("Belnr") if st in ("S", "D") else None,
                    "fiscal_year": d.get("Gjahr") if st in ("S", "D") else None,
                    "message": d.get("Message") or ("Posted" if st == "S" else "Unknown SAP error"),
                })
                logger.info(f"[BANK POST] row {res['row']}: {res['status']} {res['document_no']} - {res['message']}")
        else:
            sap_status = "ok"
            for n, (item, res) in enumerate(prepared, start=1):
                d = client.post(f"{batch_id}-{n:04d}", item, item.get("match_by") or match_by)
                if d.get("SkippedFields"):
                    res.setdefault("warnings", []).append(bank_fields_skipped_note(item["bank_gl"], d["SkippedFields"]))
                sap_st = d.get("Status")
                success = sap_st == "S"
                res.update(
                    {
                        "status": {"S": "SUCCESS", "W": "POSTED_NOT_CLEARED"}.get(
                            sap_st, "ERROR"
                        ),
                        "document_no": d.get("Belnr") or None,
                        "fiscal_year": d.get("Gjahr") or None,
                        "clearing_doc": d.get("Augbl") or None,
                        "clearing_date": d.get("Augdt"),
                        "message": d.get("Message")
                        or ("Posted" if success else "Unknown SAP error"),
                    }
                )
                logger.info(
                    f"[BANK POST] row {res['row']}: {res['status']} {res['document_no']} - {res['message']}"
                )

    # Write SAP document numbers back:
    #   active_bs.documentid   = bank receipt document (bank row with transactionref = UTR)
    #   active_bt3i.documentid = the invoice's own SAP document (open item that was cleared), if still empty
    #   active_cnx.clearingdocid = clearing document, on the connection whose bank row has this UTR
    # clear = False: only the bank row (active_bs); the invoice is not paid yet.
    db_update: Dict[str, Any] = {"skipped": "dry_run" if dry_run else "disabled"}
    if not dry_run and update_db:
        posted = []
        for r in results:
            if r["status"] in ("POSTED", "ALREADY_POSTED") and r["document_no"] and r.get("utr"):
                posted.append({"assignment": r["utr"], "document_no": r["document_no"]})
            if r["status"] in ("SUCCESS", "POSTED_NOT_CLEARED") and r["document_no"]:
                inv_docs = sorted({_text(o.get("belnr")) for o in (r.get("open_items") or []) if _text(o.get("belnr"))})
                if r.get("invoice_ref") and len(inv_docs) == 1:
                    posted.append({"assignment": r["invoice_ref"], "document_no": inv_docs[0]})
                if r.get("utr"):
                    posted.append(
                        {"assignment": r["utr"], "document_no": r["document_no"]}
                    )
        if posted:
            try:
                from bank_posting.document_link import link_document_ids

                db_update = link_document_ids(posted, org_id=org_id, invoices=clear)
            except Exception as e:
                logger.error(f"[BANK POST] documentid update failed: {e}")
                db_update = {"error": str(e)}
        else:
            db_update = {"skipped": "no posted documents"}
        cleared = [r for r in results if r["status"] == "SUCCESS" and r.get("clearing_doc") and r.get("utr")]
        if cleared:
            from bank_posting.clearing import write_clearing_doc_by_utr

            cnx_updates = []
            for r in cleared:
                try:
                    cnx_updates.append(write_clearing_doc_by_utr(org_id, r["utr"], r["clearing_doc"],
                                                                 cfg["cnx_clearing_column"]))
                except Exception as e:
                    logger.error(f"[BANK POST] {cfg['cnx_clearing_column']} update failed for UTR {r['utr']}: {e}")
                    cnx_updates.append({"utr": r["utr"], "error": str(e)})
            db_update = {**db_update, "clearing_doc": cnx_updates}

    counts: Dict[str, int] = {}
    for r in results:
        counts[r["status"]] = counts.get(r["status"], 0) + 1

    return {
        "status": "completed",
        "batch_id": batch_id,
        "dry_run": dry_run,
        "clear": clear,
        "match_by": "AUTO" if auto_match else match_by,
        "source": file_path or "json",
        "from_config": from_config,
        "sap_posting": sap_status,
        "sap_tables": {"used": sap_tables, "ignored": ignored_tables},
        "total": len(results),
        "summary": counts,
        "db_update": db_update,
        "results": results,
        "timestamp": datetime.now().isoformat(timespec="seconds"),
    }


# ---------------------------------------------------------------------------
# Entry point for API requests: bank or invoice file
# ---------------------------------------------------------------------------
def process_request(
    file_type: Optional[str] = None,
    file_path: Optional[str] = None,
    items: Optional[List[Dict[str, Any]]] = None,
    sheet: Optional[str] = None,
    dry_run: bool = False,
    match_by: Optional[str] = None,
    check_sap_open_items: Optional[bool] = None,
    update_db: bool = True,
    tenant_id: Optional[str] = None,
    org_id: Optional[str] = None,
    company_code: Optional[str] = None,
    clear: bool = True,
) -> Dict[str, Any]:
    """
    file_type: "bank" (F-30 receipt + clearing) or "invoice" (FB70 invoice validation).
    If omitted, it is detected from the Excel header (or assumed "bank" for items).
    """
    ftype = (file_type or "").strip().lower() or None
    if ftype and ftype not in FILE_TYPES:
        raise ValueError(f"file_type must be one of {FILE_TYPES}")

    rows: Optional[List[tuple]] = None
    if file_path:
        rows = load_sheet_rows(file_path, sheet, tenant_id=tenant_id, org_id=org_id)
        detected = detect_file_type(rows)
        if ftype and detected and ftype != detected:
            raise ValueError(
                f"file_type is '{ftype}' but the Excel columns look like a {detected} file"
            )
        ftype = ftype or detected
        if not ftype:
            raise ValueError(
                "Could not tell if this is a bank or invoice file from its header; "
                "set file_type to 'bank' or 'invoice'"
            )
    ftype = ftype or "bank"

    if ftype == "invoice":
        from bank_posting.invoice import process_invoice_file

        return process_invoice_file(
            sheet_rows=rows,
            items=None if rows is not None else items,
            source=file_path or "json",
            dry_run=dry_run,
            match_by=match_by,
            update_db=update_db,
            company_code=company_code,
            org_id=org_id,
        )

    res = process_bank_posting(
        file_path=file_path,
        items=items,
        sheet=sheet,
        dry_run=dry_run,
        match_by=match_by,
        check_sap_open_items=check_sap_open_items,
        update_db=update_db,
        tenant_id=tenant_id,
        org_id=org_id,
        sheet_rows=rows,
        clear=clear,
    )
    return {"file_type": "bank", **res}


if __name__ == "__main__":
    import argparse, json

    p = argparse.ArgumentParser(description="Bank receipt posting with clearing")
    p.add_argument("file_path")
    p.add_argument("--sheet")
    p.add_argument("--dry-run", action="store_true")
    p.add_argument("--match-by", choices=MATCH_FIELDS)
    p.add_argument("--no-sap-check", action="store_true")
    a = p.parse_args()
    out = process_bank_posting(
        a.file_path,
        sheet=a.sheet,
        dry_run=a.dry_run,
        match_by=a.match_by,
        check_sap_open_items=not a.no_sap_check,
    )
    print(json.dumps(out, indent=2, default=str))
