"""Untrusted source metadata must not change the structure of generated code."""

from __future__ import annotations

import ast
import itertools
import json
import re
from pathlib import Path

import pytest

from etl_migration_core.sources.alteryx import AlteryxSourceAdapter
from etl_migration_core.sources.informatica_powercenter import PowerCenterSourceAdapter
from etl_target_fabric.compilers.alteryx import generate_candidate
from etl_target_fabric.compilers.codegen_common import (
    parameter_name,
    pipeline_literal,
    safe_identifier,
    unique_name,
)
from etl_target_fabric.compilers.ir import compile_asset
from etl_target_fabric.compilers.m_literals import m_text_is_well_formed

_IDENTIFIER = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_PAYLOAD = "__import__('os').system('calc')"
# XML character references keep the newlines inside attribute values.
_NEWLINE = "&#10;"


def _mapping(name: str, filters: tuple[str, ...]) -> str:
    chain = ["Orders", "SQ_Orders", *filters, "OrdersCurated"]
    transformations = "".join(
        f'<TRANSFORMATION NAME="{item}" TYPE="Filter">'
        '<TABLEATTRIBUTE NAME="Filter Condition" VALUE="Amount &gt; 0"/></TRANSFORMATION>'
        for item in filters
    )
    instances = "".join(
        f'<INSTANCE NAME="{item}" TRANSFORMATION_NAME="{item}" TYPE="{kind}"/>'
        for item, kind in (
            ("Orders", "SOURCE"),
            ("SQ_Orders", "TRANSFORMATION"),
            *((item, "TRANSFORMATION") for item in filters),
            ("OrdersCurated", "TARGET"),
        )
    )
    connectors = "".join(
        f'<CONNECTOR FROMFIELD="Amount" FROMINSTANCE="{left}" '
        f'TOFIELD="Amount" TOINSTANCE="{right}"/>'
        for left, right in itertools.pairwise(chain)
    )
    return (
        f'<MAPPING NAME="{name}">'
        '<TRANSFORMATION NAME="SQ_Orders" TYPE="Source Qualifier"/>'
        f"{transformations}{instances}{connectors}</MAPPING>"
    )


def _hostile_repository(tmp_path: Path) -> Path:
    variable = f"$$a{_NEWLINE}{_PAYLOAD}{_NEWLINE}b"
    colliding = (f"a{_NEWLINE}{_PAYLOAD}{_NEWLINE}b", f"a {_PAYLOAD} b")
    xml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<POWERMART REPOSITORY_VERSION="10.5"><REPOSITORY NAME="R"><FOLDER NAME="Sales">'
        '<SOURCE DATABASETYPE="Flat File" NAME="Orders">'
        '<SOURCEFIELD DATATYPE="decimal" FIELDNUMBER="1" NAME="Amount"/></SOURCE>'
        '<TARGET DATABASETYPE="Flat File" NAME="OrdersCurated">'
        '<TARGETFIELD DATATYPE="decimal" FIELDNUMBER="1" NAME="Amount"/></TARGET>'
        f"{_mapping('m_first', colliding)}"
        f"{_mapping('m_second', ('FLT_Valid',))}"
        '<SESSION MAPPINGNAME="m_first" NAME="s_first"/>'
        '<SESSION MAPPINGNAME="m_second" NAME="s_second"/>'
        '<TASK NAME="asg_vars" TYPE="Assignment">'
        f'<VALUEPAIR NAME="{variable}" VALUE="@pipeline().globalParameters.secret"/>'
        '<VALUEPAIR NAME="$$spark" VALUE="shadow"/>'
        "</TASK>"
        '<WORKFLOW NAME="wf_hostile">'
        '<TASKINSTANCE NAME="Start" TASKNAME="Start" TASKTYPE="Start"/>'
        '<TASKINSTANCE NAME="asg_vars" TASKNAME="asg_vars" TASKTYPE="Assignment"/>'
        '<TASKINSTANCE NAME="s_first" TASKNAME="s_first" TASKTYPE="Session"/>'
        '<TASKINSTANCE NAME="s_second" TASKNAME="s_second" TASKTYPE="Session"/>'
        '<WORKFLOWLINK FROMTASK="Start" TOTASK="asg_vars"/>'
        '<WORKFLOWLINK FROMTASK="asg_vars" TOTASK="s_first"/>'
        '<WORKFLOWLINK FROMTASK="s_first" TOTASK="s_second"/>'
        "</WORKFLOW></FOLDER></REPOSITORY></POWERMART>"
    )
    path = tmp_path / "hostile_repository.xml"
    path.write_text(xml, encoding="utf-8")
    return path


def _assert_no_injected_python(code: str) -> None:
    tree = ast.parse(code)
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            raise AssertionError(f"unexpected import: {ast.unparse(node)}")
        if isinstance(node, ast.ImportFrom):
            assert node.module == "pyspark.sql", ast.unparse(node)
        if isinstance(node, ast.Name):
            assert node.id not in {"__import__", "os", "exec", "eval"}, ast.unparse(node)
        if isinstance(node, ast.Attribute):
            assert node.attr != "system", ast.unparse(node)
        if isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name):
                    assert target.id not in {"spark", "F"}, ast.unparse(node)


