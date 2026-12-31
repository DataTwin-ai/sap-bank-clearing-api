# AR Inbox → SAP: invoice posting and connection clearing

This page is for the team that calls the API from AR Inbox.

| Step | Call | What SAP does | What is written in our DB |
|---|---|---|---|
| 1. Invoice | `POST /api/invoice/post` | Posts a **new** customer invoice and returns its document number | `active_bt3i.documentid` = SAP document number |
| 2. Clearing | `POST /api/clearing/post` | Posts the bank receipt and clears **all** invoices of the connection in **one** document | `active_cnx.clearingdocid` = SAP clearing document number; `active_bs.documentid` = bank receipt document |
| 3. Auto-match (optional) | `POST /api/clearing/match` | Finds which **SAP open invoices** a bank receipt pays, creates the connection and clears it (step 2 logic) | `active_cnx` rows (new connection), then `clearingdocid` |

Step 2 finds each invoice in SAP through the `documentid` written in step 1, so run step 1 for every
invoice of a connection first.

Base URL: `https://demo.datatwin.ai/sap/bank` (live) or `http://<host>:8000` (local).
Every call needs the header `X-API-Key: <key>`. Swagger: `<base URL>/docs`.

Always call with `"dry_run": true` first. A dry run runs every check (step 1 also runs an SAP
simulation), posts nothing and writes nothing.

### Company code, customer and SAP accounts: found by the API

AR Inbox does not have to send SAP company code, customer number or G/L accounts. An organisation has items in
several SAP company codes (OM0000000002: DPDL and 01AB), so the company code is found **per invoice**:

