"""Evaluating ethical walls.

Everything here answers one question: *is this user walled off from this
object for this permission?*  The answer is computed in SQL so that the same
rule drives single-object checks and queryset filtering.

Typical use::

    from walls import barriers

    visible = barriers.exclude_walled(Matter.objects.all(), request.user)
    if barriers.is_walled(request.user, matter, "matters.view_matter"):
        raise PermissionDenied

Walls are already applied by ``ObjectPermissionChecker``, the authentication
backend, ``get_objects_for_user`` and everything built on them; reach for
this module when a project composes its own permission queries.

Cascades
--------
Protecting a parent can protect its children. Declare the link once::

    barriers.register_cascade(Document, Matter, via="matter")

After that a wall around a ``Matter`` also walls off its ``Document`` rows.
``via`` is either an ORM lookup from the child to the parent's primary key,
or a callable that receives a subquery of walled parent keys and returns a
``Q`` on the child.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable
from typing import Any

from django.contrib.auth.models import AnonymousUser
from django.db import connections, models
from django.db.models import (
    BigIntegerField,
    BooleanField,
    Case,
    CharField,
    Exists,
    OuterRef,
    Q,
    QuerySet,
    Value,
    When,
)
from django.db.models.functions import Cast, Replace

from walls import registry
from walls.conf import settings as walls_settings
from walls.ctypes import get_content_type
from walls.exceptions import WallViolation

Via = str | Callable[[Any], Q]

_cascades: dict[type[models.Model], list[tuple[type[models.Model], Via]]] = {}


# ------------------------------------------------------------------ cascades
def register_cascade(
    child: type[models.Model], parent: type[models.Model], via: Via
) -> None:
    """Make walls around ``parent`` objects cover their ``child`` objects."""
    links = _cascades.setdefault(child, [])
    links[:] = [(model, link) for model, link in links if model is not parent]
    links.append((parent, via))


def unregister_cascade(
    child: type[models.Model], parent: type[models.Model] | None = None
) -> None:
    if parent is None:
        _cascades.pop(child, None)
        return
    links = _cascades.get(child, [])
    links[:] = [(model, link) for model, link in links if model is not parent]


def cascades_for(model: type[models.Model]) -> list[tuple[type[models.Model], Via]]:
    return list(
        _cascades.get(model) or _cascades.get(model._meta.concrete_model or model, [])
    )


# ------------------------------------------------------------------- helpers
def _codename(perm: Any) -> str | None:
    if perm is None:
        return None
    codename = getattr(perm, "codename", perm)
    return codename.split(".", 1)[1] if "." in codename else codename


def _identity(user: Any) -> Any:
    """Map Django's ``AnonymousUser`` to the anonymous user row, if there is one."""
    if isinstance(user, AnonymousUser) and walls_settings.ANONYMOUS_USER_NAME:
        from walls.utils import get_anonymous_user

        try:
            return get_anonymous_user()
        except Exception:  # no such row: the visitor simply has no identity
            return user
    return user


def enforced_for(user: Any) -> bool:
    """Whether walls apply to ``user`` at all."""
    if not walls_settings.ENFORCE_WALLS:
        return False
    if getattr(user, "is_superuser", False) and walls_settings.SUPERUSER_BYPASSES_WALLS:
        return False
    return True


# One rule for every key type and every API: a stored key stands for an
# object only if it is that object's key written out in full, ``str(obj.pk)``.
# That is what ``has_perm`` goes by (in django-guardian too), so listing can
# never be more generous than checking: "01", "+1" and "-0" are not the keys
# of objects 1 and 0, and an upper-case UUID is not the key of anything.
_INTEGER_KEY = r"^(0|-?[1-9][0-9]{0,17})"  # up to 18 digits always fit in 64 bits
_INTEGER_KEY_19 = r"^[1-9][0-9]{18}"  # 19 digits fit up to the maximum...
_NEGATIVE_KEY_19 = r"^-[1-9][0-9]{18}"  # ...and down to the minimum
_BIGINT_MAX, _BIGINT_MIN = str(2**63 - 1), str(-(2**63))
_UUID_KEY = r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"


