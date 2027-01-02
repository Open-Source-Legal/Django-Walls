"""Convenience functions. Signatures match ``guardian.shortcuts``.

Additions over django-guardian: :func:`assign_perms`, :func:`remove_perms`
and :func:`set_perms` (several permissions in one statement), and the
``respect_walls`` argument of :func:`get_users_with_perms`.
"""

from __future__ import annotations

import warnings
from collections import defaultdict
from collections.abc import Iterable
from functools import lru_cache
from typing import Any, TypeVar

from django.apps import apps
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.contrib.contenttypes.models import ContentType
from django.db.models import Model, Q, QuerySet
from django.shortcuts import _get_queryset  # type: ignore[attr-defined]

from walls import barriers, registry
from walls.core import ObjectPermissionChecker
from walls.ctypes import get_content_type
from walls.exceptions import (
    MixedContentTypeError,
    MultipleIdentityAndObjectError,
    WrongAppError,
)
from walls.utils import (
    get_anonymous_user_or_none,
    get_group_model,
    get_group_obj_perms_model,
    get_identity,
    get_user_obj_perms_model,
    group_member_ids,
    group_memberships,
)

T = TypeVar("T", bound=Model)


# ---------------------------------------------------------------- helpers
@lru_cache(None)
def _get_ct_cached(app_label: str, codename: str) -> ContentType:
    return ContentType.objects.get(app_label=app_label, permission__codename=codename)


def clear_ct_cache(**kwargs: Any) -> None:
    _get_ct_cached.cache_clear()


def _global_permission(perm: Permission | str) -> Permission:
    if isinstance(perm, Permission):
        return perm
    try:
        app_label, codename = perm.split(".", 1)
    except ValueError:
        raise ValueError(
            "For global permissions, first argument must be in format: "
            f"'app_label.codename' (is {perm!r})"
        )
    return Permission.objects.get(content_type__app_label=app_label, codename=codename)


def _strip_app_label(perm: Permission | str) -> Permission | str:
    if isinstance(perm, str) and "." in perm:
        return perm.split(".", 1)[1]
    return perm


def resolve_permissions(perms: Iterable[Permission | str]) -> list[Permission]:
    """Turn ``"app_label.codename"`` strings into ``Permission`` rows."""
    return [_global_permission(perm) for perm in perms]


def _is_bulk(value: Any) -> bool:
    return isinstance(value, (QuerySet, list))


def _is_nobody(user_or_group: Any) -> bool:
    """An empty queryset of users or groups: there is nobody to act on.

    django-guardian answers ``None`` for it without looking at the
    permission, exactly as both libraries do for an empty list. This
    evaluates the queryset, as guardian does; a bulk grant then reuses the
    result, a bulk revocation pays the one extra query.
    """
    return isinstance(user_or_group, QuerySet) and not user_or_group


def _manager(user: Any, obj: Any) -> Any:
    """Object-permission manager for the identity kind and target."""
    target = obj.model if isinstance(obj, QuerySet) else obj
    if isinstance(target, list):
        target = target[0]
    model = (
        get_user_obj_perms_model(target)
        if user is not None
        else get_group_obj_perms_model(target)
    )
    return model.objects


# ------------------------------------------------------------------ write
def assign_perm(perm: str | Permission, user_or_group: Any, obj: Any = None) -> Any:
    """Grant ``perm`` to a user or group, globally or on ``obj``.

    ``user_or_group`` and ``obj`` may each be a list or queryset for bulk
    grants, but not both at once. Without ``obj`` the permission is added to
    the user's / group's model-level permissions and ``perm`` must be
    ``"app_label.codename"``.
    """
    if isinstance(user_or_group, list) and not user_or_group:
        return None
    if isinstance(obj, list) and not obj:
        return None
    user, group = get_identity(user_or_group)
    if obj is None:
        permission = _global_permission(perm)
        if _is_nobody(user_or_group):
            return None
        if user is not None:
            user.user_permissions.add(permission)
        elif group is not None:
            group.permissions.add(permission)
        return permission

    perm = _strip_app_label(perm)
    identity = user if user is not None else group
    manager = _manager(user, obj)
    if _is_bulk(obj):
        if _is_bulk(user_or_group):
            raise MultipleIdentityAndObjectError(
                "Only bulk operations on either users/groups OR objects supported"
            )
        return manager.bulk_assign_perm(perm, identity, obj)
    if _is_nobody(user_or_group):
        return None
    if _is_bulk(user_or_group):
        return manager.assign_perm_to_many(perm, identity, obj, ignore_conflicts=True)
    return manager.assign_perm(perm, identity, obj)


