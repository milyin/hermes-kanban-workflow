"""Read the installation's explicit Field Service permissions."""
# Copyright (c) 2026

from pathlib import Path

from project_policy import read_yaml

SETTINGS = Path("kanban-workflow/field-service.yaml")
PROFILE = "field_service"


def directions(home):
    values = read_yaml(home / SETTINGS)
    values = {} if values is None else values
    if set(values) - {"upstream", "downstream"} or any(type(value) is not bool for value in values.values()):
        raise ValueError("Field Service settings must use boolean upstream and downstream values")
    return {"upstream": False, "downstream": False, **values}
