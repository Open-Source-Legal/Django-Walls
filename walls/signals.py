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
    post_save,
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

    action = (
        AuditEvent.Action.WALL_CREATED if created else AuditEvent.Action.WALL_UPDATED
    )
    audit.record_wall(instance, action, _snapshot(instance))
    send_walls_changed(instance, action, using)


def wall_deleted(sender: Any, instance: Any, using: str, **kwargs: Any) -> None:
    from walls.models import AuditEvent

    # Events written while the wall was being torn down must not keep
    # pointing at it; their ``wall_name`` still identifies it.
    events = AuditEvent.objects.using(audit.database(instance))
    events.filter(wall_id=instance.pk).update(wall=None)
    audit.record_wall(instance, AuditEvent.Action.WALL_DELETED, _snapshot(instance))
    send_walls_changed(instance, AuditEvent.Action.WALL_DELETED, using)


def wall_permissions_changed(
    sender: Any, instance: Any, action: str, pk_set: Any, using: str, **kwargs: Any
) -> None:
    from django.contrib.auth.models import Permission

    from walls.models import AuditEvent

    if action not in ("post_add", "post_remove", "post_clear"):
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


def _surviving_wall(instance: Any, using: str) -> Any:
    """The wall a deleted child belonged to, unless it is going away too."""
    from walls.models import Wall

    if instance.wall_id == _reporting.get() or instance.wall_id in _deleting.get():
        return None
    return Wall.objects.using(using).filter(pk=instance.wall_id).first()


@contextmanager
def remembering(instance: Any) -> Iterator[None]:
    """Around one save: what :func:`remember_row` noted is for this save only.

    A project's receiver may save the instance again meanwhile. That save goes
    on from what the outer one noted, and the outer one from what it recorded.
    """
    noted = instance.__dict__
    outer = noted.get("_walls_before")
    inner = None
    try:
        yield
        inner = noted.get("_walls_before")
    finally:
        noted.pop("_walls_before", None)
        if outer is not None:
            same = inner is not None and inner.pk == outer.pk
            instance._walls_before = inner if same else outer


def remember_row(
    sender: Any, instance: Any, using: str, raw: bool = False, **kwargs: Any
) -> None:
    """Before a party or protected object is saved: what does the row say now?

    Only asked when a change is audited or announced. Saving may put somebody
    or something else in the row, or move it to another wall.
    """
    from walls.models import WallObject, WallParty

    # The row with the wall in it, also for a child of multi-table inheritance.
    model = WallParty if isinstance(instance, WallParty) else WallObject
    pk = getattr(instance, model._meta.pk.attname)
    if pk is None:
        link = sender._meta.get_ancestor_link(model)
        pk = getattr(instance, link.attname) if link is not None else None
    audited = audit.walls_enabled()
    noted = instance.__dict__.get("_walls_before")
    if noted is not None and noted.pk == pk and audited and not raw:
        return  # a save within a save, see ``remembering``
    instance.__dict__.pop("_walls_before", None)
    # Not by ``_state.adding``: a fixture, or a row built by hand with its key,
    # can change an existing one as well.
    if pk is None or not (audited or walls_watched()):
        return
    rows = model._base_manager.using(using).filter(pk=pk)
    connection = transaction.get_connection(using)
    if audited and connection.in_atomic_block:
        # Of two edits at the same time, the second replaces what the first one
        # stored. Without a lock it would record what was there before both.
        if connection.features.has_select_for_update:
            rows = rows.select_for_update()
        else:
            # SQLite locks when it writes. A transaction that reads first is
            # refused at once, without waiting, if somebody else wrote since.
            rows.update(wall=F("wall"))
    instance._walls_before = rows.first()


def _find(model: Any, pk: Any, using: str) -> Any:
    return model._base_manager.using(using).filter(pk=pk).first()


