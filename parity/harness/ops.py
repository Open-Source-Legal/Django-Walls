"""Operations: the writes both libraries are put through.

An operation is a plain tuple of strings, numbers and nested tuples. Nothing
in it refers to a live object, so a sequence can be printed as it is, stored
as JSON, replayed and shrunk.

Library operations are applied to django-guardian and to Walls in turn, each
inside a savepoint, and :func:`apply` returns what each one answered in a
normal form: ``("ok", value)`` or ``("raises", "ExceptionName")``.
Shared operations (group membership, user flags, deleting and re-creating
rows) are made once, through Django.

References
----------
permission  ``("s", "view_case")`` the string as given, or
            ``("p", "case", "view_case")`` a ``Permission`` instance
identity    ``("u", 1)`` ``("anon",)`` ``("g", 0)``, bulk ``("ul", (1, 2))``
            ``("uq", (1, 2))`` ``("gl", ...)`` ``("gq", ...)`` (list / queryset),
            or ``("bad", kind)`` for something that is neither
target      ``("o", "case", 0)`` ``("none",)`` (model-level), bulk
            ``("ol", "case", (0, 1))`` ``("oq", "case", (0, 1))``
            ``("oall", "case")``, ``("new", "case")`` an unsaved instance,
            ``("proxy", 0)`` a ``ClosedCase`` for ``case`` 0
"""

from __future__ import annotations

import uuid
from collections.abc import Callable
from typing import Any

from django.contrib.auth import get_user_model
from django.contrib.auth.models import AnonymousUser, Group, Permission
from django.db import transaction
from django.db.models import QuerySet

from parity.harness import divergences
from parity.harness.sides import GUARDIAN, SIDES, WALLS, Side
from parity.harness.world import APP, MODEL_KEYS, MODELS, ModelInfo, World, WorldSpec
from parity.parityapp.models import ClosedCase

Op = tuple
Outcome = tuple

#: Walls keeps django-guardian's exception names; only the base class differs.
_EXCEPTION_ALIASES = {"WallsError": "GuardianError"}

SHARED_OPS = frozenset(
    {
        "member",
        "flag",
        "del_user",
        "rev_user",
        "del_group",
        "rev_group",
        "del_obj",
        "rev_obj",
    }
)


_UNSAVED_UUID = uuid.UUID("0badc0de-0000-4000-8000-000000000000")


class Skip(Exception):
    """The operation does not apply to the world as it is now."""


# ---------------------------------------------------------------- resolving
def perm_arg(world: World, ref: tuple) -> Any:
    if ref[0] == "s":
        return ref[1]
    return world.permission(ref[1], ref[2])


def perm_codename(ref: tuple) -> str:
    """The bare codename a reference ends up meaning."""
    if ref[0] == "p":
        return ref[2]
    return ref[1].split(".", 1)[1] if "." in ref[1] else ref[1]


def ident_arg(world: World, ref: tuple, *, write: bool = False) -> Any:
    """Turn an identity reference into what the libraries are handed.

    Writes for a deleted user or group are skipped: the row a grant would
    point at is gone, and the databases only notice at commit.
    """
    kind = ref[0]
    if kind == "u":
        if write and not world.user_alive(ref[1]):
            raise Skip("user is deleted")
        return world.user(ref[1])
    if kind == "anon":
        if write and not world.user_alive(0):
            raise Skip("anonymous user row is deleted")
        return AnonymousUser()
    if kind == "g":
        if not world.groups:
            raise Skip("no groups")
        if write and not world.group_alive(ref[1]):
            raise Skip("group is deleted")
        return world.group(ref[1])
    if kind in ("ul", "uq"):
        if write and not all(world.user_alive(i) for i in ref[1]):
            raise Skip("a user is deleted")
        if kind == "ul":
            return [world.user(i) for i in ref[1]]
        pks = [world.users[i % len(world.users)]["pk"] for i in ref[1]]
        return get_user_model().objects.filter(pk__in=pks)
    if kind in ("gl", "gq"):
        if not world.groups:
            raise Skip("no groups")
        if write and not all(world.group_alive(j) for j in ref[1]):
            raise Skip("a group is deleted")
        if kind == "gl":
            return [world.group(j) for j in ref[1]]
        pks = [world.groups[j % len(world.groups)]["pk"] for j in ref[1]]
        return Group.objects.filter(pk__in=pks)
    if kind == "bad":
        return {
            "none": None,
            "str": "somebody",
            "int": 1,
            "perm": Permission.objects.first(),
            "mixed": [world.user(1), world.group(0)] if world.groups else ["x"],
        }[ref[1]]
    raise ValueError(f"unknown identity reference {ref!r}")


