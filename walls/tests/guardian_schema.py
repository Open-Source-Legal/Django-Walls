"""django-guardian's two generic tables, made without django-guardian.

The models live in a migration state of their own. Real model classes would
register themselves on ``User``, ``Group`` and ``Permission``, and Django would
then cascade into the tables - which is exactly what does not happen in a
project that has removed guardian. The schema editor turns them into the DDL
guardian's own migrations produce on the database at hand.
"""

from __future__ import annotations

from typing import Any

from django.conf import settings
from django.db import connection, models
from django.db.migrations.loader import MigrationLoader
from django.db.migrations.state import ModelState


def _state(name: str, principal: str, target: str) -> ModelState:
    def key(to: str) -> models.ForeignKey:
        return models.ForeignKey(to, on_delete=models.CASCADE, related_name="+")

    return ModelState(
        "guardian",
        name,
        [
            ("id", models.AutoField(primary_key=True)),
            ("object_pk", models.CharField(max_length=255)),
            ("content_type", key("contenttypes.ContentType")),
            ("permission", key("auth.Permission")),
            (principal, key(target)),
        ],
        options={
            "unique_together": {(principal, "permission", "object_pk")},
            "indexes": [
                models.Index(
                    fields=["content_type", "object_pk"],
                    name=f"guardian_{principal}_ct_obj",
                )
            ],
        },
    )


def guardian_models() -> tuple[Any, Any]:
    """``(UserObjectPermission, GroupObjectPermission)`` as migrations see them."""
    state = MigrationLoader(connection).project_state()
    state.add_model(_state("UserObjectPermission", "user", settings.AUTH_USER_MODEL))
    state.add_model(_state("GroupObjectPermission", "group", "auth.Group"))
    return tuple(
        state.apps.get_model("guardian", name)
        for name in ("UserObjectPermission", "GroupObjectPermission")
    )
