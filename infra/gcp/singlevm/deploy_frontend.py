"""Release a frontend image: the one root command the frontend deployer may run.

The frontend repository deploys as its own service account, which has OS Login on
the VM without administrator rights. A sudoers rule (README "Frontend deployer")
lets that account run exactly this file as root. It takes an image digest and a
commit, always releases the frontend component, and reads the registry token from
standard input, so the frontend pipeline can never touch the backend, the
database or server configuration.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from apply_release import deploy

ROOT = Path("/opt/weaves/singlevm")


def parse(argv: list[str]) -> argparse.Namespace:
    """Accept exactly an image and a revision; anything else is refused."""
    parser = argparse.ArgumentParser(
        description=__doc__.splitlines()[0], allow_abbrev=False
    )
    parser.add_argument("--image", required=True)
    parser.add_argument("--revision", required=True)
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> None:
    """Hand the frontend release to the shared, locked release handler."""
    args = parse(sys.argv[1:] if argv is None else argv)
    deploy(ROOT, "frontend", args.image, args.revision, sys.stdin.read().strip())


if __name__ == "__main__":
    main()
