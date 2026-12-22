"""Where django-guardian and Walls are *meant* to differ.

The suite's rule is that the two libraries agree on everything, with the
exceptions named in this module. Each exception is

* listed in :data:`CATALOGUE` and in the README under "Differences from
  django-guardian" (a test keeps the two in step),
* pinned by a test in ``parity/tests/test_divergences.py`` that shows both
  behaviours side by side, so the list cannot quietly go stale, and
* either emulated (the guardian side is given the intended meaning) or
  steered around, so the fuzzers go on comparing everything that follows.

Nothing else is excused: a disagreement that is not named here fails.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from parity.harness.world import MODELS, ModelInfo, World


@dataclass(frozen=True)
class Divergence:
    slug: str
    summary: str
    guardian: str
    walls: str
    handling: str


CATALOGUE: tuple[Divergence, ...] = (
    Divergence(
        slug="bulk-grant-by-stored-rows",
        summary="Bulk grants to a user go by the stored grants",
        guardian=(
            "bulk_assign_perm skips every object on which the user already "
            "*effectively* holds the permission: through a group, or because "
            "the user is a superuser. No row is stored, so the access is gone "
            "when the membership or the superuser flag is. For an inactive "
            "user it re-inserts existing grants and fails on the unique "
            "constraint."
        ),
        walls=(
            "A direct grant is stored on every object that does not have one, "
            "whatever the user holds by other means - what assign_perm does "
            "for a single object in both libraries."
        ),
        handling="emulated",
    ),
    Divergence(
        slug="bulk-grant-validates-permission",
        summary="Bulk grants check that the permission belongs to the model",
        guardian=(
            "bulk_assign_perm and assign_perm_to_many store a Permission "
            "instance of another model as it is. The grant is then counted by "
            "get_users_with_perms and get_groups_with_perms but by nothing "
            "else."
        ),
        walls="ValidationError, as assign_perm raises in both libraries.",
        handling="steered",
    ),
    Divergence(
        slug="unsaved-object-in-bulk-call",
        summary="Unsaved objects are rejected by every call",
        guardian=(
            "Only the single-object calls raise ObjectNotPersisted. The bulk "
            "calls raise IntegrityError or ValueError, or (SQLite, generic "
            "tables) silently store nothing, depending on the path."
        ),
        walls="ObjectNotPersisted, always.",
        handling="steered",
    ),
    Divergence(
        slug="mixin-uses-direct-tables",
        summary="add_obj_perm / del_obj_perm use the model's direct table",
        guardian=(
            "user.add_obj_perm and group.add_obj_perm always write to the "
            "generic table. On a model with direct tables the grant is stored "
            "where nothing reads it."
        ),
        walls="The table the model is configured to use, as assign_perm does.",
        handling="steered",
    ),
    Divergence(
        slug="anonymous-row-missing-no-object",
        summary="Checks without an object never look for the anonymous user",
        guardian=(
            "The backend loads the anonymous user row before it looks at the "
            "object, so anonymous.has_perm(perm) costs a query and raises "
            "User.DoesNotExist when that row is missing."
        ),
        walls=(
            "Without a model instance there is nothing for an object backend "
            "to say: False (or an empty set), no query."
        ),
        handling="excused",
    ),
    Divergence(
        slug="codenames-listed-once",
        summary="A codename is listed once",
        guardian=(
            "get_group_perms repeats a codename for every one of the user's "
            "groups that holds it, and a prefetched checker's get_perms for "
            "every grant (user and each group)."
        ),
        walls="Each codename once.",
        handling="compared as sets",
    ),
    Divergence(
        slug="prefetch-replaces-cache",
        summary="prefetch_perms replaces what a checker knew",
        guardian=(
            "Calling prefetch_perms again on a checker appends the current "
            "grants to those it had cached: revoked permissions stay."
        ),
        walls="The checker's knowledge of the prefetched objects is replaced.",
        handling="not probed (a checker is prefetched once)",
    ),
    Divergence(
        slug="auto-prefetch-per-model",
        summary="Auto-prefetch is per model",
        guardian=(
            "With AUTO_PREFETCH the first check loads the user's grants on "
            "every model and keeps them on the user instance."
        ),
        walls=(
            "The first check of each model loads that model. A grant made on "
            "another model in between is therefore seen by the same instance."
        ),
        handling="readers are fresh instances after every write",
    ),
    Divergence(
        slug="uuid-keys-in-shared-generic-table",
        summary="UUID-keyed models work in the generic tables on PostgreSQL",
        guardian=(
            "get_objects_for_user / get_objects_for_group cast every "
            "object_pk the planner happens to visit to uuid. Once the same "
            "user or group also holds a grant on a model with another kind of "
            "key, PostgreSQL may fail the query with DataError (invalid input "
            "syntax for type uuid)."
        ),
        walls=(
            "The cast is guarded by the content type and the shape of the "
            "key. The answer is checked against the reference."
        ),
        handling="checked against the reference",
    ),
    Divergence(
        slug="keys-are-compared-as-written",
        summary="A stored key counts only if it is the object's key as written",
        guardian=(
            "Grants are stored under str(obj.pk) and has_perm looks for "
            "exactly that. The list APIs are looser in places: a key such as "
            "'01', or a UUID in upper case, is converted on some code paths "
            "(and some databases) and then lists an object that has_perm "
            "denies; a key that cannot be converted makes the call fail."
        ),
        walls=(
            "The same rule everywhere: only the spelling str(obj.pk) produces "
            "names the object. Never more generous than has_perm."
        ),
        handling="pinned; the API never stores such keys, so the fuzzers never meet one",
    ),
    Divergence(
        slug="foreign-permission-never-counts",
        summary="A grant of another model's permission never counts",
        guardian=(
            "Such a row (its own bulk calls can store one) is ignored by "
            "has_perm, get_perms and get_objects_for_user, but a prefetched "
            "checker and AUTO_PREFETCH read it: the foreign codename is "
            "reported, and has_perm passes for it."
        ),
        walls=(
            "Ignored on every path. Walls cannot store such a row itself; a "
            "database that came from django-guardian may contain some."
        ),
        handling="pinned; the generators are steered away from storing such rows",
    ),
    Divergence(
        slug="orphan-cleanup-unparsable-keys",
        summary="Orphan cleanup survives keys it cannot parse",
        guardian=(
            "clean_orphan_obj_perms looks every row's object up through the "
            "generic foreign key. A key that is not valid for the model (text "
            "where an integer is expected, left behind by a change of key "
            "type, say) raises ValueError or ValidationError and the run stops."
        ),
        walls="Such a row cannot point at an object: it is an orphan and is removed.",
        handling="pinned; the generators never store such keys",
    ),
    Divergence(
        slug="custom-content-type-deleted-object",
        summary="A grant on a deleted object is stored under any content-type function",
        guardian=(
            "A generic grant on an instance whose row is gone is stored (and "
            "is an orphan). With a custom GUARDIAN_GET_CONTENT_TYPE the same "
            "call raises AttributeError instead, because the object is looked "
            "up to validate the permission."
        ),
        walls="Stored in both cases, as guardian does with the default function.",
        handling="the content-type variant test deletes no objects",
    ),
    Divergence(
        slug="manager-klass-returns-queryset",
        summary="A manager passed as klass always comes back as a queryset",
        guardian=(
            "For a superuser, or a holder of the model-level permission, "
            "get_objects_for_user returns klass as it was given: a Manager "
            "stays a Manager, which cannot be iterated."
        ),
        walls="A queryset in every case.",
        handling="a returned manager is read through .all()",
    ),
    Divergence(
        slug="mixed-storage-several-perms",
        summary="Models with one direct and one generic table can be queried",
        guardian=(
            "get_objects_for_user with several permissions raises TypeError "
            "when a model keeps user grants in a direct table and group grants "
            "in the generic one (integer and text keys are sorted together)."
        ),
        walls="Answers. The answer is checked against the reference.",
        handling="checked against the reference",
    ),
)


# ---------------------------------------------------------------- harness
def unsaved_instance_is_safe(info: ModelInfo) -> bool:
    """Whether the generators may pass ``Model()`` as a target.

    Not a divergence, a property of the harness: a model whose key has a
    default (UUID, text) is "persisted" as far as either library can tell, and
    a grant in a direct table would then point at a row that does not exist.
    The database only objects when the transaction ends, far from the cause.
    """
    return not (info.any_direct and info.pk_kind in ("uuid", "text"))


# ------------------------------------------------------------- recognising
def _target_info(target: tuple) -> ModelInfo | None:
    if target[0] in ("o", "ol", "oq", "oall", "new"):
        return MODELS[target[1]]
    if target[0] == "proxy":
        return MODELS["case"]
    return None


def _is_bulk_target(target: tuple) -> bool:
    return target[0] in ("ol", "oq", "oall")


def _is_bulk_ident(ident: tuple) -> bool:
    return ident[0] in ("ul", "uq", "gl", "gq")


def _parts(op: tuple) -> tuple[str, tuple, tuple, tuple] | None:
    """``(call, perm, ident, target)`` of a grant or revocation, else ``None``."""
    if op[0] in ("assign", "remove"):
        _, perm, ident, target = op
        if _is_bulk_target(target) and not _is_bulk_ident(ident):
            return (f"bulk_{op[0]}_perm", perm, ident, target)
        if _is_bulk_ident(ident) and not _is_bulk_target(target):
            many = (
                "assign_perm_to_many" if op[0] == "assign" else "remove_perm_from_many"
            )
            return (many, perm, ident, target)
        return (f"{op[0]}_perm", perm, ident, target)
    if op[0] == "mgr":
        _, method, _kind, perm, ident, target, _ignore = op
        return (method, perm, ident, target)
    return None


def _foreign_permission(perm: tuple, target: tuple) -> bool:
    """A ``Permission`` instance that belongs to another content type.

    Which content type an object has is up to ``GET_CONTENT_TYPE``: by
    default a proxy shares its concrete model's, and the proxy's own
    permissions are foreign to it; a custom function can turn that around.
    """
    from django.contrib.contenttypes.models import ContentType

    from parity.harness.world import APP
    from parity.parityapp.models import ClosedCase
    from walls.ctypes import get_content_type

    info = _target_info(target)
    if perm[0] != "p" or info is None:
        return False
    model = ClosedCase if target[0] == "proxy" else info.model
    owner = ContentType.objects.get_by_natural_key(APP, perm[1])
    return owner != get_content_type(model)


def _unsaved(target: tuple) -> bool:
    info = _target_info(target)
    return (
        target[0] == "new" and info is not None and info.pk_kind in ("auto", "bigint")
    )


def bulk_assign_by_effective_perm(world: World, op: tuple) -> bool:
    """Would guardian's ``bulk_assign_perm`` go by something other than the
    stored grants here? (``bulk-grant-by-stored-rows``)"""
    parts = _parts(op)
    if parts is None or parts[0] != "bulk_assign_perm":
        return False
    _, perm, ident, target = parts
    if ident[0] not in ("u", "anon"):
        return False  # for a group, effective and stored are the same thing
    from parity.harness import ops
    from parity.harness.sides import GUARDIAN

    index = 0 if ident[0] == "anon" else ident[1]
    record = world.users[index % len(world.users)]
    if record["is_superuser"] or not record["is_active"]:
        return True
    if _foreign_permission(perm, target):
        return False
    codename = ops.perm_codename(perm)
    try:
        objects = list(ops.target_arg(world, target))
    except ops.Skip:
        return False
    user = world.user(index)
    for obj in objects:
        if getattr(obj, "pk", None) is None:
            return False
        if codename in set(GUARDIAN.shortcuts.get_group_perms(user, obj)):
            return True
    return False


def steer_around(world: World, op: tuple) -> str | None:
    """The slug of the documented divergence ``op`` would run into, if any."""
    if op[0] == "mixin":
        _, _action, ident, _perm, target = op
        info = _target_info(target)
        kind = "user" if ident[0] in ("u", "anon") else "group"
        if info is not None and info.storage(kind) == "direct":
            return "mixin-uses-direct-tables"
        return None
    parts = _parts(op)
    if parts is None:
        return None
    call, perm, ident, target = parts
    if call in ("bulk_assign_perm", "assign_perm_to_many") and _foreign_permission(
        perm, target
    ):
        return "bulk-grant-validates-permission"
    if call in ("assign_perm_to_many", "remove_perm_from_many") and _unsaved(target):
        return "unsaved-object-in-bulk-call"
    return None


def _probe_models(probe: tuple) -> list[str]:
    """Keys of the models a ``gofu`` / ``gofg`` probe can be about."""
    klass = probe[3]
    if klass[0] in ("model", "manager", "qs"):
        return [klass[1]]
    # klass=None: the model comes from the permissions' app label and codename.
    names = [probe[2][1]] if probe[2][0] == "one" else list(probe[2][1])
    codes = {name.split(".", 1)[-1] for name in names}
    return [key for key, info in MODELS.items() if codes & set(info.codenames)]


def guardian_cannot_answer(
    world: World, probe: tuple, guardian_answer: Any
) -> str | None:
    """The slug of the documented way django-guardian failed here, if it did.

    ``mixed-storage-several-perms``: ``TypeError`` for a model with one
    direct and one generic table. ``uuid-keys-in-shared-generic-table``:
    ``DataError`` on PostgreSQL for a UUID-keyed model in the generic tables.
    The caller then checks Walls against the reference instead.
    """
    from django.db import connection

    if probe[0] not in ("gofu", "gofg"):
        return None
    infos = [MODELS[key] for key in _probe_models(probe)]
    if guardian_answer == ("raises", "TypeError"):
        if any(info.user_storage != info.group_storage for info in infos):
            return "mixed-storage-several-perms"
    if guardian_answer == ("raises", "DataError") and connection.vendor == "postgresql":
        if any(
            info.pk_kind == "uuid"
            and "generic" in (info.user_storage, info.group_storage)
            for info in infos
        ):
            return "uuid-keys-in-shared-generic-table"
    return None


def anonymous_row_missing_no_object(
    world: World, probe: tuple, theirs: Any, ours: Any
) -> bool:
    """guardian failing to find the anonymous user for a check that has no
    object to check. (``anonymous-row-missing-no-object``)"""
    if probe[0] != "backend" or probe[1] != ("anon",):
        return False
    if probe[2] not in (("none",), ("nonmodel",)) or world.user_alive(0):
        return False
    if not (isinstance(theirs, dict) and isinstance(ours, dict)):
        return False
    missing = ("raises", "DoesNotExist")
    return (
        missing in theirs.values()
        and all(answer in (False, []) for answer in ours.values())
        and all(theirs[name] in (missing, ours[name]) for name in theirs)
    )