def assign(perm: Any, user_or_group: Any, obj: Any = None) -> Any:
    warnings.warn(
        "Shortcut function 'assign' is being renamed to 'assign_perm'. "
        "Update your code accordingly.",
        DeprecationWarning,
        stacklevel=2,
    )
    return assign_perm(perm, user_or_group, obj)


def remove_perm(
    perm: str | Permission, user_or_group: Any = None, obj: Any = None
) -> tuple[int, dict] | None:
    """Revoke ``perm`` from a user or group, globally or on ``obj``."""
    if isinstance(user_or_group, list) and not user_or_group:
        return None
    if obj is None and _is_bulk(user_or_group):
        raise MultipleIdentityAndObjectError(
            "Bulk global permissions removal is not supported"
        )
    user, group = get_identity(user_or_group)
    if obj is None:
        permission = _global_permission(perm)
        if user is not None:
            user.user_permissions.remove(permission)
        elif group is not None:
            group.permissions.remove(permission)
        return None

    perm = _strip_app_label(perm)
    if isinstance(obj, list) and not obj:
        return None
    identity = user if user is not None else group
    manager = _manager(user, obj)
    if _is_bulk(obj):
        if _is_bulk(user_or_group):
            raise MultipleIdentityAndObjectError(
                "Only bulk operations on either users/groups OR objects are supported"
            )
        return manager.bulk_remove_perm(perm, identity, obj)
    if _is_nobody(user_or_group):
        return None
    if _is_bulk(user_or_group):
        return manager.remove_perm_from_many(perm, identity, obj)
    return manager.remove_perm(perm, identity, obj)


def assign_perms(
    perms: Iterable[str | Permission], user_or_group: Any, obj: Model
) -> list:
    """Grant several permissions on one object in a single statement."""
    user, group = get_identity(user_or_group)
    return _manager(user, obj).assign_perms(
        [_strip_app_label(perm) for perm in perms], user or group, obj
    )


def remove_perms(
    perms: Iterable[str | Permission], user_or_group: Any, obj: Model
) -> tuple[int, dict]:
    """Revoke several permissions on one object in a single statement."""
    user, group = get_identity(user_or_group)
    return _manager(user, obj).remove_perms(
        [_strip_app_label(perm) for perm in perms], user or group, obj
    )


def set_perms(
    perms: Iterable[str | Permission], user_or_group: Any, obj: Model
) -> None:
    """Make ``perms`` the complete set ``user_or_group`` holds on ``obj``."""
    user, group = get_identity(user_or_group)
    _manager(user, obj).set_perms(
        [_strip_app_label(perm) for perm in perms], user or group, obj
    )


# ------------------------------------------------------------------- read
def get_perms(user_or_group: Any, obj: Model) -> list[str]:
    """Codenames ``user_or_group`` effectively holds on ``obj``."""
    return ObjectPermissionChecker(user_or_group).get_perms(obj)


def get_user_perms(user: Any, obj: Model) -> QuerySet:
    """Codenames granted to ``user`` directly on ``obj`` (no groups)."""
    return ObjectPermissionChecker(user).get_user_perms(obj)


def get_group_perms(user_or_group: Any, obj: Model) -> QuerySet:
    """Codenames granted on ``obj`` through groups."""
    return ObjectPermissionChecker(user_or_group).get_group_perms(obj)


def get_perms_for_model(cls: type[Model] | Model | str) -> QuerySet:
    """Every ``Permission`` defined for a model (class, instance or label)."""
    if isinstance(cls, str):
        app_label, model_name = cls.split(".")
        model: Any = apps.get_model(app_label, model_name)
    else:
        model = cls
    return Permission.objects.filter(content_type=get_content_type(model))


def _obj_rows(perm_model: Any, ctype: Any, obj: Model) -> QuerySet:
    """All grants stored on ``obj`` in ``perm_model``."""
    if perm_model.objects.is_generic():
        return perm_model.objects.filter(content_type=ctype, object_pk=str(obj.pk))
    return perm_model.objects.filter(content_object_id=obj.pk)


def _only_perms(
    rows: QuerySet, ctype: Any, only_with_perms_in: Iterable[str] | None
) -> QuerySet:
    if only_with_perms_in is None:
        return rows
    ids = list(registry.permission_ids(ctype, only_with_perms_in).values())
    return rows.filter(permission_id__in=ids)


