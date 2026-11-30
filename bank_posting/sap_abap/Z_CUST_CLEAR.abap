FUNCTION z_cust_clear
  IMPORTING
    VALUE(iv_bukrs) TYPE bukrs
    VALUE(iv_kunnr) TYPE kunnr
    VALUE(iv_budat) TYPE budat
    VALUE(iv_bldat) TYPE bldat OPTIONAL
    VALUE(iv_blart) TYPE blart DEFAULT 'AB'
    VALUE(iv_monat) TYPE monat OPTIONAL
    VALUE(iv_waers) TYPE waers
    VALUE(iv_docs) TYPE string
    VALUE(iv_xblnr) TYPE xblnr1 OPTIONAL
    VALUE(iv_bktxt) TYPE bktxt OPTIONAL
  EXPORTING
    VALUE(ev_status) TYPE char1
    VALUE(ev_augbl) TYPE augbl
    VALUE(ev_gjahr) TYPE gjahr
    VALUE(ev_augdt) TYPE augdt
    VALUE(ev_cleared) TYPE int4
    VALUE(ev_message) TYPE bapi_msg.
*----------------------------------------------------------------------
* Clears open items of one customer that are already posted (F-32 / FB05
* "transfer posting with clearing"): e.g. a bank payment posted on account
* by Z_BANK_POST against the invoice(s) it pays. No new line items are
* posted; SAP creates a clearing document only.
*   IV_DOCS: document numbers (BELNR) of the open items, comma separated
*            (payment + invoices). Their balance must be zero (full match).
* RFC-enabled; called by DataTwin via /sap/bc/soap/rfc.
* EV_STATUS: S = cleared (EV_CLEARED = items cleared), W = clearing document
*            posted but not every item found cleared, E = error (nothing posted)
*----------------------------------------------------------------------

  TYPES: BEGIN OF ty_item,
           belnr TYPE belnr_d,
           gjahr TYPE gjahr,
           buzei TYPE buzei,
           shkzg TYPE shkzg,
           wrbtr TYPE wrbtr,
           waers TYPE waers,
         END OF ty_item.

  DATA: lt_ftpost  TYPE STANDARD TABLE OF ftpost,
        lt_ftclear TYPE STANDARD TABLE OF ftclear,
        lt_fttax   TYPE STANDARD TABLE OF fttax,
        lt_blntab  TYPE STANDARD TABLE OF blntab,
        ls_blntab  TYPE blntab,
        lt_raw     TYPE STANDARD TABLE OF string,
        lv_raw     TYPE string,
        lt_docs    TYPE STANDARD TABLE OF belnr_d,
        lv_belnr   TYPE belnr_d,
        lt_items   TYPE STANDARD TABLE OF ty_item,
        lv_kunnr   TYPE kunnr,
        lv_balance TYPE wrbtr,
        lv_bal_txt TYPE char20,
        lv_bldat   TYPE bldat,
        lv_date    TYPE char10,
        lv_missing TYPE string,
        lv_msgid   TYPE sy-msgid,
        lv_msgno   TYPE sy-msgno,
        lv_msgty   TYPE sy-msgty,
        lv_msgv1   TYPE sy-msgv1,
        lv_msgv2   TYPE sy-msgv2,
        lv_msgv3   TYPE sy-msgv3,
        lv_msgv4   TYPE sy-msgv4,
        lv_subrc   TYPE sy-subrc.

  CLEAR: ev_status, ev_augbl, ev_gjahr, ev_augdt, ev_cleared, ev_message.

  CALL FUNCTION 'CONVERSION_EXIT_ALPHA_INPUT'
    EXPORTING input  = iv_kunnr
    IMPORTING output = lv_kunnr.

*--------------------------------------------------------------------*
* 0. Document numbers (padded to 10 digits)
*--------------------------------------------------------------------*
  SPLIT iv_docs AT ',' INTO TABLE lt_raw.
  LOOP AT lt_raw INTO lv_raw.
    CONDENSE lv_raw.
    IF lv_raw IS INITIAL.
      CONTINUE.
    ENDIF.
    CALL FUNCTION 'CONVERSION_EXIT_ALPHA_INPUT'
      EXPORTING input  = lv_raw
      IMPORTING output = lv_belnr.
    APPEND lv_belnr TO lt_docs.
  ENDLOOP.
  SORT lt_docs BY table_line.
  DELETE ADJACENT DUPLICATES FROM lt_docs COMPARING table_line.
  IF lines( lt_docs ) < 2.
    ev_status  = 'E'.
    ev_message = 'Give at least two documents to clear (payment and invoice) in IV_DOCS'.
    RETURN.
  ENDIF.

