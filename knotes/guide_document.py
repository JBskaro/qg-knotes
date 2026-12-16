# SPDX-License-Identifier: GPL-3.0-only
"""Standalone illustrated guides. No remote scripts or absolute paths."""

import base64
import hashlib
import pathlib
import zipfile
from html import escape
from typing import TYPE_CHECKING

from knotes import catalog, language

if TYPE_CHECKING:
    from knotes.video_guide import Step

ASSETS = pathlib.Path(__file__).with_name("guide_assets")


def _media(folder: pathlib.Path) -> str:
    from knotes.video_guide import source

    file = source(folder)
    if not file:
        return ""
    member = catalog.properties(folder).get("архив") or {}
    name = pathlib.PureWindowsPath(str(member.get("name") or file.name)).name
    attrs = f' data-name="{escape(name)}"'
    if file.suffix.lower() == ".zip" and member and file.is_file():
        try:
            with zipfile.ZipFile(file) as archive:
                item = archive.getinfo(member["name"])
                if item.compress_type == zipfile.ZIP_STORED and not item.flag_bits & 1:
                    attrs += f' data-offset="{item.header_offset}" data-size="{item.file_size}"'
        except (OSError, KeyError, zipfile.BadZipFile):
            pass
    return attrs


def _figure(step: "Step") -> str:
    jpeg = base64.b64encode(step.frame.jpeg).decode("ascii")
    box = ""
    if step.focus:
        x, y, w, h = step.focus
        box = f'<i style="left:{x}%;top:{y}%;width:{w}%;height:{h}%"></i>'
    return f'<figure><img alt="{escape(step.title)}" src="data:image/jpeg;base64,{jpeg}">{box}</figure>'


def render(title: str, summary: str, steps: list["Step"]) -> str:
    ru = language.current() == "ru"
    script = "\n".join((ASSETS / f"{name}.js").read_text("utf8") for name in ("export", "reader"))
    digest = base64.b64encode(hashlib.sha256(script.encode()).digest()).decode()
    css = (ASSETS / "reader.css").read_text("utf8")
    media = {folder: _media(folder) for folder in dict.fromkeys(s.frame.folder for s in steps)}
    nav, body = [], []
    chapter = ""
    for i, step in enumerate(steps, 1):
        if step.chapter and step.chapter != chapter:
            chapter = step.chapter
            nav.append(f"<strong>{escape(chapter)}</strong>")
            body.append(f"<h3>{escape(chapter)}</h3>")
        heading = f"{i}. {escape(step.title)}"
        nav.append(f'<a href="#s{i}">{heading}</a>')
        attrs = media[step.frame.folder]
        body.append(f'<section><div id="s{i}" data-at="{step.frame.second:.3f}"{attrs}>')
        body.append(f"<time>{escape(step.stamp)}</time><h2>{heading}</h2><p>{escape(step.text)}</p>")
        if step.code:
            body.append(f"<pre><code>{escape(step.code)}</code></pre>")
        body.append(_figure(step) + "</div></section>")
    lang = "ru" if ru else "en"
    label = "Содержание" if ru else "Contents"
    return f"""<!doctype html><html lang="{lang}"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; img-src data: blob:; media-src blob:;
style-src 'unsafe-inline'; script-src 'sha256-{digest}'; base-uri 'none'; form-action 'none'">
<title>{escape(title)}</title><style>{css}</style></head>
<body><main><nav><b>{label}</b>{"".join(nav)}</nav><article>
<header><h1>{escape(title)}</h1><p>{escape(summary)}</p></header>
{"".join(body)}</article></main><script type="module">{script}</script></body></html>"""
