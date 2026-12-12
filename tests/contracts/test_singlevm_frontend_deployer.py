"""The frontend deployer's only root command releases the frontend and nothing else.

The frontend repository used to deploy as the same service account as the backend,
with administrator (sudo) login on the VM that holds the database and every key.
It now runs as its own account whose sudoers rule allows only deploy_frontend.py.
"""

from __future__ import annotations

import io
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "infra/gcp/singlevm"))
import apply_release
import deploy as singlevm_deploy
import deploy_frontend

IMAGE = "asia-south1-docker.pkg.dev/weaves-510819/weaves/frontend@sha256:" + "a" * 64
SHA = "1" * 40


@pytest.fixture
def released(monkeypatch):
    calls = []
    monkeypatch.setattr(deploy_frontend, "deploy", lambda *args: calls.append(args))
    monkeypatch.setattr(sys, "stdin", io.StringIO("registry-token\n"))
    return calls


def test_it_always_releases_the_frontend_component(released) -> None:
    deploy_frontend.main(["--image", IMAGE, "--revision", SHA])

    assert released == [
        (Path("/opt/weaves/singlevm"), "frontend", IMAGE, SHA, "registry-token")
    ]


@pytest.mark.parametrize(
    "extra",
    [
        ["--component", "backend"],
        ["--bundle", "/tmp/evil"],
        ["--comp", "backend"],
        ["--image-extra", "x"],
    ],
    ids=["component", "bundle", "abbreviation", "unknown"],
)
def test_anything_beyond_an_image_and_a_revision_is_refused(released, extra) -> None:
    with pytest.raises(SystemExit):
        deploy_frontend.main(["--image", IMAGE, "--revision", SHA, *extra])

    assert released == []


def test_a_backend_image_is_refused_by_the_release_handler(tmp_path) -> None:
    backend = IMAGE.replace("/frontend@", "/backend@")

    with pytest.raises(ValueError, match="image digest"):
        apply_release.deploy(tmp_path, "frontend", backend, SHA, "token")


def test_the_backend_release_installs_the_wrapper_on_the_vm() -> None:
    assert "deploy_frontend.py" in singlevm_deploy.BUNDLE_FILES
    assert "deploy_frontend.py" in apply_release.TOOL_FILES
