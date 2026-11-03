"""Rebuild the resource catalog from the recorded upstream map snapshots."""

import hashlib
import json
from pathlib import Path
import re
import urllib.request


def main() -> None:
    destination = Path(__file__).resolve().parents[1] / "src/texmini/font_resources.json"
    catalog = json.loads(destination.read_text(encoding="utf-8"))
    outlines: dict[str, str] = {}
    for source in catalog["sources"]:
        with urllib.request.urlopen(source["url"], timeout=45) as response:
            data = response.read()
        if hashlib.sha256(data).hexdigest() != source["sha256"]:
            raise ValueError(f"Upstream map changed: {source['url']}")
        for line in data.decode("utf-8").splitlines():
            line = line.strip()
            if not line or line.startswith("%"):
                continue
            fonts = re.findall(r"<([\w.-]+\.pfb)\b", line)
            if len(fonts) == 1:
                outlines[line.split()[0]] = fonts[0]
    catalog["outlines"] = dict(sorted(outlines.items()))
    destination.write_text(json.dumps(catalog, indent=2) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
