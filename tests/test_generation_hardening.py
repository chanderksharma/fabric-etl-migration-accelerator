"""Tier-0 generation isolation, candidate cache, and additive generation jobs."""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

from accelerator.runtime.runs import RunService
from etl_migration_core.contracts.artifacts import ArtifactSet
from etl_migration_core.contracts.spi import IR_SPI_VERSION, TargetPlatformInfo
from etl_migration_core.plugins import require_compatible_spi
from etl_migration_core.sources.alteryx import AlteryxSourceAdapter
from etl_migration_core.targets.registry import TargetPlatformRegistry
from etl_target_fabric.compilers.alteryx import Target, generate_candidate
from etl_target_fabric.compilers.m_literals import m_text_is_well_formed

_LINEAR = """<?xml version="1.0"?>
<AlteryxDocument yxmdVer="2024.1">
  <Nodes>
    <Node ToolID="1">
      <GuiSettings Plugin="AlteryxBasePluginsGui.TextInput.TextInput">
        <Position x="48" y="54" />
      </GuiSettings>
      <Properties>
        <Configuration>
          <NumRows value="1" />
          <Fields><Field name="Amount" /></Fields>
          <Data><r><c>1</c></r></Data>
        </Configuration>
      </Properties>
      <EngineSettings
        EngineDll="AlteryxBasePluginsEngine.dll"
        EngineDllEntryPoint="AlteryxTextInput" />
    </Node>
    <Node ToolID="2">
      <GuiSettings Plugin="{plugin}">
        <Position x="168" y="54" />
      </GuiSettings>
      <Properties><Configuration>{configuration}</Configuration></Properties>
      <EngineSettings EngineDll="AlteryxBasePluginsEngine.dll" EngineDllEntryPoint="{entry}" />
    </Node>
  </Nodes>
  <Connections>
    <Connection>
      <Origin ToolID="1" Connection="Output" />
      <Destination ToolID="2" Connection="Input" />
    </Connection>
  </Connections>
</AlteryxDocument>
"""


def _completed_run(tmp_path: Path, workflows: dict[str, str]) -> tuple[RunService, str]:
    source = tmp_path / "estate"
    source.mkdir()
    for name, body in workflows.items():
        (source / name).write_text(body, encoding="utf-8")
    service = RunService(tmp_path / "state", artifact_root=tmp_path / "artifacts")
    run = service.create_run(service.preview(source).snapshot_id)
    service.execute(run.id)
    assert service.get_run(run.id).status == "completed"
    return service, run.id


def test_missing_linear_tool_configuration_scaffolds_instead_of_raising(tmp_path: Path) -> None:
    cases = (
        ("AlteryxBasePluginsGui.Sort.Sort", "AlteryxSort", "", "SortInfo"),
        ("AlteryxBasePluginsGui.Formula.Formula", "AlteryxFormula", "", "FormulaFields"),
        ("AlteryxBasePluginsGui.Unique.Unique", "AlteryxUnique", "", "UniqueFields"),
        (
            "AlteryxBasePluginsGui.RegEx.RegEx",
            "AlteryxRegEx",
            "<Method>ParseComplex</Method>",
            "ParseComplex",
        ),
    )
    for plugin, entry, configuration, key in cases:
        path = tmp_path / f"{key}.yxmd"
        path.write_text(
            _LINEAR.format(plugin=plugin, entry=entry, configuration=configuration),
            encoding="utf-8",
        )
        candidate = generate_candidate(path, "notebook")
        assert candidate.validation_state == "scaffold"
        assert any(f"missing {key}" in diagnostic for diagnostic in candidate.diagnostics)


