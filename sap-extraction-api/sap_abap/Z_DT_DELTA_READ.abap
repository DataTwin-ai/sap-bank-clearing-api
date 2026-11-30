FUNCTION z_dt_delta_read
  IMPORTING
    VALUE(iv_table) TYPE tabname
    VALUE(iv_from_date) TYPE sydatum
    VALUE(iv_from_time) TYPE syuzeit
    VALUE(iv_only_time) TYPE flag DEFAULT space
  EXPORTING
    VALUE(ev_snapshot_date) TYPE sydatum
    VALUE(ev_snapshot_time) TYPE syuzeit
    VALUE(ev_count) TYPE int4
    VALUE(ev_rows_json) TYPE string
    VALUE(ev_message) TYPE string.

  " DataTwin watermark pull (read-only, remote-enabled; function group ZDT_DELTA, package $TMP).
  " Returns the rows of a delta table that were created or changed since IV_FROM_DATE / IV_FROM_TIME
  " (SAP server time) plus SAP's own clock at the start (EV_SNAPSHOT_*), which becomes the next watermark.
  " Rows are serialized exactly like ZGENERIC_DATA_SRV (ZCL_GEN_DATA_QRY): /ui2/cl_json with
  " pretty_mode-none, one JSON object per row; EV_ROWS_JSON is a JSON array of them.
  " IV_ONLY_TIME = 'X' returns just the SAP clock (used before a full table read).
  "
  " Rules per table:
  "   BSID, BSAD  document header BKPF entered (CPUDT + CPUTM) or changed (AEDAT / UPDDT) since the
  "               watermark; BSAD also returns items cleared by a clearing document entered since then.
  "   VBRK        created (ERDAT + ERZET) or changed (AEDAT) since the watermark.
  "   VBRP        all items of such VBRK documents, plus items created (ERDAT + ERZET) since then.
  " AEDAT / UPDDT carry a date only, so rows changed on the watermark day come back on every pull that
  " day; DataTwin skips them because their values did not change.

  TYPES: BEGIN OF ty_doc,
           bukrs TYPE bukrs,
           belnr TYPE belnr_d,
           gjahr TYPE gjahr,
         END OF ty_doc,
         BEGIN OF ty_vb,
           vbeln TYPE vbeln_vf,
         END OF ty_vb.
  DATA: lt_docs TYPE STANDARD TABLE OF ty_doc WITH EMPTY KEY,
        lt_vb   TYPE STANDARD TABLE OF ty_vb WITH EMPTY KEY,
        lr_tab  TYPE REF TO data,
        lv_tab  TYPE tabname,
        lv_json TYPE string,
        lv_n    TYPE i.
  FIELD-SYMBOLS: <lt_data> TYPE STANDARD TABLE,
                 <ls_row>  TYPE any.

  ev_snapshot_date = sy-datum.
  ev_snapshot_time = sy-uzeit.
  IF iv_only_time = abap_true.
    RETURN.
  ENDIF.

  lv_tab = to_upper( iv_table ).
  TRY.
      DATA(lo_struct) = CAST cl_abap_structdescr( cl_abap_typedescr=>describe_by_name( lv_tab ) ).
      DATA(lo_tabd) = cl_abap_tabledescr=>create( p_line_type = lo_struct ).
      CREATE DATA lr_tab TYPE HANDLE lo_tabd.
      ASSIGN lr_tab->* TO <lt_data>.
    CATCH cx_root.
      ev_message = |Unknown table { lv_tab }|.
      RETURN.
  ENDTRY.

  TRY.
      CASE lv_tab.
        WHEN 'BSID' OR 'BSAD'.
          SELECT bukrs, belnr, gjahr FROM bkpf
            WHERE cpudt > @iv_from_date
               OR ( cpudt = @iv_from_date AND cputm >= @iv_from_time )
               OR aedat >= @iv_from_date
               OR upddt >= @iv_from_date
            INTO TABLE @lt_docs.
          IF lt_docs IS NOT INITIAL.
            SELECT * FROM (lv_tab)
              FOR ALL ENTRIES IN @lt_docs
              WHERE bukrs = @lt_docs-bukrs
                AND belnr = @lt_docs-belnr
                AND gjahr = @lt_docs-gjahr
              INTO TABLE @<lt_data>.
            IF lv_tab = 'BSAD'.
              SELECT * FROM (lv_tab)
                FOR ALL ENTRIES IN @lt_docs
                WHERE bukrs = @lt_docs-bukrs
                  AND augbl = @lt_docs-belnr
                  AND auggj = @lt_docs-gjahr
                APPENDING TABLE @<lt_data>.
            ENDIF.
          ENDIF.

        WHEN 'VBRK'.
          SELECT * FROM (lv_tab)
            WHERE erdat > @iv_from_date
               OR ( erdat = @iv_from_date AND erzet >= @iv_from_time )
               OR aedat >= @iv_from_date
            INTO TABLE @<lt_data>.

        WHEN 'VBRP'.
          SELECT vbeln FROM vbrk
            WHERE erdat > @iv_from_date
               OR ( erdat = @iv_from_date AND erzet >= @iv_from_time )
               OR aedat >= @iv_from_date
            INTO TABLE @lt_vb.
          SELECT vbeln FROM vbrp
            WHERE erdat > @iv_from_date
               OR ( erdat = @iv_from_date AND erzet >= @iv_from_time )
            APPENDING TABLE @lt_vb.
          IF lt_vb IS NOT INITIAL.
            SELECT * FROM (lv_tab)
              FOR ALL ENTRIES IN @lt_vb
              WHERE vbeln = @lt_vb-vbeln
              INTO TABLE @<lt_data>.
          ENDIF.

        WHEN OTHERS.
          ev_message = |No watermark rule for table { lv_tab }|.
          RETURN.
      ENDCASE.
    CATCH cx_sy_dynamic_osql_error cx_sy_open_sql_db INTO DATA(lx_sql).
      ev_message = lx_sql->get_text( ).
      RETURN.
  ENDTRY.

  SORT <lt_data>.
  DELETE ADJACENT DUPLICATES FROM <lt_data> COMPARING ALL FIELDS.
  ev_count = lines( <lt_data> ).

  ev_rows_json = `[`.
  lv_n = 0.
  LOOP AT <lt_data> ASSIGNING <ls_row>.
    lv_json = /ui2/cl_json=>serialize( data = <ls_row> pretty_name = /ui2/cl_json=>pretty_mode-none ).
    lv_n = lv_n + 1.
    IF lv_n > 1.
      ev_rows_json = ev_rows_json && `,`.
    ENDIF.
    ev_rows_json = ev_rows_json && lv_json.
  ENDLOOP.
  ev_rows_json = ev_rows_json && `]`.

ENDFUNCTION.
