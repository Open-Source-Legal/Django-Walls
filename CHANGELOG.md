# Changelog

## 0.3.0 (2027-01-02)

Upgrading: run `python manage.py migrate walls`; this release adds `walls.0003`
and `walls.0004`. Then look for walls that had widened before the upgrade, as
"Deleted permissions" in the README describes.

Added:

- `walls.signals.grants_changed` and `walls.signals.walls_changed`, sent once
  per call after Walls has changed grants or walls, whether or not the audit
  trail is on
  ([#5](https://github.com/Open-Source-Legal/Django-Walls/issues/5)). See
  "Signals" in the README.

Fixed:

- Deleting the last permission a wall was limited to made the wall block
  everything, including read; a legal hold then hid its files from everybody
  ([#13](https://github.com/Open-Source-Legal/Django-Walls/issues/13)). Such a
  wall now blocks nothing. The new field `Wall.is_limited` (migration
  `walls.0004`) tells it from a wall whose list is empty on purpose, which
  still blocks everything. Each wall that loses permissions this way gets one
  audit event and one `walls_changed`, and the admin shows what a wall blocks.
  **A wall that has already widened cannot be repaired automatically**: it looks
  like one that was never limited. "Deleted permissions" in the README shows
  how to find candidates.
- After a move from django-guardian, deleting a user, group, permission or
  content type that had a generic guardian grant failed with an
  `IntegrityError`: the leftover guardian tables still referred to it
  ([#6](https://github.com/Open-Source-Legal/Django-Walls/issues/6)). The new
  migration `walls.0003` gives their foreign keys `ON DELETE CASCADE` on
  PostgreSQL and SQLite; reversing it makes them guardian's own again. On other
  databases the new system check `walls.W003` points out the tables (it runs
  with `migrate` and `check --database <alias>`).
- Rolling back to django-guardian brought back generic grants revoked under
  Walls and lost the ones made under it
  ([#7](https://github.com/Open-Source-Legal/Django-Walls/issues/7)).
  Reversing `walls.0002`, which `migrate walls zero` does, now carries the
  current generic grants back into guardian's tables. It stops before anything
  is changed if `guardian` is installed and the two hold different grants.
  The README has a "Rolling back" section; read it first, as `migrate walls
  zero` also undoes migrations of yours that depend on `walls`.
- `assign_perms` is all or nothing where it saves rows one at a time (a custom
  `save()`, `post_save` receivers, MySQL). It no longer goes through an
  overridden `assign_perm` of a custom manager there, as it never did elsewhere.
- `remove_perms` on a manager did nothing when the permissions came from a
  generator; `remove_perm_from_many` left the audit trail empty when the people
  did.
- A change and its audit event are one transaction when they are in one
  database. Outside of one, a grant, revocation or wall could be stored although
  its event could not.
- With `WALLS_AUDIT_GRANTS`, bulk revocations and `set_perms` delete exactly
  what they record, also with a read replica that lags or when somebody else
  grants something at that moment.
- Changes made through a proxy of `Wall`, `WallParty` or `WallObject` are
  audited.
- Editing an existing wall party or protected object is audited. The admin and
  `save()` could take one person off a wall and put another on it, or move a
  row to another wall, without the audit trail naming either
  ([#12](https://github.com/Open-Source-Legal/Django-Walls/issues/12)). It now
  has a `party_removed` or `object_released` event for what left and a
  `party_added` or `object_protected` event for what joined. While wall changes
  are audited, saving an existing row costs two or three more queries, and some
  more when there is something to record.
- Saving or deleting a wall, party or protected object in another database than
  the default one (`save(using=...)`) wrote its audit event to the default
  database, where it failed or linked to whatever had the same keys. The event
  is now stored next to the row, unless a database router has a place for
  `AuditEvent`. An actor from a different database is named, not linked.
- `get_users_with_perms` listed people for a permission that a wall limited to
  certain permissions takes away from them
  ([#16](https://github.com/Open-Source-Legal/Django-Walls/issues/16)). With
  `only_with_perms_in` somebody is now listed if they hold one of those
  permissions and no wall takes that one away; without it, if anything they hold
  is left. The queryset and the dict of `attach_perms=True` list the same
  people. An inactive user whose every grant is walled off is no longer listed.
  A name in `only_with_perms_in` that is no permission of the model, or has an
  app label, no longer gets superusers past such a wall.

## 0.2.0 (2026-12-22)

A guardian-parity suite (`parity/`) now runs django-guardian and Walls side
by side on the same models and requires the same answer to every question:
seeded random sequences, property-based search, exhaustive enumeration of
every way a permission can be held, and differential tests of the views,
admin, orphan cleanup and data migration. Nearly everything below was found
by it. The README's "Differences from django-guardian" is now the complete,
tested list.

The comparison is with django-guardian 3.5.4, which came out on the day of
this release and changed some answers; Walls follows it.

Changed, as in django-guardian 3.5.4:

- `get_objects_for_user` returns nothing for an inactive user, superusers
  included. Every check (`has_perm`, the checker, the backend) already denied
  them; a list no longer shows what a check refuses. django-guardian's
  `GUARDIAN_LEGACY_INACTIVE_USER_OBJECTS`, which restores the old answer, is
  not supported.
- Without an anonymous user row (it is missing, or `ANONYMOUS_USER_NAME` is
  `None`), anonymous visitors hold nothing: the backend, the checker,
  `get_perms` and `get_objects_for_user` answer "no" or an empty result
  instead of raising `User.DoesNotExist`. A missing row is logged once.
  `walls.utils.get_anonymous_user_or_none` is the lookup behind it.
- `get_objects_for_user(AnonymousUser(), ...)` goes by the anonymous user
  row throughout: an inactive row gets nothing, a superuser row everything.
- A model-level permission counts in `get_objects_for_user` only for the
  model it belongs to. A user holding `app.share` for one model no longer
  gets every object of another model of the app that has a permission with
  the same codename.

django-guardian 3.5.4 in turn now does three things Walls already did (bulk
grants go by the stored grants, models with one direct and one generic table
can be queried for several permissions, a check without an object does not
fail for want of an anonymous user), so those are no longer differences.

Faster:

- `get_objects_for_user` builds its wall filter once per call instead of once
  per permission. Asking for four permissions used to cost four times the
  filter of one, in Python, whether or not any wall existed; it now costs the
  same as one when all are required, and at most two lookups (the user's
  grants, the groups') when any one will do. `benchmarks/wall_filter.py`
  measures it.

Aligned with django-guardian:

- `assign_perm` / `remove_perm` with an empty queryset of users or groups
  return `None` and do not look at the permission.
- `assign_perm(perm, user_or_group, queryset)` raises for an unknown or
  foreign permission even when the queryset is empty.
- `get_objects_for_user` accepts a sliced queryset where everything is
  allowed (superuser, model-level permission) instead of raising `TypeError`.
  Walled rows are taken off before the slice.
- `clean_orphan_obj_perms` counts `skip_batches` and `max_batches` per table,
  and ignores both without a `batch_size`.

Fixed:

- `get_objects_for_user` and `get_objects_for_group` never found objects in
  the generic tables whose integer key has 19 digits.
- `assign_perms` and `set_perms` failed on PostgreSQL when the same
  permission was named twice.
- `get_objects_for_user` listed an object for a stored key that only
  *converts* to its key (`"01"`, `"-0"`, a UUID in upper case), although
  `has_perm` denied it. A key now counts only as written, `str(obj.pk)`.
- A stored grant of another model's permission (a database migrated from
  django-guardian can contain some) was counted by
  `get_objects_for_user(user, [])`, attached by `get_users_with_perms`, and
  honoured by a prefetched checker and under `WALLS_AUTO_PREFETCH`.
- Bulk grants stored the key `"None"` for an unsaved object. Every call now
  raises `ObjectNotPersisted`.
- `clean_orphan_obj_perms` raised `OverflowError` on SQLite for a key outside
  the integer range.
- With a user model keyed by a UUID, deleting a user who was a party to a
  wall raised `TypeError`: the audit event could not be stored.
- `get_users_with_perms(obj, attach_perms=True)` left out every holder whose
  effective permissions are empty (an inactive user, say) as soon as *any*
  wall protected the object, even one that concerns nobody on the list. Only
  somebody a wall actually keeps away is left out now.

## 0.1.0 (2026-12-21)

First release. Extracted from [OpenContracts](https://github.com/Open-Source-Legal/OpenContracts),
where it replaced django-guardian.

- django-guardian compatible models, managers, shortcuts, authentication
  backend, admin, view mixins, decorators and template tag.
- Migration that imports django-guardian's generic object permissions, and a
  `walls_drop_guardian_tables` command to remove the old tables afterwards.
- Ethical walls: screens, restricted walls, permission-scoped walls (legal
  holds), time windows, cascades from parent to child objects.
- Audit trail of wall changes and, optionally, of grants and revocations.
- `assign_perms`, `remove_perms` and `set_perms` for several permissions at once.
- Release workflow that publishes to PyPI with Trusted Publishing (`RELEASING.md`).
