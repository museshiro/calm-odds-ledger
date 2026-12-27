"""Sandbox entrypoint: copy the bind receipt to /output/PREDICTED.json.

Runs offline with no secrets. The live bot is bot.py, run by the entrant.
"""

import shutil
from pathlib import Path


def main() -> None:
    source = Path(__file__).resolve().parent / "PREDICTED.json"
    target = Path("/output/PREDICTED.json")
    target.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(source, target)
    print(f"copied {source} -> {target}")


if __name__ == "__main__":
    main()
