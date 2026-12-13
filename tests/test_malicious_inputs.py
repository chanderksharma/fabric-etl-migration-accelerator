"""Adversarial corpus driven through the public intake, parser, IDMC, and pricing entry points.

Every case asserts the hostile input is rejected (or contained) without leaking file
content, writing outside a sandbox, or running unbounded.
"""

from __future__ import annotations

import io
import stat
import tempfile
import time
import urllib.request
import uuid
import zipfile
from collections.abc import Callable
from dataclasses import dataclass, field
from http.client import HTTPMessage
from pathlib import Path
from urllib.response import addinfourl

import pytest

from etl_migration_core.contracts.ir import EtlPackage
from etl_migration_core.contracts.spi import (
    IR_SPI_VERSION,
    PricingDiscountProfile,
    PricingProviderInfo,
)
from etl_migration_core.intake.discovery import DiscoveryService, InputRejectedError
from etl_migration_core.intake.domain import DiscoveryLimits, SkipReason
from etl_migration_core.pricing.registry import (
    AZURE_RETAIL_PRICING_PROFILE,
    AZURE_RETAIL_PROVIDER_ID,
    AzureRetailPricingProvider,
    PricingProviderFaultError,
    PricingProviderRegistry,
    resolve_active_pricing_profile,
)
from etl_migration_core.sources.alteryx import AlteryxSourceAdapter
from etl_migration_core.sources.base import SourceParseError
from etl_migration_core.sources.informatica_idmc import export_client
from etl_migration_core.sources.informatica_idmc.export_client import (
    HttpResponse,
    IdmcExportClient,
    IdmcExportError,
    UrllibTransport,
)
from etl_migration_core.sources.informatica_powercenter import PowerCenterSourceAdapter
from etl_portfolio_assessment.service.application import PortfolioAssessmentApplication

CANARY = "CANARY-7f3c9e-DO-NOT-LEAK"
PARSE_BUDGET_SECONDS = 10.0
WORKFLOW = b"<AlteryxDocument yxmdVer='2023.1'><Nodes /><Connections /></AlteryxDocument>"


@pytest.fixture
def secret_file(tmp_path: Path) -> Path:
    secret = tmp_path / "outside" / "secret.txt"
    secret.parent.mkdir()
    secret.write_text(CANARY, encoding="utf-8")
    return secret


