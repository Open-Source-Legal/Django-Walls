"""Keys the API never writes, but a generic table can still contain.

Both libraries store a grant under ``str(obj.pk)``. A table can hold other
spellings all the same: rows imported from elsewhere, written through a
hand-built instance, or left behind when a model changed its key type.
django-guardian's rule is strict - a stored key names an object only if it is
that object's key written out in full - and listing must not be more generous
than checking: ``"01"`` is not the key of object 1.

Each test plants one such row for a user and for a group, identically in both
libraries' tables, and asks everything.
"""

from __future__ import annotations

import itertools

import pytest
from django.contrib.auth.models import Permission
from django.contrib.contenttypes.models import ContentType
from django.db import connection, transaction

from parity.harness.probes import ALL_FLAGS, ask, stored_rows
from parity.harness.sides import GUARDIAN, SIDES, WALLS
from parity.harness.world import MODELS, World, WorldSpec

pytestmark = pytest.mark.django_db

SPEC = WorldSpec(
    models=("folder", "ledger", "doc", "label", "filing", "hybrid"),
    users=1,
    groups=1,
    objects=3,
)
UUID = "ffffffff-ffff-ffff-ffff-ffffffffffff"  # the key of doc 1

#: model -> spellings that are *not* the key of any object, though several
#: of them convert to one. ``{n}`` is an existing object's integer key.
JUNK = {
    "folder": [
        "0{n}",
        "00{n}",
        "+{n}",
        "-0{n}",
        " {n}",
        "{n} ",
        "{n}\n",
        "\n{n}",
        "{n}.0",
        "{n}e0",
        "{n}_0",
        "0x{n}",
        "１",
        "abc",
        "",
        "None",
        "9" * 19,
        "9" * 30,
        str(2**63),
        str(-(2**63) - 1),
    ],
    # Ledger holds 0, 1 and the largest 64-bit integer.
    "ledger": [
        "-0",
        "00",
        "+0",
        "0.0",
        " 0",
        "01",
        str(2**63),
        "0" + str(2**63 - 1),
        "+" + str(2**63 - 1),
    ],
    "doc": [
        UUID.upper(),
        UUID.replace("-", ""),
        UUID.replace("-", "").upper(),
        "{" + UUID + "}",
        "urn:uuid:" + UUID,
        " " + UUID,
        UUID + "\n",
        UUID[:-1],
        UUID + "f",
        "abc",
        "",
        "1",
        "ffff-ffff-ffff-ffff-ffff-ffff-ffff-ffff",
    ],
    "label": ["Alpha", "ALPHA", "alpha ", " alpha", "alpha\n", "alph", "%", "_lpha"],
    "filing": ["0{n}", "{n}.0", "+{n}"],
    "hybrid": ["0{n}", " {n}"],  # only its group table is generic
}
CASES = [(key, spelling) for key, spellings in JUNK.items() for spelling in spellings]


def build() -> World:
    spec = SPEC
    world = World.build(spec)
    # Known keys for the models whose junk refers to them.
    world.revive_obj("ledger", 0)
    return world


def plant(world: World, key: str, object_pk: str) -> None:
    """The same row in both libraries' generic tables, past every check."""
    info = MODELS[key]
    ctype = ContentType.objects.get_for_model(info.model)
    permission = Permission.objects.get(content_type=ctype, codename=info.codenames[3])
    for side in SIDES:
        for kind, who in (("user", world.user(1)), ("group", world.group(0))):
            model = side.perm_model(kind, info.model)
            if not model.objects.is_generic():
                continue
            model.objects.bulk_create(
                [
                    model(
                        **{kind: who},
                        permission=permission,
                        content_type=ctype,
                        object_pk=object_pk,
                    )
                ]
            )