def test_mixed_estate_keeps_the_good_workflow_and_reraises_os_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    good = _LINEAR.format(
        plugin="AlteryxBasePluginsGui.Sort.Sort",
        entry="AlteryxSort",
        configuration="<SortInfo><Field field='Amount' order='Ascending' /></SortInfo>",
    )
    bad = good.replace("AlteryxSort", "AlteryxSort", 1) + "<!-- BAD-MARKER -->"
    service, identity = _completed_run(
        tmp_path,
        {"good.yxmd": good, "bad.yxmd": bad},
    )
    original = generate_candidate

    def fail_bad(path: Path, target: str, graph: object = None) -> object:
        if "BAD-MARKER" in path.read_text(encoding="utf-8"):
            raise RuntimeError("compiler fault")
        return original(path, target, graph=graph)  # type: ignore[arg-type]

    monkeypatch.setattr("accelerator.runtime.generation_service.generate_candidate", fail_bad)
    written = service.write_artifacts(identity, "notebook")
    blocked = [item for item in written.candidates if item.validation_state == "blocked"]
    kept = [item for item in written.candidates if item.validation_state != "blocked"]
    assert blocked and "unexpected generation fault" in blocked[0].diagnostics[0]
    assert kept

    def fail_os(path: Path, target: str, graph: object = None) -> object:
        raise OSError("disk")

    monkeypatch.setattr("accelerator.runtime.generation_service.generate_candidate", fail_os)
    with pytest.raises(OSError, match="disk"):
        service.write_artifacts(identity, "notebook")
    service.close()


def test_generation_job_caches_candidates_without_writing_artifacts(tmp_path: Path) -> None:
    body = _LINEAR.format(
        plugin="AlteryxBasePluginsGui.Sort.Sort",
        entry="AlteryxSort",
        configuration="<SortInfo><Field field='Amount' order='Ascending' /></SortInfo>",
    )
    service, identity = _completed_run(tmp_path, {"orders.yxmd": body})
    job = service.create_generation_job(identity, "notebook")
    service.execute_generation_job(job.id)
    completed = service.generation_jobs(identity)[0]
    assert completed.status == "completed"
    assert completed.candidates
    assert not (tmp_path / "artifacts").exists()
    preview = service.workflow_candidates(identity, 0, "notebook")
    assert preview[0].code_sha256 == completed.candidates[0].code_sha256
    with service._connection() as connection:
        rows = connection.execute("SELECT key FROM cache WHERE key LIKE 'candidate:%'").fetchall()
        artifacts = connection.execute(
            "SELECT key FROM cache WHERE key LIKE 'artifact:candidate:%'"
        ).fetchall()
    assert rows and artifacts
    projected = ArtifactSet.model_validate_json(
        service._store.cache_get("cache", artifacts[0]["key"]) or ""
    )
    assert projected.files == ()
    service.close()


def test_spi_handshake_rejects_only_an_incompatible_declaration() -> None:
    class Current:
        platform_id = "example"
        display_name = "Example"
        provider_version = "1.0.0"
        supported_ir_versions = ("1.0.0",)
        implemented = True
        capabilities = ()
        description = "Current SPI"

        def evaluator(self) -> None:
            return None

        def info(self) -> TargetPlatformInfo:
            return TargetPlatformInfo(
                platform_id=self.platform_id,
                display_name=self.display_name,
                provider_version=self.provider_version,
                supported_ir_versions=self.supported_ir_versions,
                implemented=True,
                status="ready",
                capabilities=self.capabilities,
                description=self.description,
            )

    require_compatible_spi(Current(), "example")
    registry = TargetPlatformRegistry()
    registry.register(Current())
    incompatible = Current()
    incompatible.spi_version = "2.0.0"  # type: ignore[attr-defined]
    with pytest.raises(ValueError, match=IR_SPI_VERSION):
        registry.register(incompatible)


