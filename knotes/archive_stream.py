# SPDX-License-Identifier: GPL-3.0-only
"""Seekable input for FFmpeg. A pipe cannot seek back from an MP4 index at the end of a movie."""

import contextlib
import http.server
import pathlib
import re
import secrets
import subprocess
import threading
import zipfile
from collections.abc import Iterator
from typing import BinaryIO

from knotes import media_archive, providers, system, transcript
from knotes.language import tr

BLOCK = 256 * 1024
DEMUX = {
    ".mp4": "mov",
    ".mov": "mov",
    ".m4a": "mov",
    ".mkv": "matroska",
    ".webm": "matroska",
    ".wma": "asf",
}


def _send(source: BinaryIO, output: BinaryIO, offset: int, length: int) -> None:
    if offset and isinstance(source, zipfile.ZipExtFile):
        source.seek(offset)
        offset = 0
    while offset or length:
        data = source.read(min(BLOCK, offset or length))
        if not data:
            raise EOFError
        if offset:
            offset -= len(data)
        else:
            output.write(data)
            length -= len(data)


class _Handler(http.server.BaseHTTPRequestHandler):
    timeout = 10

    def log_message(self, *_args: object) -> None:
        pass

    def do_GET(self) -> None:
        server = self.server
        if self.path != server.route:
            self.send_error(404)
            return
        size = server.member.size
        span = self.headers.get("Range", "")
        match = re.fullmatch(r"bytes=(\d+)-(\d*)", span)
        start = int(match[1]) if match else 0
        end = min(size - 1, int(match[2])) if match and match[2] else size - 1
        if start > end:
            self.send_error(416)
            return
        self.send_response(206 if match else 200)
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Length", str(end - start + 1))
        if match:
            self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        self.end_headers()
        try:
            with media_archive.stream(server.file, server.member) as source:
                _send(source, self.wfile, start, end - start + 1)
        except (ConnectionError, TimeoutError):
            return  # FFmpeg closes a range early when it seeks.


class _Source(http.server.HTTPServer):
    allow_reuse_address = False

    def __init__(self, file: pathlib.Path, member: media_archive.Member):
        self.file, self.member = file, member
        self.route = "/" + secrets.token_hex(24)
        self.failed = False
        super().__init__(("127.0.0.1", 0), _Handler)

    def handle_error(self, _request: object, _client_address: object) -> None:
        self.failed = True


@contextlib.contextmanager
def address(file: pathlib.Path, member: media_archive.Member) -> Iterator[str]:
    with _Source(file, member) as server:
        worker = threading.Thread(target=server.serve_forever, args=(0.05,), daemon=True)
        worker.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}{server.route}"
        finally:
            server.shutdown()
            worker.join()
        if server.failed:
            raise providers.ProviderError(tr("Failed to read the recording from the archive."))


def prepare(file: pathlib.Path, folder: pathlib.Path, rate: int) -> None:
    track = folder / "общая.flac"
    with transcript.locked(track):
        if track.exists():
            return
        member = media_archive.selected(file, folder)
        stamp = media_archive.version(file)
        suffix = pathlib.PureWindowsPath(member.name).suffix.lower()
        working = track.with_suffix(".flac.tmp")
        try:
            with address(file, member) as url:
                subprocess.run(
                    [
                        system.ffmpeg(),
                        "-nostdin",
                        "-v",
                        "error",
                        "-y",
                        "-protocol_whitelist",
                        "http,tcp",
                        "-http_proxy",
                        "",
                        "-f",
                        DEMUX.get(suffix, suffix[1:]),
                        "-i",
                        url,
                        "-vn",
                        "-ac",
                        "1",
                        "-ar",
                        str(rate),
                        "-f",
                        "flac",
                        str(working),
                    ],
                    check=True,
                    capture_output=True,
                    creationflags=subprocess.CREATE_NO_WINDOW,
                )
            if media_archive.version(file) != stamp:
                raise providers.ProviderError(tr("The recording in the archive changed. Add the archive again."))
            transcript.replace(working, track)
        except subprocess.CalledProcessError as error:
            raise providers.ProviderError(tr("Failed to read the recording from the archive.")) from error
        finally:
            working.unlink(missing_ok=True)
