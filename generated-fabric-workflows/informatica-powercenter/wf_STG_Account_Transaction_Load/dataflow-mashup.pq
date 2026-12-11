section Section1;

shared SourceBindings = error "Configure source bindings before refresh";

shared stg_peo_account_txns = let
    ubsrealty_acct_transaction = Record.Field(SourceBindings, "UBSREALTY_ACCT_TRANSACTION"),
    exp_calc_1 = Table.AddColumn(ubsrealty_acct_transaction, "O_FUNDID", each Text.Trim(Text.From(Record.Field(_, "FUNDID")))),
    exp_calc_2 = Table.AddColumn(exp_calc_1, "O_ACCT_NO", each Text.Trim(Text.From(Record.Field(_, "Acct_no")))),
    exp_calc_3 = Table.AddColumn(exp_calc_2, "O_period_enddate", each try Date.FromText(Text.Trim(Text.From(Record.Field(_, "period_enddate"))), [Format="dd-MMM-yyyy", Culture="en-US"]) otherwise null),
    exp_calc_4 = Table.AddColumn(exp_calc_3, "O_period_startdate", each try Date.FromText(Text.Trim(Text.From(Record.Field(_, "period_startdate"))), [Format="dd-MMM-yyyy", Culture="en-US"]) otherwise null),
    exp_calc_5 = Table.AddColumn(exp_calc_4, "O_INV_NAME", each Text.Trim(Text.From(Record.Field(_, "investorname")))),
    exp_calc_6 = Table.AddColumn(exp_calc_5, "O_rundate", each try Date.FromText(Text.Trim(Text.From(Record.Field(_, "rundate"))), [Format="dd-MMM-yyyy", Culture="en-US"]) otherwise null),
    exp_calc_7 = Table.AddColumn(exp_calc_6, "V_ADVISORY_FEES", each Number.From(Record.Field(_, "Fees_r")) + Number.From(Record.Field(_, "incentive_fees_r"))),
    exp_calc_8 = Table.AddColumn(exp_calc_7, "O_ADVISORY_FEES", each Record.Field(_, "V_ADVISORY_FEES")),
    exp_calc_9 = Table.AddColumn(exp_calc_8, "V_NET_REAL_UNREAL_GAIN_LOSS", each Number.From(Record.Field(_, "Unrealized_Apprec_r")) + Number.From(Record.Field(_, "Realized_Apprec_r"))),
    exp_calc_10 = Table.AddColumn(exp_calc_9, "O_NET_REAL_UNREAL_GAIN_LOSS", each Record.Field(_, "V_NET_REAL_UNREAL_GAIN_LOSS")),
    exp_calc_11 = Table.AddColumn(exp_calc_10, "V_NET_TXN", each Number.From(Record.Field(_, "Distributions_Income_r")) + Number.From(Record.Field(_, "Contributions_DRIP_r")) + Number.From(Record.Field(_, "Contributions_r")) + Number.From(Record.Field(_, "Redemptions_r"))),
    exp_calc_12 = Table.AddColumn(exp_calc_11, "O_NET_TXN", each Record.Field(_, "V_NET_TXN")),
    exp_calc_13 = Table.AddColumn(exp_calc_12, "TS_CREATED", each DateTime.LocalNow()),
    exp_calc_14 = Table.AddColumn(exp_calc_13, "CREATED_BY", each "HUB_OWNER"),
    exp_calc_15 = Table.AddColumn(exp_calc_14, "MODIFIED_BY", each "HUB_OWNER"),
    exp_calc_16 = Table.AddColumn(exp_calc_15, "IS_ACTIVE", each "Y"),
    exp_calc = Table.RemoveColumns(exp_calc_16, {"V_ADVISORY_FEES", "V_NET_REAL_UNREAL_GAIN_LOSS", "V_NET_TXN"}, MissingField.Ignore),
    stg_peo_account_txns_renamed = Table.RenameColumns(exp_calc, {{"Redemptions_r", "REDEMPTIONS"}, {"Income_r", "INCOME"}, {"Fees_r", "FEES"}, {"Unrealized_Apprec_r", "UNREALIZED_APPREC"}, {"Realized_Apprec_r", "REALIZED_APPREC"}, {"Ending_Balance_r", "ENDING_BALANCE"}, {"UV_Before_DP", "UV_BEFORE_DP"}, {"distpay_r", "DISTPAY"}, {"adfeepay_r", "ADFEEPAY"}, {"adfeebill_r", "ADFEEBILL"}, {"ownership", "OWNERSHIP"}, {"AdvFee", "ADVFEE"}, {"incentive_fees_r", "INCENTIVE_FEES"}, {"O_rundate", "RUNDATE"}, {"O_ADVISORY_FEES", "ADVISORY_FEES"}, {"O_NET_REAL_UNREAL_GAIN_LOSS", "NET_REAL_UNREAL_GAIN_LOSS"}, {"O_NET_TXN", "NET_TXN"}, {"O_FUNDID", "FUND_ID"}, {"O_ACCT_NO", "ACCT_NO"}, {"O_INV_NAME", "INV_NAME"}, {"O_period_enddate", "PERIOD_ENDDATE"}, {"O_period_startdate", "PERIOD_STARTDATE"}, {"maskedinvestorname", "MASKED_INV_NAME"}, {"currency", "CURRENCY"}, {"fund_name", "FUND_NAME"}, {"Begininng_Balance_r", "BEGININNG_BAL"}, {"Contributions_r", "CONTRIBUTIONS"}, {"Contributions_DRIP_r", "CONTRIBUTIONS_DRIP"}, {"Distributions_Income_r", "DISTRIBUTIONS_INCOME"}, {"Tax_Other_Withheld_r", "TAX_OTHER_WITHHELD"}}, MissingField.Ignore)
in
    stg_peo_account_txns_renamed;