def _end_of_text(connection: Any) -> str:
    """The regular-expression anchor for the very end of a value.

    ``$`` also matches before a trailing newline in Python (which SQLite's
    ``REGEXP`` is implemented with) and in MySQL.
    """
    return {"sqlite": r"\Z", "mysql": r"\z"}.get(connection.vendor, "$")


def _key_expression(model: type[models.Model], ctype: Any, using: Any) -> Any:
    """An expression that turns ``object_pk`` into ``model``'s key type.

    ``None`` for a model whose key is compared as the text it is stored as.

    Generic tables hold keys of every model in one text column, and a
    database is free to evaluate a cast before the content-type filter, so a
    bare ``CAST(object_pk AS bigint)`` can fail on another model's UUID. The
    cast is therefore wrapped in ``CASE WHEN <right content type and
    well-formed key>``.

    "Well-formed" means canonical: only the spelling ``str(obj.pk)`` produces
    is converted. Any other row yields ``NULL`` and matches nothing.
    """
    pk: Any = model._meta.pk
    while isinstance(pk, models.ForeignKey):  # multi-table inheritance
        pk = pk.target_field
    end = _end_of_text(connections[using])

    if isinstance(pk, models.IntegerField):
        as_integer = Cast("object_pk", BigIntegerField())
        return Case(
            When(
                content_type=ctype,
                object_pk__regex=_INTEGER_KEY + end,
                then=as_integer,
            ),
            # A 19-digit key is cast only if it is in range: compared as
            # text, which orders equally long digit strings as numbers.
            When(
                content_type=ctype,
                object_pk__regex=_INTEGER_KEY_19 + end,
                object_pk__lte=_BIGINT_MAX,
                then=as_integer,
            ),
            When(
                content_type=ctype,
                object_pk__regex=_NEGATIVE_KEY_19 + end,
                object_pk__lte=_BIGINT_MIN,
                then=as_integer,
            ),
            output_field=BigIntegerField(),
        )
    if isinstance(pk, models.UUIDField):
        if connections[using].features.has_native_uuid_field:
            as_key: Any = Cast("object_pk", models.UUIDField())
            key_field: Any = models.UUIDField()
        else:
            # Stored as 32 hexadecimal digits where there is no uuid type.
            as_key = Replace("object_pk", Value("-"), Value(""))
            key_field = CharField()
        return Case(
            When(content_type=ctype, object_pk__regex=_UUID_KEY + end, then=as_key),
            output_field=key_field,
        )
    return None


def _pk_values(rows: QuerySet, model: type[models.Model], ctype: Any) -> QuerySet:
    """``object_pk`` strings of ``rows`` converted to ``model``'s key type.

    Converting this side (rather than casting the outer primary key to text,
    as django-guardian does) keeps the outer query on its primary-key index.
    See :func:`_key_expression` for which strings are converted.
    """
    key = _key_expression(model, ctype, rows.db)
    if key is None:
        return rows.values("object_pk")
    return rows.annotate(_pk=key).values("_pk")


# --------------------------------------------------------------------- walls
def applicable_walls(user: Any, at: Any = None) -> QuerySet:
    """Walls in force that stand in ``user``'s way.

    A screen applies to the parties listed on it; a restricted wall applies
    to everybody who is *not* listed. Group parties cover their members.
    """
    from walls.models import Wall, WallParty

    user = _identity(user)
    walls = Wall.objects.in_force(at)
    user_pk = getattr(user, "pk", None)
    if user_pk is None:
        # No identity: on no screen, outside every restricted wall.
        return walls.filter(kind=Wall.Kind.INCLUDE)
    listed = Q(user_id=user_pk)
    groups = getattr(user, "groups", None)
    if groups is not None:
        listed |= Q(group_id__in=groups.values("pk"))
    membership = Exists(WallParty.objects.filter(listed, wall_id=OuterRef("pk")))
    return walls.filter(
        (Q(kind=Wall.Kind.EXCLUDE) & membership)
        | (Q(kind=Wall.Kind.INCLUDE) & ~membership)
    )