def _designer_join_workflow() -> str:
    return """<AlteryxDocument><Nodes>
<Node ToolID="1"><GuiSettings Plugin="AlteryxBasePluginsGui.DbFileInput.DbFileInput"/>
<Properties><Configuration><File>left.csv</File></Configuration></Properties></Node>
<Node ToolID="2"><GuiSettings Plugin="AlteryxBasePluginsGui.DbFileInput.DbFileInput"/>
<Properties><Configuration><File>right.csv</File></Configuration></Properties></Node>
<Node ToolID="3"><GuiSettings Plugin="AlteryxBasePluginsGui.Join.Join"/>
<Properties><Configuration joinByRecordPos="False">
<JoinInfo connection="Left"><Field field="Product"/></JoinInfo>
<JoinInfo connection="Right"><Field field="Segment"/></JoinInfo>
<SelectConfiguration><Configuration outputConnection="Join"><SelectFields>
<SelectField field="Right_Segment" selected="True" rename="MatchedSegment" input="Right_"/>
<SelectField field="Right_Country" selected="False" input="Right_"/>
<SelectField field="*Unknown" selected="True"/>
</SelectFields></Configuration></SelectConfiguration>
</Configuration></Properties></Node>
<Node ToolID="4"><GuiSettings Plugin="AlteryxBasePluginsGui.DbFileOutput.DbFileOutput"/>
<Properties><Configuration><File>matched.csv</File></Configuration></Properties></Node>
<Node ToolID="5"><GuiSettings Plugin="AlteryxBasePluginsGui.DbFileOutput.DbFileOutput"/>
<Properties><Configuration><File>left_only.csv</File></Configuration></Properties></Node>
<Node ToolID="6"><GuiSettings Plugin="AlteryxBasePluginsGui.DbFileOutput.DbFileOutput"/>
<Properties><Configuration><File>right_only.csv</File></Configuration></Properties></Node>
</Nodes><Connections>
<Connection><Origin ToolID="2" Connection="Output"/>
<Destination ToolID="3" Connection="Right"/></Connection>
<Connection><Origin ToolID="1" Connection="Output"/>
<Destination ToolID="3" Connection="Left"/></Connection>
<Connection><Origin ToolID="3" Connection="Join"/>
<Destination ToolID="4" Connection="Input"/></Connection>
<Connection><Origin ToolID="3" Connection="Left"/>
<Destination ToolID="5" Connection="Input"/></Connection>
<Connection><Origin ToolID="3" Connection="Right"/>
<Destination ToolID="6" Connection="Input"/></Connection>
</Connections></AlteryxDocument>"""


@pytest.mark.parametrize("target", ["notebook", "dataflow"])
def test_alteryx_join_honors_anchors_anti_outputs_and_select_configuration(
    tmp_path: Path, target: Target
) -> None:
    path = tmp_path / "designer_join.yxmd"
    path.write_text(_designer_join_workflow(), encoding="utf-8")
    candidate = generate_candidate(path, target)
    assert candidate.validation_state == "generated_unvalidated", candidate.diagnostics
    assert "MatchedSegment" in candidate.code
    assert "Right_Country" in candidate.code
    if target == "notebook":
        ast.parse(candidate.code)
        assert 'dbfileinput["Product"]' in candidate.code
        assert "'left_anti'" in candidate.code
        assert "source_paths['1']" in candidate.required_bindings
        assert "source_paths['2']" in candidate.required_bindings
    else:
        assert m_text_is_well_formed(candidate.code)
        assert 'dbfileinput, {"Product"}' in candidate.code
        assert "JoinKind.LeftAnti" in candidate.code
        assert "Table.RenameColumns" in candidate.code

    adapter = AlteryxSourceAdapter()
    match = adapter.probe(path, path.name)
    assert match is not None
    edges = adapter.parse(path, match).assets[0].mapping_graphs[0].edges
    assert [(e.source, e.target_port) for e in edges[:2]] == [("2", "Right"), ("1", "Left")]

    unsupported_path = tmp_path / "unsupported_join_select.yxmd"
    unsupported_path.write_text(
        _designer_join_workflow().replace('rename="MatchedSegment"', 'type="Double"'),
        encoding="utf-8",
    )
    assert not generate_candidate(unsupported_path, target).definition_ready