def ident_kind(ref: tuple) -> str | None:
    """ "user", "group" or ``None`` when the reference is neither."""
    if ref[0] in ("u", "anon", "ul", "uq"):
        return "user"
    if ref[0] in ("g", "gl", "gq"):
        return "group"
    return None


def target_info(ref: tuple) -> ModelInfo | None:
    if ref[0] in ("o", "ol", "oq", "oall", "new"):
        return MODELS[ref[1]]
    if ref[0] == "proxy":
        return MODELS["case"]
    return None


def target_arg(world: World, ref: tuple, *, write: bool = False) -> Any:
    """Turn a target reference into an instance, list, queryset or ``None``.

    Reads may name a deleted object (the instance outlives the row). Writes
    may too where the grant goes to a generic table; a direct table has a
    real foreign key, so those writes are skipped.
    """
    kind = ref[0]
    if kind == "none":
        return None
    info = target_info(ref)
    assert info is not None
    if info.key not in world.objects:
        raise Skip("model is not part of this world")
    if kind == "o":
        if write and info.any_direct and not world.obj_alive(info.key, ref[2]):
            raise Skip("object is deleted and the table is direct")
        return world.obj(info.key, ref[2])
    if kind == "proxy":
        if write and not world.obj_alive("case", ref[1]):
            raise Skip("object is deleted and the table is direct")
        return world.obj("case", ref[1], model=ClosedCase)
    if kind == "new":
        instance = info.model()
        if info.pk_kind == "uuid":
            # The default is random; both libraries must see the same key.
            instance.pk = _UNSAVED_UUID
        return instance
    if kind == "ol":
        if write and info.any_direct:
            if not all(world.obj_alive(info.key, k) for k in ref[2]):
                raise Skip("an object is deleted and the table is direct")
        return [world.obj(info.key, k) for k in ref[2]]
    if kind == "oq":
        pks = [world.pk(info.key, k) for k in ref[2]]
        return info.model.objects.filter(pk__in=pks)
    if kind == "oall":
        return info.model.objects.all()
    raise ValueError(f"unknown target reference {ref!r}")


def is_bulk_target(ref: tuple) -> bool:
    return ref[0] in ("ol", "oq", "oall")


def is_bulk_ident(ref: tuple) -> bool:
    return ref[0] in ("ul", "uq", "gl", "gq") or ref == ("bad", "mixed")


# -------------------------------------------------------------- normalising
def exception_name(exc: BaseException) -> str:
    name = type(exc).__name__
    return _EXCEPTION_ALIASES.get(name, name)


def _row_key(world: World, row: Any) -> tuple:
    who = row.user_id if hasattr(row, "user_id") else row.group_id
    where = row.object_pk if hasattr(row, "object_pk") else row.content_object_id
    return (who, world.codename(row.permission_id), str(where))


def normalize_write(world: World, value: Any) -> Any:
    """Reduce a write's return value to what both libraries should agree on."""
    if value is None:
        return None
    if isinstance(value, Permission):
        return ("permission", value.content_type.model, value.codename)
    if isinstance(value, tuple) and len(value) == 2 and isinstance(value[1], dict):
        return ("deleted", value[0])
    if isinstance(value, list):
        return ("rows", sorted(_row_key(world, row) for row in value))
    if hasattr(value, "permission_id"):
        return ("row", _row_key(world, value))
    return ("value", repr(value))


