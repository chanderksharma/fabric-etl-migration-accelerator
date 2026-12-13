section Section1;

shared SourceBindings = error "Configure source bindings before refresh";

shared alteryxfile_input_browsetool_xlsx_query_sheet1 = let
    alteryxfile_input_browsetool_xlsx_query_sheet1 = Record.Field(SourceBindings, "1")
in
    alteryxfile_input_browsetool_xlsx_query_sheet1;

shared alteryxfile_selecttool_xlsx_query_sheet1 = let
    alteryxfile_selecttool_xlsx_query_sheet1 = Record.Field(SourceBindings, "11")
in
    alteryxfile_selecttool_xlsx_query_sheet1;

shared alteryxselect = let
    join_Joined = Table.NestedJoin(alteryxfile_input_browsetool_xlsx_query_sheet1, {"Product"}, alteryxfile_selecttool_xlsx_query_sheet1, {"Segment"}, "__right", JoinKind.Inner),
    join_RightColumns = Table.ColumnNames(alteryxfile_selecttool_xlsx_query_sheet1),
    join_OutputColumns = List.Transform(join_RightColumns, each if List.Contains(Table.ColumnNames(alteryxfile_input_browsetool_xlsx_query_sheet1), _) or List.Contains({"Right_Cost price", "Right_Country", "Right_Date", "Right_Month Name", "Right_Month Number", "Right_Product", "Right_Sale Price", "Right_Segment", "Right_Units Sold", "Right_Year"}, "Right_" & _) then "Right_" & _ else _),
    join_Raw = Table.ExpandTableColumn(join_Joined, "__right", join_RightColumns, join_OutputColumns),
    join = Table.SelectColumns(join_Raw, List.Combine({{"Right_Segment"}, {"Right_Country"}, {"Right_Product"}, {"Right_Units Sold"}, {"Right_Sale Price"}, {"Right_Date"}, {"Right_Month Number"}, {"Right_Month Name"}, {"Right_Year"}, {"Right_Cost price"}, List.Difference(Table.ColumnNames(join_Raw), {"Right_Segment", "Right_Country", "Right_Product", "Right_Units Sold", "Right_Sale Price", "Right_Date", "Right_Month Number", "Right_Month Name", "Right_Year", "Right_Cost price"})}))
in
    join;
