section Section1;

shared SourceBindings = error "Configure source bindings before refresh";

shared exp_date_validation = let
    aum_src_file = Record.Field(SourceBindings, "AUM_Src_File"),
    exp_passthrough_1 = Table.AddColumn(aum_src_file, "v_File_Name", each List.Last(Text.Split(Text.From(Record.Field(_, "CurrentlyProcessedFileName")), "/"))),
    exp_passthrough_2 = Table.AddColumn(exp_passthrough_1, "File_Name", each Record.Field(_, "v_File_Name")),
    exp_passthrough_3 = Table.AddColumn(exp_passthrough_2, "v_File_Date", each Text.BeforeDelimiter(List.Last(Text.Split(Text.From(Record.Field(_, "CurrentlyProcessedFileName")), "_")), ".")),
    exp_passthrough_4 = Table.AddColumn(exp_passthrough_3, "File_Date", each Record.Field(_, "v_File_Date")),
    exp_passthrough_5 = Table.AddColumn(exp_passthrough_4, "v_SRC_TYPE", each let Segments = Text.Split(Text.From(Record.Field(_, "CurrentlyProcessedFileName")), "/") in Segments{List.Count(Segments) - 3}),
    exp_passthrough_6 = Table.AddColumn(exp_passthrough_5, "SRC_TYPE", each if Record.Field(_, "v_SRC_TYPE") = "OCONNOR" then "OC" else Record.Field(_, "v_SRC_TYPE")),
    exp_passthrough_7 = Table.AddColumn(exp_passthrough_6, "SUBMISSION_TYPE", each "AUM"),
    exp_passthrough = Table.RemoveColumns(exp_passthrough_7, {"v_File_Name", "v_File_Date", "v_SRC_TYPE"}, MissingField.Ignore),
    exp_date_validation_1 = Table.AddColumn(exp_passthrough, "Date_FLAG", each if (try Date.FromText(Text.From(Record.Field(_, "File_Date")), [Format="yyyyMMdd", Culture="en-US"]) otherwise null) <> null then "1" else "0"),
    exp_date_validation_2 = Table.AddColumn(exp_date_validation_1, "v_AUM_DATE", each if Record.Field(_, "Date_FLAG") = "1" then try Date.StartOfMonth(Date.FromText(Text.From(Record.Field(_, "File_Date")), [Format="yyyyMMdd", Culture="en-US"])) otherwise null else null),
    exp_date_validation_3 = Table.AddColumn(exp_date_validation_2, "AUM_DATE", each try Date.ToText(Date.From(Record.Field(_, "v_AUM_DATE")), "yyyyMMdd") otherwise null),
    exp_date_validation_4 = Table.AddColumn(exp_date_validation_3, "v_REJECT_REASON", each if Record.Field(_, "v_AUM_DATE") = null then "Invalid Date format" else null),
    exp_date_validation_5 = Table.AddColumn(exp_date_validation_4, "REJECT_REASON", each Record.Field(_, "v_REJECT_REASON")),
    exp_date_validation = Table.RemoveColumns(exp_date_validation_5, {"Date_FLAG", "v_AUM_DATE", "v_REJECT_REASON"}, MissingField.Ignore)
in
    exp_date_validation;

shared rtrtrans_default1 = let
    rtrtrans_default1_alias1 = Table.AddColumn(exp_date_validation, "FundGroup2", each Record.Field(_, "FundGroup")),
    rtrtrans_default1_alias2 = Table.AddColumn(rtrtrans_default1_alias1, "AUM2", each Record.Field(_, "AUM")),
    rtrtrans_default1_alias3 = Table.AddColumn(rtrtrans_default1_alias2, "File_Name2", each Record.Field(_, "File_Name")),
    rtrtrans_default1_alias4 = Table.AddColumn(rtrtrans_default1_alias3, "AUM_DATE2", each Record.Field(_, "AUM_DATE")),
    rtrtrans_default1_alias5 = Table.AddColumn(rtrtrans_default1_alias4, "REJECT_REASON2", each Record.Field(_, "REJECT_REASON")),
    rtrtrans_default1_alias6 = Table.AddColumn(rtrtrans_default1_alias5, "SRC_TYPE2", each Record.Field(_, "SRC_TYPE")),
    rtrtrans_default1_alias7 = Table.AddColumn(rtrtrans_default1_alias6, "SUBMISSION_TYPE2", each Record.Field(_, "SUBMISSION_TYPE")),
    rtrtrans_default1 = Table.SelectRows(rtrtrans_default1_alias7, each not ((Record.Field(_, "REJECT_REASON") = null) or ((Record.Field(_, "REJECT_REASON") <> null) and (Record.Field(_, "SRC_TYPE") = "HFS")) or ((Record.Field(_, "REJECT_REASON") <> null) and (Record.Field(_, "SRC_TYPE") = "OC"))))
in
    rtrtrans_default1;