def guarded(world: World, call: Callable[[], Any], normalize: Any = None) -> Outcome:
    """Run ``call`` in a savepoint; a failure leaves the database untouched."""
    try:
        with transaction.atomic():
            value = call()
            if normalize is not None:
                value = normalize(world, value)
    except Skip:
        raise
    except Exception as exc:  # noqa: BLE001 - whatever it raises is the answer
        return ("raises", exception_name(exc))
    return ("ok", value)


# ---------------------------------------------------------------- executing
def apply(world: World, op: Op) -> tuple[Outcome, Outcome] | None:
    """Apply ``op``. Returns ``(guardian outcome, walls outcome)``.

    ``None`` means the operation was shared, did not apply to the current
    world, or falls under a documented divergence the suite steers around
    (see :mod:`parity.harness.divergences`).
    """
    name = op[0]
    world.touch()
    if name in SHARED_OPS:
        _apply_shared(world, op)
        return None
    if divergences.steer_around(world, op):
        return None
    try:
        return tuple(_apply_on(side, world, op) for side in SIDES)  # type: ignore[return-value]
    except Skip:
        return None
    finally:
        world.touch()


def _apply_shared(world: World, op: Op) -> None:
    name = op[0]
    if name == "member":
        _, user_index, group_index, joined = op
        if not world.groups:
            return
        if not (world.user_alive(user_index) and world.group_alive(group_index)):
            return
        user, group = world.user(user_index), world.group(group_index)
        if joined:
            user.groups.add(group)
        else:
            user.groups.remove(group)
    elif name == "flag":
        world.set_flag(op[1], op[2], op[3])
    elif name == "del_user":
        world.delete_user(op[1])
    elif name == "rev_user":
        world.revive_user(op[1])
    elif name == "del_group":
        if world.groups:
            world.delete_group(op[1])
    elif name == "rev_group":
        if world.groups:
            world.revive_group(op[1])
    elif name == "del_obj":
        if op[1] in world.objects:
            world.delete_obj(op[1], op[2])
    elif name == "rev_obj":
        if op[1] in world.objects:
            world.revive_obj(op[1], op[2])


