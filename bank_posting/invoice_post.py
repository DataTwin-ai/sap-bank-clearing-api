"""
New customer invoice in SAP -> SAP document number -> active_bt3i.documentid.

POST /api/invoice/post, per item:
    1. Format checks: company code, customer, dates, amount, currency, revenue G/L, reference.
    2. DB: the active_bt3i row (org + documentnumber = invoice_ref) must not have a documentid yet.
    3. SAP (OData, read-only): customer exists for the company code and is not blocked;
       if the reference is already in SAP (BSID / BSAD, XBLNR or ZUONR, debit), that
       document is linked instead of posting a second one (ALREADY_IN_SAP).
    4. dry_run = true : SAP simulation (Z_INVOICE_POST, IV_SIMULATE = X), nothing posted.
       dry_run = false: Z_INVOICE_POST posts Dr customer (key 01) / Cr revenue G/L (key 50).
    5. update_db: active_bt3i.documentid = SAP document number (only where it is still empty).

SAP reference fields: XBLNR holds up to 16 characters (and drives SAP's duplicate check),
ZUONR 18, BKTXT 25. Longer references are rejected.
"""

import re
import uuid
from datetime import date, datetime
from decimal import Decimal
from typing import Any, Dict, List, Optional, Tuple

import psycopg2

from bank_posting.invoice import SAPInvoiceIndex, invoice_items_from_rows
from bank_posting.posting import (
    SAPBankPostingClient,
    _blank,
    _text,
    alpha,
    detect_file_type,
    header_of,
    load_bank_config,
    load_sheet_rows,
    logger,
    sap_defaults,
    parse_amount,
    parse_date,
    sap_customer_for,
)
from db_manager import get_db_credentials

REF_MAX = 25  # BKPF-BKTXT

# FB70 Excel (sheet FB70_Upload): columns of bank_posting.invoice.INVOICE_COLUMNS plus these optional ones
EXTRA_FILE_COLUMNS = {"BUKRS": "company_code", "MWSKZ": "tax_code"}


def items_from_sheet(rows: List[tuple]) -> List[Dict[str, Any]]:
    """
    FB70 layout -> invoice_post items:
      ZUONR invoice_ref, ACCNT customer, WRBTR amount (gross), WAERS currency, HKONT revenue G/L,
      BLDAT / BUDAT dates, SGTXT text, BUSCS 'Invoice'; optional BUKRS company code, MWSKZ tax code,
      WRBTR1 G/L amount (only compared with WRBTR).
    Company code / tax code / G/L missing in the file come from the request.
    """
    detected = detect_file_type(rows)
    if detected and detected != "invoice":
        raise ValueError(f"The Excel columns look like a {detected} file, not an invoice (FB70) file")
    items = invoice_items_from_rows(rows)
    header = header_of(rows)
    extra_idx = {f: header.index(h) for h, f in EXTRA_FILE_COLUMNS.items() if h in header}
    for it in items:
        values = rows[it["row"] - 1]
        for f, i in extra_idx.items():
            it[f] = values[i] if i < len(values) else None
    return items


# ---------------------------------------------------------------------------
# Request -> items
# ---------------------------------------------------------------------------
def normalise_invoice_post(raw: Dict[str, Any], defaults: Dict[str, Any], cfg: Dict[str, Any]) -> Dict[str, Any]:
    def pick(k: str) -> Any:
        return raw.get(k) if not _blank(raw.get(k)) else defaults.get(k)

    doc_raw = pick("doc_date")
    post_raw = pick("posting_date") if not _blank(pick("posting_date")) else doc_raw
    return {
        "row": raw.get("row"),
        "invoice_ref": _text(raw.get("invoice_ref")),
        "company_code": _text(pick("company_code")).upper(),
        "customer": alpha(pick("customer")),
        "gl_account": alpha(pick("gl_account")),
        "tax_code": _text(pick("tax_code")).upper(),
        "currency": _text(pick("currency")).upper(),
        "amount_raw": raw.get("amount"),
        "amount": parse_amount(raw.get("amount")),
        "doc_date_raw": doc_raw,
        "doc_date": parse_date(doc_raw),
        "posting_date_raw": post_raw,
        "posting_date": parse_date(post_raw),
        "baseline_date": parse_date(pick("baseline_date")),
        "period": _text(pick("period")),
        "doc_type": _text(pick("doc_type")).upper() or cfg["invoice_doc_type"],
        "item_text": _text(raw.get("item_text"))[:50],
        "transaction_type": _text(raw.get("transaction_type")),
        "gl_amount": parse_amount(raw.get("gl_amount")),
    }