*--------------------------------------------------------------------*
* 1. Every document must be open for this customer; balance must be 0
*--------------------------------------------------------------------*
  LOOP AT lt_docs INTO lv_belnr.
    SELECT belnr, gjahr, buzei, shkzg, wrbtr, waers FROM bsid_view
      WHERE bukrs = @iv_bukrs AND kunnr = @lv_kunnr AND belnr = @lv_belnr
      APPENDING CORRESPONDING FIELDS OF TABLE @lt_items.
    IF sy-subrc <> 0.
      lv_missing = |{ lv_missing } { lv_belnr }|.
    ENDIF.
  ENDLOOP.
  IF lv_missing IS NOT INITIAL.
    ev_status  = 'E'.
    ev_message = |Not open for customer { lv_kunnr } in { iv_bukrs }:{ lv_missing }|.
    RETURN.
  ENDIF.

  LOOP AT lt_items INTO DATA(ls_item).
    IF ls_item-waers <> iv_waers.
      ev_status  = 'E'.
      ev_message = |Document { ls_item-belnr } is in { ls_item-waers }, not { iv_waers }|.
      RETURN.
    ENDIF.
    IF ls_item-shkzg = 'S'.
      lv_balance = lv_balance + ls_item-wrbtr.
    ELSE.
      lv_balance = lv_balance - ls_item-wrbtr.
    ENDIF.
  ENDLOOP.
  IF lv_balance <> 0.
    WRITE lv_balance TO lv_bal_txt CURRENCY iv_waers LEFT-JUSTIFIED.
    ev_status  = 'E'.
    ev_message = |Not a full match: open items do not balance (difference { lv_bal_txt } { iv_waers })|.
    RETURN.
  ENDIF.

*--------------------------------------------------------------------*
* 2. Header + open item selection
*--------------------------------------------------------------------*
  lv_bldat = COND #( WHEN iv_bldat IS NOT INITIAL THEN iv_bldat ELSE iv_budat ).
  WRITE lv_bldat TO lv_date.
  APPEND VALUE #( stype = 'K' count = 1 fnam = 'BKPF-BLDAT' fval = lv_date ) TO lt_ftpost.
  WRITE iv_budat TO lv_date.
  APPEND VALUE #( stype = 'K' count = 1 fnam = 'BKPF-BUDAT' fval = lv_date ) TO lt_ftpost.
  APPEND VALUE #( stype = 'K' count = 1 fnam = 'BKPF-BLART' fval = iv_blart ) TO lt_ftpost.
  APPEND VALUE #( stype = 'K' count = 1 fnam = 'BKPF-BUKRS' fval = iv_bukrs ) TO lt_ftpost.
  APPEND VALUE #( stype = 'K' count = 1 fnam = 'BKPF-WAERS' fval = iv_waers ) TO lt_ftpost.
  IF iv_xblnr IS NOT INITIAL.
    APPEND VALUE #( stype = 'K' count = 1 fnam = 'BKPF-XBLNR' fval = iv_xblnr ) TO lt_ftpost.
  ENDIF.
  IF iv_bktxt IS NOT INITIAL.
    APPEND VALUE #( stype = 'K' count = 1 fnam = 'BKPF-BKTXT' fval = iv_bktxt ) TO lt_ftpost.
  ENDIF.
  IF iv_monat IS NOT INITIAL.
    APPEND VALUE #( stype = 'K' count = 1 fnam = 'BKPF-MONAT' fval = iv_monat ) TO lt_ftpost.
  ENDIF.

  LOOP AT lt_docs INTO lv_belnr.
    APPEND VALUE #( agkoa = 'D' agkon = lv_kunnr agbuk = iv_bukrs xnops = 'X'
                    selfd = 'BELNR' selvon = lv_belnr ) TO lt_ftclear.
  ENDLOOP.

