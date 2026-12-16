# SPDX-License-Identifier: GPL-3.0-only
"""Query OSV for all pinned Windows packages without installing or importing them."""

import ast
import json
import re
import time
import urllib.request
from pathlib import Path


def packages() -> list[tuple[str, str, str]]:
    result = []
    for line in Path("requirements.lock").read_text(encoding="utf-8").splitlines():
        part = line.strip()
        if not part or part.startswith(("#", "--hash=")):
            continue
        name, version = part.removesuffix("\\").strip().split("==")
        if not name or not version:
            raise ValueError("Invalid dependency pin")
        result.append(("PyPI", name, version))
    if not result:
        raise ValueError("Empty lock file")
    tree = ast.parse(Path("build.py").read_text(encoding="utf-8"))
    native = next(
        ast.literal_eval(node.value)
        for node in tree.body
        if isinstance(node, ast.Assign)
        and any(isinstance(t, ast.Name) and t.id == "NATIVE_PACKAGES" for t in node.targets)
    )
    if not native:
        raise ValueError("Missing NuGet packages")
    for package in native:
        name, major, minor, patch = package.rsplit(".", 3)
        version = ".".join((major, minor, patch))
        if not re.fullmatch(r"\d+\.\d+\.\d+", version):
            raise ValueError("Invalid NuGet version")
        result.append(("NuGet", name, version))
    return result


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *_args, **_kwargs) -> None:
        return None


def main() -> int:
    pins = packages()
    queries = [{"package": {"ecosystem": e, "name": n}, "version": v} for e, n, v in pins]
    request = urllib.request.Request(
        "https://api.osv.dev/v1/querybatch",
        json.dumps({"queries": queries}).encode(),
        {"Content-Type": "application/json"},
    )
    client = urllib.request.build_opener(NoRedirect())
    for attempt in range(3):
        try:
            with client.open(request, timeout=30) as response:
                results = json.load(response)["results"]
            break
        except OSError:
            if attempt == 2:
                raise
            time.sleep(3)
    failed = False
    for pin, result in zip(pins, results, strict=True):
        if not isinstance(result, dict) or result.keys() - {"vulns"}:
            raise ValueError("Incomplete or invalid OSV response")
        for item in result.get("vulns", []):
            print(*pin, item["id"])
            failed = True
    print(f"Checked {len(pins)} packages against OSV")
    return int(failed)


if __name__ == "__main__":
    raise SystemExit(main())
