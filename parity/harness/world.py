"""The shared state both libraries are asked about.

A :class:`World` is a handful of users, groups and target objects. Operations
and probes never hold model instances; they name things by position
(``("u", 2)``, ``("o", "folder", 0)``), so a recorded sequence can be printed,
replayed and shrunk. The world turns a reference into a *fresh* instance for
whichever library is asking, so that nothing one library caches on an
instance can leak into the other's answer.
"""

from __future__ import annotations

import copy
import uuid
from dataclasses import dataclass, field
from typing import Any

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group, Permission
from django.contrib.contenttypes.models import ContentType

from parity.parityapp import models as app_models

APP = "parityapp"
ANONYMOUS_USERNAME = "AnonymousUser"


def create_user(name: str, **fields: Any) -> Any:
    """A saved user of whatever the user model is, identified by ``name``."""
    User = get_user_model()
    return User.objects.create(**{User.USERNAME_FIELD: name}, **fields)


def users_named(name: str) -> Any:
    User = get_user_model()
    return User.objects.filter(**{User.USERNAME_FIELD: name})


@dataclass(frozen=True)
class ModelInfo:
    """One target model and how each library stores grants on it."""

    key: str
    model: Any
    user_storage: str  # "direct" | "generic"
    group_storage: str
    pk_kind: str  # "auto" | "uuid" | "text" | "bigint"

    @property
    def codenames(self) -> tuple[str, ...]:
        meta = self.model._meta
        defaults = tuple(f"{a}_{meta.model_name}" for a in meta.default_permissions)
        return defaults + tuple(code for code, _ in meta.permissions)

    @property
    def any_direct(self) -> bool:
        return "direct" in (self.user_storage, self.group_storage)

    def storage(self, kind: str) -> str:
        return self.user_storage if kind == "user" else self.group_storage


MODELS: dict[str, ModelInfo] = {
    info.key: info
    for info in (
        ModelInfo("case", app_models.Case, "direct", "direct", "auto"),
        ModelInfo("evidence", app_models.Evidence, "direct", "direct", "uuid"),
        ModelInfo("brief", app_models.Brief, "direct", "direct", "text"),
        ModelInfo("hybrid", app_models.Hybrid, "direct", "generic", "auto"),
        ModelInfo("folder", app_models.Folder, "generic", "generic", "auto"),
        ModelInfo("doc", app_models.Doc, "generic", "generic", "uuid"),
        ModelInfo("label", app_models.Label, "generic", "generic", "text"),
        ModelInfo("ledger", app_models.Ledger, "generic", "generic", "bigint"),
        ModelInfo("filing", app_models.Filing, "generic", "generic", "auto"),
    )
}
MODEL_KEYS = tuple(MODELS)

#: Text keys that have tripped up key handling somewhere: digits that look
#: like another model's integer key, case, whitespace, quoting, SQL and regex
#: metacharacters, and text that looks like a UUID.
TEXT_KEYS = (
    "1",
    "alpha",
    "2",
    "Alpha",
    "01",
    "a b",
    "naïve-ü",
    "x'y\"z",
    "100%_done\\",
    " lead",
    "-1",
    "0",
    "1.0",
    "00000000-0000-0000-0000-000000000001",
    "^[0-9]+$",
    "None",
    "k" * 80,
)

#: 64-bit keys: zero, negative, small, and values with 18, 19 and the maximum
#: number of digits (snowflake-style identifiers have 19).
BIGINT_KEYS = (
    1,
    0,
    -1,
    2,
    999_999_999_999_999_999,
    1_000_000_000_000_000_000,
    2**63 - 1,
    -(2**63),
    1_541_815_603_606_036_480,
    -999_999_999_999_999_999,
)

_UUID_SPACE = uuid.UUID("6ba7b810-9dad-11d1-80b4-00c04fd430c8")
UUID_KEYS = (
    uuid.UUID(int=0),
    uuid.UUID("ffffffff-ffff-ffff-ffff-ffffffffffff"),
    uuid.UUID("00000000-0000-0000-0000-000000000001"),
    uuid.UUID("12345678-1234-5678-1234-567812345678"),
    uuid.UUID("abcdefab-cdef-abcd-efab-cdefabcdefab"),
)


