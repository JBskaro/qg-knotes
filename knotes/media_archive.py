# SPDX-License-Identifier: GPL-3.0-only
"""Index recordings without extracting them. Only a selected member is read for transcription."""

import contextlib
import dataclasses
import datetime
import hashlib
import os
import pathlib
import stat
import subprocess
import zipfile
from collections.abc import Iterator
from typing import BinaryIO

from knotes import catalog, providers, transcript
from knotes.language import tr

FORMATS = {".zip", ".7z", ".rar"}
MAX_RECORDINGS = 5000


@dataclasses.dataclass(frozen=True)
class Member:
    name: str
    size: int
    crc: str


def _seven_zip() -> str:
    for root in ("ProgramW6432", "ProgramFiles", "ProgramFiles(x86)"):
        if base := os.environ.get(root):
            exe = pathlib.Path(base) / "7-Zip" / "7z.exe"
            if exe.is_file():
                return str(exe)
    raise providers.ProviderError(tr("Install 7-Zip to read RAR and 7z archives. ZIP works without it."))


def _external(file: pathlib.Path) -> Iterator[Member]:
    result = subprocess.run(
        [_seven_zip(), "l", "-slt", "-ba", "-sccUTF-8", "--", str(file)],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        timeout=60,
        creationflags=subprocess.CREATE_NO_WINDOW,
    )
    if result.returncode:
        raise providers.ProviderError(tr("Could not read the archive. Check that it is complete and not encrypted."))
    for block in result.stdout.decode("utf-8-sig").replace("\r\n", "\n").split("\n\n"):
        fields = dict(line.split(" = ", 1) for line in block.splitlines() if " = " in line)
        if fields.get("Symbolic Link") or fields.get("Hard Link"):
            continue
        if fields.get("Encrypted") == "+":
            raise providers.ProviderError(tr("Password-protected archives are not supported."))
        if fields.get("Path") and fields.get("Size", "").isdigit() and not fields.get("Attributes", "").startswith("D"):
            yield Member(fields["Path"], int(fields["Size"]), fields.get("CRC", ""))


def _members(file: pathlib.Path) -> Iterator[Member]:
    if file.suffix.lower() != ".zip":
        yield from _external(file)
        return
    with zipfile.ZipFile(file) as archive:
        for item in archive.infolist():
            if item.flag_bits & 1:
                raise providers.ProviderError(tr("Password-protected archives are not supported."))
            if not item.is_dir() and not stat.S_ISLNK(item.external_attr >> 16) and "\x00" not in item.orig_filename:
                yield Member(item.filename, item.file_size, f"{item.CRC:08X}")


def recordings(file: pathlib.Path) -> list[Member]:
    entries = []
    names = set()
    try:
        for member in _members(file):
            path = pathlib.PureWindowsPath(member.name)
            if path.suffix.lower() not in catalog.RECORDING_FILES or not member.size:
                continue
            if (
                not member.name.isprintable()
                or path.anchor
                or ".." in path.parts
                or ":" in member.name
                or member.name.startswith("@")
            ):
                continue
            if path in names or len(entries) >= MAX_RECORDINGS:
                raise providers.ProviderError(tr("The archive has duplicate paths or too many recordings."))
            names.add(path)
            entries.append(member)
    except (subprocess.TimeoutExpired, zipfile.BadZipFile, UnicodeError, ValueError) as error:
        raise providers.ProviderError(
            tr("Could not read the archive. Check that it is complete and not encrypted.")
        ) from error
    if not entries:
        raise providers.ProviderError(tr("No supported recordings found in the archive."))
    return entries


def version(file: pathlib.Path) -> str:
    info = file.stat()
    return f"{info.st_size}:{info.st_mtime_ns}"


def index(file: pathlib.Path, root: pathlib.Path, project: str = "") -> int:
    file = file.resolve()
    stamp = version(file)
    entries = recordings(file)
    root.mkdir(parents=True, exist_ok=True)
    with transcript.locked(root / transcript.SOURCE):
        for member in entries:
            _register(root, file, stamp, member, project)
    return len(entries)


def _key(file: pathlib.Path, stamp: str, member: Member) -> str:
    identity = f"{os.path.normcase(file)}\0{member.name}\0{member.size}\0{member.crc or stamp}"
    return hashlib.sha256(identity.encode()).hexdigest()[:24]


def _register(root: pathlib.Path, file: pathlib.Path, stamp: str, member: Member, project: str) -> None:
    key = _key(file, stamp, member)
    folder = root / f"archive-{key}"
    if folder.exists():
        return
    folder.mkdir()
    title = pathlib.PureWindowsPath(member.name).with_suffix("").as_posix()
    catalog.set_(
        folder,
        title=title,
        project=project,
        started=datetime.datetime.now().isoformat(timespec="seconds"),
        archive=dataclasses.asdict(member),
        версия_источника=key,
    )
    transcript.write_text(folder / transcript.SOURCE, str(file))


def selected(file: pathlib.Path, folder: pathlib.Path) -> Member:
    if not file.is_absolute() or not file.is_file():
        raise providers.ProviderError(tr("Archive not found. Restore it to its original location: {file}", file=file))
    data = catalog.properties(folder)
    stamp = version(file)
    for member in recordings(file):
        if dataclasses.asdict(member) == data.get("архив") and _key(file, stamp, member) == data.get(
            "версия_источника"
        ):
            return member
    raise providers.ProviderError(tr("The recording in the archive changed. Add the archive again."))


@contextlib.contextmanager
def stream(file: pathlib.Path, member: Member) -> Iterator[BinaryIO]:
    if file.suffix.lower() == ".zip":
        with zipfile.ZipFile(file) as archive, archive.open(member.name) as source:
            yield source
        return
    command = [_seven_zip(), "x", "-so", "-spd", "-ssc", "-bsp0", "--", str(file), member.name]
    with subprocess.Popen(
        command,
        stdout=subprocess.PIPE,
        stdin=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        creationflags=subprocess.CREATE_NO_WINDOW,
    ) as task:
        try:
            yield task.stdout
        finally:
            if task.poll() is None:
                task.kill()