def _apply_on(side: Side, world: World, op: Op) -> Outcome:
    name = op[0]
    if name in ("assign", "remove"):
        _, perm, ident, target = op
        function = getattr(side.shortcuts, f"{name}_perm")
        args = (
            perm_arg(world, perm),
            ident_arg(world, ident, write=True),
            target_arg(world, target, write=True),
        )
        if side is GUARDIAN and divergences.bulk_assign_by_effective_perm(world, op):
            return guarded(
                world,
                lambda: _assign_each(
                    side, world, perm, ident, target, strip_label=True
                ),
            )
        return guarded(world, lambda: function(*args), normalize_write)

    if name == "mgr":
        _, method, kind, perm, ident, target, ignore_conflicts = op
        info = target_info(target)
        assert info is not None
        args = (
            perm_arg(world, perm),
            ident_arg(world, ident, write=True),
            target_arg(world, target, write=True),
        )
        # The manager a caller would reach for: the one the library names
        # for the object in hand (a proxy may have a content type, and so a
        # table, of its own).
        anchor = args[2]
        if isinstance(anchor, QuerySet):
            anchor = anchor.model
        elif isinstance(anchor, list):
            anchor = anchor[0] if anchor else info.model
        manager = side.perm_model(kind, anchor).objects
        kwargs = {}
        if method in ("bulk_assign_perm", "assign_perm_to_many"):
            kwargs["ignore_conflicts"] = ignore_conflicts
        if side is GUARDIAN and divergences.bulk_assign_by_effective_perm(world, op):
            return guarded(
                world,
                lambda: _assign_each(
                    side, world, perm, ident, target, strip_label=False
                ),
            )
        return guarded(
            world, lambda: getattr(manager, method)(*args, **kwargs), normalize_write
        )

    if name == "mixin":
        _, action, ident, perm, target = op
        mixin = side.user_mixin if ident_kind(ident) == "user" else side.group_mixin
        method = mixin.add_obj_perm if action == "add" else mixin.del_obj_perm
        args = (
            ident_arg(world, ident, write=True),
            perm_arg(world, perm),
            target_arg(world, target, write=True),
        )
        return guarded(world, lambda: method(*args), normalize_write)

    if name == "form":
        _, ident, target, codenames = op
        form_class = (
            side.forms.UserObjectPermissionsForm
            if ident_kind(ident) == "user"
            else side.forms.GroupObjectPermissionsForm
        )
        who = ident_arg(world, ident, write=True)
        obj = target_arg(world, target, write=True)

        def submit() -> Any:
            form = form_class(who, obj, {"permissions": list(codenames)})
            shape = (
                sorted(code for code, _ in form.fields["permissions"].choices),
                sorted(form.fields["permissions"].initial),
            )
            if not form.is_valid():
                return ("invalid", shape, sorted(form.errors))
            form.save_obj_perms()
            return ("saved", shape)

        return guarded(world, submit)

    if name == "multi":
        _, method, perms, ident, target = op
        who = ident_arg(world, ident, write=True)
        obj = target_arg(world, target, write=True)
        perm_args = [perm_arg(world, perm) for perm in perms]
        if side is WALLS:
            function = getattr(side.shortcuts, method)
            return guarded(
                world, lambda: function(perm_args, who, obj), normalize_write
            )
        return guarded(
            world,
            lambda: _multi_through_guardian(side, world, method, perm_args, who, obj),
            normalize_write,
        )

    if name == "orphans":
        return guarded(world, lambda: side.utils.clean_orphan_obj_perms())

    raise ValueError(f"unknown operation {op!r}")


def _stored(side: Side, kind: str, who: Any, obj: Any) -> Any:
    """Rows ``side`` stores for one identity on one object."""
    from guardian.ctypes import get_content_type

    model = side.perm_model(kind, obj)
    rows = model.objects.filter(**{kind: who})
    if model.objects.is_generic():
        return rows.filter(content_type=get_content_type(obj), object_pk=str(obj.pk))
    return rows.filter(content_object_id=obj.pk)


def _assign_each(
    side: Side,
    world: World,
    perm: tuple,
    ident: tuple,
    target: tuple,
    *,
    strip_label: bool,
) -> Any:
    """What a bulk grant to a user means, spelled out one object at a time.

    Stands in for django-guardian's ``bulk_assign_perm`` where it decides by
    the user's *effective* permission instead of the stored grants (see
    :func:`parity.harness.divergences.bulk_assign_by_effective_perm`).
    Returns what the bulk call returns: the rows that were created.
    """
    from guardian.ctypes import get_content_type

    user, _ = side.utils.get_identity(ident_arg(world, ident, write=True))
    objects = target_arg(world, target, write=True)
    permission = perm_arg(world, perm)
    if strip_label and isinstance(permission, str) and "." in permission:
        permission = permission.split(".", 1)[1]  # what the shortcut does
    if isinstance(objects, list) and not objects:
        # An empty list is answered before the permission is looked at.
        return None if strip_label else ("rows", [])
    model = objects[0].__class__ if isinstance(objects, list) else objects.model
    if isinstance(permission, str):
        permission = Permission.objects.get(
            content_type=get_content_type(model), codename=permission
        )
    instances = list(objects)
    manager = side.perm_model("user", model).objects
    created = []
    for instance in instances:
        if _stored(side, "user", user, instance).filter(permission=permission).exists():
            continue
        created.append(manager.assign_perm(permission, user, instance))
    return normalize_write(world, created)