| Value | Taken from, in this order |
|---|---|
| Company code + customer | 1. the request / Excel row<br>2. **SAP**: the company code and customer where the invoice is open with the same amount (bank post, clearing)<br>3. DataTwin tables: `bukrs` stored by the SAP extraction (`active_bt3i`, `active_bt3h`); for invoice posting this is the only lookup, because the invoice is not in SAP yet<br>4. `[org:<org_id>]` `company_code`; customer: `[customers:<org_id>]` by customer name |
| Bank G/L, house bank, value date, revenue G/L, tax code, currency | 1. the request / Excel row<br>2. `[company:<company code>]`<br>3. `[org:<org_id>]` (only when the org's `company_code` is the same company) |

SAP comes before the DataTwin tables because document numbers repeat across company codes (1800000003 exists in
01AB, ITC3 and SGG1); only SAP knows which one is open with this amount. When an invoice is open in more than one
company with the same amount, the request is INVALID and asks for `company_code`.

```ini
[company:DAT1]
currency = INR
gl_account = 40400000          ; revenue G/L (invoice posting)
tax_code =                     ; empty = no tax
bank_gl = 24520000             ; Balances with scheduled banks - Curr accounts (field status G005)
value_date_required = true     ; G005 needs a value date: value_date = posting_date

[company:DPDL]
currency = INR
bank_gl = 10601012             ; (DPDL) SBI Receipt
house_bank = SBIDL             ; field status requires house bank + account ID
house_bank_account = SBIM
value_date_required = true

[company:01AB]
currency = INR
bank_gl = 100104               ; ICICI (Inc Bank), field status G001: no value date / house bank

[org:OM0000000001]
company_code = DAT1            ; last fallback for this org

[customers:OM0000000001]
; DataTwin customer name (active_bt3i.sendername / active_cnx.customername) = SAP customer number
TEST Customer_02 TEST02 = 30000001
```

The response shows where each value came from: `company_from`, `customer_from`, `from_config` (clearing, invoice) and
`results[].resolved` (bank post). A wrong company code in the request gets a hint, e.g. "this reference is open in SAP
for company 01AB / customer 0000100027 (5000.00 INR)".

---

## 1. Invoice: post in SAP, store the document number

### Request

```json
POST /api/invoice/post
{
  "org_id": "OM0000000001",
  "company_code": "DAT1",
  "gl_account": "40400000",
  "tax_code": "",
  "currency": "INR",
  "dry_run": true,
  "update_db": true,
  "items": [
    {
      "invoice_ref": "TMI3130009778",
      "customer": "30000001",
      "amount": 1165840.00,
      "doc_date": "2026-03-15",
      "posting_date": "2026-11-23",
      "item_text": "WPP MEDIA invoice TMI3130009778"
    }
  ]
}
```

`company_code`, `customer`, `gl_account`, `tax_code`, `currency`, `doc_date`, `posting_date` can be given
once at request level or per item (the item value wins).

| Field | Required | Meaning |
|---|---|---|
| `org_id` | yes | `active_bt3i.orgid` |
| `items[].invoice_ref` | yes | DataTwin invoice number = `active_bt3i.documentnumber`. Up to 25 characters (see below) |
| `items[].amount` | yes | Gross amount |
| `customer` | yes | **SAP** customer number. Default: `[customers:…]` by the invoice's `active_bt3i.sendername` |
| `company_code` | yes | SAP company code. Default: `[org:…]` |
| `gl_account` | no | Revenue G/L account. Default: from SAP, the G/L of the latest earlier invoice of the same document type (DR) for this customer (BSIS credit line, not tax), else of any customer of the company code; its tax code too when `tax_code` is not sent. Then `[company:…]` / `[org:…]`. The response says where it came from (`gl_from`). |
| `currency` | yes | Currency. Default: `[org:…]` |
| `doc_date` | yes | Invoice date `YYYY-MM-DD` |
| `posting_date` | no | Default `doc_date`. The SAP period must be open: send today's date for old invoices (a doc date of 2026-03-15 falls in the closed period 012/2025) |
| `tax_code` | no | SAP tax code (default `[org:…]`). Empty = no tax. When set, SAP calculates the tax out of the gross amount |
| `item_text` | no | Line text (50 characters) |
| `baseline_date`, `period`, `doc_type` | no | Defaults: from payment terms, from posting date, `DR` |
| `dry_run` | no | Default `false` |
| `update_db` | no | Default `true` |

Where `invoice_ref` goes in SAP: header reference `XBLNR` (if ≤ 16 characters, also SAP's duplicate check),
assignment `ZUONR` (if ≤ 18), header text `BKTXT` (always, ≤ 25).

### What SAP posts

| Line | Posting key | Account | Amount |
|---|---|---|---|
| 1 | 01 | Customer 30000001 | Dr 1,165,840.00 |
| 2 | 50 | Revenue G/L 40400000 | Cr 1,165,840.00 (net + tax lines if `tax_code` is set) |

### Checks (nothing is posted if one fails)

1. Fields above; no duplicate `invoice_ref` in the request.
2. `active_bt3i` row for `org_id` + `invoice_ref` has no `documentid` yet (otherwise: already linked).
   No row at all → warning, the invoice is posted but the number cannot be stored.
3. SAP: customer exists for the company code and is not blocked.
4. SAP: if the reference is already in SAP for this customer (XBLNR or ZUONR), that document is **linked**
   instead of posting a second one (`ALREADY_IN_SAP`).
5. Dry run: SAP simulation of the posting (accounts, tax code, field status, period). Real run: posting.

### Response

```json
{
  "status": "completed",
  "batch_id": "INP20261123191812-1A2B",
  "dry_run": false,
  "org_id": "OM0000000001",
  "summary": { "POSTED": 1 },
  "results": [
    { "row": 1, "status": "POSTED", "invoice_ref": "TMI3130009778", "document_no": "1800000010",
      "fiscal_year": "2026", "message": "Invoice document 1800000010/2026 posted" }
  ],
  "db_update": { "invoices_updated": 1, "invoice_matches": [ { "documentnumber": "TMI3130009778", "documentid": "1800000010" } ] }
}
```

(Example values; the document number comes from SAP.)

| `results[].status` | Meaning | Posted? | `documentid` written? |
|---|---|---|---|
| `VALID` | Dry run passed (incl. SAP simulation) | no | no |
| `INVALID` | A check failed, reason in `message` | no | no |
| `POSTED` | New SAP invoice, number in `document_no` | yes | yes |
| `ALREADY_IN_SAP` | Reference already in SAP, that document is used | no | yes |
| `ERROR` | SAP refused the posting, SAP message in `message` | no | no |
| `NOT_POSTED` | SAP function not reachable | no | no |

### From an Excel file in S3 instead of `items`

Upload the FB70 Excel to the tenant bucket and send its key:

```json
POST /api/invoice/post
{
  "org_id": "OM0000000001",
  "tenant_id": "DM00005",
  "file_path": "AR Inbox Post ERP/OM0000000001/invoice_fb70_sample.xlsx",
  "sheet": "FB70_Upload",
  "company_code": "DAT1",
  "gl_account": "40400000",
  "dry_run": true
}
```

| `file_path` form | File read from |
|---|---|
| key + `tenant_id` | `s3://dt-<tenant_id lower-case><env suffix>/<file_path>`, e.g. `s3://dt-dm00005-dev/AR Inbox Post ERP/OM0000000001/invoice.xlsx` (dev suffix `-dev`) |
| `s3://bucket/key` or `https://bucket.s3.amazonaws.com/key` | that object |
| other text | a file on the API server (or the same file name in its `data/` folder) |

The file is downloaded to the server's `data/s3/` folder and read; each row becomes one item.

| Column | Item field | Required |
|---|---|---|
| ZUONR | `invoice_ref` | yes |
| ACCNT | `customer` (SAP number) | yes |
| WRBTR | `amount` (gross) | yes |
| WAERS | `currency` | yes |
| BLDAT / BUDAT | `doc_date` / `posting_date` | yes |
| HKONT | `gl_account` (empty cell → request value) | yes (column) |
| BUSCS | must be `Invoice` | yes (column) |
| BUKRS, MWSKZ | `company_code`, `tax_code` (empty → request value) | no |
| SGTXT | `item_text` | no |
| WRBTR1 | only compared with WRBTR (warning if different and no tax code) | no |

A bank-layout file (NEWKO_2 / WRBTR_2) is rejected with 400. A key that does not exist returns 400 `S3 file not found: s3://…`.
Sample: [samples/invoice_fb70_sample.xlsx](samples/invoice_fb70_sample.xlsx), [samples/invoice_post_s3.json](samples/invoice_post_s3.json).

### Invoice already posted in SAP by someone else

`POST /api/bank/post` with `"file_type": "invoice"` only **finds** the invoice in SAP and stores its number;
it never posts. Same fields as above plus `match_by` (`ANY` / `XBLNR` / `ZUONR` / `BELNR`).

---

## 2. Connection clearing

A connection is all rows of `public.active_cnx` with the same `orgid` + `documentid`:
one `source = 'Bank'` row (the receipt) and one or more `source = 'Invoice'` rows.

### Request: minimal (after step 1)

```json
POST /api/clearing/post
{
  "org_id": "OM0000000001",
  "connection_id": "5677/20260703/1110380",
  "posting_date": "2026-11-23",
  "dry_run": true
}
```

From `config.ini`: company code, currency, bank G/L, value date (`[org:…]`) and the SAP customer
(`[customers:…]`, by the connection's `customername`). The API takes from `active_cnx`:
- invoices: the invoice rows (`connectingdocumentnumber`, `documentvalue`); each number is replaced by its SAP
  document number from `active_bt3i.documentid` (`match_by` = `BELNR`, the default);
- amount and UTR: the bank row (`documentvalue`, `connectingdocumentnumber`).

The response lists what was taken in `filled_from_connection`, and `invoices[].connection_ref` shows the
DataTwin number next to the SAP number.

### Request: everything explicit

```json
{
  "org_id": "OM0000000001",
  "connection_id": "25677/20261117/30000",
  "company_code": "DAT1",
  "customer": "30000001",
  "bank_gl": "24520000",
  "currency": "INR",
  "posting_date": "2026-11-23",
  "value_date": "2026-11-23",
  "amount": 11000,
  "utr": "TESTUTR0001",
  "match_by": "BELNR",
  "invoices": [
    { "invoice_ref": "1800000000", "amount": 10000 },
    { "invoice_ref": "1800000002", "amount": 1000 }
  ],
  "dry_run": true,
  "update_db": true
}
```

### Fields

| Field | Required | Default | Meaning |
|---|---|---|---|
| `org_id` | yes | | `active_cnx.orgid` |
| `connection_id` | yes | | `active_cnx.documentid` |
| `company_code` | yes | `[org:…]` | SAP company code |
| `customer` | yes | `[customers:…]` by connection `customername` | SAP customer number. All invoices must belong to this customer |
| `bank_gl` | yes | `[org:…]` | Bank G/L account (debit line, posting key 40) |
| `currency` | yes | `[org:…]` | Currency of the receipt and of every invoice |
| `posting_date` | yes | | `YYYY-MM-DD`. The SAP period must be open |
| `doc_date` | no | `posting_date` | Document date |
| `amount` | no | bank row | Receipt amount. Must equal the sum of `invoices[].amount` |
| `utr` | no | bank row | Bank reference. ≤ 16 characters: SAP header reference + duplicate check. 17–18: assignment only, with a warning. More: rejected |
| `invoices[]` | no | invoice rows | `invoice_ref` + `amount`. Each amount must equal the open amount in SAP |
| `match_by` | no | `BELNR` | SAP field that holds `invoice_ref`: `BELNR` (SAP document number), `XBLNR` or `ZUONR`. If it does not find every invoice in SAP but one other field finds all of them, that field is used and the response has a warning (e.g. `XBLNR` sent for a connection that holds SAP document numbers) |
| `item_text` | no | `<connection_id> <utr>` | Text on the bank line |
| `doc_type` | no | `DZ` | SAP document type |
| `value_date` | no | `posting_date` if `value_date_required = true` | Required by bank G/Ls with field status G005 (24520000); must be left out for G001 (24500000). If the bank G/L has no value date or assignment field (SAP: `Field BSEG-VALUT. / BSEG-ZUONR. does not exist`), the posting is sent again without that field and the response has a warning. |
| `period` | no | | Only if needed |
| `dry_run` | no | `false` | `true` = check only |
| `update_db` | no | `true` | Write the clearing document to `active_cnx` and the bank receipt document to `active_bs` |

### Checks (in this order, nothing is posted if one fails)

1. The connection exists for the org, and `clearingdocid` is still empty on all its rows (no double clearing).
2. `update_db: true` → the column `active_cnx.clearingdocid` exists.
3. Invoices taken from the connection have an SAP document number in `active_bt3i.documentid`.
4. Dates, company code, currency, customer, bank G/L, UTR length, no duplicate invoices.
5. **Bank amount = sum of the invoice amounts.** Partial clearing (`partially_cleared`) is rejected.
6. SAP (BSID / BSAD): every invoice is an open item of this customer in this company code, same currency,
   open amount = invoice amount. An invoice that is already cleared is reported with its clearing document.
7. In SAP (`Z_BANK_POST_CLEAR_MULTI`): UTR not posted before, every invoice still open.

### What SAP posts (`dry_run: false`)

One FB05 document (incoming payment):

| Line | Posting key | Account | Amount |
|---|---|---|---|
| 1 | 40 | Bank G/L 24520000 | Dr 11,000 |
| 2 | 15 (generated) | Customer 30000001 | Cr 11,000, clears 1800000000 and 1800000002 |

The posting document is also the clearing document (`AUGBL` of every invoice).

### Response (real dry run)

```json
{
  "status": "completed",
  "batch_id": "CLR20261123191449-5826",
  "dry_run": true,
  "result": "VALID",
  "message": "Validation passed",
  "org_id": "OM0000000001",
  "connection_id": "25677/20261117/30000",
  "document_no": null,
  "clearing_doc": null,
  "invoices": [
    { "invoice_ref": "1800000000", "amount": 10000.0, "open_amount": 10000.0, "sap_status": "OPEN",
      "message": "Open in SAP, amount matches" },
    { "invoice_ref": "1800000002", "amount": 1000.0, "open_amount": 1000.0, "sap_status": "OPEN",
      "message": "Open in SAP, amount matches" }
  ],
  "filled_from_connection": [],
  "connection": { "rows": 3, "invoice_rows": 2, "bank_rows": 1, "clearing_column": "clearingdocid", "column_exists": false },
  "sap_posting": "skipped (dry_run)",
  "db_update": { "skipped": "dry_run" }
}
```

After a real posting, `result` is `SUCCESS`, and `document_no` / `clearing_doc` / `clearing_date` hold the SAP
document. `db_update` then shows `{"table": "active_cnx", "column": "clearingdocid", "value": "<doc>", "rows_updated": 3, "active_bs": {"bank_updated": 1, ...}}`.

| `result` | Meaning | Posted in SAP? | DB written? |
|---|---|---|---|
| `VALID` | Dry run, all checks passed | no | no |
| `INVALID` | A check failed; reason in `message` and `invoices[].message` | no | no |
| `SUCCESS` | Posted, every invoice cleared | yes | yes |
| `POSTED_NOT_CLEARED` | Posted, but not every invoice was found cleared; check FBL5N | yes | yes (prevents a second posting) |
| `ERROR` | SAP refused the posting; SAP message in `message` | no | no |
| `NOT_POSTED` | The SAP function is not reachable | no | no |

HTTP status for both calls: `200` for all of the above; `401` wrong or missing API key;
`422` required field missing; `500` SAP or database not reachable.

### What is written

```sql
UPDATE public.active_cnx SET clearingdocid = '<clearing_doc>'
 WHERE orgid = '<org_id>' AND documentid = '<connection_id>'
   AND (clearingdocid IS NULL OR clearingdocid = '');
```

Every row of the connection (bank and invoices) gets the same number. A value that is already there is never overwritten.

The bank row in `active_bs` (`transactiontype = 'Bank'`, `transactionref` = the connection's UTR) gets the bank receipt
document in `documentid` (the posting document; for a payment posted earlier with `clear = false`, that payment), only
where `documentid` is still empty, the same way as `POST /api/bank/post`. If this update fails, the SAP result and
`clearingdocid` stay; `db_update.active_bs.error` says why.

---

## 3. Auto-match: bank receipts with SAP open invoices

For invoices that are **already open in SAP** (posted in SAP, or by step 1): the API finds the invoices a bank
receipt pays, writes the connection to `active_cnx` and clears it. AR Inbox does not have to build the connection.

### How a receipt is matched

| Input | Where from |
|---|---|
| Bank receipts | `active_bs` of the org: credit > 0, `documentid` empty (not posted in SAP yet). Or `bank_items` in the request (dry run only) |
| Open invoices | SAP BSID, **live** (not the extracted copy, which can be out of date), customer names from KNA1 |
| Company codes of the org | `[org:<org_id>] company_codes` in config.ini, else the `bukrs` the SAP extraction stored for the org in `active_bt3h` / `active_bt3i` |

| Result | When | What happens |
|---|---|---|
| `MATCHED` | The bank narration names the SAP customer (2+ words of the name) **or** an invoice reference (BELNR / XBLNR / ZUONR / VBELN), the invoices add up to **exactly** the bank amount, same currency, posted on or before the bank date, and there is **one** answer only | Can be connected and cleared |
| `REVIEW` | Same, but several invoice sets fit (e.g. many invoices with the same amount), the name is one word only (e.g. `SHANKAR`), or two receipts claim the same invoice | Nothing written. `suggested` + `options`: a person picks one in AR Inbox, or sends it to `/api/clearing/post` |
| `AMOUNT_ONLY` | An open invoice has the amount, but the narration names neither the customer nor the invoice | Never connected: the same amount alone is not proof |
| `CONNECTED` | The receipt already has a connection | With `clear: true` it is cleared like `/api/clearing/post` |
| `NO_MATCH` | Nothing fits | `reason` says why |

Up to `max_invoices` (default 5) invoices of **one** customer can make up one receipt. Partial payments are not matched.
Invoices that are already in an open connection are left out.

### Request

```json
{
  "org_id": "OM0000000002",
  "date_from": "2026-11-01",
  "date_to": "2026-11-30",
  "create_connections": false,
  "clear": false,
  "dry_run": true
}
```

| Field | Default | Meaning |
|---|---|---|
| `org_id` | required | Organisation |
| `date_from`, `date_to` | all | Bank transaction date range |
| `bank_refs` | all | Only these receipts (`transactionref` / UTR / `transactionnumber`). **Required for real clearing** |
| `bank_items` | – | Receipts in the request instead of `active_bs` (`utr`, `date`, `amount`, `narration`): to try the matching, dry run only |
| `max_invoices` | 5 | Most invoices one receipt may pay (1–10) |
| `posting_date` | bank date | SAP posting date of the clearing |
| `create_connections` | false | Write `MATCHED` receipts to `active_cnx` |
| `clear` | false | Clear `MATCHED` (and `CONNECTED`, not yet cleared) receipts |
| `dry_run` | **true** | true = nothing written, nothing posted; the clearing is checked against SAP with the connection as it would be written |

Order for real data: 1) dry run, read `results`; 2) `dry_run: false`, `create_connections: true`, `clear: true`,
`bank_refs: [...]` for the receipts you checked.

### The connection that is written (AR Inbox layout)

One row per invoice (`sno` 1..n) and one bank row (`sno` n+1), all with `documentid` = `connectinggroupref` =
bank `transactionnumber`:

| Column | Invoice row | Bank row |
|---|---|---|
| `connectingdocumentnumber` | SAP document number (BELNR) | UTR (`transactionref`) |
| `customeraccount` / `customername` | SAP customer / KNA1 name | empty |
| `documentvalue` = `sourceamount` | invoice amount | bank amount |
| `documentstatus` | `fully_cleared` | `fully_cleared` |
| `transactiontype` / `themename` / `processcode` | `Connections` / `IT_CNX` / `CNX` | same |
| `transactionid` | `CTXSAP…` (one per connection) | same |
| `linkreftype` | `SAP_AUTO_MATCH` (rows written by this API) | same |

Nothing is written when the connection id already exists. `/api/clearing/post` takes the SAP customer from
`customeraccount` when the connection has exactly one.

### Response (dry run, shortened)

```json
{
  "batch_id": "MCH20261124115920-1A2B",
  "summary": { "bank_receipts": 5, "MATCHED": 2, "REVIEW": 2, "AMOUNT_ONLY": 0, "CONNECTED": 0, "NO_MATCH": 1 },
  "sap": { "open_invoices": 44, "company_codes": ["01AB", "DAT1", "MH01", "TA02", "..."],
           "company_codes_from": "DataTwin tables (bukrs stored by the SAP extraction for this org)" },
  "results": [
    {
      "status": "MATCHED", "confidence": "HIGH", "connection_id": "DEMO/20261124/1192980",
      "bank": { "utr": "DTDEMO1192980", "date": "2026-11-24", "amount": 1192980.0, "currency": "INR (default)",
                "narration": "NEFT Cr-DTDEMO1192980-HDFC0000240-TEST CUSTOMER_02 TEST02--RE-0090000064" },
      "reason": "invoice 4800000014 / 0090000064 referenced in the bank narration; customer name 'TEST Customer_02 TEST02' in the bank narration; invoice total = bank amount 1192980.00 INR",
      "match": { "company_code": "DAT1", "customer": "0030000001", "customer_name": "TEST Customer_02 TEST02",
                 "invoices": [ { "belnr": "4800000014", "gjahr": "2026", "xblnr": "0090000064", "amount": 1192980.0, "currency": "INR" } ] },
      "clearable": true,
      "connection": { "created": false, "preview_rows": 2, "reason": "dry_run" },
      "clearing": { "result": "VALID", "message": "Validation passed", "company_code": "DAT1", "bank_gl": "0024520000" }
    },
    {
      "status": "REVIEW", "confidence": "MEDIUM",
      "reason": "18 invoice sets add up to 118000.00 INR; the suggestion takes the oldest invoices - pick one ...",
      "suggested": { "company_code": "TA02", "customer": "0000000006", "invoices": [ { "belnr": "0000010001", "amount": 118000.0 } ] }
    }
  ]
}
```

`clearable: false` means the company code has no `bank_gl` in `[company:<bukrs>]` yet.

---

## 4. Bank receipts

| Case | Call |
|---|---|
| The receipt is matched to invoices in a connection (`active_cnx`) | `POST /api/clearing/post` (section 2), one call per connection |
| A bank Excel (F-30 layout) or a JSON list, **one receipt clears one invoice** per row | `POST /api/bank/post` |

`/api/bank/post` with a file in S3:

```json
{
  "file_type": "bank",
  "tenant_id": "DM00005",
  "org_id": "OM0000000002",
  "file_path": "AR Inbox Post ERP/OM0000000002/bank_CTXBS0126270000028_1795429634553.xlsx",
  "sheet": "FB70_Upload",
  "dry_run": true,
  "update_db": true
}
```

The same S3 rules apply as for invoices. Excel columns per row (F-30 layout): BLDAT, BLART, BUKRS, BUDAT, MONAT, WAERS,
NEWBS_1 / NEWKO_1 (customer) / WRBTR_1, ZUONR_1 (invoice reference), NEWBS_2 (40) / NEWKO_2 (bank G/L) / WRBTR_2 (amount),
ZUONR_2 (UTR), SGTXT_1 / SGTXT_2. The same with JSON `items`:

```json
{
  "org_id": "OM0000000001",
  "match_by": "BELNR",
  "dry_run": true,
  "items": [
    { "doc_date": "2026-11-23", "posting_date": "2026-11-23", "company_code": "DAT1", "currency": "INR",
      "customer": "30000001", "bank_gl": "24520000", "value_date": "2026-11-23", "amount": 10000.00,
      "invoice_ref": "1800000000", "utr": "UTR0001", "item_text": "Bank receipt" }
  ]
}
```

Result per row: SAP posting = clearing document in `results[].document_no`, written to `active_bt3i.documentid`
(invoice) and `active_bs.documentid` (bank row whose `transactionref` = UTR).

More rules for bank rows:
- Empty company code, currency, bank G/L, house bank and house bank account are taken from `[org:<org_id>]`;
  `value_date_required = true` sends value date = posting date. The response lists them in `from_config`.
- `house_bank` / `house_bank_account` (SAP HBKID / HKTID): needed when the bank G/L's field status requires them,
  e.g. DPDL receipt G/L 10601012 → `SBIDL` / `SBIM`.
- A 17–18 character UTR (e.g. `PHDFCH01086920604`) is accepted: it is not sent as SAP reference (XBLNR, 16 characters),
  so SAP's duplicate check by UTR is skipped (warning in the row), but `active_bs` is still linked by it.

## 5. Before the first real run

| # | Who | What | Status |
|---|---|---|---|
| 1 | SAP | `Z_INVOICE_POST` and `Z_BANK_POST_CLEAR_MULTI` | active in A4H client 400 (`$TMP`, created 2026-12-21; earlier in client 200); other systems need a transport |
| 2 | Finance / SAP | Revenue G/L and tax code for DAT1. The revenue accounts 34400000 and 40010000 require a tax code, but DAT1's tax procedure (ITC3IN) has no output tax code, so SAP rejects both. 40400000 (Sales Offsetting Acct) works without tax (tested in simulation) | **open** |
| 3 | DB team | `ALTER TABLE public.active_cnx ADD COLUMN clearingdocid text;` (also `inactive_cnx` if rows are moved there) | **open** |
| 4 | Finance | SAP customer number, company code, revenue G/L and tax code per invoice / org | **open**: AR Inbox must send them |
| 5 | DevOps | Deploy this API version to the live server | **open** |

## 6. Undo

| What | SAP | DB |
|---|---|---|
| Wrong invoice (step 1) | **FB08** reverse the invoice document (only while it is not cleared) | `UPDATE active_bt3i SET documentid = NULL WHERE orgid = '<org>' AND documentnumber = '<invoice_ref>' AND documentid = '<doc>';` |
| Wrong clearing (step 2) | **FBRA** for the clearing document, "Resetting and reversing" | `UPDATE public.active_cnx SET clearingdocid = NULL WHERE orgid = '<org>' AND documentid = '<connection_id>' AND clearingdocid = '<doc>';` and `UPDATE public.active_bs SET documentid = NULL WHERE orgid = '<org>' AND transactionref = '<utr>' AND documentid = '<doc>';` |
