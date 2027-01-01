"""A third opinion on ``get_objects_for_user`` and ``get_objects_for_group``.

django-guardian cannot always answer: on PostgreSQL it fails with
``DataError`` for a UUID-keyed model once the same generic table holds another
model's keys, and for a model with one direct and one generic table it fails
with ``TypeError``. Skipping those questions would leave Walls unchecked
exactly where its SQL differs most.

So the rule both libraries implement is written down here a third time, in a
dozen lines of Python over the grants django-guardian has *stored* (which the
suite separately requires to equal Walls'). The reference is not trusted on
its own word either: every time django-guardian does answer, the reference
must give the same answer, so a mistake in it shows up at once.

A sliced queryset cannot be filtered: unless the user may see everything, or
nothing, the right answer is the ``TypeError`` Django raises for it. The
reference says so with :data:`CANNOT_FILTER_A_SLICE`, because django-guardian
may run into its ``DataError`` before it gets that far.

The reference answers ``None`` for questions it does not model (permissions
of another app, or named so that both libraries refuse the question) and those
are compared between the libraries only.
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field
from typing import Any

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group, Permission
from django.contrib.contenttypes.models import ContentType

from parity.harness.sides import GUARDIAN
from parity.harness.world import APP, MODELS, World

#: The answer where a sliced queryset would have to be filtered.
CANNOT_FILTER_A_SLICE = ("raises", "TypeError")

USE_GROUPS, ANY_PERM, WITH_SUPERUSER, GLOBAL_PERMS = range(4)


@dataclass
class Snapshot:
    """Who holds what, read once per state of the world."""

    #: (kind, principal id, model key) -> {object key: {codenames}}
    grants: dict[tuple[str, Any, str], dict[str, set[str]]] = field(
        default_factory=lambda: defaultdict(lambda: defaultdict(set))
    )
    #: user id -> group ids
    memberships: dict[Any, set[Any]] = field(default_factory=lambda: defaultdict(set))
    #: ("user" | "group", id) -> {(app label, model name, codename)}
    model_level: dict[tuple[str, Any], set[tuple[str, str, str]]] = field(
        default_factory=lambda: defaultdict(set)
    )


def snapshot(world: World) -> Snapshot:
    cached = getattr(world, "_reference_snapshot", None)
    if cached is not None and cached[0] == world.generation:
        return cached[1]
    snap = Snapshot()
    permissions = {
        pk: (label, model, code)
        for pk, label, model, code in Permission.objects.values_list(
            "pk", "content_type__app_label", "content_type__model", "codename"
        )
    }
    key_of_ctype = {
        ContentType.objects.get_for_model(info.model, for_concrete_model=True).pk: key
        for key, info in MODELS.items()
    }
    for kind in ("user", "group"):
        generic = GUARDIAN.perm_model(kind, None)
        for ctype_id, who, perm_id, object_pk in generic.objects.values_list(
            "content_type_id", f"{kind}_id", "permission_id", "object_pk"
        ):
            key = key_of_ctype.get(ctype_id)
            _, model_name, code = permissions[perm_id]
            # Only a permission of the object's own model counts.
            if key is not None and MODELS[key].model._meta.model_name == model_name:
                snap.grants[(kind, who, key)][object_pk].add(code)
        for key, info in MODELS.items():
            model = GUARDIAN.perm_model(kind, info.model)
            if model is generic:
                continue
            for who, perm_id, target in model.objects.values_list(
                f"{kind}_id", "permission_id", "content_object_id"
            ):
                _, model_name, code = permissions[perm_id]
                if info.model._meta.model_name == model_name:
                    snap.grants[(kind, who, key)][str(target)].add(code)
    User = get_user_model()
    # The column that points at the user is named after the user model.
    groups, own = User._meta.get_field("groups"), User._meta.get_field(
        "user_permissions"
    )
    for user_id, group_id in groups.remote_field.through.objects.values_list(
        f"{groups.m2m_field_name()}_id", f"{groups.m2m_reverse_field_name()}_id"
    ):
        snap.memberships[user_id].add(group_id)
    for user_id, perm_id in own.remote_field.through.objects.values_list(
        f"{own.m2m_field_name()}_id", f"{own.m2m_reverse_field_name()}_id"
    ):
        snap.model_level[("user", user_id)].add(permissions[perm_id])
    for group_id, perm_id in Group.permissions.through.objects.values_list(
        "group_id", "permission_id"
    ):
        snap.model_level[("group", group_id)].add(permissions[perm_id])
    world._reference_snapshot = (world.generation, snap)  # type: ignore[attr-defined]
    return snap


def _question(
    world: World, perms: tuple, klass: tuple
) -> tuple[str, set[str], list] | None:
    """``(model key, codenames, candidate keys)`` or ``None`` if not modelled."""
    from parity.harness.probes import _klass

    names = [perms[1]] if perms[0] == "one" else list(perms[1])
    if klass[0] == "none":
        # No klass: the model is the one the app-labelled permissions belong
        # to. Modelled when every name carries the label and they agree.
        owners = set()
        for name in names:
            label, _, code = name.rpartition(".")
            if label != APP or code == "share":
                return None
            owners.update(k for k in world.objects if code in MODELS[k].codenames)
        if len(owners) != 1 or not names:
            return None
        klass = ("model", owners.pop())
    if klass[0] not in ("model", "manager", "qs"):
        return None
    key = klass[1]
    info = MODELS[key]
    codenames = set()
    labelled = False
    for name in names:
        label, _, code = name.rpartition(".")
        if label and label != APP:
            return None
        # From the first app label on, every codename is looked up to find the
        # model it belongs to, and a question about two models is refused.
        labelled = labelled or bool(label)
        if labelled and (code not in info.codenames or code == "share"):
            return None  # ("share": two models have it, so the lookup fails)
        # Before that a codename is taken as it is. One that is no permission
        # of this model is simply one that nobody holds.
        codenames.add(code)
    if klass[0] == "qs":
        within = _klass(world, klass).values("pk")
        rows = info.model.objects.filter(pk__in=within)
    else:
        rows = info.model.objects.all()
    return key, codenames, [str(pk) for pk in rows.values_list("pk", flat=True)]


def _decide(codenames: set[str], any_perm: bool, held: set[str]) -> bool:
    if not codenames:
        return bool(held)  # perms=[]: any grant at all
    if any_perm:
        return bool(held & codenames)
    return codenames <= held


def _is_sliced(klass: tuple) -> bool:
    return klass[0] == "qs" and klass[2] == "sliced"


def objects_for_user(world: World, probe: tuple) -> set[str] | tuple | None:
    """Keys ``get_objects_for_user`` must return for a ``gofu`` probe, or the
    error it must raise."""
    _, user_ref, perms, klass, flags, _post = probe
    question = _question(world, perms, klass)
    if question is None:
        return None
    key, codenames, candidates = question
    index = 0 if user_ref[0] == "anon" else user_ref[1]
    record = world.users[index % len(world.users)]
    # An anonymous visitor is the anonymous user row; without the row,
    # nobody. An inactive user gets nothing, superuser or not.
    if user_ref[0] == "anon" and not record["alive"]:
        return set()
    if not record["is_active"]:
        return set()
    if flags[WITH_SUPERUSER] and record["is_superuser"]:
        return set(candidates)
    snap = snapshot(world)
    groups = snap.memberships.get(record["pk"], set())

    if flags[GLOBAL_PERMS] and flags[WITH_SUPERUSER]:
        # A model-level permission counts for the model it belongs to, not
        # for another model of the app that has the same codename.
        model_name = MODELS[key].model._meta.model_name
        owned = set(snap.model_level.get(("user", record["pk"]), ()))
        for group in groups:
            owned |= snap.model_level.get(("group", group), set())
        held_globally = {code for code in codenames if (APP, model_name, code) in owned}
        remaining = codenames - held_globally
        if held_globally and (not remaining or flags[ANY_PERM]):
            return set(candidates)
        codenames = remaining
    if _is_sliced(klass):
        return CANNOT_FILTER_A_SLICE

    direct = snap.grants.get(("user", record["pk"], key), {})
    result = set()
    for candidate in candidates:
        held = set(direct.get(candidate, ()))
        if flags[USE_GROUPS]:
            for group in groups:
                held |= snap.grants.get(("group", group, key), {}).get(candidate, set())
        if _decide(codenames, flags[ANY_PERM], held):
            result.add(candidate)
    return result


def objects_for_group(world: World, probe: tuple) -> set[str] | tuple | None:
    """Keys ``get_objects_for_group`` must return for a ``gofg`` probe, or the
    error it must raise."""
    _, group_index, perms, klass, any_perm, accept_global_perms, _post = probe
    if not world.groups:
        return None
    question = _question(world, perms, klass)
    if question is None:
        return None
    key, codenames, candidates = question
    record = world.groups[group_index % len(world.groups)]
    snap = snapshot(world)
    if accept_global_perms:
        model_name = MODELS[key].model._meta.model_name
        owned = snap.model_level.get(("group", record["pk"]), set())
        held_globally = {code for code in codenames if (APP, model_name, code) in owned}
        remaining = codenames - held_globally
        if held_globally and (not remaining or any_perm):
            return set(candidates)
        codenames = remaining
    if _is_sliced(klass):
        return CANNOT_FILTER_A_SLICE
    grants = snap.grants.get(("group", record["pk"], key), {})
    return {
        candidate
        for candidate in candidates
        if _decide(codenames, any_perm, set(grants.get(candidate, ())))
    }


def expected(world: World, probe: tuple) -> set[str] | tuple | None:
    if probe[0] == "gofu":
        return objects_for_user(world, probe)
    if probe[0] == "gofg":
        return objects_for_group(world, probe)
    return None
