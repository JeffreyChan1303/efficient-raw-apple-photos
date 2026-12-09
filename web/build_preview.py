"""Build the hosted marketing preview from an explicit public asset list."""

import argparse
import shutil
from pathlib import Path

ROOT = Path(__file__).resolve().parent


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path, help="New directory for the static site")
    output = parser.parse_args().output
    output.mkdir()
    (output / "demo").mkdir()
    (output / "sample").mkdir()
    index = (ROOT / "index.html").read_text(encoding="utf-8")
    before, signup = index.split("<!-- local-signup-start -->")
    _, after = signup.split("<!-- local-signup-end -->")
    (output / "index.html").write_text(
        before + "<p>Beta signups will open after the pilot.</p>" + after,
        encoding="utf-8",
    )
    shutil.copyfile(ROOT / "demo.html", output / "demo" / "index.html")
    shutil.copyfile(ROOT / "sample.html", output / "sample" / "index.html")
    for asset in ("styles.css", "demo.js", "sample.js", "coastal-inlet.jpg"):
        shutil.copyfile(ROOT / asset, output / asset)


if __name__ == "__main__":
    main()
