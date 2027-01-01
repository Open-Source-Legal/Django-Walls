"""Signals about changed grants and walls, and the receivers Walls connects.

``grants_changed`` and ``walls_changed`` are for applications that remember
the answers of permission checks and need to know when to look again. Each is
sent once per call, after the write and in its transaction, whether or not the
audit trail is on. A receiver that raises makes the call raise and undoes the
change.

The receivers below keep the audit trail of wall changes, and pass them on.
Changes made with ``bulk_create`` or ``QuerySet.update`` send no model signals;
``Wall.add_parties`` and ``Wall.protect`` report their own.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from functools import wraps
from typing import Any

from django.apps import apps
from django.db import transaction
from django.db.models import F
from django.db.models.signals import (
    class_prepared,
    m2m_changed,
    post_delete,
    post_migrate,
    post_save,
    pre_delete,
    pre_save,
)
from django.dispatch import Signal

from walls import audit

#: Object permissions were granted or revoked. ``sender`` is the model that
#: stores the grants. Arguments: ``using``, ``action`` (``"grant"`` or
#: ``"revoke"``), ``content_type``, ``object_pks``, ``codenames`` and
#: ``principals`` (users or groups, by the kind of ``sender``).
grants_changed = Signal()

#: A wall, its parties or its protected objects changed. ``sender`` is
#: ``Wall``. Arguments: ``using``, ``action`` (an ``AuditEvent.Action``) and
#: ``wall``. A deleted wall keeps its key while receivers run, not longer.
walls_changed = Signal()


def walls_watched() -> bool:
    """True when ``walls_changed`` has a receiver."""
    from walls.models import Wall

    return walls_changed.has_listeners(Wall)


def walls_reported() -> bool:
    """True when a change to a wall is audited or announced."""
    return audit.walls_enabled() or walls_watched()


def _condemning(handler: Any) -> Any:
    """If ``handler`` fails, so does the transaction of the row just saved:
    catching the error must not leave a change that was not reported."""

    @wraps(handler)
    def wrapper(sender: Any, using: str, **kwargs: Any) -> None:
        with transaction.mark_for_rollback_on_error(using=using):
            handler(sender=sender, using=using, **kwargs)

    return wrapper


def send_walls_changed(wall: Any, action: str, using: str) -> None:
    from walls.models import Wall

    if walls_watched():
        walls_changed.send(sender=Wall, using=using, action=action, wall=wall)


# Walls being deleted right now: their parties and protected objects go with
# them and are summarised by the single "wall deleted" event.
_deleting: ContextVar[frozenset] = ContextVar("walls_deleting", default=frozenset())


@contextmanager
def deleting(*wall_ids: Any) -> Iterator[None]:
    """Mark walls as being deleted for the duration of the block."""
    token = _deleting.set(_deleting.get() | frozenset(wall_ids))
    try:
        yield
    finally:
        _deleting.reset(token)


# The wall whose ``remove_parties`` / ``unprotect`` is deleting rows: it writes
# its own, fully linked events.
_reporting: ContextVar[Any] = ContextVar("walls_reporting", default=None)


@contextmanager
def recorded_by_caller(wall_id: Any) -> Iterator[None]:
    token = _reporting.set(wall_id)
    try:
        yield
    finally:
        _reporting.reset(token)


def _snapshot(wall: Any) -> dict[str, Any]:
    return {
        "kind": wall.kind,
        "is_active": wall.is_active,
        "reference": wall.reference,
        "starts_at": wall.starts_at.isoformat() if wall.starts_at else None,
        "expires_at": wall.expires_at.isoformat() if wall.expires_at else None,
    }


@_condemning
def wall_saved(
    sender: Any, instance: Any, created: bool, using: str, **kwargs: Any
) -> None:
    from walls.models import AuditEvent

    if kwargs.get("raw"):
        # A fixture. Its list is set next, on this instance. Where that empties
        # the list, it is not somebody asking to block everything.
        instance._walls_limited_by_fixture = instance.is_limited
        if not instance.is_limited:
            # From before ``is_limited``? If the wall lists the same permissions
            # already, no other signal follows.
            mark_limited_walls(using, [instance.pk])
    action = (
        AuditEvent.Action.WALL_CREATED if created else AuditEvent.Action.WALL_UPDATED
    )
    audit.record_wall(instance, action, _snapshot(instance))
    send_walls_changed(instance, action, using)


def wall_deleted(sender: Any, instance: Any, using: str, **kwargs: Any) -> None:
    from walls.models import AuditEvent

    # Events written while the wall was being torn down must not keep
    # pointing at it; their ``wall_name`` still identifies it.
    AuditEvent.objects.filter(wall_id=instance.pk).update(wall=None)
    audit.record_wall(instance, AuditEvent.Action.WALL_DELETED, _snapshot(instance))
    send_walls_changed(instance, AuditEvent.Action.WALL_DELETED, using)


def wall_permissions_changed(
    sender: Any, instance: Any, action: str, pk_set: Any, using: str, **kwargs: Any
) -> None:
    from django.contrib.auth.models import Permission

    from walls.models import AuditEvent

    if action.startswith("pre_"):
        _before_permissions_change(instance, using)
        return
    _after_permissions_change(instance, action, using)
    if not walls_reported():
        return
    codenames = sorted(
        Permission.objects.filter(pk__in=pk_set or ()).values_list(
            "codename", flat=True
        )
    )
    audit.record_wall(
        instance,
        AuditEvent.Action.WALL_UPDATED,
        {"permissions": action.removeprefix("post_"), "codenames": codenames},
    )
    send_walls_changed(instance, AuditEvent.Action.WALL_UPDATED, using)


def _before_permissions_change(wall: Any, using: str) -> None:
    """Note what the list says now.

    Simultaneous changes to one wall take turns: each must see what the other
    leaves of the list. The update that changes nothing takes the lock. Unlike
    ``SELECT ... FOR UPDATE`` it lets rows that refer to the wall be written,
    such as audit events, and SQLite waits for it.
    """
    from django.db.models import Exists, OuterRef

    from walls.models import Wall

    walls = Wall._base_manager.using(using).filter(pk=wall.pk)
    walls.update(is_limited=F("is_limited"))
    wall._walls_before = walls.values_list(
        "is_limited", Exists(_listed(using).filter(wall_id=OuterRef("pk")))
    ).first()


def _after_permissions_change(wall: Any, action: str, using: str) -> None:
    """Keep ``Wall.is_limited``: a list that is emptied on purpose stands for
    every permission."""
    from walls.models import Wall

    was_limited, had_permissions = wall.__dict__.pop("_walls_before", None) or (
        False,
        False,
    )
    from_fixture = wall.__dict__.pop("_walls_limited_by_fixture", False)
    if action == "post_clear":
        limited = False
    elif _listed(using).filter(wall_id=wall.pk).exists():
        limited = True
    elif from_fixture:
        limited = True  # it says that nothing is left, and that is so now
    else:
        # Nothing is listed now. If nothing was before, this call did not empty
        # the list. (Adding what somebody else just took off adds nothing.)
        limited = was_limited and not had_permissions
    if limited != was_limited:
        Wall._base_manager.using(using).filter(pk=wall.pk).update(is_limited=limited)
    wall.is_limited = limited


def _listed(using: str) -> Any:
    """Which permissions are on which walls."""
    from walls.models import Wall

    return Wall.permissions.through._base_manager.using(using)


def remember_limited_walls(
    sender: Any, instance: Any, using: str, origin: Any = None, **kwargs: Any
) -> None:
    """Before a ``Permission`` is deleted: which walls list it?

    Django deletes those rows without a signal, and before ``post_delete``.
    What is found is kept on ``origin``, the object or queryset ``delete()``
    was called on, so that a wall that loses several is reported once.
    """
    if not walls_reported():
        return
    walls = dict(
        _listed(using)
        .filter(permission_id=instance.pk)
        .values_list("wall_id", "wall__is_limited")
    )
    keeper = instance if origin is None else origin
    losses = keeper.__dict__.setdefault("_walls_losses", {})
    losses.pop(instance.pk, None)  # from an earlier attempt that failed
    if walls:
        losses[instance.pk] = (instance.codename, list(walls))
        if not all(walls.values()):  # rows written past ``Wall.permissions``
            mark_limited_walls(using, list(walls))


def mark_limited_walls(using: str, wall_ids: Any = None) -> None:
    """Mark walls that list permissions and are not marked as limited yet."""
    from walls.models import Wall

    listed = _listed(using)
    if wall_ids is not None:
        listed = listed.filter(wall_id__in=wall_ids)
    Wall._base_manager.using(using).filter(
        is_limited=False, pk__in=listed.values("wall_id")
    ).update(is_limited=True)


def mark_walls_of_migrations(sender: Any, using: str, **kwargs: Any) -> None:
    """After ``migrate``: a data migration that makes walls uses models that
    send no signals to the receivers here.

    ``flush`` sends this too, and neither says whether this database has the
    column: Walls may be migrated to an earlier state, elsewhere or not at all.
    """
    from django.db import connections

    from walls.models import Wall

    table = Wall._meta.db_table
    connection = connections[using]
    with connection.cursor() as cursor:
        if table not in connection.introspection.table_names(cursor):
            return
        columns = connection.introspection.get_table_description(cursor, table)
    if "is_limited" in {column.name for column in columns}:
        mark_limited_walls(using)


def report_limited_walls(
    sender: Any, instance: Any, using: str, origin: Any = None, **kwargs: Any
) -> None:
    """The walls stand as they did, limited to what is left. Say so.

    By the first ``post_delete`` every permission of the call is gone.
    """
    from django.db.models import Count

    from walls.models import AuditEvent, Wall

    keeper = instance if origin is None else origin
    losses = keeper.__dict__.pop("_walls_losses", None)
    if not losses:
        return
    # Left over from an earlier attempt that failed?
    kept = set(
        sender._base_manager.using(using)
        .filter(pk__in=list(losses))
        .values_list("pk", flat=True)
    )
    codenames: dict[Any, list[str]] = {}
    for pk, (codename, wall_ids) in losses.items():
        if pk not in kept:
            for wall_id in wall_ids:
                codenames.setdefault(wall_id, []).append(codename)
    walls = Wall._base_manager.using(using).filter(pk__in=list(codenames))
    for wall in walls.annotate(_left=Count("permissions")).order_by("pk"):
        audit.record_wall(
            wall,
            AuditEvent.Action.WALL_UPDATED,
            {
                "permissions": "deleted",
                "codenames": sorted(codenames[wall.pk]),
                "remaining": wall._left,
            },
        )
        send_walls_changed(wall, AuditEvent.Action.WALL_UPDATED, using)


def _surviving_wall(instance: Any, using: str) -> Any:
    """The wall a deleted child belonged to, unless it is going away too."""
    from walls.models import Wall

    if instance.wall_id == _reporting.get() or instance.wall_id in _deleting.get():
        return None
    return Wall.objects.using(using).filter(pk=instance.wall_id).first()


def remember_wall(sender: Any, instance: Any, using: str, **kwargs: Any) -> None:
    """Before a party or protected object is saved: which wall is it on now?

    Only asked when somebody listens. Saving may move the row to another wall,
    and both of them change then.
    """
    instance._walls_previous_id = None
    # Not by ``_state.adding``: a fixture, or a row built by hand with its key,
    # can move an existing one as well.
    if instance.pk is not None and walls_watched():
        instance._walls_previous_id = (
            sender._base_manager.using(using)
            .filter(pk=instance.pk)
            .values_list("wall_id", flat=True)
            .first()
        )


def _announce_edit(instance: Any, using: str) -> None:
    """An existing row was saved: it may name somebody or something else now,
    or belong to another wall."""
    from walls.models import AuditEvent, Wall

    if not walls_watched():
        return
    previous = instance.__dict__.pop("_walls_previous_id", None)
    if previous is not None and previous != instance.wall_id:
        left = Wall.objects.using(using).filter(pk=previous).first()
        if left is not None:
            send_walls_changed(left, AuditEvent.Action.WALL_UPDATED, using)
    send_walls_changed(instance.wall, AuditEvent.Action.WALL_UPDATED, using)


@_condemning
def party_saved(
    sender: Any, instance: Any, created: bool, using: str, **kwargs: Any
) -> None:
    from walls.models import AuditEvent

    if created:
        audit.record_wall_parties(instance.wall, [instance], added=True)
        send_walls_changed(instance.wall, AuditEvent.Action.PARTY_ADDED, using)
    else:
        _announce_edit(instance, using)


def party_deleted(sender: Any, instance: Any, using: str, **kwargs: Any) -> None:
    from walls.models import AuditEvent

    wall = _surviving_wall(instance, using)
    if wall is not None:
        # The user or group may be the thing being deleted: do not link to it.
        audit.record_wall_parties(wall, [instance], added=False, link=False)
        send_walls_changed(wall, AuditEvent.Action.PARTY_REMOVED, using)


@_condemning
def object_saved(
    sender: Any, instance: Any, created: bool, using: str, **kwargs: Any
) -> None:
    from walls.models import AuditEvent

    if created:
        audit.record_wall_objects(instance.wall, [instance], added=True)
        send_walls_changed(instance.wall, AuditEvent.Action.OBJECT_PROTECTED, using)
    else:
        _announce_edit(instance, using)


def object_deleted(sender: Any, instance: Any, using: str, **kwargs: Any) -> None:
    from walls.models import AuditEvent

    wall = _surviving_wall(instance, using)
    if wall is not None:
        audit.record_wall_objects(wall, [instance], added=False, link=False)
        send_walls_changed(wall, AuditEvent.Action.OBJECT_RELEASED, using)


# Signals know a sender by its ``id``. Were a connected class to be collected,
# the next class at its address would inherit the receivers.
_connected: set[Any] = set()


def connect() -> None:
    """Connect the receivers above, for the models of Walls and every model
    derived from them: Django sends a proxy's signals with the proxy as sender.
    """
    from walls.models import Wall

    m2m_changed.connect(
        wall_permissions_changed,
        sender=Wall.permissions.through,
        dispatch_uid="walls.wall_permissions_changed",
    )
    post_migrate.connect(
        mark_walls_of_migrations,
        sender=apps.get_app_config("walls"),
        dispatch_uid="walls.mark_walls_of_migrations",
    )
    for model in apps.get_models():
        _connect_model(model)
    # Models that are defined later.
    class_prepared.connect(_connect_model, dispatch_uid="walls.connect_model")


def _connect_model(sender: Any, **kwargs: Any) -> None:
    from django.contrib.auth.models import Permission

    from walls.models import Wall, WallObject, WallParty

    if sender._meta.concrete_model is Permission:  # itself or a proxy
        _connected.add(sender)
        for signal, handler in (
            (pre_delete, remember_limited_walls),
            (post_delete, report_limited_walls),
        ):
            signal.connect(
                handler, sender=sender, dispatch_uid=f"walls.{handler.__name__}"
            )
    for base, saved, deleted in (
        (Wall, wall_saved, wall_deleted),
        (WallParty, party_saved, party_deleted),
        (WallObject, object_saved, object_deleted),
    ):
        if not issubclass(sender, base):
            continue
        _connected.add(sender)
        uid = f"walls.{saved.__name__}"
        post_save.connect(saved, sender=sender, dispatch_uid=uid)
        if base is not Wall:
            pre_save.connect(remember_wall, sender=sender, dispatch_uid=uid)
        # Deleting a child of multi-table inheritance also sends the signal
        # for the parent row, which is the one connected here.
        if sender._meta.concrete_model is base:
            post_delete.connect(
                deleted, sender=sender, dispatch_uid=f"walls.{deleted.__name__}"
            )
