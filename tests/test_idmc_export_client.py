"""Bounded IDMC export acquisition tests."""

import io
import json
import socket
import zipfile
from dataclasses import dataclass
from http.client import HTTPMessage
from pathlib import Path
from urllib.request import Request

import pytest

from etl_migration_core.sources.informatica_idmc.export_client import (
    HttpResponse,
    IdmcExportClient,
    IdmcExportError,
    _SafeRedirectHandler,
)


@dataclass
class FakeTransport:
    responses: list[HttpResponse | Exception]

    def __post_init__(self) -> None:
        self.calls: list[tuple[str, str, dict[str, str], bytes | None]] = []

    def request(
        self,
        method: str,
        url: str,
        headers: dict[str, str],
        body: bytes | None = None,
    ) -> HttpResponse:
        self.calls.append((method, url, headers, body))
        item = self.responses.pop(0)
        if isinstance(item, Exception):
            raise item
        return item


def _public_resolver(host: str) -> tuple[str, ...]:
    return ("93.184.216.34",)


def _package_bytes() -> bytes:
    output = io.BytesIO()
    with zipfile.ZipFile(output, "w") as archive:
        archive.writestr("manifest.json", '{"assets":[]}')
    return output.getvalue()


def test_export_client_polls_and_writes_package_atomically(tmp_path: Path) -> None:
    package = _package_bytes()
    transport = FakeTransport(
        [
            HttpResponse(200, {}, b'{"id":"job-1"}'),
            HttpResponse(200, {}, b'{"status":{"state":"IN_PROGRESS"}}'),
            HttpResponse(200, {}, b'{"status":{"state":"SUCCESSFUL"}}'),
            HttpResponse(200, {"Content-Type": "application/zip"}, package),
        ]
    )
    client = IdmcExportClient(
        base_api_url="https://dm.example.com/saas",
        session_id="session-value",
        resolver=_public_resolver,
        transport=transport,
        poll_interval_seconds=0,
        max_polls=3,
    )
    destination = tmp_path / "export.zip"

    result = client.export(
        object_ids=("asset-1", "asset-2"),
        destination=destination,
        job_name="etl-assessment",
    )

    assert result.job_id == "job-1"
    assert result.path == destination
    assert result.size_bytes == len(package)
    assert len(result.sha256) == 64
    assert destination.read_bytes() == package
    request = json.loads(transport.calls[0][3] or b"{}")
    assert request["objects"] == [
        {"id": "asset-1", "includeDependencies": True},
        {"id": "asset-2", "includeDependencies": True},
    ]
    assert all(
        call[2]["INFA-SESSION-ID"] == "session-value"
        for call in transport.calls
    )


def test_export_client_surfaces_terminal_failure_without_package_write(
    tmp_path: Path,
) -> None:
    transport = FakeTransport(
        [
            HttpResponse(200, {}, b'{"id":"job-2"}'),
            HttpResponse(
                200,
                {},
                b'{"status":{"state":"FAILED","message":"Dependency unavailable"}}',
            ),
        ]
    )
    destination = tmp_path / "export.zip"
    client = IdmcExportClient(
        base_api_url="https://dm.example.com/saas",
        session_id="session-value",
        resolver=_public_resolver,
        transport=transport,
        poll_interval_seconds=0,
        max_polls=2,
    )

    with pytest.raises(IdmcExportError, match="Dependency unavailable"):
        client.export(object_ids=("asset-1",), destination=destination)

    assert not destination.exists()


def test_export_client_rejects_untrusted_url_and_invalid_package(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="HTTPS"):
        IdmcExportClient(
            base_api_url="http://dm.example.com/saas",
            session_id="session-value",
            transport=FakeTransport([]),
        )
    client = IdmcExportClient(
        base_api_url="https://dm.example.com/saas",
        session_id="session-value",
        resolver=_public_resolver,
        transport=FakeTransport(
            [
                HttpResponse(200, {}, b'{"id":"job-3"}'),
                HttpResponse(200, {}, b'{"status":{"state":"SUCCESSFUL"}}'),
                HttpResponse(200, {}, b"not-a-zip"),
            ]
        ),
        poll_interval_seconds=0,
    )

    with pytest.raises(IdmcExportError, match="ZIP"):
        client.export(
            object_ids=("asset-1",),
            destination=tmp_path / "export.zip",
        )