def questions(key: str) -> list[tuple]:
    info = MODELS[key]
    view = info.codenames[3]
    asked: list[tuple] = []
    for flags in (
        ALL_FLAGS[0],
        (True, True, True, True),
        (False, False, True, True),
        (True, False, False, False),
    ):
        for perms in (("one", view), ("many", ()), ("many", (view, info.codenames[1]))):
            for klass in (
                ("model", key),
                ("qs", key, "all", ()),
                ("qs", key, "subset", (0, 1)),
            ):
                asked.append(("gofu", ("u", 1), perms, klass, flags, "keys"))
    for perms, any_perm in itertools.product(
        (("one", view), ("many", ())), (False, True)
    ):
        asked.append(("gofg", 0, perms, ("model", key), any_perm, True, "keys"))
        asked.append(
            ("gofg", 0, perms, ("qs", key, "all", ()), any_perm, False, "keys")
        )
    for index in range(SPEC.objects):
        target = ("o", key, index)
        asked += [("perms", ("u", 1), target), ("perms", ("g", 0), target)]
        asked += [
            ("guwp", target, True, False, True, None),
            ("guwp", target, False, False, False, (view,)),
        ]
        asked += [("ggwp", target, True, None), ("ggwp", target, False, (view,))]
        asked.append(("django", ("u", 1), target))
    for ident, prefetch in itertools.product(
        (("u", 1), ("g", 0)), ("none", "all", "list")
    ):
        asked.append(("checker", ident, key, (0, 1, 2), prefetch))
    return asked


def gained(answer) -> list:
    """What an answer lets somebody have: listed keys, or codenames."""
    if isinstance(answer, tuple) and answer[:1] == ("keys",):
        return list(answer[1])
    if isinstance(answer, dict):
        found = []
        for name, value in answer.items():
            if name == "prefetch":
                continue  # whether prefetching ran, not what it found
            if value is True or (isinstance(value, list) and value):
                found.append((name, value))
        return found
    return list(answer or [])


@pytest.mark.parametrize("key, spelling", CASES, ids=[f"{k}:{s!r}" for k, s in CASES])
def test_a_misspelt_key_is_nobodys_key(key, spelling):
    world = build()
    world.user(1).groups.add(world.group(0))
    object_pk = spelling.replace("{n}", str(world.pk(key, 0)))
    existing = {str(record["pk"]) for record in world.objects[key]}
    assert object_pk not in existing, "the table of junk contains a real key"
    plant(world, key, object_pk)
    assert stored_rows(GUARDIAN, world) == stored_rows(WALLS, world) != []

    looser = set()
    for probe in questions(key):
        ours = ask(WALLS, world, probe)
        # Walls: the row is nobody's. No list names an object, no check passes.
        assert not (isinstance(ours, tuple) and ours[:1] == ("raises",)), (probe, ours)
        assert gained(ours) == [], (probe, ours)
        theirs = ask(GUARDIAN, world, probe)
        if theirs != ours:
            looser.add(probe[0])
            # django-guardian differs only in the documented ways: a list API
            # converted the key (``keys-are-compared-as-written``), or
            # PostgreSQL refused its cast (``uuid-keys-in-shared-generic-table``).
            assert probe[0] in ("gofu", "gofg"), (probe, theirs)
            if theirs == ("raises", "DataError"):
                assert connection.vendor == "postgresql", (probe, theirs)
            elif theirs[0] == "raises":
                # ...or the key could not be converted at all.
                assert theirs[1] in (
                    "ValueError",
                    "ValidationError",
                    "OverflowError",
                ), (probe, theirs)
            else:
                assert theirs[0] == "keys" and theirs[1], (probe, theirs)
    # Checking an object never honours a misspelt key, in either library.
    assert looser <= {"gofu", "gofg"}


def test_guardian_lists_what_it_does_not_grant():
    """The divergence, shown once in full: the same row, the same object."""
    world = build()
    folder = world.obj("folder", 0)
    plant(world, "folder", f"0{folder.pk}")
    group = world.group(0)
    for side in SIDES:
        assert side.shortcuts.get_perms(group, folder) == []
    theirs = GUARDIAN.shortcuts.get_objects_for_group(
        group, "view_folder", type(folder)
    )
    ours = WALLS.shortcuts.get_objects_for_group(group, "view_folder", type(folder))
    assert list(theirs) == [folder]  # listed, though get_perms says no
    assert list(ours) == []


@pytest.mark.parametrize("key", ["folder", "ledger", "doc", "label", "filing"])
def test_the_real_key_next_to_misspelt_ones_still_counts(key):
    """The strictness must not cost a legitimate grant."""
    world = build()
    world.user(1).groups.add(world.group(0))
    for spelling in JUNK[key]:
        plant(world, key, spelling.replace("{n}", str(world.pk(key, 0))))
    view = MODELS[key].codenames[3]
    for side in SIDES:
        for index in range(SPEC.objects):
            side.shortcuts.assign_perm(view, world.user(1), world.obj(key, index))
    wanted = sorted(str(record["pk"]) for record in world.objects[key])
    probe = (
        "gofu",
        ("u", 1),
        ("one", view),
        ("model", key),
        (False, False, True, True),
        "keys",
    )
    ours = ask(WALLS, world, probe)
    assert ours == ("keys", wanted)
    theirs = ask(GUARDIAN, world, probe)
    assert theirs == ours or theirs[0] == "raises", theirs


