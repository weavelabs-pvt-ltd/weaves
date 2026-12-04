"""The image and CI install the same, exact runtime packages on any day.

CI, 4 Dec 2026: ``requirements.txt`` allowed ranges, a new fastapi and opentelemetry-api
pair was released, and every request failed in a build that changed no code. The exact
versions now live in ``constraints.txt``, which ``requirements.txt`` references.
"""

from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*")


def _normalized(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def _lines(path: str) -> list[str]:
    return [
        line.strip()
        for line in (ROOT / path).read_text().splitlines()
        if line.strip() and not line.lstrip().startswith(("#", "-r", "-c"))
    ]


def _pins() -> dict[str, str]:
    pins = {}
    for line in _lines("constraints.txt"):
        name, separator, version = line.partition("==")
        assert separator and version, f"constraints.txt must pin exactly: {line}"
        pins[_normalized(name)] = version
    return pins


def test_every_runtime_requirement_has_an_exact_pin() -> None:
    pins = _pins()

    for line in _lines("requirements.txt"):
        match = _NAME.match(line)
        assert match, line
        assert _normalized(match.group()) in pins, f"{match.group()} is not pinned"


def test_every_install_uses_the_pins() -> None:
    """requirements.txt references the pins itself, so no installer can forget them."""
    requirements = (ROOT / "requirements.txt").read_text().splitlines()
    dockerfile = (ROOT / "Dockerfile").read_text()

    assert "-c constraints.txt" in [line.strip() for line in requirements]
    assert "-r requirements.txt" in (ROOT / "requirements-dev.txt").read_text()
    # The image must have the file next to requirements.txt before it installs.
    assert dockerfile.index(
        "COPY requirements.txt constraints.txt ./"
    ) < dockerfile.index("pip install")
