# SPDX-License-Identifier: GPL-3.0-only
"""Hand selected screenshots to the requesting MCP process after review in the app."""

import dataclasses
import json
import pathlib
import re
import contextlib
import secrets
import tempfile
import time
import zipfile

from knotes import minutes, privacy, providers, settings, transcript, video_guide
from knotes.language import tr
from knotes.mcp import ToolError

LIFETIME = 7200


@dataclasses.dataclass
class Session:
    directory: tempfile.TemporaryDirectory
    folders: dict[str, pathlib.Path]
    until: float
    seen: set[int] = dataclasses.field(default_factory=set)


_sessions: dict[str, Session] = {}


def _expire() -> None:
    for name in list(_sessions):
        if time.monotonic() > _sessions[name].until or _cancelled(name):
            close(name)


def close(ticket: str) -> None:
    if session := _sessions.pop(ticket, None):
        session.directory.cleanup()


def begin(folders: list[pathlib.Path]) -> str:
    _expire()
    if len(_sessions) >= 8:
        raise ToolError("Закройте предыдущие задания или перезапустите подключение к Узелку.")
    directory = tempfile.TemporaryDirectory(prefix="qgv-" + secrets.token_hex(16) + "-")
    ticket = pathlib.Path(directory.name).name
    index = {privacy.meeting_id(f.name): f for f in folders}
    _sessions[ticket] = Session(directory, index, time.monotonic() + LIFETIME)
    return ticket


def _target(folder: pathlib.Path, total: int) -> pathlib.Path:
    return folder / (video_guide.FILE if total == 1 else video_guide.COMBINED)


def cancel(ticket: str) -> None:
    if not re.fullmatch(r"qgv-[a-f0-9]{32}-[a-z0-9_]{8}", ticket):
        return
    root = pathlib.Path(tempfile.gettempdir()) / ticket
    with contextlib.suppress(OSError):
        if root.is_dir() and not root.is_symlink() and not root.is_junction():
            (root / "cancelled").touch(exist_ok=False)


def _cancelled(ticket: str) -> bool:
    return (pathlib.Path(_sessions[ticket].directory.name) / "cancelled").exists()


def share(ticket: str, chosen: list[video_guide.Frame], digest: bool, expected: str | None = None) -> None:
    root = pathlib.Path(tempfile.gettempdir()) / ticket
    if (
        not re.fullmatch(r"qgv-[a-f0-9]{32}-[a-z0-9_]{8}", ticket)
        or root.parent != pathlib.Path(tempfile.gettempdir())
        or not root.is_dir()
        or root.is_symlink()
        or root.is_junction()
    ):
        raise ToolError("Сеанс помощника завершён.")
    groups: dict[pathlib.Path, list[video_guide.Frame]] = {}
    for frame in chosen:
        groups.setdefault(frame.folder, []).append(frame)
    config = settings.load()
    names = tuple(name for f in groups for name in privacy.people(f, config.my_name, ())) if config.hide_names else ()
    hider = privacy.Hider(names) if config.hide_personal_data else None
    rows = []
    with zipfile.ZipFile(root / "pending.zip", "x") as archive:
        for n, (folder, frames) in enumerate(groups.items(), 1):
            for frame, speech in zip(frames, video_guide._dialogue(folder, frames), strict=True):
                key = len(rows) + 1
                archive.writestr(f"{key}.jpg", frame.jpeg)
                text = "\n".join(speech)
                rows.append(dict(frame=key, video=n, second=frame.second, speech=hider.hide(text) if hider else text))
        data = dict(
            rows=rows,
            order=[privacy.meeting_id(f.name) for f in groups],
            digest=digest,
            prompt=minutes.instruction(video_guide.DEFAULT),
            version=video_guide.version(_target(chosen[0].folder, len(groups))) if expected is None else expected,
        )
        archive.writestr("task.json", json.dumps(data, ensure_ascii=False).encode())
    (root / "pending.zip").replace(root / "approved.zip")


def _read(ticket: str) -> tuple[Session, pathlib.Path, dict]:
    if ticket in _sessions and _cancelled(ticket):
        close(ticket)
        raise ToolError("Предпросмотр отменён или не удалось подготовить видео. Повторите запрос.")
    _expire()
    session = _sessions.get(ticket)
    if not session:
        raise ToolError("Сеанс недоступен. Запросите предпросмотр заново.")
    path = pathlib.Path(session.directory.name) / "approved.zip"
    if not path.is_file():
        raise ToolError("Кадры ещё не переданы. Проверьте выбор в Узелке и нажмите «Передать помощнику».")
    with zipfile.ZipFile(path) as archive:
        data = json.loads(archive.read("task.json"))
    if set(data["order"]) != set(session.folders):
        raise ToolError("Список видео изменился. Повторите предпросмотр.")
    return session, path, data


def task(ticket: str, video: int = 1) -> dict:
    _, _, data = _read(ticket)
    total = len(data["order"])
    if not 1 <= video <= total:
        raise ToolError("Неверный номер видео.")
    return dict(
        instruction=data["prompt"],
        mode="digest" if data["digest"] else "guide",
        videos=total,
        video=video,
        frames=[r for r in data["rows"] if r["video"] == video],
    )


def picture(ticket: str, frame: int) -> bytes:
    session, path, data = _read(ticket)
    if not 1 <= frame <= len(data["rows"]):
        raise ToolError("Нет такого кадра среди переданных.")
    with zipfile.ZipFile(path) as archive:
        jpeg = archive.read(f"{frame}.jpg")
    session.seen.add(frame)
    return jpeg


def save(ticket: str, title: str, summary: str, steps: list[dict]) -> dict:
    session, path, data = _read(ticket)
    if not title.strip() or not summary.strip() or not steps or len(steps) > len(data["rows"]):
        raise ToolError("Нужны заголовок, результат и шаги со ссылками на кадры.")
    folders = [session.folders[key] for key in data["order"]]
    result = []
    previous = 0
    with zipfile.ZipFile(path) as archive:
        for step in steps:
            key = step.get("frame") if isinstance(step, dict) else None
            if type(key) is not int or key <= previous or key not in session.seen:
                raise ToolError("Укажите просмотренные кадры по порядку, без повторов.")
            if not all(isinstance(step.get(k), str) and step[k].strip() for k in ("title", "text")):
                raise ToolError("Для каждого шага заполните title и text.")
            previous = key
            row = data["rows"][key - 1]
            frame = video_guide.Frame(folders[row["video"] - 1], row["second"], archive.read(f"{key}.jpg"))
            prefix = tr("Video {number}", number=row["video"]) + " · " if len(folders) > 1 else ""
            result.append(
                video_guide.Step(
                    prefix + transcript.time(frame.second),
                    step["title"],
                    step["text"],
                    frame,
                    **video_guide.details(step),
                )
            )
    target = _target(folders[0], len(folders))
    try:
        video_guide.store(target, video_guide._document(title, summary, result), data["version"])
    except (providers.ProviderError, FileNotFoundError) as error:
        raise ToolError("Файл изменился после предпросмотра. Повторите выбор.") from error
    close(ticket)
    return {"файл": target.name, "шагов": len(result), "видео": len(folders)}