def _in_scope(
    walls: QuerySet, model: type[models.Model], *codenames: str | None
) -> QuerySet:
    """Keep walls that block at least one of ``codenames`` on ``model``.

    A wall that was never limited blocks everything. ``None`` (or no codename
    at all) asks for those walls only, and so does a codename that is not a
    permission of the model. A limited wall whose permissions have all been
    deleted blocks nothing (see ``Wall.is_limited``).
    """
    from walls.models import Wall

    scope = Wall.permissions.through.objects.filter(wall_id=OuterRef("pk"))
    unscoped = Q(is_limited=False) & ~Exists(scope)
    named = [codename for codename in codenames if codename is not None]
    ids = list(registry.permission_ids(get_content_type(model), named).values())
    if not ids:
        return walls.filter(unscoped)
    if len(ids) == 1:
        return walls.filter(unscoped | Exists(scope.filter(permission_id=ids[0])))
    return walls.filter(unscoped | Exists(scope.filter(permission_id__in=ids)))


def _reach_q(
    walls: QuerySet,
    model: type[models.Model],
    seen: tuple[type[models.Model], ...] = (),
) -> Q:
    """``Q`` on ``model`` matching rows that sit behind any of ``walls``."""
    from walls.models import WallObject

    ctype = get_content_type(model)
    protected = WallObject.objects.filter(wall__in=walls, content_type=ctype)
    q = Q(pk__in=_pk_values(protected, model, ctype))
    for parent, via in cascades_for(model):
        if parent in seen or parent is model:
            continue  # a cycle would never terminate
        parent_q = _reach_q(walls, parent, (*seen, model))
        parent_pks = parent._base_manager.filter(parent_q).values("pk")
        q |= via(parent_pks) if callable(via) else Q(**{f"{via}__in": parent_pks})
    return q


def blocked_q(user: Any, model: type[models.Model], perm: Any = None) -> Q:
    """``Q`` matching the rows of ``model`` that ``user`` is walled off from.

    ``perm`` is a codename (``"view_matter"`` or ``"matters.view_matter"``)
    or a ``Permission``. With ``perm=None`` only walls that block every
    permission count.
    """
    if not enforced_for(user):
        return Q(pk__in=[])
    walls = _in_scope(applicable_walls(user), model, _codename(perm))
    return _reach_q(walls, model)


def blocked_any_q(user: Any, model: type[models.Model], perms: Iterable[Any]) -> Q:
    """``Q`` matching the rows ``user`` is walled off from for *at least one*
    of ``perms``.

    The same rows as ``blocked_q`` for each permission, OR-ed together, but
    as one lookup of the walls however many permissions there are: a row is
    behind a wall for one of the permissions exactly when it is behind a wall
    that blocks one of them. With no permissions, only walls that block
    everything count (``blocked_q(user, model)``).
    """
    if not enforced_for(user):
        return Q(pk__in=[])
    codenames = [_codename(perm) for perm in perms]
    return _reach_q(_in_scope(applicable_walls(user), model, *codenames), model)


def has_cascades(model: type[models.Model]) -> bool:
    """Whether walls around other objects can reach rows of ``model``."""
    return bool(cascades_for(model))


def grant_blocked(
    user: Any, model: type[models.Model], ctype: Any, *, generic: bool
) -> Exists:
    """For rows of an object-permission table: is ``user`` walled off from
    the row's object for the row's permission?

    Used as ``grants.filter(~grant_blocked(...))`` it leaves the grants a
    wall does not take away, each judged by its own permission, with one
    lookup of the walls for the whole table. That is what "any one of these
    permissions will do" needs: an object qualifies through a permission
    that is granted *and* not walled off.

    Only walls that name the object itself are seen here. A model that walls
    can reach through a cascade (:func:`has_cascades`) must be filtered with
    :func:`blocked_q` instead.
    """
    from walls.models import WallObject

    protected = WallObject.objects.filter(
        wall__in=applicable_walls(user), content_type=ctype
    ).filter(
        # Never limited to any permission: the wall blocks everything.
        Q(wall__is_limited=False, wall__permissions__isnull=True)
        | Q(wall__permissions=OuterRef("permission_id"))
    )
    if generic:
        # Text against text: both sides hold ``str(obj.pk)``.
        return Exists(protected.filter(object_pk=OuterRef("object_pk")))
    key = _key_expression(model, ctype, protected.db)
    if key is None:
        return Exists(protected.filter(object_pk=OuterRef("content_object_id")))
    return Exists(protected.annotate(_pk=key).filter(_pk=OuterRef("content_object_id")))