def validate_invoice_post(item: Dict[str, Any]) -> List[str]:
    errs: List[str] = []
    ref = item["invoice_ref"]
    if item["transaction_type"] and item["transaction_type"].lower() != "invoice":
        errs.append(f"BUSCS must be 'Invoice', got '{item['transaction_type']}'")
    if not ref:
        errs.append("invoice_ref is missing")
    elif len(ref) > REF_MAX:
        errs.append(f"invoice_ref '{ref}' is {len(ref)} characters; SAP allows {REF_MAX}")
    if not re.fullmatch(r"[A-Z0-9]{4}", item["company_code"]):
        errs.append(f"Invalid company code: '{item['company_code']}'")
    if not item["customer"]:
        errs.append("customer (SAP customer number) is missing")
    if not item["gl_account"]:
        errs.append("gl_account (revenue G/L) is missing")
    if item["tax_code"] and not re.fullmatch(r"[A-Z0-9]{1,2}", item["tax_code"]):
        errs.append(f"Invalid tax code: '{item['tax_code']}'")
    if not re.fullmatch(r"[A-Z]{3}", item["currency"]):
        errs.append(f"Invalid currency: '{item['currency']}'")
    if item["amount"] is None or item["amount"] <= 0:
        errs.append(f"Invalid amount: '{_text(item['amount_raw'])}'")
    if item["doc_date"] is None:
        errs.append(f"Invalid/missing doc_date: '{_text(item['doc_date_raw'])}'")
    if item["posting_date"] is None:
        errs.append(f"Invalid posting_date: '{_text(item['posting_date_raw'])}'")
    if item["period"] and not (item["period"].isdigit() and 1 <= int(item["period"]) <= 16):
        errs.append(f"Invalid posting period: '{item['period']}'")
    return errs


# ---------------------------------------------------------------------------
# Database: active_bt3i
# ---------------------------------------------------------------------------
def bt3i_invoice_info(org_id: str, refs: List[str], env: Optional[str] = None) -> Dict[str, Dict[str, List[str]]]:
    """
    documentnumber (upper-cased) -> {"ids": documentids already set, "names": sendernames,
    "bukrs": company codes (filled by the SAP extraction)}.
    A missing key means there is no active_bt3i invoice row for that number.
    """
    if not refs:
        return {}
    c = get_db_credentials(env)
    conn = psycopg2.connect(host=c["host"], port=c["port"], user=c["user"],
                            password=c["password"], dbname=c["database"])
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT upper(trim(documentnumber)), "
                "       array_remove(array_agg(DISTINCT nullif(trim(documentid), '')), NULL), "
                "       array_remove(array_agg(DISTINCT nullif(trim(sendername), '')), NULL), "
                "       array_remove(array_agg(DISTINCT nullif(trim(bukrs::text), '')), NULL), "
                "       array_remove(array_agg(DISTINCT nullif(upper(trim(currency)), '')), NULL) "
                "FROM public.active_bt3i "
                "WHERE orgid = %s AND transactiontype = 'Invoice' AND upper(trim(documentnumber)) = ANY(%s) "
                "GROUP BY 1",
                (org_id, [r.upper() for r in refs]),
            )
            return {r[0]: {"ids": list(r[1] or []), "names": list(r[2] or []), "bukrs": list(r[3] or []),
                           "currency": list(r[4] or [])}
                    for r in cur.fetchall()}
    finally:
        conn.close()


def bt3i_document_ids(org_id: str, refs: List[str], env: Optional[str] = None) -> Dict[str, List[str]]:
    """documentnumber (upper-cased) -> documentids already set ([] = row exists, no documentid yet)."""
    return {k: v["ids"] for k, v in bt3i_invoice_info(org_id, refs, env).items()}