@pytest.mark.parametrize("target", ["notebook", "dataflow"])
def test_alteryx_filter_false_unique_duplicates_select_drop_and_expr_ast(
    tmp_path: Path, target: Target
) -> None:
    workflow = """<AlteryxDocument><Nodes>
<Node ToolID="1"><GuiSettings Plugin="AlteryxBasePluginsGui.TextInput.TextInput"/>
<Properties><Configuration><NumRows value="1"/>
<Fields><Field name="Id"/><Field name="DropMe"/><Field name="Code"/></Fields>
<Data><r><c>1</c><c>x</c><c>abc</c></r></Data></Configuration></Properties></Node>
<Node ToolID="2"><GuiSettings Plugin="AlteryxBasePluginsGui.AlteryxSelect.AlteryxSelect"/>
<Properties><Configuration><SelectFields>
<SelectField field="DropMe" selected="False"/>
<SelectField field="Code" selected="True" rename="CleanCode"/>
<SelectField field="*Unknown" selected="True"/>
</SelectFields></Configuration></Properties></Node>
<Node ToolID="3"><GuiSettings Plugin="AlteryxBasePluginsGui.Formula.Formula"/>
<Properties><Configuration><FormulaFields>
<FormulaField field="Normalized" expression="COALESCE(Lowercase([CleanCode]), &quot;none&quot;)"/>
</FormulaFields></Configuration></Properties></Node>
<Node ToolID="4"><GuiSettings Plugin="AlteryxBasePluginsGui.Filter.Filter"/>
<Properties><Configuration><Expression>[Id] = 1 AND [Normalized] != &quot;z&quot;</Expression>
</Configuration></Properties></Node>
<Node ToolID="5"><GuiSettings Plugin="AlteryxBasePluginsGui.Unique.Unique"/>
<Properties><Configuration>
<UniqueFields><Field field="Id"/></UniqueFields>
</Configuration></Properties></Node>
<Node ToolID="6"><GuiSettings Plugin="AlteryxBasePluginsGui.DbFileOutput.DbFileOutput"/>
<Properties><Configuration><File>ok.csv</File></Configuration></Properties></Node>
<Node ToolID="7"><GuiSettings Plugin="AlteryxBasePluginsGui.DbFileOutput.DbFileOutput"/>
<Properties><Configuration><File>dups.csv</File></Configuration></Properties></Node>
<Node ToolID="8"><GuiSettings Plugin="AlteryxBasePluginsGui.DbFileOutput.DbFileOutput"/>
<Properties><Configuration><File>rejected.csv</File></Configuration></Properties></Node>
</Nodes><Connections>
<Connection><Origin ToolID="1" Connection="Output"/>
<Destination ToolID="2" Connection="Input"/></Connection>
<Connection><Origin ToolID="2" Connection="Output"/>
<Destination ToolID="3" Connection="Input"/></Connection>
<Connection><Origin ToolID="3" Connection="Output"/>
<Destination ToolID="4" Connection="Input"/></Connection>
<Connection><Origin ToolID="4" Connection="True"/>
<Destination ToolID="5" Connection="Input"/></Connection>
<Connection><Origin ToolID="4" Connection="False"/>
<Destination ToolID="8" Connection="Input"/></Connection>
<Connection><Origin ToolID="5" Connection="Unique"/>
<Destination ToolID="6" Connection="Input"/></Connection>
<Connection><Origin ToolID="5" Connection="Duplicates"/>
<Destination ToolID="7" Connection="Input"/></Connection>
</Connections></AlteryxDocument>"""
    path = tmp_path / "branches.yxmd"
    path.write_text(workflow, encoding="utf-8")
    candidate = generate_candidate(path, target)
    assert candidate.validation_state == "generated_unvalidated", candidate.diagnostics
    if target == "notebook":
        ast.parse(candidate.code)
        assert '.drop(*["DropMe"])' in candidate.code
        assert '.withColumnRenamed("Code", "CleanCode")' in candidate.code
        assert "F.coalesce(F.lower(" in candidate.code
        assert "~F.coalesce(" in candidate.code
        assert "F.row_number().over(" in candidate.code
    else:
        assert m_text_is_well_formed(candidate.code)
        assert 'Table.RemoveColumns(textinput, {"DropMe"}' in candidate.code
        assert 'Table.RenameColumns(' in candidate.code
        assert "Text.Lower(" in candidate.code
        assert "not ((" in candidate.code
        assert "Table.Skip(_, 1)" in candidate.code