def filter_under_slice(queryset: QuerySet, condition: Q) -> QuerySet:
    """``queryset.filter(condition)``, also for a queryset that is sliced.

    Django refuses to filter once a slice has been taken. A caller may hand
    ``get_objects_for_user`` a sliced queryset all the same - for a superuser
    or a holder of the model-level permission django-guardian returns it
    untouched - and walls still have to come off it. The condition is applied
    to the rows the slice is taken *from*: the result is the first rows the
    user may see, not the first rows minus the walled ones.
    """
    query = getattr(queryset, "query", None)  # a manager has none
    if query is None or not query.is_sliced:
        return queryset.filter(condition)
    low, high = query.low_mark, query.high_mark
    clone = queryset.all()
    clone.query.clear_limits()
    clone = clone.filter(condition)
    clone.query.set_limits(low, high)
    return clone


def exclude_walled(queryset: QuerySet, user: Any, perm: Any = None) -> QuerySet:
    """Drop rows ``user`` is walled off from. No query is executed.

    A sliced queryset is accepted; see :func:`filter_under_slice`.
    """
    if not enforced_for(user):
        return queryset
    return filter_under_slice(queryset, ~blocked_q(user, queryset.model, perm))


def walled_flags(
    user: Any, model: type[models.Model], pks: Iterable[Any], codenames: list[str]
) -> QuerySet:
    """Rows of ``(pk, walled?, walled?, ...)``, one flag per codename.

    A single query answers "which of these permissions do walls take away"
    for any number of objects of one model.
    """
    walls = applicable_walls(user)
    flags = {
        f"_walled_{index}": Case(
            When(_reach_q(_in_scope(walls, model, codename), model), then=Value(True)),
            default=Value(False),
            output_field=BooleanField(),
        )
        for index, codename in enumerate(codenames)
    }
    return (
        model._base_manager.filter(pk__in=list(pks))
        .annotate(**flags)
        .values_list("pk", *flags)
    )


def blocked_codenames(
    user: Any, obj: models.Model, codenames: Iterable[str]
) -> set[str]:
    """The subset of ``codenames`` that walls take away from ``user`` on ``obj``.

    One query, whatever the number of codenames.
    """
    codenames = list(dict.fromkeys(codenames))
    if not codenames or obj.pk is None or not enforced_for(user):
        return set()
    row = walled_flags(user, type(obj), [obj.pk], codenames).first()
    if row is None:
        return set()
    return {codename for codename, walled in zip(codenames, row[1:]) if walled}


def is_walled(user: Any, obj: models.Model, perm: Any = None) -> bool:
    """True when a wall stands between ``user`` and ``obj`` for ``perm``."""
    if obj.pk is None or not enforced_for(user):
        return False
    model = type(obj)
    return (
        model._base_manager.filter(pk=obj.pk)
        .filter(blocked_q(user, model, perm))
        .exists()
    )


def require_unwalled(user: Any, obj: models.Model, perm: Any = None) -> None:
    """Raise :class:`~walls.exceptions.WallViolation` if ``user`` is walled off."""
    if is_walled(user, obj, perm):
        raise WallViolation(
            "An ethical wall prevents this user from accessing the object."
        )


def walls_between(user: Any, obj: models.Model, perm: Any = None) -> list:
    """The walls that keep ``user`` away from ``obj``. For explanations and
    admin screens; costs one query per candidate wall."""
    if obj.pk is None or not enforced_for(user):
        return []
    from walls.models import Wall

    model = type(obj)
    candidates = _in_scope(applicable_walls(user), model, _codename(perm))
    target = model._base_manager.filter(pk=obj.pk)
    return [
        wall
        for wall in candidates
        if target.filter(_reach_q(Wall.objects.filter(pk=wall.pk), model)).exists()
    ]