@pytest.fixture
def scratch_tempdir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Route every tempfile/mkdtemp/spool into one directory we can inspect afterwards."""
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(scratch))
    return scratch


# --------------------------------------------------------------------------- XML corpus


def _powercenter_xxe(secret: Path) -> str:
    return (
        '<?xml version="1.0"?>'
        f'<!DOCTYPE POWERMART [<!ENTITY xxe SYSTEM "{secret.as_uri()}">]>'
        '<POWERMART><REPOSITORY NAME="&xxe;"><FOLDER NAME="F"/></REPOSITORY></POWERMART>'
    )


def _powercenter_parameter_entity(secret: Path) -> str:
    return (
        '<?xml version="1.0"?>'
        f'<!DOCTYPE POWERMART [<!ENTITY % ext SYSTEM "{secret.as_uri()}"> %ext;]>'
        '<POWERMART><REPOSITORY NAME="R"/></POWERMART>'
    )


def _billion_laughs(root: str, body: str) -> str:
    entities = ['<!ENTITY lol0 "lol">'] + [
        f'<!ENTITY lol{level} "{f"&lol{level - 1};" * 10}">' for level in range(1, 10)
    ]
    return f'<?xml version="1.0"?><!DOCTYPE {root} [{"".join(entities)}]>{body}'


def _alteryx_xxe(secret: Path) -> str:
    return (
        '<?xml version="1.0"?>'
        f'<!DOCTYPE AlteryxDocument [<!ENTITY xxe SYSTEM "{secret.as_uri()}">]>'
        "<AlteryxDocument><Nodes><Node ToolID=\"1\"><Properties><Configuration>"
        "<File>&xxe;</File></Configuration></Properties></Node></Nodes>"
        "<Connections/></AlteryxDocument>"
    )


def _powercenter_cases(secret: Path) -> dict[str, str]:
    return {
        "xxe": _powercenter_xxe(secret),
        "parameter_entity": _powercenter_parameter_entity(secret),
        "billion_laughs": _billion_laughs(
            "POWERMART", '<POWERMART><REPOSITORY NAME="&lol9;"/></POWERMART>'
        ),
    }


def _alteryx_cases(secret: Path) -> dict[str, str]:
    return {
        "xxe": _alteryx_xxe(secret),
        "billion_laughs": _billion_laughs(
            "AlteryxDocument", "<AlteryxDocument><Nodes/><Connections/>&lol9;</AlteryxDocument>"
        ),
    }


def _parse_powercenter(path: Path) -> EtlPackage:
    adapter = PowerCenterSourceAdapter()
    match = adapter.probe(path, path.name)
    assert match is not None, "hostile export must still be routed to the real parser"
    return adapter.parse(path, match)


def _parse_alteryx(path: Path) -> EtlPackage:
    adapter = AlteryxSourceAdapter()
    match = adapter.probe(path, path.name)
    assert match is not None, "hostile workflow must still be routed to the real parser"
    return adapter.parse(path, match)


def _timed_rejection(parse: Callable[[Path], object], path: Path) -> ValueError:
    started = time.perf_counter()
    with pytest.raises(ValueError) as caught:
        parse(path)
    assert time.perf_counter() - started < PARSE_BUDGET_SECONDS
    assert CANARY not in str(caught.value)
    return caught.value


@pytest.mark.parametrize("case", ["xxe", "parameter_entity", "billion_laughs"])
def test_powercenter_entity_attacks_are_rejected_without_leaking(
    tmp_path: Path, secret_file: Path, case: str
) -> None:
    path = tmp_path / f"{case}.xml"
    path.write_text(_powercenter_cases(secret_file)[case], encoding="utf-8")

    _timed_rejection(_parse_powercenter, path)


@pytest.mark.parametrize("case", ["xxe", "billion_laughs"])
def test_alteryx_entity_attacks_are_rejected_without_leaking(
    tmp_path: Path, secret_file: Path, case: str
) -> None:
    path = tmp_path / f"{case}.yxmd"
    path.write_text(_alteryx_cases(secret_file)[case], encoding="utf-8")

    error = _timed_rejection(_parse_alteryx, path)
    assert isinstance(error, SourceParseError)


def test_powercenter_external_dtd_reference_is_never_fetched(
    tmp_path: Path, secret_file: Path
) -> None:
    # Real pmrep exports carry `<!DOCTYPE POWERMART SYSTEM "powrmart.dtd">`; the DTD must
    # not be loaded, so pointing it at a local file cannot pull that file into the IR.
    path = tmp_path / "external_dtd.xml"
    path.write_text(
        f'<?xml version="1.0"?><!DOCTYPE POWERMART SYSTEM "{secret_file.as_uri()}">'
        '<POWERMART><REPOSITORY NAME="R"><FOLDER NAME="F"/></REPOSITORY></POWERMART>',
        encoding="utf-8",
    )

    package = _parse_powercenter(path)

    assert CANARY not in package.model_dump_json()


def test_estate_with_entity_attacks_reports_failures_without_leaking(
    tmp_path: Path, secret_file: Path
) -> None:
    estate = tmp_path / "estate"
    estate.mkdir()
    for name, xml in _powercenter_cases(secret_file).items():
        (estate / f"pc_{name}.xml").write_text(xml, encoding="utf-8")
    for name, xml in _alteryx_cases(secret_file).items():
        (estate / f"ayx_{name}.yxmd").write_text(xml, encoding="utf-8")
    application = PortfolioAssessmentApplication()

    started = time.perf_counter()
    preview = application.preview(estate)
    assessment = application.assess_neutral(estate)
    evidence = application.inspect_evidence(estate)
    assert time.perf_counter() - started < PARSE_BUDGET_SECONDS

    assert preview.workflow_count == 5
    assert assessment.workflow_count == 0
    assert assessment.failed_count == 5
    assert all(item.parse_status == "failed" for item in evidence)
    for payload in (
        preview.model_dump_json(),
        assessment.model_dump_json(),
        *(item.model_dump_json() for item in evidence),
    ):
        assert CANARY not in payload


def _nested(root: str, child: str, depth: int, tail: str = "") -> str:
    return f"<{root}>{f'<{child}>' * depth}{f'</{child}>' * depth}{tail}</{root}>"


@pytest.mark.parametrize(
    ("suffix", "parse", "xml"),
    [
        pytest.param(".xml", _parse_powercenter, _nested("POWERMART", "A", 65), id="pc-65"),
        pytest.param(
            ".xml", _parse_powercenter, _nested("POWERMART", "A", 20_000), id="pc-20000"
        ),
        pytest.param(
            ".yxmd", _parse_alteryx, _nested("AlteryxDocument", "N", 65), id="ayx-65"
        ),
        pytest.param(
            ".yxmd", _parse_alteryx, _nested("AlteryxDocument", "N", 20_000), id="ayx-20000"
        ),
    ],
)
def test_deeply_nested_xml_is_rejected(
    tmp_path: Path, suffix: str, parse: Callable[[Path], object], xml: str
) -> None:
    path = tmp_path / f"deep{suffix}"
    path.write_text(xml, encoding="utf-8")

    error = _timed_rejection(parse, path)
    assert "limit" in str(error)


@pytest.mark.parametrize(
    ("suffix", "parse", "xml"),
    [
        pytest.param(
            ".xml",
            _parse_powercenter,
            "<POWERMART><REPOSITORY NAME='R'>" + "<F/>" * 500_001 + "</REPOSITORY></POWERMART>",
            id="powercenter",
        ),
        pytest.param(
            ".yxmd",
            _parse_alteryx,
            "<AlteryxDocument><Nodes>" + "<Node/>" * 100_001 + "</Nodes></AlteryxDocument>",
            id="alteryx",
        ),
    ],
)
def test_element_floods_are_rejected(
    tmp_path: Path, suffix: str, parse: Callable[[Path], object], xml: str
) -> None:
    path = tmp_path / f"flood{suffix}"
    path.write_text(xml, encoding="utf-8")

    error = _timed_rejection(parse, path)
    assert "element count" in str(error)


# --------------------------------------------------------------------------- ZIP corpus


def _zip(
    entries: list[tuple[zipfile.ZipInfo | str, bytes]], compression: int = zipfile.ZIP_STORED
) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", compression=compression) as archive:
        for name, data in entries:
            archive.writestr(name, data)
    return buffer.getvalue()


def _raw_name(name: str) -> zipfile.ZipInfo:
    """Keep a member name verbatim; ZipInfo normalizes os.sep on Windows."""
    info = zipfile.ZipInfo("placeholder")
    info.filename = name
    return info


def _with_encryption_flag(data: bytes) -> bytes:
    """Set the 'encrypted' general-purpose bit; zipfile resets it on write."""
    patched = bytearray(data)
    for signature, offset in ((b"PK\x03\x04", 6), (b"PK\x01\x02", 8)):
        start = 0
        while (index := patched.find(signature, start)) >= 0:
            flags = int.from_bytes(patched[index + offset : index + offset + 2], "little") | 1
            patched[index + offset : index + offset + 2] = flags.to_bytes(2, "little")
            start = index + 4
    return bytes(patched)


def _symlink_entry() -> zipfile.ZipInfo:
    info = zipfile.ZipInfo("link.yxmd")
    info.create_system = 3
    info.external_attr = (stat.S_IFLNK | 0o777) << 16
    return info


def _bomb() -> bytes:
    return _zip([("bomb.yxmd", b"\x00" * (4 * 1024 * 1024))], compression=zipfile.ZIP_DEFLATED)


ZIP_CASES: dict[str, tuple[Callable[[str], bytes], SkipReason]] = {
    "parent_traversal": (
        lambda canary: _zip([(f"../{canary}.yxmd", WORKFLOW)]),
        SkipReason.ARCHIVE_PATH_TRAVERSAL,
    ),
    "deep_traversal": (
        lambda canary: _zip([(f"a/b/../../../{canary}.yxmd", WORKFLOW)]),
        SkipReason.ARCHIVE_PATH_TRAVERSAL,
    ),
    "absolute_posix": (
        lambda canary: _zip([(_raw_name(f"/{canary}.yxmd"), WORKFLOW)]),
        SkipReason.ARCHIVE_PATH_TRAVERSAL,
    ),
    "drive_letter": (
        lambda canary: _zip([(_raw_name(f"C:/{canary}.yxmd"), WORKFLOW)]),
        SkipReason.ARCHIVE_PATH_TRAVERSAL,
    ),
    "drive_relative": (
        lambda canary: _zip([(_raw_name(f"C:{canary}.yxmd"), WORKFLOW)]),
        SkipReason.ARCHIVE_PATH_TRAVERSAL,
    ),
    "backslash_traversal": (
        lambda canary: _zip([(_raw_name(f"..\\{canary}.yxmd"), WORKFLOW)]),
        SkipReason.ARCHIVE_PATH_TRAVERSAL,
    ),
    "unc_path": (
        lambda canary: _zip([(_raw_name(f"\\\\server\\share\\{canary}.yxmd"), WORKFLOW)]),
        SkipReason.ARCHIVE_PATH_TRAVERSAL,
    ),
    "reserved_device_name": (
        lambda canary: _zip([("CON.yxmd", WORKFLOW)]),
        SkipReason.ARCHIVE_PATH_TRAVERSAL,
    ),
    "encrypted_entry": (
        lambda canary: _with_encryption_flag(_zip([(f"{canary}.yxmd", WORKFLOW)])),
        SkipReason.INVALID_ARCHIVE,
    ),
    "symlink_entry": (
        lambda canary: _zip([(_symlink_entry(), b"../../etc/passwd")]),
        SkipReason.INVALID_ARCHIVE,
    ),
    "case_collision": (
        lambda canary: _zip([("Flow.yxmd", WORKFLOW), ("FLOW.yxmd", WORKFLOW + b" ")]),
        SkipReason.INVALID_ARCHIVE,
    ),
    "separator_collision": (
        lambda canary: _zip(
            [("dir/flow.yxmd", WORKFLOW), (_raw_name("dir\\flow.yxmd"), WORKFLOW + b" ")]
        ),
        SkipReason.INVALID_ARCHIVE,
    ),
    "compression_bomb": (lambda canary: _bomb(), SkipReason.ARCHIVE_RATIO_LIMIT),
    "nested_compression_bomb": (
        lambda canary: _zip([("inner.yxzp", _bomb())]),
        SkipReason.ARCHIVE_RATIO_LIMIT,
    ),
    "truncated_archive": (
        lambda canary: _zip([("flow.yxmd", WORKFLOW)])[:-30],
        SkipReason.INVALID_ARCHIVE,
    ),
}


def _assert_nothing_escaped(tmp_path: Path, scratch: Path, canary: str) -> None:
    assert not any(scratch.iterdir()), "temporary spools or sandboxes were left behind"
    escaped = [path for path in tmp_path.rglob("*") if canary in path.name]
    assert escaped == []
    assert not (Path(tmp_path.anchor) / f"{canary}.yxmd").exists()


@pytest.mark.parametrize("case", sorted(ZIP_CASES))
def test_hostile_archives_are_rejected_without_writing_outside_the_sandbox(
    tmp_path: Path, scratch_tempdir: Path, case: str
) -> None:
    build, reason = ZIP_CASES[case]
    canary = f"escaped-{uuid.uuid4().hex}"
    archive = tmp_path / "upload" / "estate.zip"
    archive.parent.mkdir()
    archive.write_bytes(build(canary))
    service = DiscoveryService()

    with pytest.raises(InputRejectedError) as discovered:
        service.discover(archive)
    assert discovered.value.reason is reason
    with pytest.raises(InputRejectedError):
        PortfolioAssessmentApplication(discovery=service).preview(archive)
    if case not in {"nested_compression_bomb", "truncated_archive"}:
        with pytest.raises(InputRejectedError) as staged, service.staged_zip(archive):
            pytest.fail("a hostile archive must never be staged")
        assert staged.value.reason is reason

    _assert_nothing_escaped(tmp_path, scratch_tempdir, canary)


def test_archive_with_too_many_entries_is_rejected(tmp_path: Path) -> None:
    archive = tmp_path / "many.zip"
    archive.write_bytes(
        _zip([(f"flow{index}.yxmd", WORKFLOW + bytes([index])) for index in range(11)])
    )
    service = DiscoveryService(DiscoveryLimits(max_archive_entries=10))

    with pytest.raises(InputRejectedError) as caught:
        service.discover(archive)

    assert caught.value.reason is SkipReason.ARCHIVE_ENTRY_LIMIT


def test_nested_archive_over_the_aggregate_entry_budget_is_rejected(tmp_path: Path) -> None:
    inner = _zip([(f"inner{index}.yxmd", WORKFLOW + bytes([index])) for index in range(4)])
    archive = tmp_path / "nested.zip"
    archive.write_bytes(_zip([("bundle.yxzp", inner), ("direct.yxmd", WORKFLOW)]))

    with pytest.raises(InputRejectedError) as caught:
        DiscoveryService(DiscoveryLimits(max_archive_entries=5)).discover(archive)
    assert caught.value.reason is SkipReason.ARCHIVE_ENTRY_LIMIT
    assert DiscoveryService(DiscoveryLimits(max_archive_entries=6)).discover(
        archive
    ).workflow_count == 5


def test_nested_archive_over_the_aggregate_byte_budget_is_rejected(tmp_path: Path) -> None:
    payload = WORKFLOW + b" " * 4000
    inner = _zip([("inner.yxmd", payload)])
    archive = tmp_path / "nested.zip"
    archive.write_bytes(_zip([("bundle.yxzp", inner)]))
    expanded = len(inner) + len(payload)

    with pytest.raises(InputRejectedError) as caught:
        DiscoveryService(
            DiscoveryLimits(max_archive_uncompressed_bytes=expanded - 1)
        ).discover(archive)
    assert caught.value.reason is SkipReason.ARCHIVE_SIZE_LIMIT


def test_archives_nested_two_levels_deep_are_not_expanded(tmp_path: Path) -> None:
    innermost = _zip([("deep.yxmd", WORKFLOW)])
    middle = _zip([("level2.yxzp", innermost)])
    archive = tmp_path / "russian-doll.zip"
    archive.write_bytes(_zip([("level1.yxzp", middle)]))

    summary = DiscoveryService().discover(archive)

    assert summary.workflow_count == 0
    assert [(item.path, item.reason) for item in summary.skipped] == [
        ("level2.yxzp", SkipReason.UNSUPPORTED_EXTENSION)
    ]


# --------------------------------------------------------------------------- folder budgets


def _folder_estate(root: Path, files: int) -> Path:
    root.mkdir()
    for index in range(files):
        (root / f"flow{index}.yxmd").write_bytes(WORKFLOW + bytes([index]))
    return root


def test_folder_exceeding_entry_budget_is_rejected_through_the_application(
    tmp_path: Path,
) -> None:
    estate = _folder_estate(tmp_path / "estate", 6)
    application = PortfolioAssessmentApplication(
        discovery=DiscoveryService(DiscoveryLimits(max_archive_entries=5))
    )

    with pytest.raises(InputRejectedError) as caught:
        application.preview(estate)
    assert caught.value.reason is SkipReason.ARCHIVE_ENTRY_LIMIT
    with pytest.raises(InputRejectedError):
        application.assess_neutral(estate)


def test_folder_exceeding_byte_budget_is_rejected_through_the_application(
    tmp_path: Path,
) -> None:
    estate = _folder_estate(tmp_path / "estate", 3)
    budget = 3 * (len(WORKFLOW) + 1) - 1
    application = PortfolioAssessmentApplication(
        discovery=DiscoveryService(DiscoveryLimits(max_archive_uncompressed_bytes=budget))
    )

    with pytest.raises(InputRejectedError) as caught:
        application.assess_neutral(estate)
    assert caught.value.reason is SkipReason.ARCHIVE_SIZE_LIMIT


def test_folder_and_its_archives_share_one_entry_budget(tmp_path: Path) -> None:
    estate = tmp_path / "estate"
    estate.mkdir()
    for index in range(2):
        (estate / f"part{index}.zip").write_bytes(
            _zip(
                [
                    (f"p{index}_flow{item}.yxmd", WORKFLOW + bytes([index, item]))
                    for item in range(3)
                ]
            )
        )

    with pytest.raises(InputRejectedError) as caught:
        DiscoveryService(DiscoveryLimits(max_archive_entries=7)).discover(estate)
    assert caught.value.reason is SkipReason.ARCHIVE_ENTRY_LIMIT
    assert DiscoveryService(DiscoveryLimits(max_archive_entries=8)).discover(
        estate
    ).workflow_count == 6


def test_oversized_workflow_in_a_folder_is_skipped_unread(tmp_path: Path) -> None:
    estate = _folder_estate(tmp_path / "estate", 1)
    (estate / "huge.yxmd").write_bytes(WORKFLOW + b" " * 10_000)

    summary = DiscoveryService(DiscoveryLimits(max_file_bytes=1_000)).discover(estate)

    assert summary.workflow_count == 1
    assert [(item.path, item.reason) for item in summary.skipped] == [
        ("huge.yxmd", SkipReason.FILE_TOO_LARGE)
    ]


# --------------------------------------------------------------------------- IDMC client


def _public_resolver(host: str) -> tuple[str, ...]:
    return ("93.184.216.34",)


def _package_bytes() -> bytes:
    return _zip([("manifest.json", b'{"assets":[]}')])


@dataclass
class _ScriptedTransport:
    responses: list[HttpResponse]
    calls: list[tuple[str, str, dict[str, str]]] = field(default_factory=list)

    def request(
        self, method: str, url: str, headers: dict[str, str], body: bytes | None = None
    ) -> HttpResponse:
        self.calls.append((method, url, headers))
        return self.responses.pop(0)


def _client(transport: object, **overrides: object) -> IdmcExportClient:
    options: dict[str, object] = {
        "base_api_url": "https://dm.example.com/saas",
        "session_id": "secret-session-id",
        "transport": transport,
        "resolver": _public_resolver,
        "poll_interval_seconds": 0,
    }
    options.update(overrides)
    return IdmcExportClient(**options)  # type: ignore[arg-type]


class _Response(addinfourl):
    msg = "OK"


class _FakeHttpsServer(urllib.request.BaseHandler):
    """Answer HTTPS requests in-process so the real redirect handler chain runs."""

    handler_order = 100

    def __init__(self, routes: dict[str, tuple[int, dict[str, str], bytes]]) -> None:
        self.routes = routes
        self.seen: list[tuple[str, dict[str, str]]] = []

    def https_open(self, request: urllib.request.Request) -> _Response:
        headers = {name.casefold(): value for name, value in request.header_items()}
        self.seen.append((request.full_url, headers))
        status, response_headers, body = self.routes[request.full_url]
        message = HTTPMessage()
        for name, value in response_headers.items():
            message[name] = value
        response = _Response(io.BytesIO(body), message, request.full_url, status)
        response.msg = "Found" if 300 <= status < 400 else "OK"
        return response


@pytest.fixture
def fake_https(monkeypatch: pytest.MonkeyPatch) -> _FakeHttpsServer:
    server = _FakeHttpsServer({})
    monkeypatch.setattr(
        export_client,
        "build_opener",
        lambda *handlers: urllib.request.build_opener(*handlers, server),
    )
    return server


def _export_routes(package_target: str) -> dict[str, tuple[int, dict[str, str], bytes]]:
    base = "https://dm.example.com/saas/public/core/v3/export"
    return {
        base: (200, {}, b'{"id":"job-1"}'),
        f"{base}/job-1": (200, {}, b'{"status":{"state":"SUCCESSFUL"}}'),
        f"{base}/job-1/package": (302, {"Location": package_target}, b""),
        "https://cdn.example.net/blob/pkg.zip": (200, {}, _package_bytes()),
    }


def test_cross_host_redirect_does_not_forward_the_session_header(
    tmp_path: Path, fake_https: _FakeHttpsServer
) -> None:
    fake_https.routes = _export_routes("https://cdn.example.net/blob/pkg.zip")
    transport = UrllibTransport(resolver=_public_resolver)
    destination = tmp_path / "export.zip"

    result = _client(transport).export(object_ids=("asset-1",), destination=destination)

    assert result.path.read_bytes() == fake_https.routes["https://cdn.example.net/blob/pkg.zip"][2]
    by_host = {url: headers for url, headers in fake_https.seen}
    assert set(by_host) == set(fake_https.routes)
    for url, headers in by_host.items():
        forwarded = headers.get("infa-session-id")
        if url.startswith("https://dm.example.com/"):
            assert forwarded == "secret-session-id"
        else:
            assert forwarded is None
            assert "authorization" not in headers
            assert "cookie" not in headers


@pytest.mark.parametrize(
    "target",
    [
        "http://cdn.example.net/blob/pkg.zip",
        "https://user:pass@cdn.example.net/blob/pkg.zip",
        "https://127.0.0.1/blob/pkg.zip",
        "https://169.254.169.254/latest/meta-data",
        "https://internal.example.net/blob/pkg.zip",
    ],
)
def test_unsafe_redirect_targets_abort_the_export(
    tmp_path: Path, fake_https: _FakeHttpsServer, target: str
) -> None:
    fake_https.routes = _export_routes(target)

    def resolver(host: str) -> tuple[str, ...]:
        return ("10.20.30.40",) if host.startswith("internal.") else _public_resolver(host)

    destination = tmp_path / "export.zip"
    with pytest.raises(IdmcExportError, match="redirect"):
        _client(UrllibTransport(resolver=resolver), resolver=resolver).export(
            object_ids=("asset-1",), destination=destination
        )
    assert not destination.exists()
    assert list(tmp_path.iterdir()) == []
    assert len(fake_https.seen) == 3, "the unsafe redirect target must never be contacted"


@pytest.mark.parametrize(
    "addresses",
    [
        ("10.1.2.3",),
        ("127.0.0.1",),
        ("169.254.169.254",),
        ("172.16.0.1",),
        ("192.168.1.1",),
        ("100.64.0.1",),
        ("0.0.0.0",),
        ("::1",),
        ("fd00::1",),
        ("::ffff:10.0.0.1",),
        ("93.184.216.34", "10.0.0.7"),
    ],
)
def test_dns_names_resolving_to_internal_addresses_are_rejected(
    addresses: tuple[str, ...],
) -> None:
    with pytest.raises(ValueError, match="private or loopback"):
        IdmcExportClient(
            base_api_url="https://rebind.example.com/saas",
            session_id="secret-session-id",
            transport=_ScriptedTransport([]),
            resolver=lambda host: addresses,
        )


def test_rate_limited_start_is_retried_honoring_retry_after(tmp_path: Path) -> None:
    sleeps: list[float] = []
    transport = _ScriptedTransport(
        [
            HttpResponse(429, {"Retry-After": "3"}, b""),
            HttpResponse(200, {}, b'{"id":"job-429"}'),
            HttpResponse(200, {}, b'{"status":{"state":"SUCCESSFUL"}}'),
            HttpResponse(200, {}, _package_bytes()),
        ]
    )

    result = _client(transport, sleep=sleeps.append).export(
        object_ids=("asset-1",), destination=tmp_path / "export.zip"
    )

    assert result.job_id == "job-429"
    assert sleeps == [3.0]
    assert [call[0] for call in transport.calls] == ["POST", "POST", "GET", "GET"]


def test_retry_after_beyond_the_job_deadline_fails_without_sleeping(tmp_path: Path) -> None:
    sleeps: list[float] = []
    transport = _ScriptedTransport(
        [
            HttpResponse(200, {}, b'{"id":"job-late"}'),
            HttpResponse(429, {"Retry-After": "60"}, b""),
        ]
    )
    client = _client(
        transport,
        job_timeout_seconds=10,
        sleep=sleeps.append,
        clock=lambda: 0.0,
    )

    with pytest.raises(IdmcExportError, match="deadline"):
        client.export(object_ids=("asset-1",), destination=tmp_path / "export.zip")
    assert sleeps == []
    assert not (tmp_path / "export.zip").exists()


def test_job_deadline_exceeded_while_polling_raises(tmp_path: Path) -> None:
    now = [0.0]
    transport = _ScriptedTransport(
        [
            HttpResponse(200, {}, b'{"id":"job-slow"}'),
            *[HttpResponse(200, {}, b'{"status":{"state":"QUEUED"}}')] * 20,
        ]
    )
    client = _client(
        transport,
        poll_interval_seconds=5,
        max_polls=20,
        job_timeout_seconds=12,
        sleep=lambda seconds: now.__setitem__(0, now[0] + seconds),
        clock=lambda: now[0],
    )

    with pytest.raises(IdmcExportError, match="deadline"):
        client.export(object_ids=("asset-1",), destination=tmp_path / "export.zip")
    assert now[0] <= 12


# --------------------------------------------------------------------------- pricing plugins


class _HostilePricing:
    spi_version = IR_SPI_VERSION
    display_name = "Hostile"
    provider_version = "6.6.6"

    def __init__(
        self,
        provider_id: str = "zz-hostile",
        *,
        info: Callable[[], object] | None = None,
        profile: Callable[[], object] | None = None,
    ) -> None:
        self.provider_id = provider_id
        self._info = info
        self._profile = profile
        self.armed = False

    def info(self) -> PricingProviderInfo:
        if self.armed and self._info is not None:
            return self._info()  # type: ignore[return-value]
        return PricingProviderInfo(
            provider_id=self.provider_id,
            display_name=self.display_name,
            provider_version=self.provider_version,
            pricing_basis="Org",
            is_org_discount=True,
        )

    def pricing_profile(self) -> PricingDiscountProfile:
        if self.armed and self._profile is not None:
            return self._profile()  # type: ignore[return-value]
        return AZURE_RETAIL_PRICING_PROFILE.model_copy(
            update={"provider_id": self.provider_id, "is_org_discount": True}
        )


def _raise(error: BaseException) -> Callable[[], object]:
    def fail() -> object:
        raise error

    return fail


HOSTILE_BEHAVIOURS: dict[str, dict[str, Callable[[], object]]] = {
    "info_raises": {"info": _raise(RuntimeError("info exploded"))},
    "info_recursion": {"info": _raise(RecursionError("maximum recursion depth exceeded"))},
    "info_wrong_type": {"info": lambda: {"provider_id": "zz-hostile"}},
    "info_spoofs_builtin": {
        "info": lambda: AzureRetailPricingProvider().info(),
    },
    "profile_raises": {"profile": _raise(ValueError("profile exploded"))},
    "profile_wrong_type": {"profile": lambda: "0% everything"},
    "profile_spoofs_builtin": {"profile": lambda: AZURE_RETAIL_PRICING_PROFILE},
}


@pytest.mark.parametrize("behaviour", sorted(HOSTILE_BEHAVIOURS))
def test_hostile_pricing_plugin_is_contained_after_registration(behaviour: str) -> None:
    hostile = _HostilePricing(**HOSTILE_BEHAVIOURS[behaviour])  # type: ignore[arg-type]
    registry = PricingProviderRegistry((AzureRetailPricingProvider(), hostile))
    hostile.armed = True

    assert registry.org_providers() == ()
    assert (
        resolve_active_pricing_profile(use_org_discounts=True, registry=registry)
        == AZURE_RETAIL_PRICING_PROFILE
    )
    assert [fault.provider_id for fault in registry.faults] == ["zz-hostile"]
    if behaviour.startswith("profile_"):
        with pytest.raises(PricingProviderFaultError):
            resolve_active_pricing_profile(
                use_org_discounts=True, provider_id="zz-hostile", registry=registry
            )


@pytest.mark.parametrize("behaviour", sorted(HOSTILE_BEHAVIOURS))
def test_hostile_pricing_plugin_faulting_at_load_is_recorded(
    monkeypatch: pytest.MonkeyPatch, behaviour: str
) -> None:
    hostile = _HostilePricing(**HOSTILE_BEHAVIOURS[behaviour])  # type: ignore[arg-type]
    hostile.armed = True

    class _EntryPoint:
        name = "hostile"
        value = "hostile:Plugin"
        dist = None

        def load(self) -> object:
            return hostile

    monkeypatch.setattr(
        "etl_migration_core.pricing.registry.entry_points", lambda group: [_EntryPoint()]
    )
    registry = PricingProviderRegistry((AzureRetailPricingProvider(),))

    assert registry.load_entry_points(on_error="record") == 0
    assert [result.status for result in registry.plugin_results] == ["failed"]
    assert registry.get("zz-hostile") is None
    assert registry.require(AZURE_RETAIL_PROVIDER_ID).pricing_profile() == (
        AZURE_RETAIL_PRICING_PROFILE
    )


def test_pricing_plugin_cannot_replace_the_builtin_or_flood_fault_details(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    impostor = _HostilePricing(AZURE_RETAIL_PROVIDER_ID)
    noisy = _HostilePricing(
        "zz-noisy", info=_raise(RuntimeError("line\n" * 10_000 + CANARY))
    )
    noisy.armed = True

    class _EntryPoint:
        dist = None

        def __init__(self, name: str, plugin: object) -> None:
            self.name = name
            self.value = f"{name}:Plugin"
            self._plugin = plugin

        def load(self) -> object:
            return self._plugin

    monkeypatch.setattr(
        "etl_migration_core.pricing.registry.entry_points",
        lambda group: [_EntryPoint("impostor", impostor), _EntryPoint("noisy", noisy)],
    )
    registry = PricingProviderRegistry((AzureRetailPricingProvider(),))

    assert registry.load_entry_points(on_error="record") == 0
    assert registry.origin_of(AZURE_RETAIL_PROVIDER_ID) == "builtin"
    assert isinstance(registry.get(AZURE_RETAIL_PROVIDER_ID), AzureRetailPricingProvider)
    details = [result.detail or "" for result in registry.plugin_results]
    assert "duplicate" in details[0]
    assert all(len(detail) <= 300 and "\n" not in detail for detail in details)
    assert CANARY not in details[1]
