"""Build the installable QQ hello-bye plugin archive."""

import argparse
from pathlib import Path
from zipfile import ZIP_DEFLATED, ZipFile

ROOT = Path(__file__).resolve().parent.parent
PLUGIN = "astrbot_plugin_v2_hello_bye"
FILES = (
    "LICENSE", "README.md", "_conf_schema.json", "delivery.py", "main.py",
    "metadata.yaml", "outbox.py", "rules.py", "service_protocol.py",
)


def package(destination: Path) -> None:
    with ZipFile(destination, "w", compression=ZIP_DEFLATED) as archive:
        for name in FILES:
            path = ROOT / name
            archive.write(path, f"{PLUGIN}/{name}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("destination", type=Path)
    package(parser.parse_args().destination)
