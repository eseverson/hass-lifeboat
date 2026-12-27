"""Print the test requirements from pyproject.toml, with the versions that a checkout of Home Assistant asks for.

Usage: python tests/dev_requirements.py path/to/core
"""

import json
import re
import sys
import tomllib
from pathlib import Path

PIN = re.compile(r"([A-Za-z0-9_.-]+)(?:\[.*\])?==([^\s;]+)")
# Comes from the checkout itself.
HARNESS = "pytest-homeassistant"


def normalize(name: str) -> str:
    """Spell a package name the way package indexes compare it."""
    return re.sub(r"[-_.]+", "-", name).lower()


def main() -> None:
    """Print one requirement per line, and the changed versions to stderr."""
    core = Path(sys.argv[1]) / "homeassistant"
    lines = (core / "package_constraints.txt").read_text().splitlines()
    for manifest in sorted((core / "components").glob("*/manifest.json")):
        lines += json.loads(manifest.read_text()).get("requirements", [])
    wanted = {normalize(pin[1]): pin[2] for line in lines if (pin := PIN.match(line))}

    pyproject = tomllib.loads((Path(__file__).parents[1] / "pyproject.toml").read_text())
    for requirement in pyproject["dependency-groups"]["test"]:
        name, ours = PIN.match(requirement).groups()
        if name == HARNESS:
            continue
        version = wanted.get(normalize(name), ours)
        if version != ours:
            print(f"{name}: {ours} -> {version}", file=sys.stderr)
        print(f"{name}=={version}")


if __name__ == "__main__":
    main()