def _assert_plain_m_names(code: str) -> None:
    names = re.findall(r"^\s*(?:shared\s+)?(\S[^=\n]*?)\s*=\s", code, flags=re.MULTILINE)
    assert names
    for name in names:
        assert _IDENTIFIER.fullmatch(name), name


@pytest.fixture
def hostile_asset(tmp_path: Path):  # type: ignore[no-untyped-def]
    source = _hostile_repository(tmp_path)
    adapter = PowerCenterSourceAdapter()
    match = adapter.probe(source, source.name)
    assert match is not None
    package = adapter.parse(source, match)
    asset = next(item for item in package.assets if len(item.mapping_graphs) == 2)
    return package, asset


def test_hostile_powercenter_names_cannot_inject_notebook_code(hostile_asset) -> None:  # type: ignore[no-untyped-def]
    package, asset = hostile_asset

    notebook = compile_asset(package, asset, "notebook")

    assert notebook.code
    _assert_no_injected_python(notebook.code)
    assert "param_spark = globals().get('param_spark'" in notebook.code


def test_hostile_powercenter_names_keep_dataflow_well_formed(hostile_asset) -> None:  # type: ignore[no-untyped-def]
    package, asset = hostile_asset

    dataflow = compile_asset(package, asset, "dataflow")

    assert m_text_is_well_formed(dataflow.code)
    assert _PAYLOAD not in dataflow.code.replace('"', "'")
    _assert_plain_m_names(dataflow.code)


def test_hostile_pipeline_variables_are_names_and_values_are_literals(hostile_asset) -> None:  # type: ignore[no-untyped-def]
    package, asset = hostile_asset

    pipeline = compile_asset(package, asset, "pipeline")
    content = json.loads(pipeline.code)
    activities = content["properties"]["activities"]
    set_variables = [item for item in activities if item["type"] == "SetVariable"]

    assert set_variables
    for activity in set_variables:
        assert _IDENTIFIER.fullmatch(activity["typeProperties"]["variableName"])
    values = {item["typeProperties"]["value"] for item in set_variables}
    assert "@@pipeline().globalParameters.secret" in values
    assert all(_IDENTIFIER.fullmatch(name) for name in content["properties"]["variables"])


def test_hostile_alteryx_tool_ids_cannot_inject_notebook_code(tmp_path: Path) -> None:
    hostile_id = f"9{_NEWLINE}{_PAYLOAD}{_NEWLINE}"
    nodes = "".join(
        f'<Node ToolID="{tool_id}">'
        '<GuiSettings Plugin="AlteryxBasePluginsGui.Filter.Filter"><Position x="0" y="0"/>'
        "</GuiSettings><Properties><Configuration>"
        "<Expression>[Amount] &gt; 0</Expression><Mode>Custom</Mode>"
        '</Configuration><Annotation DisplayMode="0"><Name>Keep valid</Name></Annotation>'
        "</Properties>"
        '<EngineSettings EngineDll="AlteryxBasePluginsEngine.dll" '
        'EngineDllEntryPoint="AlteryxFilter"/></Node>'
        for tool_id in ("2", hostile_id)
    )
    source = tmp_path / "hostile.yxmd"
    source.write_text(
        "<AlteryxDocument><Nodes>"
        '<Node ToolID="1"><GuiSettings Plugin="AlteryxBasePluginsGui.DbFileInput.DbFileInput">'
        '<Position x="0" y="0"/></GuiSettings><Properties><Configuration>'
        "<File>orders.csv</File></Configuration></Properties>"
        '<EngineSettings EngineDll="AlteryxBasePluginsEngine.dll" '
        'EngineDllEntryPoint="AlteryxDbFileInput"/></Node>'
        f"{nodes}</Nodes><Connections>"
        '<Connection><Origin ToolID="1" Connection="Output"/>'
        '<Destination ToolID="2" Connection="Input"/></Connection>'
        f'<Connection><Origin ToolID="2" Connection="True"/>'
        f'<Destination ToolID="{hostile_id}" Connection="Input"/></Connection>'
        "</Connections></AlteryxDocument>",
        encoding="utf-8",
    )
    assert AlteryxSourceAdapter().probe(source, source.name) is not None

    notebook = generate_candidate(source, "notebook")
    dataflow = generate_candidate(source, "dataflow")

    _assert_no_injected_python(notebook.code)
    assert m_text_is_well_formed(dataflow.code)
    _assert_plain_m_names(dataflow.code)


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("$$RunDate", "RunDate"),
        ("$$spark", "param_spark"),
        ("$$print", "param_print"),
        ("$$class", "param_class"),
        ("$$a\nimport os\nb", "a_import_os_b"),
        ("$$1st", "param_1st"),
        ("$$", ""),
    ],
)
def test_parameter_name_keeps_valid_names_and_neutralises_the_rest(
    raw: str, expected: str
) -> None:
    assert parameter_name(raw) == expected


def test_naming_helpers_never_emit_keywords_or_raw_suffixes() -> None:
    used = {"orders"}
    assert unique_name("orders", used, "7\n__import__('os')") == "orders_7___import___os"
    assert safe_identifier("let") == "let_"
    assert safe_identifier("import") == "import_"
    assert safe_identifier("spark") == "spark_"
    assert pipeline_literal("@concat('a')") == "@@concat('a')"
    assert pipeline_literal("plain") == "plain"
