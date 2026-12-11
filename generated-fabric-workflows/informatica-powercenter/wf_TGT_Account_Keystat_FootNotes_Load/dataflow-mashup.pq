section Section1;

shared SourceBindings = error "Configure source bindings before refresh";

shared SqlTransformBindings = error "Configure SQL transform functions before refresh";

shared t_footnotes_keystat = let
    stg_footnotes_keystat = Record.Field(SourceBindings, "STG_FOOTNOTES_KEYSTAT"),
    sql_get_sequence = Record.Field(SqlTransformBindings, "SQL_GET_SEQUENCE")(stg_footnotes_keystat),
    exp_renamed = Table.RenameColumns(sql_get_sequence, {{"ORG_output", "ORG"}, {"ORG_ID_output", "ORG_ID"}, {"FOOTNOTE_output", "FOOTNOTE"}, {"FOOTNOTE_NO_output", "FOOTNOTE_NO"}, {"TYPE_output", "TYPE"}, {"FUND_ID_output", "FUND_ID"}}, MissingField.Ignore),
    exp_1 = Table.AddColumn(exp_renamed, "TS_CREATED", each DateTime.LocalNow()),
    exp_2 = Table.AddColumn(exp_1, "CREATED_BY", each "PEO"),
    exp_3 = Table.AddColumn(exp_2, "TS_LAST_MODIFIED", each DateTime.LocalNow()),
    exp_4 = Table.AddColumn(exp_3, "MODIFIED_BY", each "PEO"),
    exp_5 = Table.AddColumn(exp_4, "IS_ACTIVE", each "Y"),
    exp_6 = Table.AddColumn(exp_5, "SOURCE_SYSTEM", each "PEO"),
    exp = Table.AddColumn(exp_6, "SEQ_ID", each Record.Field(_, "seq_val")),
    sql_utc_timestamp = Record.Field(SqlTransformBindings, "SQL_UTC_TIMESTAMP")(exp),
    t_footnotes_keystat_renamed = Table.RenameColumns(sql_utc_timestamp, {{"CREATED_BY_output", "CREATED_BY"}, {"SOURCE_SYSTEM_output", "SOURCE_SYSTEM"}, {"IS_ACTIVE_output", "IS_ACTIVE"}, {"ORG_output", "ORG"}, {"ORG_ID_output", "ORG_ID"}, {"FOOTNOTE_output", "FOOTNOTE"}, {"FOOTNOTE_NO_output", "FOOTNOTE_NO"}, {"TYPE_output", "TYPE"}, {"FUND_ID_output", "FUND_ID"}, {"SEQ_ID_output", "ID"}}, MissingField.Ignore)
in
    t_footnotes_keystat_renamed;