class WallRing:
    """The walls around one object, loaded once and evaluated in memory.

    Use it to answer the question for many users at a time ("who can still
    see this matter?"). For one user prefer :func:`is_walled`.
    """

    def __init__(self, obj: models.Model, at: Any = None) -> None:
        self.obj = obj
        self.walls: list[Any] = []
        self._users: dict[Any, set[Any]] = {}
        self._groups: dict[Any, set[Any]] = {}
        self._scopes: dict[Any, set[str]] = {}
        if obj.pk is None or not walls_settings.ENFORCE_WALLS:
            return
        self.walls = self._reaching(obj, at)
        if not self.walls:
            return
        from walls.models import Wall, WallParty

        ids = [wall.pk for wall in self.walls]
        for wall_id, user_id, group_id in WallParty.objects.filter(
            wall_id__in=ids
        ).values_list("wall_id", "user_id", "group_id"):
            if user_id is not None:
                self._users.setdefault(wall_id, set()).add(user_id)
            else:
                self._groups.setdefault(wall_id, set()).add(group_id)
        ctype_id = get_content_type(obj).pk
        # The list and ``is_limited`` in one query: they change together.
        rows = Wall.objects.filter(pk__in=ids).order_by()
        for wall_id, limited, scoped_ctype, codename in rows.values_list(
            "pk",
            "is_limited",
            "permissions__content_type_id",
            "permissions__codename",
        ):
            if codename is None and not limited:
                continue
            scope = self._scopes.setdefault(wall_id, set())
            if scoped_ctype == ctype_id:
                scope.add(codename)

    @staticmethod
    def _reaching(obj: models.Model, at: Any) -> list[Any]:
        from walls.models import Wall

        model = type(obj)
        ctypes = [get_content_type(model)]
        pending = [model]
        seen = {model}
        while pending:
            for parent, _ in cascades_for(pending.pop()):
                if parent not in seen:
                    seen.add(parent)
                    pending.append(parent)
                    ctypes.append(get_content_type(parent))
        candidates = (
            Wall.objects.in_force(at)
            .filter(protected_objects__content_type__in=ctypes)
            .distinct()
        )
        target = model._base_manager.filter(pk=obj.pk)
        return [
            wall
            for wall in candidates
            if target.filter(_reach_q(Wall.objects.filter(pk=wall.pk), model)).exists()
        ]

    def __bool__(self) -> bool:
        return bool(self.walls)

    def _covers(self, wall: Any, codename: str | None) -> bool:
        scope = self._scopes.get(wall.pk)
        if scope is None:
            return True  # blocks every permission
        return codename is not None and codename in scope

    def _stops(self, wall: Any, user_id: Any, group_ids: Iterable[Any]) -> bool:
        listed = user_id in self._users.get(wall.pk, ()) or bool(
            self._groups.get(wall.pk, set()).intersection(group_ids)
        )
        return listed if wall.kind == wall.Kind.EXCLUDE else not listed

    def blocks(
        self, user: Any, group_ids: Iterable[Any], codename: str | None = None
    ) -> bool:
        """Whether a wall keeps ``user`` (member of ``group_ids``) from ``codename``."""
        if not self.walls or not enforced_for(user):
            return False
        group_ids = set(group_ids)
        return any(
            self._covers(wall, codename) and self._stops(wall, user.pk, group_ids)
            for wall in self.walls
        )

    def filter_codenames(
        self, user: Any, group_ids: Iterable[Any], codenames: Iterable[str]
    ) -> set[str]:
        """``codenames`` minus those the walls take away from ``user``."""
        group_ids = set(group_ids)
        return {
            codename
            for codename in codenames
            if not self.blocks(user, group_ids, codename)
        }

    def limited_codenames(self) -> list[set[str]]:
        """The codenames of the object's model that limited walls list, in sets
        that the same walls block. Every other codename is only blocked by walls
        that block everything."""
        walls: dict[str, set[Any]] = {}
        for wall_id, scope in self._scopes.items():
            for codename in scope:
                walls.setdefault(codename, set()).add(wall_id)
        together: dict[frozenset, set[str]] = {}
        for codename, wall_ids in walls.items():
            together.setdefault(frozenset(wall_ids), set()).add(codename)
        return list(together.values())

    def walled_users_q(
        self, codename: str | None = None, *, limited_only: bool = False
    ) -> Q:
        """``Q`` on the user model matching users kept away from the object.

        ``limited_only`` leaves out the walls that block every permission, for
        a caller that has applied those already. The people on a wall are
        parameters of the query, so each wall should be in it once.
        """
        from walls.utils import group_member_ids

        walled = Q(pk__in=[])
        for wall in self.walls:
            if not self._covers(wall, codename):
                continue
            if limited_only and wall.pk not in self._scopes:
                continue
            listed = Q(pk__in=list(self._users.get(wall.pk, ())))
            groups = self._groups.get(wall.pk)
            if groups:
                listed |= Q(pk__in=group_member_ids(list(groups)))
            walled |= listed if wall.kind == wall.Kind.EXCLUDE else ~listed
        if walls_settings.SUPERUSER_BYPASSES_WALLS:
            walled &= Q(is_superuser=False)
        return walled