def _multi_through_guardian(
    side: Side, world: World, method: str, perms: list, who: Any, obj: Any
) -> Any:
    """``assign_perms`` / ``remove_perms`` / ``set_perms`` as guardian calls.

    The three are Walls additions; this is what they are documented to be
    equivalent to, written with django-guardian's single-permission calls.
    """
    from guardian.ctypes import get_content_type

    user, group = side.utils.get_identity(who)
    kind, who = ("user", user) if user is not None else ("group", group)
    manager = side.perm_model(kind, obj).objects
    stripped = [
        perm.split(".", 1)[1] if isinstance(perm, str) and "." in perm else perm
        for perm in perms
    ]
    if method == "assign_perms":
        # One row per permission, however often or however it was named.
        rows = {}
        for perm in stripped:
            row = manager.assign_perm(perm, who, obj)
            rows[row.permission_id] = row
        return list(rows.values())
    if method == "remove_perms":
        return (sum(manager.remove_perm(perm, who, obj)[0] for perm in stripped), {})
    # set_perms: exactly these, anything else revoked.
    if getattr(obj, "pk", None) is None:
        raise side.exceptions.ObjectNotPersisted("not persisted")
    ctype = get_content_type(obj)
    keep = []
    for perm in stripped:
        if isinstance(perm, str):
            perm = Permission.objects.get(content_type=ctype, codename=perm)
        elif perm.content_type_id != ctype.pk:
            from django.core.exceptions import ValidationError

            raise ValidationError("permission of another content type")
        keep.append(perm)
    _stored(side, kind, who, obj).exclude(permission__in=keep).delete()
    for perm in keep:
        manager.assign_perm(perm, who, obj)
    return None