def _holders_q(user_rows: QuerySet, group_rows: QuerySet | None) -> Q:
    """``Q`` on users named by ``user_rows`` or in a group of ``group_rows``."""
    # A single IN over a UNION ALL lets the database start from the grants.
    holder_ids = user_rows.values("user_id")
    if group_rows is not None:
        holder_ids = holder_ids.union(
            group_member_ids(group_rows.values("group_id")), all=True
        )
    return Q(pk__in=holder_ids)


def _unwalled_holders_q(
    ring: barriers.WallRing,
    ctype: Any,
    user_rows: QuerySet,
    group_rows: QuerySet | None,
    only_with_perms_in: list[str] | None,
    with_superusers: bool,
) -> Q:
    """Users that hold one of the permissions through a grant, or as a
    superuser, without a wall that takes that permission away.

    Each permission is judged on its own: a grant of one does not help somebody
    who is walled off from it and may use another one that was not granted.
    """
    asked = None if only_with_perms_in is None else set(only_with_perms_in)
    if asked:
        # Names that are no permission of this model give nobody anything. Only
        # if none is one, superusers are listed as they are without walls.
        label = f"{ctype.app_label}."
        known = registry.permission_ids(
            ctype, [name.removeprefix(label) for name in asked]
        )
        asked = set(known) or asked
    limited = ring.limited_codenames()
    if asked is not None:
        limited = [codenames & asked for codenames in limited if codenames & asked]
    special = set().union(*limited)
    ids = registry.permission_ids(ctype, special)

    allowed = Q(pk__in=[])
    superusers = Q(is_superuser=True)  # who may use a permission, holding them all
    open_to = Q(pk__in=[])
    if not asked or asked - special:
        # Everything that only walls blocking every permission take away.
        rest = {"permission_id__in": list(ids.values())}
        allowed |= _holders_q(
            user_rows.exclude(**rest),
            None if group_rows is None else group_rows.exclude(**rest),
        )
        if (
            not special
            or asked is not None
            or Permission.objects.filter(content_type=ctype)
            .exclude(codename__in=special)
            .exists()
        ):
            open_to = superusers
    for codenames in limited:
        unwalled = ~ring.walled_users_q(next(iter(codenames)), limited_only=True)
        these = {"permission_id__in": [ids[name] for name in codenames if name in ids]}
        allowed |= unwalled & _holders_q(
            user_rows.filter(**these),
            None if group_rows is None else group_rows.filter(**these),
        )
        open_to |= superusers & unwalled

    # A superuser holds every permission, whichever one was granted.
    if with_superusers:
        allowed |= open_to
    elif group_rows is not None and special:
        allowed |= open_to & _holders_q(user_rows, group_rows)
    return ~ring.walled_users_q() & allowed


def get_users_with_perms(
    obj: Model,
    attach_perms: bool = False,
    with_superusers: bool = False,
    with_group_users: bool = True,
    only_with_perms_in: list[str] | None = None,
    respect_walls: bool = True,
) -> Any:
    """Users holding permissions on ``obj``.

    Returns a queryset, or with ``attach_perms=True`` a ``{user: [codenames]}``
    dict built with a fixed number of queries.

    Users are left out if ethical walls take away every permission they would be
    listed for: those in ``only_with_perms_in`` (codenames without an app label,
    as in django-guardian), or any at all. Use
    ``respect_walls=False`` to list the stored grants themselves.
    """
    if only_with_perms_in is not None:
        only_with_perms_in = list(only_with_perms_in)
    ctype = get_content_type(obj)
    all_user_rows = _obj_rows(get_user_obj_perms_model(obj), ctype, obj)
    all_group_rows = _obj_rows(get_group_obj_perms_model(obj), ctype, obj)
    # ``only_with_perms_in`` narrows who is returned, not what is attached.
    user_rows = _only_perms(all_user_rows, ctype, only_with_perms_in)
    group_rows = _only_perms(all_group_rows, ctype, only_with_perms_in)
    groups_counted = group_rows if with_group_users else None
    ring = barriers.WallRing(obj) if respect_walls else None
    if ring:
        holders = _unwalled_holders_q(
            ring,
            ctype,
            user_rows,
            groups_counted,
            only_with_perms_in,
            with_superusers,
        )
    else:
        holders = _holders_q(user_rows, groups_counted)
        if with_superusers:
            holders |= Q(is_superuser=True)
    users = get_user_model().objects.filter(holders)
    if not attach_perms:
        return users

    people = list(users)
    # What is attached are permissions of the object's own model, as a
    # checker would report them. (Who is listed goes by any stored row.)
    own = {"permission__content_type_id": ctype.pk}
    direct: dict[Any, set[str]] = defaultdict(set)
    for user_id, codename in all_user_rows.filter(user__in=people, **own).values_list(
        "user_id", "permission__codename"
    ):
        direct[user_id].add(codename)

    effective = with_group_users or with_superusers
    via_group: dict[Any, set[str]] = defaultdict(set)
    memberships: dict[Any, set[Any]] = defaultdict(set)
    if people and (effective or ring):
        memberships = group_memberships(user.pk for user in people)
    if effective and people:
        by_group: dict[Any, set[str]] = defaultdict(set)
        for group_id, codename in all_group_rows.filter(**own).values_list(
            "group_id", "permission__codename"
        ):
            by_group[group_id].add(codename)
        for user_id, group_ids in memberships.items():
            for group_id in group_ids:
                via_group[user_id] |= by_group.get(group_id, set())

    everything: list[str] | None = None
    result: dict[Any, list[str]] = {}
    for user in people:
        if not user.is_active:
            perms: set[str] = set()
        elif not effective:
            perms = set(direct[user.pk])
        elif user.is_superuser:
            if everything is None:
                everything = list(
                    get_perms_for_model(obj).values_list("codename", flat=True)
                )
            perms = set(everything)
        else:
            perms = direct[user.pk] | via_group[user.pk]
        if ring:
            perms = ring.filter_codenames(user, memberships[user.pk], perms)
        result[user] = sorted(perms)
    return result