def test_export_client_rejects_invalid_job_id_and_private_hosts(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="local host"):
        IdmcExportClient(
            base_api_url="https://localhost/saas",
            session_id="session-value",
            transport=FakeTransport([]),
        )
    with pytest.raises(ValueError, match="private or loopback"):
        IdmcExportClient(
            base_api_url="https://169.254.169.254/saas",
            session_id="session-value",
            transport=FakeTransport([]),
        )
    with pytest.raises(ValueError, match="allowlist"):
        IdmcExportClient(
            base_api_url="https://dm.example.com/saas",
            session_id="session-value",
            resolver=_public_resolver,
            transport=FakeTransport([]),
            allowed_hosts=("allowed.informaticacloud.com",),
        )

    client = IdmcExportClient(
        base_api_url="https://dm.example.com/saas",
        session_id="session-value",
        resolver=_public_resolver,
        transport=FakeTransport([HttpResponse(200, {}, b'{"id":"../admin"}')]),
        poll_interval_seconds=0,
    )
    with pytest.raises(IdmcExportError, match="job ID"):
        client.export(object_ids=("asset-1",), destination=tmp_path / "export.zip")


def test_export_client_rejects_oversized_and_zip_bomb_packages(tmp_path: Path) -> None:
    oversized = _package_bytes()
    client = IdmcExportClient(
        base_api_url="https://dm.example.com/saas",
        session_id="session-value",
        resolver=_public_resolver,
        transport=FakeTransport(
            [
                HttpResponse(200, {}, b'{"id":"job-size"}'),
                HttpResponse(200, {}, b'{"status":{"state":"SUCCESSFUL"}}'),
                HttpResponse(200, {"Content-Type": "application/zip"}, oversized),
            ]
        ),
        poll_interval_seconds=0,
        max_package_bytes=16,
    )
    destination = tmp_path / "oversized.zip"
    with pytest.raises(IdmcExportError, match="size limit"):
        client.export(object_ids=("asset-1",), destination=destination)
    assert not destination.exists()

    bomb_buffer = io.BytesIO()
    with zipfile.ZipFile(bomb_buffer, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("zeros.bin", b"\x00" * (2 * 1024 * 1024))
    bomb_bytes = bomb_buffer.getvalue()
    bomb_client = IdmcExportClient(
        base_api_url="https://dm.example.com/saas",
        session_id="session-value",
        resolver=_public_resolver,
        transport=FakeTransport(
            [
                HttpResponse(200, {}, b'{"id":"job-bomb"}'),
                HttpResponse(200, {}, b'{"status":{"state":"SUCCESSFUL"}}'),
                HttpResponse(200, {"Content-Type": "application/zip"}, bomb_bytes),
            ]
        ),
        poll_interval_seconds=0,
        max_uncompressed_bytes=1024 * 1024,
    )
    bomb_dest = tmp_path / "bomb.zip"
    with pytest.raises(IdmcExportError, match="ZIP"):
        bomb_client.export(object_ids=("asset-1",), destination=bomb_dest)
    assert not bomb_dest.exists()




def _client(transport: FakeTransport, **overrides: object) -> IdmcExportClient:
    options: dict[str, object] = {
        "base_api_url": "https://dm.example.com/saas",
        "session_id": "session-value",
        "transport": transport,
        "resolver": _public_resolver,
        "poll_interval_seconds": 0,
    }
    options.update(overrides)
    return IdmcExportClient(**options)  # type: ignore[arg-type]


def _redirect(handler: _SafeRedirectHandler, origin: str, target: str) -> Request | None:
    request = Request(origin, headers={"INFA-SESSION-ID": "secret-session", "Accept": "x"})
    return handler.redirect_request(request, io.BytesIO(), 302, "Found", HTTPMessage(), target)


def test_redirects_strip_session_cross_origin_and_reject_unsafe_targets() -> None:
    handler = _SafeRedirectHandler(None, _public_resolver)

    same_host = _redirect(
        handler, "https://dm.example.com/saas/a", "https://dm.example.com/saas/b"
    )
    assert same_host is not None
    assert same_host.get_header("Infa-session-id") == "secret-session"

    cross_host = _redirect(handler, "https://dm.example.com/saas/a", "https://cdn.example.net/p")
    assert cross_host is not None
    assert cross_host.get_header("Infa-session-id") is None
    assert cross_host.get_header("Accept") == "x"

    with pytest.raises(IdmcExportError, match="non-HTTPS"):
        _redirect(handler, "https://dm.example.com/a", "http://dm.example.com/b")
    with pytest.raises(IdmcExportError, match="private or loopback"):
        _redirect(handler, "https://dm.example.com/a", "https://169.254.169.254/latest")
    private = _SafeRedirectHandler(None, lambda host: ("10.1.2.3",))
    with pytest.raises(IdmcExportError, match="private or loopback"):
        _redirect(private, "https://dm.example.com/a", "https://internal.example.com/b")
    allowlisted = _SafeRedirectHandler(("dm.example.com",), _public_resolver)
    with pytest.raises(IdmcExportError, match="allowlist"):
        _redirect(allowlisted, "https://dm.example.com/a", "https://evil.example.org/b")


def test_dns_names_resolving_to_private_addresses_are_rejected() -> None:
    def unresolvable(host: str) -> tuple[str, ...]:
        raise socket.gaierror("no such host")

    for resolver, message in (
        (lambda host: ("93.184.216.34", "127.0.0.1"), "private or loopback"),
        (lambda host: ("fe80::1%eth0",), "private or loopback"),
        (unresolvable, "could not be resolved"),
    ):
        with pytest.raises(ValueError, match=message):
            IdmcExportClient(
                base_api_url="https://idmc.example.com/saas",
                session_id="session-value",
                transport=FakeTransport([]),
                resolver=resolver,
            )
    with pytest.raises(ValueError, match="private or loopback"):
        IdmcExportClient(
            base_api_url="https://[::ffff:127.0.0.1]/saas",
            session_id="session-value",
            transport=FakeTransport([]),
        )


def test_get_requests_retry_transient_failures_honoring_capped_retry_after(
    tmp_path: Path,
) -> None:
    sleeps: list[float] = []
    transport = FakeTransport(
        [
            HttpResponse(200, {}, b'{"id":"job-r"}'),
            HttpResponse(503, {}, b"busy"),
            TimeoutError("read timed out"),
            HttpResponse(429, {"retry-after": "7"}, b""),
            HttpResponse(429, {"Retry-After": "9999"}, b""),
            HttpResponse(200, {}, b'{"status":{"state":"SUCCESSFUL"}}'),
            HttpResponse(200, {}, _package_bytes()),
        ]
    )
    client = _client(
        transport,
        max_retries=4,
        backoff_base_seconds=2,
        max_retry_after_seconds=30,
        sleep=sleeps.append,
    )

    result = client.export(object_ids=("asset-1",), destination=tmp_path / "export.zip")

    assert result.job_id == "job-r"
    assert len(sleeps) == 4
    assert 1 <= sleeps[0] <= 2
    assert 2 <= sleeps[1] <= 4
    assert sleeps[2:] == [7, 30]


def test_post_is_not_retried_on_server_errors_and_retries_are_bounded(tmp_path: Path) -> None:
    transport = FakeTransport([HttpResponse(500, {}, b"boom")])
    with pytest.raises(IdmcExportError, match=r"\(500\)"):
        _client(transport, sleep=lambda _: None).export(
            object_ids=("asset-1",), destination=tmp_path / "a.zip"
        )
    assert len(transport.calls) == 1

    exhausted = FakeTransport(
        [HttpResponse(200, {}, b'{"id":"job-x"}'), *[HttpResponse(502, {}, b"")] * 3]
    )
    with pytest.raises(IdmcExportError, match=r"\(502\)"):
        _client(exhausted, max_retries=2, sleep=lambda _: None).export(
            object_ids=("asset-1",), destination=tmp_path / "b.zip"
        )
    assert len(exhausted.calls) == 4


def test_job_deadline_bounds_polling(tmp_path: Path) -> None:
    now = [0.0]

    def sleep(seconds: float) -> None:
        now[0] += seconds

    transport = FakeTransport(
        [
            HttpResponse(200, {}, b'{"id":"job-slow"}'),
            *[HttpResponse(200, {}, b'{"status":{"state":"IN_PROGRESS"}}')] * 10,
        ]
    )
    client = _client(
        transport,
        poll_interval_seconds=4,
        max_polls=10,
        job_timeout_seconds=10,
        sleep=sleep,
        clock=lambda: now[0],
    )
    with pytest.raises(IdmcExportError, match="deadline"):
        client.export(object_ids=("asset-1",), destination=tmp_path / "slow.zip")
    assert len(transport.calls) == 4


def test_error_bodies_are_truncated_and_zip_rejections_explain_why(tmp_path: Path) -> None:
    noisy = FakeTransport([HttpResponse(400, {}, b"x" * 5000)])
    with pytest.raises(IdmcExportError) as caught:
        _client(noisy).export(object_ids=("asset-1",), destination=tmp_path / "n.zip")
    assert str(caught.value).endswith("x" * 200)
    assert "x" * 201 not in str(caught.value)

    traversal = io.BytesIO()
    with zipfile.ZipFile(traversal, "w") as archive:
        archive.writestr("../escape.json", "{}")
    client = _client(
        FakeTransport(
            [
                HttpResponse(200, {}, b'{"id":"job-slip"}'),
                HttpResponse(200, {}, b'{"status":{"state":"SUCCESSFUL"}}'),
                HttpResponse(200, {}, traversal.getvalue()),
            ]
        )
    )
    with pytest.raises(IdmcExportError, match="archive_path_traversal"):
        client.export(object_ids=("asset-1",), destination=tmp_path / "slip.zip")
    assert not (tmp_path / "slip.zip").exists()
