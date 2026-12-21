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
        slug="mixed-storage-several-perms",
        summary="Models with one direct and one generic table can be queried",
        guardian=(
            "get_objects_for_user with several permissions raises TypeError "
            "when a model keeps user grants in a direct table and group grants "
            "in the generic one (integer and text keys are sorted together)."
        ),
        walls="Answers. The answer is checked against guardian's own, one permission at a time.",
        handling="checked against an oracle",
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
            many = "assign_perm_to_many" if op[0] == "assign" else "remove_perm_from_many"
            return (many, perm, ident, target)
        return (f"{op[0]}_perm", perm, ident, target)
    if op[0] == "mgr":
        _, method, _kind, perm, ident, target, _ignore = op
        return (method, perm, ident, target)
    return None


def _foreign_permission(perm: tuple, target: tuple) -> bool:
    """A ``Permission`` instance that belongs to another content type."""
    info = _target_info(target)
    if perm[0] != "p" or info is None:
        return False
    return perm[1] != info.model._meta.model_name


def _unsaved(target: tuple) -> bool:
    info = _target_info(target)
    return target[0] == "new" and info is not None and info.pk_kind in ("auto", "bigint")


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


def mixed_storage_several_perms(world: World, probe: tuple, guardian_answer: Any) -> bool:
    """Is this guardian's ``TypeError`` on a mixed-storage model?
    (``mixed-storage-several-perms``)"""
    if probe[0] != "gofu" or guardian_answer != ("raises", "TypeError"):
        return False
    klass = probe[3]
    keys = [key for key, info in MODELS.items() if info.user_storage != info.group_storage]
    if klass[0] in ("model", "manager", "qs"):
        return klass[1] in keys
    # klass=None: the model comes from the permissions' app label and codename.
    names = [probe[2][1]] if probe[2][0] == "one" else list(probe[2][1])
    codes = {name.split(".", 1)[-1] for name in names}
    return any(codes & set(MODELS[key].codenames) for key in keys)


def anonymous_row_missing_no_object(world: World, probe: tuple, theirs: Any, ours: Any) -> bool:
    """guardian failing to find the anonymous user for a check that has no
    object to check. (``anonymous-row-missing-no-object``)"""
    if probe[0] != "backend" or probe[1] != ("anon",):
        return False
    if probe[2] not in (("none",), ("nonmodel",)) or world.user_alive(0):
        return False
    if not (isinstance(theirs, dict) and isinstance(ours, dict)):
        return False
    return all(answer == ("raises", "DoesNotExist") for answer in theirs.values()) and all(
        answer in (False, []) for answer in ours.values()
    )