def get_groups_with_perms(
    obj: Model, attach_perms: bool = False, only_with_perms_in: list[str] | None = None
) -> Any:
    """Groups holding permissions on ``obj``.

    Returns a queryset, or with ``attach_perms=True`` a ``{group: [codenames]}``
    dict built with a single query.
    """
    ctype = get_content_type(obj)
    all_rows = _obj_rows(get_group_obj_perms_model(obj), ctype, obj)
    # ``only_with_perms_in`` narrows which groups are returned, not what is attached.
    rows = _only_perms(all_rows, ctype, only_with_perms_in)
    if not attach_perms:
        return get_group_model().objects.filter(pk__in=rows.values("group_id"))
    if only_with_perms_in is not None:
        all_rows = all_rows.filter(group_id__in=rows.values("group_id"))
    mapping: dict[Any, list[str]] = defaultdict(list)
    for row in all_rows.select_related("group", "permission").order_by("pk"):
        mapping[row.group].append(row.permission.codename)
    return dict(mapping)


# ------------------------------------------------------ objects for a user
def _compute_codenames_and_ctype(
    perms: str | Iterable[str],
) -> tuple[ContentType | None, set[str]]:
    if isinstance(perms, str):
        perms = [perms]
    ctype = None
    app_label = None
    codenames = set()
    for perm in perms:
        if "." in perm:
            new_app_label, codename = perm.split(".", 1)
            if app_label is not None and app_label != new_app_label:
                raise MixedContentTypeError(
                    "Given perms must have same app label "
                    f"({app_label} != {new_app_label})"
                )
            app_label = new_app_label
        else:
            codename = perm
        codenames.add(codename)
        if app_label is not None:
            new_ctype = _get_ct_cached(app_label, codename)
            if ctype is not None and ctype != new_ctype:
                raise MixedContentTypeError(
                    f"ContentType was once computed to be {ctype} and another one {new_ctype}"
                )
            ctype = new_ctype
    return ctype, codenames


def _compute_queryset(ctype: Any, klass: Any) -> tuple[Any, QuerySet]:
    if ctype is None and klass is not None:
        queryset = _get_queryset(klass)
        ctype = get_content_type(queryset.model)
    elif ctype is not None and klass is None:
        queryset = _get_queryset(ctype.model_class())
    elif klass is None:
        raise WrongAppError("Cannot determine content type")
    else:
        queryset = _get_queryset(klass)
        if ctype != get_content_type(queryset.model):
            raise MixedContentTypeError(
                "Content type for given perms and klass differs"
            )
    return ctype, queryset