# ---------------------------------------------------------------------------
# SAP posting (RFC Z_INVOICE_POST)
# ---------------------------------------------------------------------------
class SAPInvoicePostClient(SAPBankPostingClient):
    def __init__(self, cfg: Dict[str, Any]):
        super().__init__({**cfg, "rfc_function": cfg["invoice_rfc_function"]})

    def post(self, item: Dict[str, Any], simulate: bool = False) -> Dict[str, Any]:  # type: ignore[override]
        def d(v: Optional[date]) -> Optional[str]:
            return v.isoformat() if v else None

        ref = item["invoice_ref"]
        params = {
            "IV_BUKRS": item["company_code"],
            "IV_KUNNR": item["customer"],
            "IV_BLDAT": d(item["doc_date"]),
            "IV_BUDAT": d(item["posting_date"]),
            "IV_BLART": item["doc_type"],
            "IV_MONAT": item["period"],
            "IV_WAERS": item["currency"],
            "IV_WRBTR": str(item["amount"]),
            "IV_HKONT": item["gl_account"],
            "IV_MWSKZ": item["tax_code"],
            "IV_XBLNR": ref if len(ref) <= 16 else None,
            "IV_ZUONR": ref if len(ref) <= 18 else None,
            "IV_BKTXT": ref,
            "IV_SGTXT": item["item_text"],
            "IV_ZFBDT": d(item["baseline_date"]),
            "IV_SIMULATE": "X" if simulate else None,
        }
        try:
            resp = self._call(self.fm, params)
        except Exception as e:
            return {"Status": "E", "Message": str(e)}
        out = {el.tag: (el.text or "").strip() for el in resp}
        return {
            "Status": out.get("EV_STATUS"),
            "Belnr": out.get("EV_BELNR") or None,
            "Gjahr": out.get("EV_GJAHR") if out.get("EV_GJAHR") not in ("", "0000") else None,
            "Message": out.get("EV_MESSAGE"),
        }