def explain(user: Any, obj: models.Model, perm: str) -> dict[str, Any]:
    """Why ``user`` can or cannot use ``perm`` on ``obj``.

    Returns ``{"allowed", "granted", "sources", "walled", "walls"}`` where
    ``sources`` lists how the permission is granted (``"superuser"``,
    ``"user"``, ``"group:<name>"``) and ``walls`` lists the walls in the way.
    """
    from walls.core import ObjectPermissionChecker
    from walls.utils import get_group_obj_perms_model

    codename = _codename(perm) or ""
    checker = ObjectPermissionChecker(user)
    subject = checker.user
    sources: list[str] = []
    if subject is not None and subject.is_active:
        if subject.is_superuser:
            sources.append("superuser")
        if codename in set(checker.get_user_perms(obj)):
            sources.append("user")
        group_model = get_group_obj_perms_model(obj)
        rows = group_model.objects.filter(
            group__in=subject.groups.all(),
            permission__codename=codename,
            **group_model.objects._object_filter(obj),
        )
        if group_model.objects.is_generic():
            rows = rows.filter(content_type=get_content_type(obj))
        sources.extend(
            f"group:{name}" for name in rows.values_list("group__name", flat=True)
        )
    walls = walls_between(user, obj, codename)
    return {
        "allowed": bool(sources) and not walls,
        "granted": bool(sources),
        "sources": sources,
        "walled": bool(walls),
        "walls": walls,
    }


# ---------------------------------------------------------------- creation
def _build(
    kind: str, name: str, parties: Any, objects: Any, permissions: Any, **fields: Any
) -> Any:
    from django.db import transaction

    from walls import audit
    from walls.models import Wall
    from walls.shortcuts import resolve_permissions

    fields.setdefault("created_by", audit.current_actor())
    with transaction.atomic():
        wall = Wall.objects.create(name=name, kind=kind, **fields)
        if permissions:
            wall.permissions.set(resolve_permissions(permissions))
        if parties:
            wall.add_parties(*parties)
        if objects:
            wall.protect(*objects)
    return wall


def screen(
    name: str,
    parties: Iterable[Any] = (),
    objects: Iterable[Any] = (),
    permissions: Iterable[Any] = (),
    **fields: Any,
) -> Any:
    """Create a screen: ``parties`` are kept out of ``objects``."""
    from walls.models import Wall

    return _build(Wall.Kind.EXCLUDE, name, parties, objects, permissions, **fields)


def restrict(
    name: str,
    parties: Iterable[Any] = (),
    objects: Iterable[Any] = (),
    permissions: Iterable[Any] = (),
    **fields: Any,
) -> Any:
    """Create a restricted wall: only ``parties`` may reach ``objects``."""
    from walls.models import Wall

    return _build(Wall.Kind.INCLUDE, name, parties, objects, permissions, **fields)


def hold(
    name: str, objects: Iterable[Any], permissions: Iterable[Any], **fields: Any
) -> Any:
    """Create a legal hold: nobody may use ``permissions`` on ``objects``.

    ``permissions`` must be given (typically the change and delete
    permissions); a hold that blocked everything would hide the objects.
    """
    permissions = list(permissions)
    if not permissions:
        raise ValueError("A legal hold needs the permissions it freezes.")
    return restrict(name, (), objects, permissions, **fields)
