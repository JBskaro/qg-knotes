# SPDX-License-Identifier: GPL-3.0-only
"""Windows OCR runs on local JPEG bytes. Only geometry leaves this module."""

import base64
import itertools
import json
import re
import threading
from collections.abc import Callable

from knotes import privacy, providers
from knotes.language import tr

# Windows PowerShell includes the WinRT bridge even on machines without Python WinRT packages.
OCR = r"""
$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false)
Add-Type -AssemblyName System.Runtime.WindowsRuntime
$asTask = [System.WindowsRuntimeSystemExtensions].GetMethods() | Where-Object {
  $_.Name -eq 'AsTask' -and $_.IsGenericMethod -and $_.GetParameters().Length -eq 1 -and
  $_.GetParameters()[0].ParameterType.Name -eq 'IAsyncOperation' + [char]96 + '1'
} | Select-Object -First 1
function Read-Operation($operation, $type) {
  $task = $asTask.MakeGenericMethod($type).Invoke($null, @($operation))
  return $task.GetAwaiter().GetResult()
}
$ocr = [Windows.Media.Ocr.OcrEngine,Windows.Foundation,ContentType=WindowsRuntime]
$decoder = [Windows.Graphics.Imaging.BitmapDecoder,Windows.Foundation,ContentType=WindowsRuntime]
$bitmap = [Windows.Graphics.Imaging.SoftwareBitmap,Windows.Foundation,ContentType=WindowsRuntime]
$result = [Windows.Media.Ocr.OcrResult,Windows.Foundation,ContentType=WindowsRuntime]
$engines = @($ocr::AvailableRecognizerLanguages | Where-Object { $_.LanguageTag -match '^(ru|en)' } |
  ForEach-Object { $ocr::TryCreateFromLanguage($_) })
if (!$engines.Count) { $engines = @($ocr::TryCreateFromUserProfileLanguages()) }
while ($null -ne ($line = [Console]::ReadLine())) {
  $stream = [Windows.Storage.Streams.InMemoryRandomAccessStream,Windows.Foundation,ContentType=WindowsRuntime]::new()
  $writer = [Windows.Storage.Streams.DataWriter,Windows.Foundation,ContentType=WindowsRuntime]::new($stream)
  $writer.WriteBytes([Convert]::FromBase64String($line))
  $null = Read-Operation ($writer.StoreAsync()) ([uint32])
  $null = $writer.DetachStream()
  $writer.Dispose()
  $stream.Seek(0)
  $image = Read-Operation ($decoder::CreateAsync($stream)) $decoder
  $pixels = Read-Operation ($image.GetSoftwareBitmapAsync()) $bitmap
  $rows = foreach ($engine in $engines) {
    $text = Read-Operation ($engine.RecognizeAsync($pixels)) $result
    foreach ($row in $text.Lines) {
      $words = foreach ($word in $row.Words) {
        $r = $word.BoundingRect
        @{s=$word.Text;x=$r.X;y=$r.Y;w=$r.Width;h=$r.Height}
      }
      @{words=@($words)}
    }
  }
  $pixels.Dispose()
  $stream.Dispose()
  [Console]::WriteLine((ConvertTo-Json -InputObject @($rows) -Compress -Depth 6))
}
"""
Box = tuple[int, int, int, int]
SENSITIVE = re.compile(
    r"@|(?:\d\D{0,3}){7}|(?:парол[ья]|логин|токен|фио|инн|снилс|password|token|api[ _-]?key)\b"
    r"|(?:[А-ЯЁ][а-яё]{2,}\s+){1,2}[А-ЯЁ][а-яё]+(?:ович|евич|овна|евна)\b",
    re.I,
)


def boxes(rows: list[dict], names: tuple[str, ...]) -> list[Box]:
    hider = privacy.Hider(names)
    found = set()
    for row in rows:
        words = row["words"]
        text = " ".join(w["s"] for w in words)
        compact = "".join(text.split())
        if not words or not (SENSITIVE.search(text) or hider.hide(text) != text or hider.hide(compact) != compact):
            continue
        x = max(0, min(int(w["x"]) for w in words) - 6)
        y = max(0, min(int(w["y"]) for w in words) - 5)
        right = max(int(w["x"] + w["w"]) for w in words) + 7
        bottom = max(int(w["y"] + w["h"]) for w in words) + 6
        found.add((x, y, right - x, bottom - y))
    return sorted(found)


def scan(
    images: list[bytes], names: tuple[str, ...], cancel: threading.Event, progress: Callable[[int], None]
) -> list[list[Box]]:
    result = []
    for group in itertools.batched(images, 6, strict=False):
        providers.stop_on(cancel)()
        data = b"".join(base64.b64encode(frame) + b"\n" for frame in group)
        try:
            code, out, _ = providers.run_program(
                [
                    r"C:\Windows\System32\WindowsPowerShell\v1.0\powershell.exe",
                    "-NoProfile",
                    "-NonInteractive",
                    "-Command",
                    OCR,
                ],
                input_=data,
                tick=providers.stop_on(cancel),
            )
            lines = out.decode("utf-8-sig").splitlines()
            if code or len(lines) != len(group):
                raise ValueError
            result.extend(boxes(json.loads(line), names) for line in lines)
        except (ValueError, TypeError, KeyError, OSError) as exc:
            raise providers.ProviderError(
                tr("Windows OCR unavailable. Check language packs or mask areas manually.")
            ) from exc
        progress(len(result))
    return result