def _granted_pks(
    perm_model: Any,
    ctype: Any,
    target: type[Model],
    walled_for: Any = None,
    **filters: Any,
) -> QuerySet:
    """Keys of ``target`` rows granted by ``perm_model`` rows matching ``filters``.

    The keys come back in the target's own key type, so the outer
    ``pk IN (...)`` can use the primary-key index. With ``walled_for``,
    grants that a wall takes away from that user are left out, each judged
    by its own permission.
    """
    generic = perm_model.objects.is_generic()
    if generic:
        rows = perm_model.objects.filter(content_type=ctype, **filters)
    else:
        rows = perm_model.objects.filter(**filters)
    if walled_for is not None:
        rows = rows.filter(
            ~barriers.grant_blocked(walled_for, target, ctype, generic=generic)
        )
    if generic:
        return barriers._pk_values(rows, target, ctype)
    return rows.values("content_object_id")


def _granted_q(
    target: type[Model],
    ctype: Any,
    permission_ids: list[int] | None,
    user: Any = None,
    group: Any = None,
    use_groups: bool = True,
    walled_for: Any = None,
) -> Q:
    """Rows of ``target`` on which the identity holds one of ``permission_ids``.

    ``permission_ids=None`` means "any permission at all". ``walled_for``
    leaves out grants that a wall takes away from that user (see
    :func:`walls.barriers.grant_blocked`).
    """
    if permission_ids is None:
        # Any permission *of this model*: a table can hold a grant of another
        # model's permission (django-guardian's bulk calls let one through),
        # and that is not a permission on the object.
        scope: dict[str, Any] = {"permission__content_type_id": ctype.pk}
    elif not permission_ids:
        return Q(pk__in=[])
    elif len(permission_ids) == 1:
        scope = {"permission_id": permission_ids[0]}
    else:
        scope = {"permission_id__in": permission_ids}
    if user is None:
        return Q(
            pk__in=_granted_pks(
                get_group_obj_perms_model(target), ctype, target, group=group, **scope
            )
        )
    keys = _granted_pks(
        get_user_obj_perms_model(target),
        ctype,
        target,
        walled_for=walled_for,
        user=user,
        **scope,
    )
    if use_groups:
        # One IN over a UNION ALL, not an OR of two INs: the database can then
        # start from the (few) grants and reach the rows through the primary
        # key, instead of testing every row of the table against both sets.
        keys = keys.union(
            _granted_pks(
                get_group_obj_perms_model(target),
                ctype,
                target,
                walled_for=walled_for,
                group_id__in=user.groups.values("pk"),
                **scope,
            ),
            all=True,
        )
    return Q(pk__in=keys)


def _model_level_perms(
    user: Any, ctype: Any, model: type[Model], codenames: Iterable[str]
) -> set[str]:
    """The codenames ``user`` holds as model-level permissions of ``model``.

    ``user.has_perm`` only knows ``app_label.codename``. A codename that
    another model of the app has too therefore counts only if the user,
    directly or through a group, holds it for *this* model.
    """
    held = {code for code in codenames if user.has_perm(f"{ctype.app_label}.{code}")}
    if not held:
        return held
    # The model's own content type as well: Django stores a proxy's
    # permissions on the proxy.
    of_model = Q(content_type=ctype) | Q(
        content_type__app_label=model._meta.app_label,
        content_type__model=model._meta.model_name,
    )
    shared = set(
        Permission.objects.filter(
            content_type__app_label=ctype.app_label, codename__in=held
        )
        .exclude(of_model)
        .values_list("codename", flat=True)
    )
    if not shared:
        return held
    really_held = set(
        Permission.objects.filter(of_model, codename__in=shared)
        .filter(
            Q(pk__in=user.user_permissions.values("pk"))
            | Q(group__in=user.groups.all())
        )
        .values_list("codename", flat=True)
    )
    return held - (shared - really_held)


