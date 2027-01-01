"""``walls.0002`` carries django-guardian's generic grants over, exactly.

The promise to a project that switches is that after ``migrate`` everybody
can do what they could do before. Here django-guardian's stock tables are
filled from fuzzed histories, the migration's import runs, and Walls - reading
what was imported - must give the answers guardian gives from the originals.
Reversing the migration is the promise to a project that goes back.
"""

from __future__ import annotations

import importlib
from types import SimpleNamespace
from unittest import mock

import pytest
from django.apps import apps
from django.db import connection, transaction
from guardian.models import GroupObjectPermission as StockGroup
from guardian.models import UserObjectPermission as StockUser

from parity.conftest import SEED, scaled
from parity.harness import divergences
from parity.harness import ops as ops_module
from parity.harness.choosers import RandomChooser
from parity.harness.ops import OpGenerator
from parity.harness.probes import compare_all, lean_battery, stored_rows
from parity.harness.sides import GUARDIAN, WALLS
from parity.harness.world import World, WorldSpec
from walls.models import GroupObjectPermission, UserObjectPermission

pytestmark = pytest.mark.django_db

migration = importlib.import_module("walls.migrations.0002_import_guardian_permissions")
#: Models whose grants live in the generic tables, which is what is imported.
SPEC = WorldSpec(
    models=("folder", "doc", "label", "ledger", "filing"), users=3, groups=2, objects=3
)


def run_import() -> None:
    migration.import_guardian_permissions(apps, SimpleNamespace(connection=connection))


def guardian_only_history(world: World, chooser: RandomChooser) -> None:
    """Grants made through django-guardian alone, as before the switch."""
    generator = OpGenerator(SPEC, chooser)
    for _ in range(chooser.integer(15, 60)):
        op = generator.op()
        if op[0] in ops_module.SHARED_OPS:
            ops_module.apply(world, op)
        elif divergences.steer_around(world, op):
            continue  # e.g. a bulk grant of another model's permission
        elif op[0] in ("assign", "remove", "mgr", "form"):
            try:
                ops_module._apply_on(GUARDIAN, world, op)
            except ops_module.Skip:
                pass
            world.touch()


def copy_to_stock_tables() -> None:
    """The suite keeps guardian's generic grants in tables of its own (see
    ``parity/settings.py``); a real project has them in the stock ones."""
    for kind, stock in (("user", StockUser), ("group", StockGroup)):
        rows = GUARDIAN.perm_model(kind, None).objects.values(
            f"{kind}_id", "permission_id", "content_type_id", "object_pk"
        )
        stock.objects.bulk_create([stock(**row) for row in rows])


@pytest.mark.parametrize("number", range(scaled(12)))
def test_imported_grants_answer_as_the_originals(number):
    chooser = RandomChooser(f"{SEED}:import:{number}")
    world = World.build(SPEC)
    guardian_only_history(world, chooser)
    before = stored_rows(GUARDIAN, world)
    assert before and not stored_rows(WALLS, world)
    copy_to_stock_tables()

    run_import()

    assert stored_rows(WALLS, world) == before
    assert compare_all(world, lean_battery(SPEC)) == []
    # The source is left alone, so the switch can be undone.
    assert StockUser.objects.count() + StockGroup.objects.count() == len(before)


def generic_rows(user_model, group_model) -> list[tuple]:
    return sorted(
        (kind, str(holder), *rest)
        for kind, model in (("user", user_model), ("group", group_model))
        for holder, *rest in model.objects.values_list(
            f"{kind}_id", "permission_id", "content_type_id", "object_pk"
        )
    )


@pytest.mark.parametrize("number", range(scaled(12)))
def test_reversing_returns_what_walls_holds_by_then(number):
    """Rolling back: guardian is given the grants as Walls left them."""
    chooser = RandomChooser(f"{SEED}:return:{number}")
    world = World.build(SPEC)
    guardian_only_history(world, chooser)
    copy_to_stock_tables()
    run_import()
    imported = generic_rows(StockUser, StockGroup)
    assert imported == generic_rows(UserObjectPermission, GroupObjectPermission)
    generator = OpGenerator(SPEC, chooser)
    while generic_rows(UserObjectPermission, GroupObjectPermission) == imported:
        for _ in range(chooser.integer(5, 30)):
            op = generator.op()
            if op[0] in ("assign", "remove", "mgr", "form"):
                try:
                    ops_module._apply_on(WALLS, world, op)
                except ops_module.Skip:
                    pass

    # django-guardian is installed in this project, but not in one that rolls back.
    with mock.patch.object(apps, "is_installed", return_value=False):
        migration.return_guardian_permissions(
            apps, SimpleNamespace(connection=connection)
        )

    current = generic_rows(UserObjectPermission, GroupObjectPermission)
    assert generic_rows(StockUser, StockGroup) == current


def test_import_is_repeatable_and_keeps_what_walls_already_has():
    world = World.build(SPEC)
    user, group = world.user(1), world.group(0)
    folder, other = world.obj("folder", 0), world.obj("folder", 1)
    GUARDIAN.shortcuts.assign_perm("view_folder", user, folder)
    GUARDIAN.shortcuts.assign_perm("change_folder", group, folder)
    # Granted through Walls before the import ran: one the same, one new.
    WALLS.shortcuts.assign_perm("view_folder", user, folder)
    WALLS.shortcuts.assign_perm("delete_folder", user, other)
    copy_to_stock_tables()

    run_import()
    run_import()

    assert UserObjectPermission.objects.count() == 2
    assert GroupObjectPermission.objects.count() == 1
    assert sorted(WALLS.shortcuts.get_perms(user, folder)) == ["view_folder"]
    assert WALLS.shortcuts.get_perms(group, folder) == ["change_folder"]
    assert WALLS.shortcuts.get_perms(user, other) == ["delete_folder"]


def test_import_without_guardian_tables_does_nothing():
    class NoGuardian:
        def table_names(self, cursor):
            return [
                name
                for name in type(connection.introspection).table_names(
                    connection.introspection, cursor
                )
                if not name.startswith("guardian_")
            ]

    world = World.build(SPEC)
    GUARDIAN.shortcuts.assign_perm("view_folder", world.user(1), world.obj("folder", 0))
    copy_to_stock_tables()
    fake = SimpleNamespace(
        alias=connection.alias,
        ops=connection.ops,
        cursor=connection.cursor,
        introspection=NoGuardian(),
    )
    with transaction.atomic():
        migration.import_guardian_permissions(apps, SimpleNamespace(connection=fake))
    assert not UserObjectPermission.objects.exists()