# ---------------------------------------------------------------------------
# Main entry
# ---------------------------------------------------------------------------
def process_invoice_post(payload: Dict[str, Any], dry_run: bool = False, update_db: bool = True) -> Dict[str, Any]:
    cfg = load_bank_config()
    org_id = _text(payload.get("org_id"))
    if not org_id:
        raise ValueError("org_id is required")
    started = datetime.now()
    batch_id = f"INP{started:%Y%m%d%H%M%S}-{uuid.uuid4().hex[:4].upper()}"
    log = f"[INVOICE POST] {batch_id}"

    file_path = _text(payload.get("file_path"))
    if file_path:
        # FB70 Excel: S3 key in the tenant bucket (tenant_id), s3:// / https S3 URL, or a server path
        tenant_id = _text(payload.get("tenant_id")) or None
        logger.info(f"{log}: reading '{file_path}' (tenant {tenant_id or '-'}, sheet {payload.get('sheet') or 'first'})")
        rows = load_sheet_rows(file_path, payload.get("sheet") or None, tenant_id=tenant_id, org_id=org_id)
        raw_items = items_from_sheet(rows)
        source = file_path
    else:
        raw_items = [i for i in (payload.get("items") or []) if isinstance(i, dict)]
        source = "json"
    if not raw_items:
        raise ValueError("No invoices: send 'items' or an Excel 'file_path' with at least one row")
    logger.info(f"{log}: start, org {org_id}, {len(raw_items)} item(s) from {source}, "
                f"dry_run={dry_run}, update_db={update_db}")

    try:
        bt3i = bt3i_invoice_info(org_id, [_text(r.get("invoice_ref")) for r in raw_items if _text(r.get("invoice_ref"))])
    except Exception as e:
        raise RuntimeError(f"Could not read active_bt3i: {e}") from e
    linked_ids = {k: v["ids"] for k, v in bt3i.items()}

    # SAP is read once per request: customers (KNA1 / KNB1), customer items (BSID / BSAD);
    # G/L items (BSIS) and company codes (T001) when needed.
    try:
        index: Optional[SAPInvoiceIndex] = SAPInvoiceIndex()
    except Exception as e:
        raise RuntimeError(f"Could not read customers / invoices from SAP: {e}") from e

    # Per item, the first source that has the value:
    #   customer     item / Excel > request > SAP customer whose master name (KNA1) = the invoice's
    #                customer name in active_bt3i > config [customers:<org_id>]
    #   company code item / Excel > request > active_bt3i.bukrs > the only company code the customer
    #                is created in (KNB1) > config [org:<org_id>]
    #   currency     item / Excel > request > active_bt3i currency > company code currency (T001) > config
    #   revenue G/L  item / Excel > request > SAP: latest earlier invoice of the customer, else of the
    #                company (its tax code too) > config
    #   tax code, document type, dates: item / Excel > request > config
    keys = ("company_code", "customer", "gl_account", "tax_code", "currency",
            "doc_date", "posting_date", "baseline_date", "period", "doc_type")
    from_config_set = set()
    items = []
    for n, r in enumerate(raw_items, start=1):
        r = {**r, "row": r.get("row", n)}
        info = bt3i.get(_text(r.get("invoice_ref")).upper(), {})

        customer = _text(r.get("customer")) or _text(payload.get("customer"))
        customer_note = None
        if not customer:
            names = info.get("names", [])
            if len(names) == 1:
                k, customer_note = index.customer_by_name(names[0])
                if k:
                    customer = k
                else:
                    sap_no = sap_customer_for(org_id, names[0])
                    if sap_no:
                        customer = alpha(sap_no)
                        customer_note = f"customer {customer.lstrip('0')} from config [customers:{org_id}] for '{names[0]}'"
            elif len(names) > 1:
                customer_note = f"Invoice has several customer names in active_bt3i ({', '.join(names)}): send 'customer'"

        company = _text(r.get("company_code")) or _text(payload.get("company_code"))
        company_note = None
        if not company:
            codes = info.get("bukrs", [])
            if len(codes) == 1:
                company, company_note = codes[0], f"company code {codes[0]} from active_bt3i"
            elif customer:
                codes = index.customer_company_codes(alpha(customer))
                if len(codes) == 1:
                    company = codes[0]
                    company_note = (f"company code {company} from SAP: customer {alpha(customer).lstrip('0')} "
                                    f"is created only in {company} (KNB1)")
                elif codes:
                    company_note = (f"customer {alpha(customer).lstrip('0')} is in several company codes "
                                    f"({', '.join(codes)}): send 'company_code'")
        company = company.upper()

        currency = _text(r.get("currency")) or _text(payload.get("currency"))
        currency_note = None
        if not currency:
            curs = info.get("currency", [])
            if len(curs) == 1:
                currency, currency_note = curs[0], f"currency {curs[0]} from active_bt3i"
            elif company and index.company_currency(company):
                currency = index.company_currency(company)
                currency_note = f"currency {currency} from SAP: company code currency of {company} (T001)"

        resolved = {"customer": customer, "company_code": company, "currency": currency}
        conf = sap_defaults(org_id, company)
        defaults: Dict[str, Any] = {}
        for k in keys:
            if not _blank(payload.get(k)):
                defaults[k] = payload.get(k)
            elif resolved.get(k):
                defaults[k] = resolved[k]
            elif conf.get(k):
                defaults[k] = conf[k]
                if _blank(r.get(k)) and k != "gl_account":
                    from_config_set.add(k)
        it = normalise_invoice_post(r, defaults, cfg)
        it["company_note"] = company_note if it["company_code"] == company else None
        it["customer_note"] = customer_note
        it["currency_note"] = currency_note
        # revenue G/L: item / request > SAP (how earlier invoices were posted) > config
        it["gl_from"] = ("request" if not (_blank(r.get("gl_account")) and _blank(payload.get("gl_account")))
                         else "config" if it["gl_account"] else None)
        it["tax_given"] = not (_blank(r.get("tax_code")) and _blank(payload.get("tax_code")))
        items.append(it)

    # revenue G/L from SAP for items that did not send one
    for i in items:
        if i["gl_from"] == "request" or not i["company_code"] or not i["customer"]:
            continue
        gl, tax, note = index.revenue_gl(i["company_code"], i["customer"], i["doc_type"])
        if gl:
            i["gl_account"], i["gl_from"] = gl, note
            if not i["tax_given"]:
                i["tax_code"] = tax
            logger.info(f"{log} row {i['row']}: {note}" + (f", tax code {tax}" if tax and not i["tax_given"] else ""))
        elif i["gl_from"] == "config":
            i["gl_from"] = f"config [company:{i['company_code']}] (no earlier {i['doc_type']} invoice in SAP)"
            from_config_set.add("gl_account")
    from_config = sorted(from_config_set)
    if from_config:
        logger.info(f"{log}: from config: {', '.join(from_config)}")

    for i in items:
        logger.info(
            f"{log} row {i['row']} input: ref={i['invoice_ref']} company={i['company_code']} "
            f"customer={i['customer'] or '-'} amount={i['amount']} {i['currency']} gl={i['gl_account']} "
            f"tax={i['tax_code'] or '-'} doc_date={i['doc_date']} posting_date={i['posting_date']} type={i['doc_type']}"
            + "".join(f" | {i[k]}" for k in ("customer_note", "company_note", "currency_note") if i.get(k))
        )

    results: List[Dict[str, Any]] = []
    todo: List[Tuple[Dict[str, Any], Dict[str, Any]]] = []
    seen = set()

    for item in items:
        errs = validate_invoice_post(item)
        if not item["customer"] and item["customer_note"]:
            errs = [e if not e.startswith("customer (SAP customer number) is missing") else
                    f"customer (SAP customer number) is missing. {item['customer_note']}" for e in errs]
        warns: List[str] = []
        key = (item["company_code"], item["invoice_ref"].upper())
        if not errs and key in seen:
            errs.append("Duplicate invoice_ref in this request")
        seen.add(key)

        ids = linked_ids.get(item["invoice_ref"].upper())
        if ids:
            errs.append(f"active_bt3i already has SAP documentid {', '.join(ids)} for '{item['invoice_ref']}'")
        elif ids is None and item["invoice_ref"]:
            warns.append(f"No active_bt3i invoice row for org {org_id} / '{item['invoice_ref']}': "
                         f"the SAP document number cannot be stored")
        if len(item["invoice_ref"]) > 16:
            warns.append("invoice_ref is longer than 16 characters: not stored in the SAP reference (XBLNR), "
                         "SAP's duplicate check by reference is skipped")
        if (item["gl_amount"] is not None and item["amount"] is not None
                and item["gl_amount"] != item["amount"] and not item["tax_code"]):
            warns.append(f"G/L amount (WRBTR1) {item['gl_amount']} differs from invoice amount {item['amount']} "
                         f"but no tax code is given: SAP posts the full amount to the G/L")

        res: Dict[str, Any] = {
            "row": item["row"],
            "status": "INVALID",
            "invoice_ref": item["invoice_ref"],
            "company_code": item["company_code"],
            "customer": item["customer"] or None,
            **({"customer_from": item["customer_note"]} if item["customer"] and item["customer_note"] else {}),
            **({"company_from": item["company_note"]} if item.get("company_note") else {}),
            **({"currency_from": item["currency_note"]} if item.get("currency_note") else {}),
            "gl_account": item["gl_account"],
            **({"gl_from": item["gl_from"]} if item.get("gl_from") else {}),
            "tax_code": item["tax_code"] or None,
            "amount": float(item["amount"]) if item["amount"] is not None else None,
            "currency": item["currency"],
            "document_no": None,
            "fiscal_year": None,
            "message": "",
        }

        if not errs:
            if index is None:
                try:
                    index = SAPInvoiceIndex()
                except Exception as e:
                    raise RuntimeError(f"Could not read customers / invoices from SAP: {e}") from e
            errs.extend(index.check_customer(item["customer"], item["company_code"]))
            existing = index.find_invoice(item["customer"], item["company_code"], item["invoice_ref"], "ANY")
            if not errs and existing:
                docs = sorted({(_text(m.get("belnr")), _text(m.get("gjahr"))) for m in existing})
                sap_amt = sum((Decimal(str(m.get("wrbtr") or 0)) for m in existing), Decimal("0")).quantize(Decimal("0.01"))
                if len(docs) > 1:
                    errs.append(f"Reference is already in SAP in {len(docs)} documents: "
                                + ", ".join(f"{b}/{y}" for b, y in docs))
                elif item["amount"] is not None and sap_amt != item["amount"]:
                    errs.append(f"Reference is already in SAP (document {docs[0][0]}/{docs[0][1]}) "
                                f"with amount {sap_amt}, request {item['amount']}")
                else:
                    res.update(status="ALREADY_IN_SAP", document_no=docs[0][0], fiscal_year=docs[0][1],
                               message=f"Already in SAP as document {docs[0][0]}/{docs[0][1]}: linked, not posted again")

        if errs:
            res["message"] = "; ".join(errs)
        elif res["status"] != "ALREADY_IN_SAP":
            res.update(status="VALID", message="Checks passed")
            todo.append((item, res))
        if warns:
            res["warnings"] = warns
        results.append(res)
        logger.info(f"{log} row {res['row']} checks: {res['status']} - {res['message']}"
                    + (f" | warnings: {'; '.join(warns)}" if warns else ""))

    # SAP: simulate (dry run) or post
    sap_status = "nothing to post"
    if todo:
        client = SAPInvoicePostClient(cfg)
        ok, msg = client.available()
        if not ok:
            logger.warning(f"{log}: {msg}")
            sap_status = msg
            for _, res in todo:
                if dry_run:
                    res["warnings"] = res.get("warnings", []) + [f"SAP simulation skipped: {msg}"]
                else:
                    res.update(status="NOT_POSTED", message=msg)
        else:
            sap_status = "simulated" if dry_run else "ok"
            for item, res in todo:
                logger.info(f"{log} row {res['row']}: {'simulating' if dry_run else 'POSTING'} in SAP "
                            f"({client.fm}) ref={item['invoice_ref']} amount={item['amount']} {item['currency']}")
                d = client.post(item, simulate=dry_run)
                st = d.get("Status")
                if st == "V":
                    res.update(status="VALID", message=d.get("Message") or "Simulation passed")
                elif st == "S":
                    res.update(status="POSTED", document_no=d.get("Belnr"), fiscal_year=d.get("Gjahr"),
                               message=d.get("Message") or "Posted")
                elif st == "D":
                    res.update(status="ALREADY_IN_SAP", document_no=d.get("Belnr"), fiscal_year=d.get("Gjahr"),
                               message=d.get("Message") or "Already posted")
                else:
                    res.update(status="INVALID" if dry_run else "ERROR",
                               message=d.get("Message") or "Unknown SAP error")
                logger.info(f"{log} row {res['row']} SAP: {res['status']} "
                            f"document={res['document_no']}/{res['fiscal_year']} - {res['message']}")

    # DB: active_bt3i.documentid
    db_update: Dict[str, Any] = {"skipped": "dry_run" if dry_run else "disabled"}
    if not dry_run and update_db:
        linked = [{"assignment": r["invoice_ref"], "document_no": r["document_no"]}
                  for r in results if r["status"] in ("POSTED", "ALREADY_IN_SAP") and r["document_no"]]
        if linked:
            try:
                from bank_posting.document_link import link_document_ids
                db_update = link_document_ids(linked, invoices=True, bank=False, org_id=org_id)
                logger.info(f"{log}: active_bt3i.documentid updated on {db_update.get('invoices_updated')} row(s): "
                            + ", ".join(f"{m['documentnumber']}={m['documentid']}"
                                        for m in db_update.get("invoice_matches", [])))
            except Exception as e:
                logger.exception(f"{log}: SAP document(s) {[x['document_no'] for x in linked]} exist, "
                                 f"but active_bt3i.documentid update failed: {e}")
                db_update = {"error": str(e), "sap_documents": [x["document_no"] for x in linked]}
        else:
            db_update = {"skipped": "no SAP documents"}

    counts: Dict[str, int] = {}
    for r in results:
        counts[r["status"]] = counts.get(r["status"], 0) + 1
    logger.info(f"{log}: done in {(datetime.now() - started).total_seconds():.1f}s, {counts}, sap={sap_status}")
    return {
        "status": "completed",
        "batch_id": batch_id,
        "dry_run": dry_run,
        "org_id": org_id,
        "source": source,
        "from_config": from_config,
        "sap_posting": sap_status,
        "total": len(results),
        "summary": counts,
        "db_update": db_update,
        "results": results,
        "timestamp": datetime.now().isoformat(timespec="seconds"),
    }