shared stg_trpa_file_content = let
    rtrtrans_stg_data_alias1 = Table.AddColumn(exp_date_validation, "FundGroup1", each Record.Field(_, "FundGroup")),
    rtrtrans_stg_data_alias2 = Table.AddColumn(rtrtrans_stg_data_alias1, "AUM1", each Record.Field(_, "AUM")),
    rtrtrans_stg_data_alias3 = Table.AddColumn(rtrtrans_stg_data_alias2, "File_Name1", each Record.Field(_, "File_Name")),
    rtrtrans_stg_data_alias4 = Table.AddColumn(rtrtrans_stg_data_alias3, "AUM_DATE1", each Record.Field(_, "AUM_DATE")),
    rtrtrans_stg_data_alias5 = Table.AddColumn(rtrtrans_stg_data_alias4, "REJECT_REASON1", each Record.Field(_, "REJECT_REASON")),
    rtrtrans_stg_data_alias6 = Table.AddColumn(rtrtrans_stg_data_alias5, "SRC_TYPE1", each Record.Field(_, "SRC_TYPE")),
    rtrtrans_stg_data_alias7 = Table.AddColumn(rtrtrans_stg_data_alias6, "SUBMISSION_TYPE1", each Record.Field(_, "SUBMISSION_TYPE")),
    rtrtrans_stg_data = Table.SelectRows(rtrtrans_stg_data_alias7, each Record.Field(_, "REJECT_REASON") = null),
    stg_trpa_file_content_renamed = Table.RenameColumns(rtrtrans_stg_data, {{"FundGroup1", "FUNDGROUP"}, {"SRC_TYPE1", "ORGANIZATION"}, {"AUM_DATE1", "AUMDATE"}}, MissingField.Ignore)
in
    stg_trpa_file_content_renamed;

shared unprocessed_hfs_aum_file_list = let
    rtrtrans_hfs_rejected_data_alias1 = Table.AddColumn(exp_date_validation, "FundGroup3", each Record.Field(_, "FundGroup")),
    rtrtrans_hfs_rejected_data_alias2 = Table.AddColumn(rtrtrans_hfs_rejected_data_alias1, "AUM3", each Record.Field(_, "AUM")),
    rtrtrans_hfs_rejected_data_alias3 = Table.AddColumn(rtrtrans_hfs_rejected_data_alias2, "File_Name3", each Record.Field(_, "File_Name")),
    rtrtrans_hfs_rejected_data_alias4 = Table.AddColumn(rtrtrans_hfs_rejected_data_alias3, "AUM_DATE3", each Record.Field(_, "AUM_DATE")),
    rtrtrans_hfs_rejected_data_alias5 = Table.AddColumn(rtrtrans_hfs_rejected_data_alias4, "REJECT_REASON3", each Record.Field(_, "REJECT_REASON")),
    rtrtrans_hfs_rejected_data_alias6 = Table.AddColumn(rtrtrans_hfs_rejected_data_alias5, "SRC_TYPE3", each Record.Field(_, "SRC_TYPE")),
    rtrtrans_hfs_rejected_data_alias7 = Table.AddColumn(rtrtrans_hfs_rejected_data_alias6, "SUBMISSION_TYPE3", each Record.Field(_, "SUBMISSION_TYPE")),
    rtrtrans_hfs_rejected_data = Table.SelectRows(rtrtrans_hfs_rejected_data_alias7, each (Record.Field(_, "REJECT_REASON") <> null) and (Record.Field(_, "SRC_TYPE") = "HFS")),
    hfs_reject_file_list = Table.Distinct(Table.SelectColumns(rtrtrans_hfs_rejected_data, {"File_Name3", "REJECT_REASON3"})),
    unprocessed_hfs_aum_file_list_renamed = Table.RenameColumns(hfs_reject_file_list, {{"REJECT_REASON3", "REJECT_REASON"}, {"File_Name3", "FILE_NAME"}}, MissingField.Ignore)
in
    unprocessed_hfs_aum_file_list_renamed;

shared unprocessed_oconnor_aum_file_list = let
    rtrtrans_oconnor_rejected_data_alias1 = Table.AddColumn(exp_date_validation, "FundGroup4", each Record.Field(_, "FundGroup")),
    rtrtrans_oconnor_rejected_data_alias2 = Table.AddColumn(rtrtrans_oconnor_rejected_data_alias1, "AUM4", each Record.Field(_, "AUM")),
    rtrtrans_oconnor_rejected_data_alias3 = Table.AddColumn(rtrtrans_oconnor_rejected_data_alias2, "File_Name4", each Record.Field(_, "File_Name")),
    rtrtrans_oconnor_rejected_data_alias4 = Table.AddColumn(rtrtrans_oconnor_rejected_data_alias3, "AUM_DATE4", each Record.Field(_, "AUM_DATE")),
    rtrtrans_oconnor_rejected_data_alias5 = Table.AddColumn(rtrtrans_oconnor_rejected_data_alias4, "REJECT_REASON4", each Record.Field(_, "REJECT_REASON")),
    rtrtrans_oconnor_rejected_data_alias6 = Table.AddColumn(rtrtrans_oconnor_rejected_data_alias5, "SRC_TYPE4", each Record.Field(_, "SRC_TYPE")),
    rtrtrans_oconnor_rejected_data_alias7 = Table.AddColumn(rtrtrans_oconnor_rejected_data_alias6, "SUBMISSION_TYPE4", each Record.Field(_, "SUBMISSION_TYPE")),
    rtrtrans_oconnor_rejected_data = Table.SelectRows(rtrtrans_oconnor_rejected_data_alias7, each (Record.Field(_, "REJECT_REASON") <> null) and (Record.Field(_, "SRC_TYPE") = "OC")),
    oconnor_reject_file_list = Table.Distinct(Table.SelectColumns(rtrtrans_oconnor_rejected_data, {"File_Name4", "REJECT_REASON4"})),
    unprocessed_oconnor_aum_file_list_renamed = Table.RenameColumns(oconnor_reject_file_list, {{"REJECT_REASON4", "REJECT_REASON"}, {"File_Name4", "FILE_NAME"}}, MissingField.Ignore)
in
    unprocessed_oconnor_aum_file_list_renamed;
