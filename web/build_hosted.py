"""Build Photos Archive's marketing pages and hosted waitlist Worker."""

import argparse
import base64
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parent


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path, help="New dist directory")
    output = parser.parse_args().output
    (output / "server").mkdir(parents=True)
    assets = {key: (ROOT / name).read_text(encoding="utf-8") for key, name in (
        ("index", "index.html"), ("demo", "demo.html"),
        ("styles", "styles.css"), ("calculator", "demo.js"),
        ("sample", "sample.html"), ("sampleScript", "sample.js"),
    )}
    assets["hero"] = base64.b64encode((ROOT / "coastal-inlet.jpg").read_bytes()).decode("ascii")
    source = (ROOT / "waitlist-worker.mjs").read_text(encoding="utf-8")
    (output / "server" / "index.js").write_text(
        source + "\nexport default createWorker(" + json.dumps(assets) + ");\n",
        encoding="utf-8",
    )


if __name__ == "__main__":
    main()
