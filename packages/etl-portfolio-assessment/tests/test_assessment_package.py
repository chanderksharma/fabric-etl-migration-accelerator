"""Standalone tests for the etl-portfolio-assessment PyPI package."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from etl_migration_core.contracts.ir import (
    EXTENSIBLE_SOURCE_IR_VERSION,
    AssetType,
    EtlAsset,
    EtlGraph,
    EtlNode,
    EtlPackage,
    GraphKind,
    NodeKind,
    SourcePlatform,
)
from etl_portfolio_assessment.assessment.engine import (
    NEUTRAL_ASSESSMENT_VERSION,
    NEUTRAL_RULES_FINGERPRINT,
    NEUTRAL_RULES_VERSION,
    assess_package_neutral,
    classify_neutral_operation,
)
from etl_portfolio_assessment.assessment.workload_profile import extract_workload_profile
from etl_portfolio_assessment.service.application import PortfolioAssessmentApplication
from etl_portfolio_assessment.service.stdio import main as assess_stdio_main


def test_portfolio_assessment_application_and_stdio(
    capsys: object,
) -> None:
    sample_dir = Path(__file__).parents[3] / "alteryx-workflows"
    app = PortfolioAssessmentApplication()

    preview = app.preview(sample_dir)
    assert preview.workflow_count > 0

    estate = app.assess_neutral(sample_dir)
    assert estate.failed_count == 0
    assert estate.workflow_count == preview.workflow_count
    payload = estate.model_dump_json().casefold()
    assert "dataflow gen2" not in payload
    assert "f-sku" not in payload

    evidence = app.inspect_evidence(sample_dir)
    assert len(evidence) == preview.workflow_count

    exit_code = assess_stdio_main(["assess", str(sample_dir)])
    assert exit_code in (0, 1)
    assert assess_stdio_main(["preview", str(sample_dir)]) == 0
    assert assess_stdio_main(["evidence", str(sample_dir)]) == 0
    _ = capsys
    parsed = json.loads(estate.model_dump_json())
    assert parsed["workflow_count"] == preview.workflow_count


def test_neutral_assessment_classifies_issues_per_node() -> None:
    nodes = (
        EtlNode(native_id="good", name="Good", operation="filter", kind=NodeKind.TRANSFORMATION),
        EtlNode(
            native_id="issue",
            name="Unresolved",
            operation="filter",
            kind=NodeKind.TRANSFORMATION,
            issues=("Unresolved expression",),
        ),
    )
    asset = EtlAsset(
        native_id="mapping",
        name="Mapping",
        asset_type=AssetType.MAPPING,
        mapping_graphs=(EtlGraph(kind=GraphKind.MAPPING, nodes=nodes),),
    )
    package = EtlPackage(
        source_platform=SourcePlatform.INFORMATICA_IDMC,
        source_product="Synthetic IDMC",
        export_id="synthetic",
        assets=(asset,),
    )

    assessment = assess_package_neutral(package)[0]

    assert {(item.operation, item.classification, item.count) for item in assessment.inventory} == {
        ("filter", "manual", 1),
        ("filter", "tabular", 1),
    }
    assert assessment.component_count == 2
    assert assessment.complexity_score == 7
    assert assessment.intrinsic_effort_days == 1.5
    assert assessment.unknown_components == ("filter",)


def test_neutral_assessment_flags_unrecognized_operations() -> None:
    asset = EtlAsset(
        native_id="mapping",
        name="Mapping",
        asset_type=AssetType.MAPPING,
        mapping_graphs=(
            EtlGraph(
                kind=GraphKind.MAPPING,
                nodes=(
                    EtlNode(
                        native_id="custom",
                        name="Unrecognized",
                        operation="unrecognized_custom_task",
                        kind=NodeKind.TRANSFORMATION,
                    ),
                ),
            ),
        ),
    )
    package = EtlPackage(
        source_platform=SourcePlatform.INFORMATICA_IDMC,
        source_product="Synthetic IDMC",
        export_id="synthetic",
        assets=(asset,),
    )

    assessment = assess_package_neutral(package)[0]

    assert assessment.inventory[0].classification == "manual"
    assert assessment.unknown_components == ("unrecognized_custom_task",)
    assert assessment.wave_tier == "Wave 4"


def test_unknown_source_uses_generic_neutral_profile() -> None:
    asset = EtlAsset(native_id="asset", name="Synthetic", asset_type=AssetType.MAPPING)
    package = EtlPackage(
        ir_version=EXTENSIBLE_SOURCE_IR_VERSION,
        source_platform="ssis",
        source_product="Synthetic SSIS",
        export_id="synthetic",
        assets=(asset,),
    )

    assert assess_package_neutral(package)[0].source_platform == "ssis"
    profile = extract_workload_profile(package, asset)
    assert profile.source_platform == "ssis"
    assert profile.profile_kind == "generic"


def test_neutral_rules_fingerprint_is_a_golden_value() -> None:
    # A rule or table edit changes the fingerprint (and therefore every cache key).
    # Update the literal together with NEUTRAL_RULES_VERSION in the same change.
    assert NEUTRAL_RULES_VERSION == "1.4.0"
    assert NEUTRAL_RULES_FINGERPRINT == "e8f96101ac4d"
    assert f"1.4.0+{NEUTRAL_RULES_FINGERPRINT}" == NEUTRAL_ASSESSMENT_VERSION


@pytest.mark.parametrize(
    ("operation", "has_issues", "expected"),
    [
        ("ControlContainer", False, "orchestration"),
        ("Container", False, "neutral"),
        ("Source Qualifier", False, "tabular"),
        ("filter", True, "manual"),
        ("Python", False, "script"),
        ("unrecognized", False, "manual"),
    ],
)
def test_operation_classification_golden_vectors(
    operation: str, has_issues: bool, expected: str
) -> None:
    assert classify_neutral_operation(operation, has_issues=has_issues) == expected


def test_inspect_evidence_isolates_malformed_workflows(tmp_path: Path) -> None:
    from etl_portfolio_assessment.service.application import PortfolioAssessmentApplication

    sample = Path(__file__).parents[3] / "alteryx-workflows" / "02_low_west_sample.yxmd"
    (tmp_path / "good.yxmd").write_bytes(sample.read_bytes())
    (tmp_path / "broken.yxmd").write_text("<AlteryxDocument><broken", encoding="utf-8")

    evidence = PortfolioAssessmentApplication().inspect_evidence(tmp_path)

    assert len(evidence) == 2
    parsed = [item for item in evidence if item.parse_status == "parsed"]
    failed = [item for item in evidence if item.parse_status == "failed"]
    assert len(parsed) == 1
    assert parsed[0].workflow_path.startswith("good.yxmd")
    assert len(failed) == 1
    assert failed[0].workflow_path == "broken.yxmd"
    assert failed[0].findings



def test_workflow_evidence_reads_once_and_matches_full_tree_projection(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from defusedxml import ElementTree

    from etl_migration_core.sources.alteryx.graph import _canvas_element
    from etl_portfolio_assessment.evidence.extractor import safe_text, workflow_evidence

    samples = sorted((Path(__file__).parents[3] / "alteryx-workflows").glob("*.yxmd"))
    assert samples
    with monkeypatch.context() as patch:
        patch.setattr(
            Path, "read_bytes", lambda self: pytest.fail("evidence must use a bounded read")
        )
        evidence = [workflow_evidence(path, path.name, index) for index, path in enumerate(samples)]

    for path, item in zip(samples, evidence, strict=True):
        root = ElementTree.fromstring(path.read_bytes(), forbid_dtd=True)
        for element in root.iter():
            element.tag = element.tag.rsplit("}", 1)[-1]
        parents = {child: parent for parent in root.iter() for child in parent}
        description = root.find("MetaInfo/Description")
        assert item.purpose == (
            safe_text(description.text) if description is not None and description.text else None
        )
        assert item.source_version == (safe_text(root.get("yxmdVer", ""), 100) or None)
        included = {node.id for node in item.nodes}
        expected = []
        for connection in root.findall(".//Connection"):
            origin, destination = connection.find("Origin"), connection.find("Destination")
            if not _canvas_element(connection, parents) or origin is None or destination is None:
                continue
            if origin.get("ToolID") in included and destination.get("ToolID") in included:
                expected.append(
                    (
                        origin.get("ToolID"),
                        destination.get("ToolID"),
                        safe_text(origin.get("Connection", ""), 100),
                        safe_text(destination.get("Connection", ""), 100),
                    )
                )
        assert [
            (edge.source, edge.target, edge.source_anchor, edge.target_anchor)
            for edge in item.edges
        ] == expected[:1000]


def _estate_with_exploding_parser(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    from etl_migration_core.sources.registry import SourceAdapterRegistry

    sample = Path(__file__).parents[3] / "alteryx-workflows" / "02_low_west_sample.yxmd"
    (tmp_path / "good.yxmd").write_bytes(sample.read_bytes())
    (tmp_path / "bad.yxmd").write_bytes(sample.read_bytes() + b"\n")
    original = SourceAdapterRegistry.parse

    def parse(self: SourceAdapterRegistry, path: Path, match: object) -> EtlPackage:
        if match.display_path == "bad.yxmd":  # type: ignore[attr-defined]
            raise RuntimeError("engine exploded password=hunter2")
        return original(self, path, match)  # type: ignore[arg-type]

    monkeypatch.setattr(SourceAdapterRegistry, "parse", parse)
    return tmp_path


def test_unexpected_workflow_faults_are_isolated_and_sanitized(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    estate = _estate_with_exploding_parser(tmp_path, monkeypatch)
    app = PortfolioAssessmentApplication()

    result = app.assess_neutral(estate)

    assert result.failed_count == 1
    assert result.failures == [
        "bad.yxmd: unexpected RuntimeError: engine exploded password=[redacted]"
    ]
    assert [item.path.split("!")[0] for item in result.assessments] == ["good.yxmd"]
    evidence = {item.workflow_path.split("!")[0]: item for item in app.inspect_evidence(estate)}
    assert evidence["good.yxmd"].parse_status == "parsed"
    assert evidence["bad.yxmd"].parse_status == "failed"
    assert evidence["bad.yxmd"].findings == result.failures


def test_stdio_exit_codes_distinguish_workflow_failures_from_crashes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    estate = _estate_with_exploding_parser(tmp_path, monkeypatch)
    assert assess_stdio_main(["assess", str(estate)]) == 1
    assert assess_stdio_main(["evidence", str(estate)]) == 1
    capsys.readouterr()

    def crash(self: PortfolioAssessmentApplication, path: Path) -> object:
        raise RuntimeError("discovery crashed token=abc123")

    monkeypatch.setattr(PortfolioAssessmentApplication, "preview", crash)
    assert assess_stdio_main(["preview", str(estate)]) == 2
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err == "etl-assess: error: RuntimeError: discovery crashed token=[redacted]\n"