@pytest.mark.parametrize("target", ["notebook", "dataflow"])
def test_alteryx_edge_cases_null_textinput_linear_duplicates_swaps_and_concat(
    tmp_path: Path, target: Target
) -> None:
    # Linear Unique --[Duplicates]--> Output + NULL TextInput + swapped Select renames + 3-part +
    workflow = """<AlteryxDocument><Nodes>
<Node ToolID="1"><GuiSettings Plugin="AlteryxBasePluginsGui.TextInput.TextInput"/>
<Properties><Configuration><NumRows value="2"/>
<Fields><Field name="A"/><Field name="B"/><Field name="Opt"/></Fields>
<Data><r><c>x</c><c>y</c><c/></r><r><c>x</c><c>y</c><c>z</c></r></Data>
</Configuration></Properties></Node>
<Node ToolID="2"><GuiSettings Plugin="AlteryxBasePluginsGui.AlteryxSelect.AlteryxSelect"/>
<Properties><Configuration><SelectFields>
<SelectField field="A" selected="True" rename="B"/>
<SelectField field="B" selected="True" rename="A"/>
<SelectField field="*Unknown" selected="True"/>
</SelectFields></Configuration></Properties></Node>
<Node ToolID="3"><GuiSettings Plugin="AlteryxBasePluginsGui.Formula.Formula"/>
<Properties><Configuration><FormulaFields>
<FormulaField field="Full" expression="[A] + &quot;-&quot; + [B]"/>
</FormulaFields></Configuration></Properties></Node>
<Node ToolID="4"><GuiSettings Plugin="AlteryxBasePluginsGui.Unique.Unique"/>
<Properties><Configuration>
<UniqueFields><Field field="A"/></UniqueFields>
</Configuration></Properties></Node>
<Node ToolID="5"><GuiSettings Plugin="AlteryxBasePluginsGui.DbFileOutput.DbFileOutput"/>
<Properties><Configuration><File>dups.csv</File></Configuration></Properties></Node>
</Nodes><Connections>
<Connection><Origin ToolID="1" Connection="Output"/>
<Destination ToolID="2" Connection="Input"/></Connection>
<Connection><Origin ToolID="2" Connection="Output"/>
<Destination ToolID="3" Connection="Input"/></Connection>
<Connection><Origin ToolID="3" Connection="Output"/>
<Destination ToolID="4" Connection="Input"/></Connection>
<Connection><Origin ToolID="4" Connection="Duplicates"/>
<Destination ToolID="5" Connection="Input"/></Connection>
</Connections></AlteryxDocument>"""
    path = tmp_path / "edge.yxmd"
    path.write_text(workflow, encoding="utf-8")
    candidate = generate_candidate(path, target)
    assert candidate.validation_state == "generated_unvalidated", candidate.diagnostics
    if target == "notebook":
        ast.parse(candidate.code)
        assert "None" in candidate.code and "null" not in candidate.code
        assert "__sel_tmp_1" in candidate.code
        assert "F.concat(" in candidate.code
        assert "F.row_number().over(" in candidate.code
        assert "dropDuplicates" not in candidate.code
    else:
        assert m_text_is_well_formed(candidate.code)
        assert "__sel_tmp_1" in candidate.code
        assert " & " in candidate.code
        assert "Table.Skip(_, 1)" in candidate.code