@dataclass(frozen=True)
class WorldSpec:
    """Size and shape of a world. Small on purpose: collisions find bugs."""

    models: tuple[str, ...] = ("case", "folder")
    users: int = 3  # besides the anonymous user row, which is always user 0
    groups: int = 2
    objects: int = 3
    #: Where in the lists of awkward text / 64-bit / UUID keys this world
    #: starts, so that different worlds use different keys.
    key_offset: int = 0

    def infos(self) -> list[ModelInfo]:
        return [MODELS[key] for key in self.models]


@dataclass
class World:
    spec: WorldSpec
    users: list[dict[str, Any]] = field(default_factory=list)
    groups: list[dict[str, Any]] = field(default_factory=list)
    objects: dict[str, list[dict[str, Any]]] = field(default_factory=dict)
    _codenames: dict[int, str] = field(default_factory=dict)
    #: Checkers that live across operations, per library (see probes).
    checkers: dict[tuple[str, Any], Any] = field(default_factory=dict)
    #: Bumped by every operation; instances handed out for reading are kept
    #: for as long as nothing has changed.
    generation: int = 0
    _readers: dict[tuple[str, int], Any] = field(default_factory=dict)

    # ---------------------------------------------------------------- build
    @classmethod
    def build(cls, spec: WorldSpec) -> World:
        world = cls(spec)
        User = get_user_model()
        anonymous = users_named(ANONYMOUS_USERNAME).first() or create_user(
            ANONYMOUS_USERNAME
        )
        if not (anonymous.is_active and not anonymous.is_superuser):
            User.objects.filter(pk=anonymous.pk).update(
                is_active=True, is_superuser=False
            )
        world.users.append(world._user_record(anonymous.pk, ANONYMOUS_USERNAME))
        for index in range(1, spec.users + 1):
            name = f"parity-user-{index}"
            world.users.append(world._user_record(create_user(name).pk, name))
        for index in range(spec.groups):
            group = Group.objects.create(name=f"parity-group-{index}")
            world.groups.append({"pk": group.pk, "name": group.name, "alive": True})
        for info in spec.infos():
            world.objects[info.key] = []
            for index in range(spec.objects):
                created = world._create(info, index)
                world.objects[info.key].append({"pk": created.pk, "alive": True})
        return world

    @staticmethod
    def _user_record(pk: Any, username: str) -> dict[str, Any]:
        return {
            "pk": pk,
            "username": username,
            "is_active": True,
            "is_superuser": False,
            "alive": True,
        }

    def _create(self, info: ModelInfo, index: int, pk: Any = None) -> Any:
        model = info.model
        if pk is None and info.pk_kind != "auto":
            pk = self._fresh_key(info, index)
        if info.pk_kind == "auto":
            if pk is not None:
                return model.objects.create(pk=pk, name=f"{info.key}-{index}")
            return model.objects.create(name=f"{info.key}-{index}")
        return model.objects.create(pk=pk)

    def _fresh_key(self, info: ModelInfo, index: int) -> Any:
        """The key of a new object: from the lists of awkward keys, and now
        and then a copy of another model's integer key, so that one
        ``object_pk`` string names objects of two content types."""
        position = self.spec.key_offset + index
        taken = {row["pk"] for row in self.objects.get(info.key, [])}
        neighbours = [
            row["pk"]
            for key, rows in self.objects.items()
            if MODELS[key].pk_kind == "auto"
            for row in rows
        ]
        if info.pk_kind == "uuid":
            if position < len(UUID_KEYS):
                return UUID_KEYS[position]
            return uuid.uuid5(_UUID_SPACE, f"{info.key}-{position}")
        if info.pk_kind == "text":
            wanted: Any = TEXT_KEYS[position % len(TEXT_KEYS)]
            if index == 0 and neighbours:
                wanted = str(neighbours[0])
            return wanted if wanted not in taken else f"key-{position}"
        wanted = BIGINT_KEYS[position % len(BIGINT_KEYS)]
        if index == 0 and neighbours:
            wanted = neighbours[0]
        return wanted if wanted not in taken else 1_000_000 + position

    # ------------------------------------------------------------- liveness
    def user_alive(self, index: int) -> bool:
        return self.users[index % len(self.users)]["alive"]

    def group_alive(self, index: int) -> bool:
        return bool(self.groups) and self.groups[index % len(self.groups)]["alive"]

    def obj_alive(self, key: str, index: int) -> bool:
        rows = self.objects[key]
        return rows[index % len(rows)]["alive"]

    # ------------------------------------------------------------ instances
    def user(self, index: int) -> Any:
        """A fresh instance of user ``index``, as if just loaded."""
        record = self.users[index % len(self.users)]
        User = get_user_model()
        user = User(
            pk=record["pk"],
            is_active=record["is_active"],
            is_superuser=record["is_superuser"],
            **{User.USERNAME_FIELD: record["username"]},
        )
        user._state.adding = False
        user._state.db = "default"
        return user

    def reader(self, side: str, index: int) -> Any:
        """User ``index`` as one library sees it between two operations.

        Django keeps a user's model-level permissions on the instance, as a
        request does. Reusing the instance until the next operation is what
        a view would do, and saves two queries on every question. Each
        library gets an instance of its own.
        """
        slot = (side, index % len(self.users))
        if slot not in self._readers:
            self._readers[slot] = self.user(index)
        return self._readers[slot]

    def touch(self) -> None:
        """Something changed: every instance handed out for reading is stale."""
        self.generation += 1
        self._readers.clear()

    def group(self, index: int) -> Any:
        record = self.groups[index % len(self.groups)]
        group = Group(pk=record["pk"], name=record["name"])
        group._state.adding = False
        group._state.db = "default"
        return group

    def obj(self, key: str, index: int, model: Any = None) -> Any:
        """A fresh instance of an object; a deleted one keeps its key."""
        rows = self.objects[key]
        model = model or MODELS[key].model
        instance = model(pk=rows[index % len(rows)]["pk"])
        instance._state.adding = False
        instance._state.db = "default"
        return instance

    def pk(self, key: str, index: int) -> Any:
        rows = self.objects[key]
        return rows[index % len(rows)]["pk"]

    # ------------------------------------------------------- shared changes
    def set_flag(self, index: int, flag: str, value: bool) -> None:
        record = self.users[index % len(self.users)]
        record[flag] = value
        get_user_model().objects.filter(pk=record["pk"]).update(**{flag: value})

    def delete_user(self, index: int) -> None:
        record = self.users[index % len(self.users)]
        get_user_model().objects.filter(pk=record["pk"]).delete()
        record["alive"] = False

    def revive_user(self, index: int) -> None:
        record = self.users[index % len(self.users)]
        if not record["alive"]:
            create_user(
                record["username"],
                pk=record["pk"],
                is_active=record["is_active"],
                is_superuser=record["is_superuser"],
            )
            record["alive"] = True

    def delete_group(self, index: int) -> None:
        record = self.groups[index % len(self.groups)]
        Group.objects.filter(pk=record["pk"]).delete()
        record["alive"] = False

    def revive_group(self, index: int) -> None:
        record = self.groups[index % len(self.groups)]
        if not record["alive"]:
            Group.objects.create(pk=record["pk"], name=record["name"])
            record["alive"] = True

    def delete_obj(self, key: str, index: int) -> None:
        rows = self.objects[key]
        record = rows[index % len(rows)]
        info = MODELS[key]
        # Through instances, so that multi-table parents and cascades go too.
        for instance in info.model.objects.filter(pk=record["pk"]):
            instance.delete()
        record["alive"] = False

    def revive_obj(self, key: str, index: int) -> None:
        rows = self.objects[key]
        record = rows[index % len(rows)]
        if not record["alive"]:
            self._create(MODELS[key], index % len(rows), pk=record["pk"])
            record["alive"] = True

    # -------------------------------------------------------------- lookups
    def codename(self, permission_id: int) -> str:
        if not self._codenames:
            self._codenames.update(Permission.objects.values_list("pk", "codename"))
        return self._codenames[permission_id]

    def permission(self, model_name: str, codename: str) -> Permission:
        """A ``Permission`` by natural key; a fresh copy every time."""
        ctype = ContentType.objects.get_by_natural_key(APP, model_name)
        return copy.copy(_permission(ctype.pk, codename))


_permission_cache: dict[tuple[int, str], Permission] = {}


def _permission(ctype_id: int, codename: str) -> Permission:
    key = (ctype_id, codename)
    if key not in _permission_cache:
        _permission_cache[key] = Permission.objects.get(
            content_type_id=ctype_id, codename=codename
        )
    return _permission_cache[key]