def get_objects_for_user(
    user: Any,
    perms: str | list[str],
    klass: Any = None,
    use_groups: bool = True,
    any_perm: bool = False,
    with_superuser: bool = True,
    accept_global_perms: bool = True,
) -> Any:
    """Objects on which ``user`` holds ``perms``.

    The whole rule is evaluated by the database - grants are never loaded
    into Python - and rows behind an ethical wall are removed.

    Parameters:
        user: a user or ``AnonymousUser``.
        perms: one codename or a list; all must be of one model. Use
            ``"app_label.codename"`` unless ``klass`` is given.
        klass: a model, manager or queryset to start from.
        use_groups: count grants received through groups.
        any_perm: one of ``perms`` is enough (default: all are required).
        with_superuser: a superuser gets everything.
        accept_global_perms: a model-level permission counts for every object.
    """
    ctype, codenames = _compute_codenames_and_ctype(perms)
    ctype, queryset = _compute_queryset(ctype, klass)
    target = queryset.model
    ordered = sorted(codenames)

    # Anonymous visitors are the anonymous user row. Without one (support
    # switched off, or the row is missing) they are nobody and get nothing.
    if user.is_anonymous:
        user = get_anonymous_user_or_none()
        if user is None:
            return queryset.none()
    # Inactive users get nothing, superusers included: every check
    # (``has_perm``, the checker, the backend) denies them, and a list must
    # not show what a check refuses. Looked at after the anonymous lookup,
    # because ``AnonymousUser.is_active`` is always false.
    if not user.is_active:
        return queryset.none()
    walled_for = user

    def unwalled(rows: QuerySet, names: Iterable[str]) -> QuerySet:
        """Apply walls to rows the user fully qualifies for."""
        if not barriers.enforced_for(walled_for):
            return rows
        names = list(names)
        if any_perm and len(names) > 1:
            # Qualifying through any one permission that is not walled off.
            open_ = Q()
            for name in names:
                open_ |= ~barriers.blocked_q(walled_for, target, name)
            return barriers.filter_under_slice(rows, open_)
        # Every permission is needed, so a wall against any one of them
        # removes the row: one filter, however many permissions.
        blocked = barriers.blocked_any_q(walled_for, target, names)
        return barriers.filter_under_slice(rows, ~blocked)

    if with_superuser and user.is_superuser:
        return unwalled(queryset, ordered)

    global_perms: set[str] = set()
    if accept_global_perms and with_superuser:
        global_perms = _model_level_perms(user, ctype, target, ordered)
        if global_perms and (any_perm or global_perms == codenames):
            return unwalled(queryset, ordered if not any_perm else sorted(global_perms))

    needed = [code for code in ordered if code not in global_perms]
    ids = registry.permission_ids(ctype, needed)
    enforced = barriers.enforced_for(walled_for)

    if not needed:
        # perms=[]: every object the user holds any grant on.
        allowed = _granted_q(target, ctype, None, user=user, use_groups=use_groups)
        return unwalled(queryset.filter(allowed), [])

    if any_perm:
        # Walls can be looked up once per permission, or once per grant
        # table (the user's, the groups') whatever the permissions.
        tables = 2 if use_groups else 1
        in_one_pass = len(needed) > tables and not barriers.has_cascades(target)
        if not enforced or in_one_pass:
            # One pass over the grants: those a wall takes away are left
            # out, each judged by its own permission, and what remains
            # qualifies the object.
            allowed = _granted_q(
                target,
                ctype,
                [ids[code] for code in needed if code in ids],
                user=user,
                use_groups=use_groups,
                walled_for=walled_for if enforced else None,
            )
            return queryset.filter(allowed)
        # Few permissions, or a model that walls reach through a cascade:
        # permission by permission.
        allowed = Q(pk__in=[])
        for code in needed:
            granted = _granted_q(
                target,
                ctype,
                [ids[code]] if code in ids else [],
                user=user,
                use_groups=use_groups,
            )
            allowed |= granted & ~barriers.blocked_q(walled_for, target, code)
        return queryset.filter(allowed)

    for code in needed:
        queryset = queryset.filter(
            _granted_q(
                target,
                ctype,
                [ids[code]] if code in ids else [],
                user=user,
                use_groups=use_groups,
            )
        )
    return unwalled(queryset, ordered)


def get_objects_for_group(
    group: Any,
    perms: str | list[str],
    klass: Any = None,
    any_perm: bool = False,
    accept_global_perms: bool = True,
) -> Any:
    """Objects on which ``group`` holds ``perms``. Walls do not apply to groups."""
    ctype, codenames = _compute_codenames_and_ctype(perms)
    ctype, queryset = _compute_queryset(ctype, klass)
    target = queryset.model
    ordered = sorted(codenames)

    global_perms: set[str] = set()
    if accept_global_perms:
        global_perms = set(
            group.permissions.filter(
                content_type=ctype, codename__in=ordered
            ).values_list("codename", flat=True)
        )
        if global_perms and (any_perm or global_perms == codenames):
            return queryset

    needed = [code for code in ordered if code not in global_perms]
    ids = registry.permission_ids(ctype, needed)
    if not needed:
        return queryset.filter(_granted_q(target, ctype, None, group=group))
    if any_perm:
        return queryset.filter(
            _granted_q(target, ctype, [ids[c] for c in needed if c in ids], group=group)
        )
    for code in needed:
        queryset = queryset.filter(
            _granted_q(target, ctype, [ids[code]] if code in ids else [], group=group)
        )
    return queryset