*--------------------------------------------------------------------*
* 3. Clear (FB05 transfer posting with clearing, call transaction)
*--------------------------------------------------------------------*
  CALL FUNCTION 'POSTING_INTERFACE_START'
    EXPORTING
      i_function         = 'C'
      i_mode             = 'N'
      i_update           = 'S'
      i_user             = sy-uname
    EXCEPTIONS
      client_incorrect   = 1
      function_invalid   = 2
      group_name_missing = 3
      mode_invalid       = 4
      update_invalid     = 5
      OTHERS             = 6.
  IF sy-subrc <> 0.
    ev_status  = 'E'.
    ev_message = |POSTING_INTERFACE_START failed (rc { sy-subrc })|.
    RETURN.
  ENDIF.

  CALL FUNCTION 'POSTING_INTERFACE_CLEARING'
    EXPORTING
      i_auglv                    = 'UMBUCHNG'
      i_tcode                    = 'FB05'
      i_sgfunct                  = 'C'
    IMPORTING
      e_msgid                    = lv_msgid
      e_msgno                    = lv_msgno
      e_msgty                    = lv_msgty
      e_msgv1                    = lv_msgv1
      e_msgv2                    = lv_msgv2
      e_msgv3                    = lv_msgv3
      e_msgv4                    = lv_msgv4
      e_subrc                    = lv_subrc
    TABLES
      t_blntab                   = lt_blntab
      t_ftclear                  = lt_ftclear
      t_ftpost                   = lt_ftpost
      t_fttax                    = lt_fttax
    EXCEPTIONS
      clearing_procedure_invalid = 1
      clearing_procedure_missing = 2
      table_t041a_empty          = 3
      transaction_code_invalid   = 4
      amount_format_error        = 5
      too_many_line_items        = 6
      company_code_invalid       = 7
      screen_not_found           = 8
      no_authorization           = 9
      OTHERS                     = 10.
  DATA(lv_exc) = sy-subrc.

  CALL FUNCTION 'POSTING_INTERFACE_END'
    EXCEPTIONS
      session_not_processable = 1
      OTHERS                  = 2.

  IF lv_msgid IS NOT INITIAL.
    MESSAGE ID lv_msgid TYPE 'S' NUMBER lv_msgno
      WITH lv_msgv1 lv_msgv2 lv_msgv3 lv_msgv4 INTO ev_message.
  ENDIF.

  READ TABLE lt_blntab INTO ls_blntab INDEX 1.
  IF lv_exc <> 0 OR lv_subrc <> 0 OR ls_blntab-belnr IS INITIAL.
    ev_status = 'E'.
    IF ev_message IS INITIAL.
      ev_message = |Clearing failed (exception { lv_exc }, rc { lv_subrc })|.
    ENDIF.
    RETURN.
  ENDIF.

  ev_augbl = ls_blntab-belnr.
  ev_gjahr = ls_blntab-gjahr.

*--------------------------------------------------------------------*
* 4. Confirm the items are now cleared by this document
*--------------------------------------------------------------------*
  DATA lv_count TYPE i.
  LOOP AT lt_docs INTO lv_belnr.
    SELECT COUNT(*) FROM bsad_view INTO @lv_count
      WHERE bukrs = @iv_bukrs AND kunnr = @lv_kunnr
        AND belnr = @lv_belnr AND augbl = @ev_augbl.
    ev_cleared = ev_cleared + lv_count.
  ENDLOOP.
  SELECT SINGLE augdt FROM bsad_view INTO @ev_augdt
    WHERE bukrs = @iv_bukrs AND kunnr = @lv_kunnr AND augbl = @ev_augbl.

  IF ev_cleared >= lines( lt_items ).
    ev_status  = 'S'.
    ev_message = |Clearing document { ev_augbl } cleared { ev_cleared } item(s)|.
  ELSE.
    ev_status  = 'W'.
    ev_message = |Clearing document { ev_augbl } posted, but only { ev_cleared } of { lines( lt_items ) } item(s) found cleared - check FBL5N|.
  ENDIF.

ENDFUNCTION.
