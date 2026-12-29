"""Uploads outlast the shared transport's read timeout.

Google answers the last chunk of an app bundle only after it has processed the
file, so a large upload needs a longer timeout than every other call.
"""

from __future__ import annotations

import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from typing import TYPE_CHECKING, Any

import pytest
from google.auth.credentials import AnonymousCredentials
from google_auth_httplib2 import AuthorizedHttp
from googleapiclient.http import HttpRequest, MediaFileUpload, build_http

import play_store_mcp.client as client_module

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path

    from play_store_mcp.client import PlayStoreClient

_SHARED_TIMEOUT = 0.2
_PROCESSING_TIME = 0.6


class _SlowUploadHandler(BaseHTTPRequestHandler):
    """Opens a resumable session at once, then takes its time over the file."""

    def _reply(self, body: bytes = b"", **headers: str) -> None:
        self.send_response(200)
        for name, value in headers.items():
            self.send_header(name, value)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self) -> None:
        self.rfile.read(int(self.headers["Content-Length"]))
        self._reply(Location=f"http://127.0.0.1:{self.server.server_port}/session")  # type: ignore[attr-defined]

    def do_PUT(self) -> None:
        self.rfile.read(int(self.headers["Content-Length"]))
        # conftest stubs time.sleep, so wait on an event instead.
        threading.Event().wait(_PROCESSING_TIME)
        self._reply(b"done")

    def log_message(self, *_args: Any) -> None:
        pass


@pytest.fixture
def server() -> Iterator[HTTPServer]:
    httpd = HTTPServer(("127.0.0.1", 0), _SlowUploadHandler)
    httpd.handle_error = lambda *_args: None  # type: ignore[method-assign]
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    yield httpd
    httpd.shutdown()
    httpd.server_close()


@pytest.fixture
def upload(server: HTTPServer, tmp_path: Path) -> HttpRequest:
    bundle = tmp_path / "app.aab"
    bundle.write_bytes(b"bundle")
    shared = build_http()
    shared.timeout = _SHARED_TIMEOUT
    return HttpRequest(
        AuthorizedHttp(AnonymousCredentials(), http=shared),
        lambda _resp, content: content,
        f"http://127.0.0.1:{server.server_port}/upload",
        method="POST",
        body="",
        headers={},
        resumable=MediaFileUpload(str(bundle), mimetype="application/octet-stream", resumable=True),
    )


def test_upload_outlasts_shared_timeout(client: PlayStoreClient, upload: HttpRequest) -> None:
    assert client._execute(upload) == b"done"
    assert upload.http.timeout == _SHARED_TIMEOUT


def test_upload_timeout_is_bounded(
    client: PlayStoreClient, upload: HttpRequest, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(client_module, "UPLOAD_TIMEOUT", _SHARED_TIMEOUT)
    with pytest.raises(TimeoutError):
        client._execute(upload)
