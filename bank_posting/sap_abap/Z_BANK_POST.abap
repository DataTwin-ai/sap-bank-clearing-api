FUNCTION z_bank_post
  IMPORTING
    VALUE(iv_bukrs) TYPE bukrs
    VALUE(iv_kunnr) TYPE kunnr
    VALUE(iv_bldat) TYPE bldat
    VALUE(iv_budat) TYPE budat
    VALUE(iv_valut) TYPE valut OPTIONAL
    VALUE(iv_blart) TYPE blart DEFAULT 'DZ'
    VALUE(iv_monat) TYPE monat OPTIONAL
    VALUE(iv_waers) TYPE waers
    VALUE(iv_hkont) TYPE hkont
    VALUE(iv_wrbtr) TYPE wrbtr
    VALUE(iv_utr) TYPE xblnr1 OPTIONAL
    VALUE(iv_zuonr) TYPE dzuonr OPTIONAL
    VALUE(iv_sgtxt) TYPE sgtxt OPTIONAL
    VALUE(iv_hbkid) TYPE hbkid OPTIONAL
    VALUE(iv_hktid) TYPE hktid OPTIONAL
    VALUE(iv_skip_fields) TYPE string OPTIONAL
    VALUE(iv_simulate) TYPE char1 OPTIONAL
  EXPORTING
    VALUE(ev_status) TYPE char1
    VALUE(ev_belnr) TYPE belnr_d
    VALUE(ev_gjahr) TYPE gjahr
    VALUE(ev_message) TYPE bapi_msg.
*----------------------------------------------------------------------
* Bank receipt posting WITHOUT clearing (FB01 logic) for DataTwin AR Inbox.
* The payment stays an open credit item of the customer (on account) until
* Z_CUST_CLEAR clears it against the matched invoice(s).
*   line 1: posting key 40, bank G/L IV_HKONT (debit)
*   line 2: posting key 15, customer IV_KUNNR (credit, incoming payment)
*   IV_UTR : header reference (BKPF-XBLNR) + duplicate check
*   IV_ZUONR: assignment on the customer line (e.g. the expected invoice)
*   IV_SIMULATE = X: FB01 runs up to the simulation screen, nothing is saved
* RFC-enabled; called by DataTwin via /sap/bc/soap/rfc.
* EV_STATUS: S = posted, V = simulation passed (nothing posted),
*            D = UTR already posted (EV_BELNR = that document), E = error
*----------------------------------------------------------------------

  DATA: lt_ftpost TYPE STANDARD TABLE OF ftpost,
        lt_fttax  TYPE STANDARD TABLE OF fttax,
        lt_blntab TYPE STANDARD TABLE OF blntab,
        ls_blntab TYPE blntab,
        lv_kunnr  TYPE kunnr,
        lv_hkont  TYPE hkont,
        lv_date   TYPE char10,
        lv_amount TYPE char20,
        lv_msgid  TYPE sy-msgid,
        lv_msgno  TYPE sy-msgno,
        lv_msgty  TYPE sy-msgty,
        lv_msgv1  TYPE sy-msgv1,
        lv_msgv2  TYPE sy-msgv2,
        lv_msgv3  TYPE sy-msgv3,
        lv_msgv4  TYPE sy-msgv4,
        lv_subrc  TYPE sy-subrc.

  CLEAR: ev_status, ev_belnr, ev_gjahr, ev_message.

  CALL FUNCTION 'CONVERSION_EXIT_ALPHA_INPUT'
    EXPORTING input  = iv_kunnr
    IMPORTING output = lv_kunnr.
  CALL FUNCTION 'CONVERSION_EXIT_ALPHA_INPUT'
    EXPORTING input  = iv_hkont
    IMPORTING output = lv_hkont.

*--------------------------------------------------------------------*
* 1. Duplicate check: same UTR already posted (not reversed)
*--------------------------------------------------------------------*
  IF iv_utr IS NOT INITIAL.
    SELECT SINGLE belnr, gjahr FROM bkpf
      INTO (@ev_belnr, @ev_gjahr)
      WHERE bukrs = @iv_bukrs
        AND blart = @iv_blart
        AND xblnr = @iv_utr
        AND stblg = @space.
    IF sy-subrc = 0.
      ev_status  = 'D'.
      ev_message = |UTR { iv_utr } already posted in document { ev_belnr }/{ ev_gjahr }|.
      RETURN.
    ENDIF.
  ENDIF.