# --------------------------------------------------------------- generating
class OpGenerator:
    """Draws operations for a world of a given shape."""

    def __init__(self, spec: WorldSpec, chooser: Any) -> None:
        self.spec = spec
        self.c = chooser
        self.infos = spec.infos()

    # ------------------------------------------------------------ pieces
    def user_index(self) -> int:
        # 0 is the anonymous user row; plain users come first when shrinking.
        return self.c.integer(1, self.spec.users + 1) % (self.spec.users + 1)

    def group_index(self) -> int:
        return self.c.integer(0, max(self.spec.groups - 1, 0))

    def obj_index(self) -> int:
        return self.c.integer(0, self.spec.objects - 1)

    def info(self) -> ModelInfo:
        return self.c.choice(self.infos)

    def single_ident(self) -> tuple:
        options = [(("u", self.user_index()), 6)]
        if self.spec.groups:
            options.append((("g", self.group_index()), 5))
        options.append((("anon",), 1))
        return self.c.weighted(options)

    def bulk_ident(self) -> tuple:
        users = list(range(self.spec.users + 1))
        options = [
            (("ul", tuple(self.c.subset(users, 0, 3))), 4),
            (("uq", tuple(self.c.subset(users, 0, 3))), 4),
        ]
        if self.spec.groups:
            groups = list(range(self.spec.groups))
            options += [
                (("gl", tuple(self.c.subset(groups, 0, 3))), 3),
                (("gq", tuple(self.c.subset(groups, 0, 3))), 3),
            ]
        return self.c.weighted(options)

    def bad_ident(self) -> tuple:
        return ("bad", self.c.choice(["none", "str", "int", "perm", "mixed"]))

    def codename(self, info: ModelInfo) -> str:
        return self.c.choice(info.codenames)

    def perm(self, info: ModelInfo, *, strange: bool = True) -> tuple:
        """A permission reference; mostly valid for ``info``."""
        code = self.codename(info)
        options: list[tuple[tuple, int]] = [
            (("s", code), 10),
            (("s", f"{APP}.{code}"), 5),
            (("p", info.model._meta.model_name, code), 4),
        ]
        if strange:
            other = MODELS[self.c.choice([k for k in MODEL_KEYS if k != info.key])]
            foreign = self.c.choice(other.codenames)
            options += [
                (("s", foreign), 1),
                (("p", other.model._meta.model_name, foreign), 1),
                (("s", self.c.choice(self._bogus(code))), 1),
            ]
            if info.key == "case":
                options.append((("s", "view_closedcase"), 1))
                options.append((("p", "closedcase", "view_closedcase"), 1))
        return self.c.weighted(options)

    @staticmethod
    def _bogus(code: str) -> list[str]:
        return [
            "nope",
            f"{APP}.nope",
            f"elsewhere.{code}",
            "auth.change_user",
            f"{APP}.{code}.x",
            "",
            ".",
            f".{code}",
            f"{APP}.",
            code.upper(),
            f" {code}",
        ]

    def single_target(self, info: ModelInfo) -> tuple:
        options: list[tuple[tuple, int]] = [(("o", info.key, self.obj_index()), 14)]
        if info.key == "case":
            options.append((("proxy", self.obj_index()), 1))
        if divergences.unsaved_instance_is_safe(info):
            options.append((("new", info.key), 1))
        return self.c.weighted(options)

    def bulk_target(self, info: ModelInfo) -> tuple:
        indexes = list(range(self.spec.objects))
        picked = tuple(self.c.subset(indexes, 0, 4))
        return self.c.weighted(
            [
                (("ol", info.key, picked), 4),
                (("oq", info.key, picked), 4),
                (("oall", info.key), 2),
            ]
        )

    def global_perm(self) -> tuple:
        info = self.info()
        code = self.codename(info)
        return self.c.weighted(
            [
                (("s", f"{APP}.{code}"), 8),
                (("p", info.model._meta.model_name, code), 3),
                (("s", code), 1),
                (("s", f"{APP}.nope"), 1),
            ]
        )

    # --------------------------------------------------------- operations
    def op(self) -> Op:
        kind = self.c.weighted(
            [
                ("grant", 26),
                ("revoke", 10),
                ("member", 10),
                ("bulk_objects", 6),
                ("bulk_idents", 6),
                ("global", 7),
                ("flag", 5),
                ("manager", 6),
                ("multi", 6),
                ("form", 4),
                ("mixin", 4),
                ("lifecycle", 5),
                ("misuse", 3),
                ("orphans", 1),
            ]
        )
        return getattr(self, f"_{kind}")()

    def _grant(self) -> Op:
        info = self.info()
        return (
            "assign",
            self.perm(info),
            self.single_ident(),
            self.single_target(info),
        )

    def _revoke(self) -> Op:
        info = self.info()
        return (
            "remove",
            self.perm(info),
            self.single_ident(),
            self.single_target(info),
        )

    def _member(self) -> Op:
        return ("member", self.user_index(), self.group_index(), self.c.boolean(0.75))

    def _flag(self) -> Op:
        flag = self.c.choice(["is_superuser", "is_active"])
        value = self.c.boolean(0.5)
        return ("flag", self.user_index(), flag, value)

    def _bulk_objects(self) -> Op:
        info = self.info()
        name = self.c.weighted([("assign", 3), ("remove", 2)])
        return (name, self.perm(info), self.single_ident(), self.bulk_target(info))

    def _bulk_idents(self) -> Op:
        info = self.info()
        name = self.c.weighted([("assign", 3), ("remove", 2)])
        return (name, self.perm(info), self.bulk_ident(), self.single_target(info))

    def _global(self) -> Op:
        name = self.c.weighted([("assign", 3), ("remove", 1)])
        return (name, self.global_perm(), self.single_ident(), ("none",))

    def _manager(self) -> Op:
        info = self.info()
        method = self.c.choice(
            [
                "assign_perm",
                "remove_perm",
                "bulk_assign_perm",
                "bulk_remove_perm",
                "assign_perm_to_many",
                "remove_perm_from_many",
            ]
        )
        kind = self.c.choice(["user", "group"]) if self.spec.groups else "user"
        users = list(range(self.spec.users + 1))
        groups = list(range(self.spec.groups))
        if method in ("assign_perm_to_many", "remove_perm_from_many"):
            pool, tags = (
                (users, ("ul", "uq")) if kind == "user" else (groups, ("gl", "gq"))
            )
            ident: tuple = (self.c.choice(tags), tuple(self.c.subset(pool, 0, 3)))
            target = ("o", info.key, self.obj_index())
        else:
            ident = (
                ("u", self.user_index())
                if kind == "user"
                else ("g", self.group_index())
            )
            if method.startswith("bulk"):
                target = self.bulk_target(info)
            else:
                target = self.single_target(info)
        return (
            "mgr",
            method,
            kind,
            self.perm(info),
            ident,
            target,
            self.c.boolean(0.3),
        )

    def _multi(self) -> Op:
        info = self.info()
        method = self.c.choice(["assign_perms", "remove_perms", "set_perms"])
        count = self.c.integer(0, 4)
        perms = tuple(
            self.perm(info, strange=self.c.boolean(0.1)) for _ in range(count)
        )
        return (
            "multi",
            method,
            perms,
            self.single_ident(),
            ("o", info.key, self.obj_index()),
        )

    def _form(self) -> Op:
        info = self.info()
        codes = self.c.subset(list(info.codenames), 0, len(info.codenames))
        if self.c.boolean(0.1):
            codes = [*codes, "nope"]
        return (
            "form",
            self.single_ident(),
            ("o", info.key, self.obj_index()),
            tuple(codes),
        )

    def _mixin(self) -> Op:
        info = self.info()
        ident = ("u", self.user_index())
        if self.spec.groups and self.c.boolean(0.5):
            ident = ("g", self.group_index())
        action = self.c.weighted([("add", 3), ("del", 2)])
        return ("mixin", action, ident, self.perm(info), self.single_target(info))

    def _lifecycle(self) -> Op:
        info = self.info()
        return self.c.weighted(
            [
                (("del_obj", info.key, self.obj_index()), 4),
                (("rev_obj", info.key, self.obj_index()), 4),
                (("del_user", self.user_index()), 2),
                (("rev_user", self.user_index()), 2),
                (("del_group", self.group_index()), 2),
                (("rev_group", self.group_index()), 2),
            ]
        )

    def _misuse(self) -> Op:
        """Calls a caller could plausibly get wrong."""
        info = self.info()
        name = self.c.choice(["assign", "remove"])
        return self.c.weighted(
            [
                # Neither a user nor a group. (With a valid permission: when
                # two things are wrong at once, which one is reported first
                # is not something the libraries need to agree on.)
                (
                    (
                        name,
                        self.perm(info, strange=False),
                        self.bad_ident(),
                        ("o", info.key, self.obj_index()),
                    ),
                    3,
                ),
                # Several identities and several objects at once.
                ((name, self.perm(info), self.bulk_ident(), self.bulk_target(info)), 2),
                # A model-level change for several identities.
                ((name, self.global_perm(), self.bulk_ident(), ("none",)), 2),
                # An object-level codename used model-level, and the reverse.
                ((name, ("s", self.codename(info)), self.single_ident(), ("none",)), 1),
            ]
        )

    def _orphans(self) -> Op:
        return ("orphans",)


def opening_moves(spec: WorldSpec, chooser: Any, count: int) -> list[Op]:
    """Grants and memberships only: gets a world into an interesting state fast."""
    generator = OpGenerator(spec, chooser)
    moves: list[Op] = []
    for _ in range(count):
        info = generator.info()
        if chooser.boolean(0.3) and spec.groups:
            moves.append(
                ("member", generator.user_index(), generator.group_index(), True)
            )
        else:
            moves.append(
                (
                    "assign",
                    ("s", generator.codename(info)),
                    generator.single_ident(),
                    ("o", info.key, generator.obj_index()),
                )
            )
    return moves