def test_integer_keys_of_every_size_are_found():
    """Up to 19 digits and both ends of the 64-bit range: all are real keys."""
    from parity.harness.world import BIGINT_KEYS
    from parity.parityapp.models import Ledger

    user = World.build(WorldSpec(models=(), users=1, groups=0, objects=0)).user(1)
    ledgers = [Ledger.objects.create(pk=number) for number in BIGINT_KEYS]
    for side in SIDES:
        for ledger in ledgers:
            side.shortcuts.assign_perm("view_ledger", user, ledger)
        found = side.shortcuts.get_objects_for_user(user, "view_ledger", Ledger)
        assert sorted(found.values_list("pk", flat=True)) == sorted(BIGINT_KEYS), side
    assert max(BIGINT_KEYS) == 2**63 - 1 and min(BIGINT_KEYS) == -(2**63)


# ------------------------------------------- orphan-cleanup-unparsable-keys
UNPARSABLE = [
    ("folder", "abc"),
    ("folder", "1.0"),
    ("folder", ""),
    ("doc", "abc"),
    ("doc", UUID[:-1]),
]
#: Integers, but not ones the column can hold.
OUT_OF_RANGE = ["9" * 30, str(2**63), str(-(2**63) - 1)]


@pytest.mark.parametrize(
    "key, object_pk", UNPARSABLE, ids=[f"{k}:{s!r}" for k, s in UNPARSABLE]
)
def test_orphan_cleanup_removes_a_key_that_cannot_be_parsed(key, object_pk):
    world = build()
    plant(world, key, object_pk)
    # A real grant and a real orphan next to it.
    view = MODELS[key].codenames[3]
    for side in SIDES:
        side.shortcuts.assign_perm(view, world.user(1), world.obj(key, 1))
        side.shortcuts.assign_perm(view, world.user(1), world.obj(key, 2))
    world.delete_obj(key, 2)

    with pytest.raises(Exception) as raised, transaction.atomic():
        GUARDIAN.utils.clean_orphan_obj_perms()
    assert type(raised.value).__name__ in ("ValueError", "ValidationError")
    assert (
        len(stored_rows(GUARDIAN, world)) == 4
    )  # the run stopped: nothing was removed

    assert WALLS.utils.clean_orphan_obj_perms() == 3
    assert [row[-1] for row in stored_rows(WALLS, world)] == [str(world.pk(key, 1))]


@pytest.mark.parametrize("object_pk", OUT_OF_RANGE)
def test_orphan_cleanup_removes_an_integer_key_that_is_out_of_range(object_pk):
    """No object can have such a key. Walls removes the row everywhere;
    django-guardian does on PostgreSQL and fails on SQLite, whose driver
    refuses the number."""
    world = build()
    plant(world, "folder", object_pk)
    for side in SIDES:
        side.shortcuts.assign_perm("view_folder", world.user(1), world.obj("folder", 1))

    assert WALLS.utils.clean_orphan_obj_perms() == 2  # the user's row, the group's
    assert [row[-1] for row in stored_rows(WALLS, world)] == [
        str(world.pk("folder", 1))
    ]
    try:
        with transaction.atomic():
            removed = GUARDIAN.utils.clean_orphan_obj_perms()
    except OverflowError:
        assert connection.vendor == "sqlite"
    else:
        assert removed == 2
        assert stored_rows(GUARDIAN, world) == stored_rows(WALLS, world)


def test_orphan_cleanup_agrees_on_keys_that_parse():
    """Misspelt but parsable keys: both libraries look the object up by the
    parsed value, find it, and keep the row."""
    world = build()
    number = world.pk("folder", 0)
    for object_pk in (f"0{number}", f" {number}", "-1", "987654321"):
        plant(world, "folder", object_pk)
    counts = [side.utils.clean_orphan_obj_perms() for side in SIDES]
    assert counts[0] == counts[1] > 0
    assert stored_rows(GUARDIAN, world) == stored_rows(WALLS, world)