*--------------------------------------------------------------------*
* 2. Customer must exist in the company code
*--------------------------------------------------------------------*
  SELECT SINGLE @abap_true FROM knb1 INTO @DATA(lv_found)
    WHERE kunnr = @lv_kunnr AND bukrs = @iv_bukrs.
  IF sy-subrc <> 0.
    ev_status  = 'E'.
    ev_message = |Customer { lv_kunnr } is not created for company code { iv_bukrs } (KNB1)|.
    RETURN.
  ENDIF.

*--------------------------------------------------------------------*
* 3. Build posting data (values in user format, like batch input)
*--------------------------------------------------------------------*
  WRITE iv_bldat TO lv_date.
  APPEND VALUE #( stype = 'K' count = 1 fnam = 'BKPF-BLDAT' fval = lv_date ) TO lt_ftpost.
  WRITE iv_budat TO lv_date.
  APPEND VALUE #( stype = 'K' count = 1 fnam = 'BKPF-BUDAT' fval = lv_date ) TO lt_ftpost.
  APPEND VALUE #( stype = 'K' count = 1 fnam = 'BKPF-BLART' fval = iv_blart ) TO lt_ftpost.
  APPEND VALUE #( stype = 'K' count = 1 fnam = 'BKPF-BUKRS' fval = iv_bukrs ) TO lt_ftpost.
  APPEND VALUE #( stype = 'K' count = 1 fnam = 'BKPF-WAERS' fval = iv_waers ) TO lt_ftpost.
  IF iv_utr IS NOT INITIAL.
    APPEND VALUE #( stype = 'K' count = 1 fnam = 'BKPF-XBLNR' fval = iv_utr ) TO lt_ftpost.
  ENDIF.
  IF iv_monat IS NOT INITIAL.
    APPEND VALUE #( stype = 'K' count = 1 fnam = 'BKPF-MONAT' fval = iv_monat ) TO lt_ftpost.
  ENDIF.

  WRITE iv_wrbtr TO lv_amount CURRENCY iv_waers LEFT-JUSTIFIED.

  " Line 1: bank G/L, posting key 40 (debit)
  " IV_SKIP_FIELDS (e.g. 'VALUT,ZUONR'): optional bank line fields left out because the bank
  " G/L's field status has no such field (SAP: 'Field BSEG-<x>. does not exist in dynpro SAPMF05A 0300')
  APPEND VALUE #( stype = 'P' count = 1 fnam = 'RF05A-NEWBS' fval = '40' ) TO lt_ftpost.
  APPEND VALUE #( stype = 'P' count = 1 fnam = 'BSEG-HKONT' fval = lv_hkont ) TO lt_ftpost.
  APPEND VALUE #( stype = 'P' count = 1 fnam = 'BSEG-WRBTR' fval = lv_amount ) TO lt_ftpost.
  IF iv_zuonr IS NOT INITIAL AND iv_skip_fields NS 'ZUONR'.
    APPEND VALUE #( stype = 'P' count = 1 fnam = 'BSEG-ZUONR' fval = iv_zuonr ) TO lt_ftpost.
  ENDIF.
  IF iv_sgtxt IS NOT INITIAL AND iv_skip_fields NS 'SGTXT'.
    APPEND VALUE #( stype = 'P' count = 1 fnam = 'BSEG-SGTXT' fval = iv_sgtxt ) TO lt_ftpost.
  ENDIF.
  IF iv_valut IS NOT INITIAL AND iv_skip_fields NS 'VALUT'.
    WRITE iv_valut TO lv_date.
    APPEND VALUE #( stype = 'P' count = 1 fnam = 'BSEG-VALUT' fval = lv_date ) TO lt_ftpost.
  ENDIF.
  IF iv_hbkid IS NOT INITIAL AND iv_skip_fields NS 'HBKID'.
    APPEND VALUE #( stype = 'P' count = 1 fnam = 'BSEG-HBKID' fval = iv_hbkid ) TO lt_ftpost.
  ENDIF.
  IF iv_hktid IS NOT INITIAL AND iv_skip_fields NS 'HKTID'.
    APPEND VALUE #( stype = 'P' count = 1 fnam = 'BSEG-HKTID' fval = iv_hktid ) TO lt_ftpost.
  ENDIF.

  " Line 2: customer, posting key 15 (incoming payment, credit) -> open item on account
  APPEND VALUE #( stype = 'P' count = 2 fnam = 'RF05A-NEWBS' fval = '15' ) TO lt_ftpost.
  APPEND VALUE #( stype = 'P' count = 2 fnam = 'BSEG-KUNNR' fval = lv_kunnr ) TO lt_ftpost.
  APPEND VALUE #( stype = 'P' count = 2 fnam = 'BSEG-WRBTR' fval = lv_amount ) TO lt_ftpost.
  IF iv_zuonr IS NOT INITIAL.
    APPEND VALUE #( stype = 'P' count = 2 fnam = 'BSEG-ZUONR' fval = iv_zuonr ) TO lt_ftpost.
  ENDIF.
  IF iv_sgtxt IS NOT INITIAL.
    APPEND VALUE #( stype = 'P' count = 2 fnam = 'BSEG-SGTXT' fval = iv_sgtxt ) TO lt_ftpost.
  ENDIF.

