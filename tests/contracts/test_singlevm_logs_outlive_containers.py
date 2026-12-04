"""Container logs on the single VM outlive the containers that wrote them.

Production, 28-29 Nov 2026: a task failed, and the next deploy recreated the worker.
With Docker's ``json-file`` driver the log lived inside the container's own directory,
so the failure's cause was gone before anyone looked. Every service now logs to the
VM's system journal, tagged with the container name.
"""

from __future__ import annotations

from pathlib import Path

import yaml

COMPOSE = Path(__file__).resolve().parents[2] / "infra/gcp/singlevm/compose.yaml"
# Drivers whose logs are deleted with the container.
_DIES_WITH_CONTAINER = {"json-file", "local", "none"}


def test_every_service_logs_outside_its_container() -> None:
    services = yaml.safe_load(COMPOSE.read_text())["services"]

    assert services
    for name, service in services.items():
        logging = service.get("logging") or {}
        assert logging.get("driver") == "journald", name
        assert logging["driver"] not in _DIES_WITH_CONTAINER
        # The tag is how an operator finds one container's lines in the journal.
        assert logging.get("options", {}).get("tag") == "{{.Name}}", name