def _record_edit(
    instance: Any, before: Any, using: str, raw: bool, record: Any, names: Any
) -> None:
    """Audit what an edit did to an existing row: what it said before has left
    its wall, what it says now has joined one. ``names`` are the fields that
    say what the row lists."""
    from walls.models import Wall

    if before is None or not audit.walls_enabled():
        return
    # Read back, as the instance need not say what was stored: think of
    # ``save(update_fields=...)``, or of a key given as text.
    model = type(before)
    after = _find(model, before.pk, using)
    if not raw:  # a raw save, as of a fixture, is not in ``remembering``
        instance._walls_before = after
    fields = [model._meta.get_field(name) for name in ("wall", *names)]

    def entry(row: Any) -> list[Any]:
        return [getattr(row, field.attname) for field in fields]

    if after is not None and entry(after) == entry(before):
        return
    for row, added in ((before, False), (after, True)):
        if row is None:  # a receiver has deleted it since
            continue
        # From the database that was written to; a replica may lag.
        for field in fields:
            pk = getattr(row, field.attname)
            if field.is_relation and pk is not None:
                related = _find(field.related_model, pk, using)
                if related is None and field.name == "wall":
                    # A fixture may bring the wall after its parties.
                    related = Wall(pk=pk, kind="")
                if related is not None:
                    field.set_cached_value(row, related)
        record(row.wall, [row], added=added)


def _announce_edit(instance: Any, before: Any, using: str) -> None:
    """An existing row was saved: it may name somebody or something else now,
    or belong to another wall."""
    from walls.models import AuditEvent, Wall

    if not walls_watched():
        return
    if before is not None and before.wall_id != instance.wall_id:
        left = Wall.objects.using(using).filter(pk=before.wall_id).first()
        if left is not None:
            send_walls_changed(left, AuditEvent.Action.WALL_UPDATED, using)
    send_walls_changed(instance.wall, AuditEvent.Action.WALL_UPDATED, using)


@_condemning
def party_saved(
    sender: Any,
    instance: Any,
    created: bool,
    using: str,
    raw: bool = False,
    **kwargs: Any,
) -> None:
    from walls.models import AuditEvent

    before = instance.__dict__.pop("_walls_before", None)
    record = audit.record_wall_parties
    if created and before is None:
        record(instance.wall, [instance], added=True)
    else:  # also a new child row for a parent row that was there
        _record_edit(instance, before, using, raw, record, ("user", "group"))
    if created:
        send_walls_changed(instance.wall, AuditEvent.Action.PARTY_ADDED, using)
    else:
        _announce_edit(instance, before, using)


def party_deleted(sender: Any, instance: Any, using: str, **kwargs: Any) -> None:
    from walls.models import AuditEvent

    wall = _surviving_wall(instance, using)
    if wall is not None:
        # The user or group may be the thing being deleted: do not link to it.
        audit.record_wall_parties(wall, [instance], added=False, link=False)
        send_walls_changed(wall, AuditEvent.Action.PARTY_REMOVED, using)


@_condemning
def object_saved(
    sender: Any,
    instance: Any,
    created: bool,
    using: str,
    raw: bool = False,
    **kwargs: Any,
) -> None:
    from walls.models import AuditEvent

    before = instance.__dict__.pop("_walls_before", None)
    record = audit.record_wall_objects
    if created and before is None:
        record(instance.wall, [instance], added=True)
    else:  # also a new child row for a parent row that was there
        _record_edit(
            instance, before, using, raw, record, ("content_type", "object_pk")
        )
    if created:
        send_walls_changed(instance.wall, AuditEvent.Action.OBJECT_PROTECTED, using)
    else:
        _announce_edit(instance, before, using)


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
    for model in apps.get_models():
        _connect_model(model)
    # Models that are defined later.
    class_prepared.connect(_connect_model, dispatch_uid="walls.connect_model")


def _connect_model(sender: Any, **kwargs: Any) -> None:
    from walls.models import Wall, WallObject, WallParty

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
            pre_save.connect(remember_row, sender=sender, dispatch_uid=uid)
        # Deleting a child of multi-table inheritance also sends the signal
        # for the parent row, which is the one connected here.
        if sender._meta.concrete_model is base:
            post_delete.connect(
                deleted, sender=sender, dispatch_uid=f"walls.{deleted.__name__}"
            )