*--------------------------------------------------------------------*
* 4. Post (FB01 logic, call transaction, no screens, synchronous)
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

  CALL FUNCTION 'POSTING_INTERFACE_DOCUMENT'
    EXPORTING
      i_tcode                  = 'FB01'
      i_sgfunct                = 'C'
      i_xsimu                  = iv_simulate
    IMPORTING
      e_msgid                  = lv_msgid
      e_msgno                  = lv_msgno
      e_msgty                  = lv_msgty
      e_msgv1                  = lv_msgv1
      e_msgv2                  = lv_msgv2
      e_msgv3                  = lv_msgv3
      e_msgv4                  = lv_msgv4
      e_subrc                  = lv_subrc
    TABLES
      t_blntab                 = lt_blntab
      t_ftpost                 = lt_ftpost
      t_fttax                  = lt_fttax
    EXCEPTIONS
      account_missing          = 1
      company_code_missing     = 2
      posting_key_invalid      = 3
      posting_key_missing      = 4
      record_type_invalid      = 5
      transaction_code_invalid = 6
      amount_format_error      = 7
      too_many_line_items      = 8
      company_code_invalid     = 9
      screen_not_found         = 10
      no_authorization         = 11
      OTHERS                   = 12.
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

  IF iv_simulate = 'X' AND ls_blntab-belnr IS INITIAL.
    " A clean simulation stops on the FB01 overview screen (00 344 for SAPMF05A 0700).
    IF lv_exc = 0 AND lv_msgid = '00' AND lv_msgno = '344'
       AND lv_msgv1 = 'SAPMF05A' AND lv_msgv2 = '0700'.
      ev_status  = 'V'.
      ev_message = 'Simulation passed: SAP accepted all entries, nothing posted'.
    ELSE.
      ev_status = 'E'.
      IF ev_message IS INITIAL.
        ev_message = |Simulation failed (exception { lv_exc }, rc { lv_subrc })|.
      ELSE.
        ev_message = |Simulation stopped: { ev_message }|.
      ENDIF.
    ENDIF.
    RETURN.
  ENDIF.

  IF lv_exc <> 0 OR lv_subrc <> 0 OR ls_blntab-belnr IS INITIAL.
    ev_status = 'E'.
    IF ev_message IS INITIAL.
      ev_message = |Posting failed (exception { lv_exc }, rc { lv_subrc })|.
    ENDIF.
    RETURN.
  ENDIF.

  ev_status  = 'S'.
  ev_belnr   = ls_blntab-belnr.
  ev_gjahr   = ls_blntab-gjahr.
  ev_message = |Bank document { ev_belnr }/{ ev_gjahr } posted on account (not cleared)|.

ENDFUNCTION.
