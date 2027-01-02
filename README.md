# Django Walls

Object-level permissions for Django, with ethical walls.

Django Walls is a drop-in replacement for
[django-guardian](https://github.com/django-guardian/django-guardian). It keeps
guardian's models, managers, shortcuts, authentication backend, admin, mixins
and decorators under the same names, runs the common paths in fewer queries,
and adds what legal and other professional-services software needs on top:

- **Ethical walls** (information barriers). A wall takes access away and
  overrides every grant, however it was made.
- **An audit trail** of who changed access, when, and for whom.

Requires Django 5.0 or newer and Python 3.10 or newer. Tested on Django 5.0,
5.1, 5.2, 6.0 and 6.1, on PostgreSQL and SQLite.

## Contents

- [Install](#install)
- [Migrating from django-guardian](#migrating-from-django-guardian)
- [Granting and checking permissions](#granting-and-checking-permissions)
- [Ethical walls](#ethical-walls)
- [Audit trail](#audit-trail)
- [Signals](#signals)
- [Performance](#performance)
- [Settings](#settings)
- [Differences from django-guardian](#differences-from-django-guardian)
- [Verified against django-guardian](#verified-against-django-guardian)
- [Running the tests](#running-the-tests)

## Install

```bash
pip install django-walls
```

```python
INSTALLED_APPS = [
    # ...
    "walls",
]

AUTHENTICATION_BACKENDS = [
    "django.contrib.auth.backends.ModelBackend",
    "walls.backends.ObjectPermissionBackend",
]
```

```bash
python manage.py migrate walls
```

## Migrating from django-guardian

1. Replace `"guardian"` with `"walls"` in `INSTALLED_APPS` and
   `guardian.backends.ObjectPermissionBackend` with
   `walls.backends.ObjectPermissionBackend` in `AUTHENTICATION_BACKENDS`.
2. Change imports from `guardian.` to `walls.`. Module and object names are the
   same (`walls.shortcuts.assign_perm`, `walls.models.UserObjectPermissionBase`,
   `walls.admin.GuardedModelAdmin`, and so on).
3. Run `python manage.py migrate`.
4. Uninstall django-guardian.

What happens to your data:

| Where the grants live | What the migration does |
| --- | --- |
| **Direct tables** - your own `class XUserObjectPermission(UserObjectPermissionBase)` models | Nothing. The base classes have the same fields and constraints, so `makemigrations` reports no changes and the tables are used as they are. |
| **Generic tables** - `guardian_userobjectpermission`, `guardian_groupobjectpermission` | `walls.0002` copies the rows into the Walls tables. The guardian tables are left in place so you can roll back. Remove them later with `python manage.py walls_drop_guardian_tables --yes`. |

The leftover guardian tables still refer to your users, groups, permissions
and content types, and no installed model cleans them up. On PostgreSQL and
SQLite `walls.0003` therefore gives their foreign keys `ON DELETE CASCADE`.

> **On MySQL, MariaDB and Oracle** the keys are left as they are. Until you run
> `walls_drop_guardian_tables --yes`, deleting a user, group, permission or
> content type that had a generic guardian grant fails with an
> `IntegrityError`. `migrate` warns about it, and so does
> `python manage.py check --database default` (`walls.W003`).

Things that keep working without changes:

- `GUARDIAN_*` settings are read as a fallback for the matching `WALLS_*`
  setting. `ANONYMOUS_USER_NAME` is unchanged.
- `{% load guardian_tags %}` still loads the `get_obj_perms` tag.
- `GuardianError`, `GuardianUserMixin` and `GuardianGroupMixin` remain as
  aliases.

If a third-party package imports `guardian` by name, add this at the top of
your settings module and its imports will resolve to Walls:

```python
import walls.guardian_alias

walls.guardian_alias.install()
```

See [Differences from django-guardian](#differences-from-django-guardian) for
the short list of things that are not the same.

### Rolling back

Going back is more than reversing the settings change. The `walls_*` tables
would stay and block deletes, and guardian would read its generic grants as
they were before the switch, including any you have revoked since.

First see whether one of these applies to you:

- **You have dropped the guardian tables** with `walls_drop_guardian_tables`.
  Without them there is nothing to copy the generic grants back into, and they
  are lost. Make empty ones first: switch settings and imports to guardian (step
  4; if migrations of yours depend on `walls`, see step 2 before that), run
  `python manage.py migrate guardian`, and switch back to Walls.
- **You have already gone back by changing the settings**, and guardian has been
  in use since. Its tables are the current ones then. Switch settings and
  imports to Walls once more, and run
  `python manage.py migrate walls 0001 --fake` between steps 2 and 3. That keeps
  guardian's grants and discards those of Walls.

Then:

1. Stop the application and back up the database.
2. With Walls still installed, and `guardian` not in `INSTALLED_APPS`, run

   ```bash
   python manage.py migrate walls zero --plan
   ```

   **It must list migrations of `walls` only.** If it lists any of yours, they
   would be undone too, and the tables they created dropped with their data.
   That happens when one of them, or one it builds on, has `walls` in its
   `dependencies`. Take that line out first. (If a model of yours has a foreign
   key to a model of Walls, remove the field with a migration of its own before
   you do. Your older migrations still name that model: edit or squash them, or
   they cannot build a new database, such as the one for your tests, without
   Walls.)
3. Run it for real:

   ```bash
   python manage.py migrate walls zero
   ```

   This makes the guardian tables hold the generic grants as they are in Walls
   now, says how many it removed and added, and drops Walls' own tables. **All
   ethical walls and the audit trail are deleted**, and guardian enforces no
   walls: whoever a wall kept out gets in again where they hold a grant. Repeat
   with `--database <alias>` for every database that has the tables. Do not
   start the application on Walls again in between.
4. Install django-guardian and undo steps 1 and 2 of the migration. Rename each
   `WALLS_<NAME>` setting that guardian knows to `GUARDIAN_<NAME>`; without
   `GUARDIAN_USER_OBJ_PERMS_MODEL`, for one, guardian would read other tables.
   Take out what only Walls has: the other `WALLS_*` settings,
   `walls.guardian_alias`, the audit middleware, `walls.barriers`,
   `assign_perms` and its siblings.
5. Run `python manage.py migrate`, and check the grants that matter most before
   you let people in.

Direct tables need nothing: both libraries use them as they are.

## Granting and checking permissions

The API is guardian's:

```python
from walls.shortcuts import assign_perm, remove_perm, get_objects_for_user, get_perms

assign_perm("matters.view_matter", user, matter)
assign_perm("matters.change_matter", deal_team_group, matter)

user.has_perm("matters.view_matter", matter)                  # True
get_perms(user, matter)                                        # ["view_matter", ...]
get_objects_for_user(user, "matters.view_matter")              # queryset of matters
remove_perm("matters.view_matter", user, matter)
```

For the best performance give busy models their own permission tables, exactly
as with guardian:

```python
from walls.models import GroupObjectPermissionBase, UserObjectPermissionBase

class MatterUserObjectPermission(UserObjectPermissionBase):
    content_object = models.ForeignKey(Matter, on_delete=models.CASCADE)

class MatterGroupObjectPermission(GroupObjectPermissionBase):
    content_object = models.ForeignKey(Matter, on_delete=models.CASCADE)
```

Three shortcuts are new. Each is a single statement however many permissions
are involved:

```python
from walls.shortcuts import assign_perms, remove_perms, set_perms

assign_perms(["view_matter", "change_matter"], user, matter)
remove_perms(["change_matter"], user, matter)
set_perms(["view_matter"], user, matter)   # exactly these; anything else is revoked
```

## Ethical walls

A wall never grants anything. It only takes access away, and it wins over a
direct grant, a grant through a group, and a model-level permission.

There are two kinds, matching the two things a conflicts team asks for:

| Kind | Meaning | Typical use |
| --- | --- | --- |
| **Screen** (`Wall.Kind.EXCLUDE`) | The listed users and groups are kept out. Everybody else is unaffected. | A lateral hire who acted for the other side. |
| **Restricted** (`Wall.Kind.INCLUDE`) | Only the listed users and groups may enter. Everybody else is kept out, whatever they were granted. | A confidential deal team; an internal investigation; a client's outside-counsel guideline. |

```python
from walls import barriers

# Keep one lawyer (or a whole group) away from a matter.
barriers.screen(
    "Lateral hire - Acme v. Beta",
    parties=[lateral_hire, conflicted_group],
    objects=[acme_matter],
    reason="Acted for Beta at previous firm",
    reference="CONF-2291",
)

# Only the deal team may see the matter, whatever else anyone was granted.
barriers.restrict("Project Falcon", parties=[deal_team], objects=[falcon_matter])
```

Points worth knowing:

- **Groups are negative groups.** Listing a group covers every member, now and
  later. Membership is evaluated at query time, so adding someone to the group
  is enough.
- **Being listed on a restricted wall is not a grant.** A listed party still
  needs a permission; the wall only stops everybody else.
- **Walls can be scoped to permissions.** Leave `permissions` empty and the
  wall blocks everything, including read. List permissions and only those are
  blocked.
- **A limited wall stays limited.** Deleting a `Permission` takes it off the
  walls that list it. When the last one goes, the wall blocks nothing; see
  [Deleted permissions](#deleted-permissions).
- **Walls can be timed.** `starts_at`, `expires_at` and `is_active` decide
  whether a wall is in force.

### Legal holds

A restricted wall with no parties, scoped to the permissions that alter data,
is a legal hold: nobody may change or delete the objects, but they stay
readable.

```python
barriers.hold(
    "Litigation hold - Acme",
    objects=[acme_matter],
    permissions=["matters.change_matter", "matters.delete_matter"],
)
```

### Deleted permissions

Permissions get deleted: by hand, by a data migration that renames or retires
one, or with their content type by `remove_stale_contenttypes`. A wall that was
limited to them blocks what is left of its list, and **nothing once the list is
empty**. It does not fall back to blocking everything, which would hide the
files under a legal hold from everybody.

The trade-off: if a permission is *replaced* by another one, nobody tells the
wall. Until you list the new permission, the wall does not block it. Rename the
`Permission` row instead (change its `codename`) and walls and grants follow.
To see which walls are left without effect:

```python
Wall.objects.filter(is_limited=True, permissions=None)
```

The admin says so in the "blocks" column, and the audit trail has an entry with
`"permissions": "deleted"` and `"remaining": 0`. Then list other permissions,
switch the wall off, or make it block everything.

Emptying the list yourself still means "block everything":
`wall.permissions.clear()`, removing the last entry, or taking it out in the
admin. Where nothing is listed any more there is nothing to take out, so saving
the form or `wall.permissions.set([])` leaves such a wall as it is. Use
`clear()`, or the admin action "Block every permission with selected walls that
block nothing".

`Wall.is_limited` is kept by Walls, and saving a wall does not write it. Change
the list through `wall.permissions` only. Writing to `Wall.permissions.through`
bypasses the flag: rows added there may leave a wall that widens when they go,
and deleting them there leaves a wall that blocks nothing. Walls that a data
migration makes with `apps.get_model()` are marked when `migrate` finishes; one
that loses its only permission to a later migration of the same run blocks
everything.

**Walls that widened before this was fixed** (up to 0.2.0) look exactly like
walls that were meant to block everything, so the migration `walls.0004` leaves
them alone. Review the walls that list nothing:

```python
Wall.objects.filter(is_limited=False, permissions=None)
```

Each legal hold among them (`kind="include"` without parties) is suspect, as
`barriers.hold` never makes one. So is a wall whose audit trail has added
permissions that it never took off:

```python
for wall in Wall.objects.filter(is_limited=False, permissions=None):
    missing = set()
    for event in wall.audit_events.order_by("id"):
        change = event.detail.get("permissions")
        if change == "add":
            missing |= set(event.detail["codenames"])
        elif change == "remove":
            missing -= set(event.detail["codenames"])
        elif change == "clear":
            missing.clear()
    if missing:
        print(wall.pk, wall.name, sorted(missing))
```

To repair one, list the permissions it should block.

### Where walls are applied

Automatically, in everything built on the checker: `user.has_perm(perm, obj)`,
`ObjectPermissionChecker`, `get_perms`, `get_objects_for_user`,
`get_users_with_perms`, the view mixins and decorators, and the admin's
permitted-objects filter.

If your project composes its own permission queries, apply walls with one
call. No query is executed until the queryset is:

```python
visible = barriers.exclude_walled(Matter.objects.filter(...), request.user, "view_matter")

if barriers.is_walled(request.user, matter, "view_matter"):
    raise PermissionDenied
```

`get_user_perms` and `get_group_perms` report the stored grants as they are, so
an administrator can still see and edit the grants of someone behind a wall.

### Cascades

Protecting a parent can protect its children. Declare the link once, for
example in `AppConfig.ready()`:

```python
barriers.register_cascade(Document, Matter, via="matter")
```

A wall around a matter now also covers its documents, including documents
added later. `via` is an ORM lookup from the child to the parent, or a callable
that receives a subquery of walled parent keys and returns a `Q` on the child.
A scoped wall cascades for the child's own permissions: to freeze a matter's
documents, list `documents.change_document` on the wall.

### Superusers

Walls bind superusers unless `WALLS_SUPERUSER_BYPASSES_WALLS = True`.

One limit comes from Django itself: `user.has_perm()` answers `True` for an
active superuser before any backend is asked, so a wall cannot reach that one
call. The checker, the shortcuts and `walls.barriers` do apply walls to
superusers. To close the gap, put `walls.mixins.WalledSuperuserMixin` ahead of
`AbstractUser` in your user model.

### Asking why

```python
barriers.explain(user, matter, "matters.view_matter")
# {"allowed": False, "granted": True, "sources": ["group:Litigation"],
#  "walled": True, "walls": [<Wall: Lateral hire - Acme v. Beta>]}

barriers.walls_between(user, matter)       # the walls in the way
get_users_with_perms(matter)               # who can still reach it, walls applied
get_users_with_perms(matter, only_with_perms_in=["change_matter"])  # who can still edit it
```

### Admin

Walls and the audit trail are registered in the Django admin. The wall list
shows a warning when `WALLS_ENFORCE_WALLS` is off, because walls are then
stored but not applied.

## Audit trail

`walls.models.AuditEvent` is an append-only record. Each event stores the
actor, the action, the wall, the user or group concerned, the object and the
permission, with text copies that stay readable after any of them is deleted.

- Wall changes (created, changed, deleted, party added or removed, object
  protected or released) are always recorded. Turn this off with
  `WALLS_AUDIT_WALLS = False`.
- Editing an existing party or protected object, in the admin or with `save()`,
  is recorded as what it does: the old user, group or object leaves
  (`party_removed`, `object_released`) and the new one joins (`party_added`,
  `object_protected`). A row moved to another wall leaves the one and joins the
  other. An edit that changes neither, such as of the note, is not recorded.
- Grants and revocations are recorded when `WALLS_AUDIT_GRANTS = True`. It is
  off by default because it adds one insert per grant.

Tell Walls who is acting:

```python
MIDDLEWARE = [..., "walls.middleware.AuditActorMiddleware"]   # after AuthenticationMiddleware
```

or, outside a request:

```python
from walls import audit

with audit.actor(request.user):
    wall.add_parties(lateral_hire)
```

Changes made with `bulk_create` or `QuerySet.update` on the wall models send
no signals and are not recorded; use `Wall.add_parties`, `Wall.remove_parties`,
`Wall.protect` and `Wall.unprotect`.

## Signals

An application that remembers the answers of permission checks has to know when
to look again. Model signals do not tell it: most grants are written in bulk,
which sends none. Walls sends two signals of its own.

```python
from django.db import transaction
from django.dispatch import receiver
from walls.signals import grants_changed, walls_changed

@receiver(grants_changed)
def forget_grants(sender, using, content_type, object_pks, principals, **kwargs):
    ...

@receiver(walls_changed)
def forget_walls(sender, using, **kwargs):
    transaction.on_commit(my_shared_cache.clear, using=using)
```

| Argument | `grants_changed` | `walls_changed` |
| --- | --- | --- |
| `sender` | the model that stores the grants | `Wall` |
| `using` | alias of the database written to | alias of the database written to |
| `action` | `"grant"` or `"revoke"` | an `AuditEvent.Action`, such as `"party_added"` |
| `content_type`, `object_pks` | what the grants are on | |
| `codenames`, `principals` | what was granted, and to which users or groups | |
| `wall` | | the wall; a deleted one keeps its `pk` only while receivers run |

- **Once per call, not per row**, for the functions and methods of Walls.
  `set_perms` can send two: what it revoked and what it granted.
  `barriers.screen` and its siblings send one for each step (wall, permissions,
  parties, objects). Walls, parties and protected objects changed through the
  ORM or the admin send one for each row, and a row moved to another wall one
  for each of the two.
- **They can say too much, not too little.** A call may announce a grant that
  was already there, or a revocation of something nobody held.
- **After the write, in its transaction.** A receiver that raises makes the
  call raise and undoes the change, together with the surrounding `atomic`
  block if there is one. A cache that other processes share has to be cleared
  after the commit, as above: cleared any earlier, another process can store
  the old answer again.
- **With or without the audit trail.** When nobody listens and nothing is
  audited, no query is added. When somebody does, a grant is still one
  statement; revoking from a queryset of objects or people, and `set_perms`,
  first read what they are about to take away. Changing the permissions a wall is
  limited to always takes a few queries more, to keep `Wall.is_limited`.

Not announced:

- grants written or deleted past the methods of Walls: `objects.create()`,
  `bulk_create()`, `update()`, `filter(...).delete()`, and `bulk_create()` or
  `update()` on the wall models, which includes `wall.parties.add(party)`;
- grants that go with a deleted object, account or `Permission`, and what
  `clean_orphan_obj_perms` removes (Django's `post_delete` covers all of them);
- a wall losing one of its blocked permissions in a migration that deletes the
  `Permission` through `apps.get_model()`, for which Django sends no signals to
  the receivers of the real model. The same goes for raw SQL. `delete()` on a
  permission, a queryset or a content type is announced (and audited) once for
  each wall;
- model-level permissions and group membership (Django's `m2m_changed`);
- walls that start or expire by the clock.

## Performance

Measured against django-guardian 3.5.3 on PostgreSQL 16 with 200,000 rows per
model (median of nine runs, database on the same machine). The script and
method are in
[`benchmarks/`](https://github.com/Open-Source-Legal/Django-Walls/tree/main/benchmarks).

| Operation | guardian queries | guardian ms | Walls queries | Walls ms | Faster by |
| --- | ---: | ---: | ---: | ---: | ---: |
| `assign_perm` x 200, direct tables | 1,200 | 330 | 200 | 43 | 7.7x |
| `assign_perm` x 200, generic tables | 1,200 | 329 | 200 | 49 | 6.8x |
| 7 permissions on each of 100 objects | 4,200 | 1,088 | 100 | 50 | 21.8x |
| `get_perms`, first check of 200 objects | 400 | 453 | 200 | 386 | 1.2x |
| `get_objects_for_user`, 1 permission, user + groups | 1 | 20.8 | 1 | 3.6 | 5.7x |
| `get_objects_for_user`, 2 permissions required | 3 | 4.5 | 1 | 3.9 | 1.1x |
| `get_objects_for_user`, generic tables | 1 | 26.4 | 1 | 3.8 | 6.9x |
| Users and groups holding permissions on an object, with their permissions | 106 | 115 | 5 | 5.5 | 21x |

Query counts are exact. Timings depend on the machine; with a database on
another host, each query saved is also a network round trip saved.

How:

- **Lookups are remembered.** Permission ids and the permission model for each
  target model are resolved once per process, not on every call.
- **A grant is one statement.** `INSERT ... ON CONFLICT ... RETURNING` where
  the database supports it. Walls falls back to `get_or_create` when a
  permission model has a custom `save()` or `pre_save`/`post_save` receivers,
  so those keep running. `assign_perms` grants a whole set in one statement.
- **Lists start from the grants, not the table.** User and group grants are
  combined in one `IN (... UNION ALL ...)`. The database can then walk from
  the few grant rows to the objects through the primary key. An `OR` of two
  `IN` subqueries, which guardian builds, makes it test every row.
- **Generic tables keep the primary-key index usable.** The stored text key is
  converted to the target model's key type inside a guarded `CASE`. Guardian
  casts the outer key to text instead, which rules the index out.
- **Reports are batched.** `get_users_with_perms(attach_perms=True)` takes four
  queries however many users there are, where guardian takes two per user.
- **Auto-prefetch is per model.** Guardian loads a user's grants from every
  permission table in the project on the first check; Walls loads the model
  being checked.
- **Walls are looked up once per call.** `get_objects_for_user` carries one
  wall filter however many permissions are asked about. Enforcement still has
  a price where no wall exists: building that filter takes a few milliseconds
  of Python per call (`benchmarks/wall_filter.py` measures it). A project
  that uses no walls can set `WALLS_ENFORCE_WALLS = False` and pay nothing.
- **Orphan cleanup** checks existence once per content type and batch, not
  once per row.

## Settings

Every `WALLS_<NAME>` setting falls back to `GUARDIAN_<NAME>`.

| Setting | Default | Meaning |
| --- | --- | --- |
| `WALLS_ENFORCE_WALLS` | `True` | Apply ethical walls. When `False`, walls are stored but never consulted. |
| `WALLS_SUPERUSER_BYPASSES_WALLS` | `False` | Exempt superusers from walls. |
| `WALLS_AUDIT_WALLS` | `True` | Record wall changes. |
| `WALLS_AUDIT_GRANTS` | `False` | Record grants and revocations. |
| `WALLS_AUTO_PREFETCH` | `False` | Load a user's grants for a whole model on first check and keep them on the user object. |
| `ANONYMOUS_USER_NAME` | `"AnonymousUser"` | Username of the row that stands in for anonymous visitors. `None` disables it. |
| `WALLS_ANONYMOUS_USER_CACHE_TTL` | `0` | Seconds to cache that row. `-1` caches without expiry. |
| `WALLS_GET_INIT_ANONYMOUS_USER` | `"walls.management.get_init_anonymous_user"` | Function that builds the anonymous user. |
| `WALLS_GET_CONTENT_TYPE` | `"walls.ctypes.get_default_content_type"` | Function that maps an object to its content type. |
| `WALLS_USER_OBJ_PERMS_MODEL` / `WALLS_GROUP_OBJ_PERMS_MODEL` | Walls' generic models | Replace the generic permission models. |
| `WALLS_MONKEY_PATCH_USER` / `WALLS_MONKEY_PATCH_GROUP` | `True` | Add `add_obj_perm`, `del_obj_perm` (and `get_anonymous`) to the user and group models. |
| `WALLS_RENDER_403`, `WALLS_TEMPLATE_403`, `WALLS_RAISE_403` and the `404` equivalents | guardian's defaults | How the view helpers answer a denial. |

## Differences from django-guardian

Behaviour is the same unless listed here. That sentence is tested: the
[parity suite](#verified-against-django-guardian) runs both libraries side by
side and fails on any disagreement that is not on this list.

By design:

- **Fewer queries.** Tests that assert an exact query count around grants or
  checks may need a lower number. A check without an object, for one, never
  looks the anonymous user up.
- **Auto-prefetch is per model.** Guardian loads a user's grants on every model
  at once; Walls loads the model being checked. A grant made on another model
  after the first check is therefore seen by the same user instance. The store
  lives in `user._walls_perms_cache`; drop it with
  `walls.utils.evict_obj_perms_cache`.
- **Admin templates** live under `admin/walls/model/`. Grappelli-specific
  templates are not shipped.
- **Indexes.** The generic tables carry `(user, content_type, object_pk)` and
  `(content_type, object_pk)` indexes plus the unique constraint. Guardian's
  additional four-column index is covered by that constraint and is left out.
- **`GUARDIAN_LEGACY_GLOBAL_PERMS_GROUP_UNION`** and
  **`GUARDIAN_LEGACY_INACTIVE_USER_OBJECTS`** are not supported. They restore
  behaviour that guardian itself classes as insecure: counting a group's grant
  towards a permission it does not hold, and listing objects for inactive
  users.
- **Ethical walls are on by default.** With no walls in the way they change no
  result. Set `WALLS_ENFORCE_WALLS = False` to skip the check entirely.

Where django-guardian 3.5.4 is inconsistent with itself or fails, Walls does
the consistent thing instead of copying it:

- **Bulk grants check that the permission belongs to the model**
  (`ValidationError`), as single grants do in both libraries. Guardian's bulk
  calls store a `Permission` of another model as it is.
- **A grant of another model's permission never counts.** Walls cannot store
  one, but a database that came from guardian may hold some. Guardian ignores
  them in `has_perm` and `get_objects_for_user` and honours them in a
  prefetched checker and under `AUTO_PREFETCH`.
- **Unsaved objects are rejected by every call** with `ObjectNotPersisted`.
  Guardian's bulk calls raise `IntegrityError` or `ValueError`, or store
  nothing, depending on the path.
- **add_obj_perm / del_obj_perm use the model's direct table.** Guardian's
  always write to the generic table, where a model with direct tables never
  looks.
- **A stored key counts only if it is the object's key as written**,
  `str(obj.pk)`, which is what `has_perm` goes by in both libraries. Guardian's
  list functions convert keys on some code paths, so a row keyed `"01"` (or a
  UUID in upper case, on PostgreSQL) can list an object that `has_perm`
  denies. The API never writes such keys; imported data can contain them.
- **UUID-keyed models work in the generic tables on PostgreSQL.** Guardian's
  `get_objects_for_user` casts every key it visits to `uuid` and can fail with
  `DataError` once the same user also holds a grant on a model with integer or
  text keys.
- **Orphan cleanup survives keys it cannot parse.** A key that is not valid
  for its model (left behind by a change of key type, say) is an orphan and is
  removed. Guardian's `clean_orphan_obj_perms` raises and stops; on SQLite it
  also does for an integer the column cannot hold.
- **A grant on a deleted object is stored under any content-type function.**
  With a custom `GUARDIAN_GET_CONTENT_TYPE`, guardian raises `AttributeError`
  for it; with the default function both libraries store the (orphan) grant.
- **A manager passed as klass always comes back as a queryset.** For a
  superuser guardian returns the manager itself, which cannot be iterated.
- **A codename is listed once.** Guardian's `get_group_perms` repeats a
  codename for every group that holds it.
- **prefetch_perms replaces what a checker knew** about the objects. Guardian
  appends, so a permission revoked in between stays.

Guardian's own test-suite was run against Walls during development: 482 of its
505 tests pass unchanged. The other 23 assert the items above, or reach into
guardian's private helpers.

## Verified against django-guardian

[`parity/`](https://github.com/Open-Source-Legal/Django-Walls/tree/main/parity)
is a second test-suite. It installs django-guardian and Walls in one project,
gives both the same models, users, groups and permissions (each library keeps
its grants in its own tables), puts every operation through both and requires
the same answer to every question:

- **Seeded random sequences** of grants, revocations, bulk calls, membership
  and flag changes, deleted and re-created rows and plausible misuse, with the
  stored grants compared after every step.
- **Property-based search** with [Hypothesis](https://hypothesis.works), which
  shrinks a failing sequence to a few operations.
- **Every combination** of the ways a permission can be held (direct, through
  a group, model-level for the user or the group, superuser, inactive), each
  asked under all sixteen combinations of the `get_objects_for_user` switches.
- **Every storage variant**: direct and generic tables and a mix of the two;
  integer, 64-bit, UUID and text keys; multi-table inheritance and proxies;
  one key under two content types.
- Decorators, view mixins, the template tag, forms, orphan cleanup, and walls
  that are present but in nobody's way.

```bash
pip install -e ".[parity]"
python -m pytest parity -n auto --dist worksteal            # about ten minutes
PARITY_SCALE=10 PARITY_SEED=$RANDOM python -m pytest parity -n auto   # a soak
```

See [`parity/README.md`](https://github.com/Open-Source-Legal/Django-Walls/blob/main/parity/README.md).

## Running the tests

```bash
python -m pytest walls/tests --ds=walls.tests.settings
```

SQLite in memory by default. To run against PostgreSQL:

```bash
WALLS_TEST_DATABASE_URL=postgres://user:password@localhost:5432/walls \
    python -m pytest walls/tests --ds=walls.tests.settings
```

The suite also runs inside a host project that installs `walls` and
`walls.testapp`.

## License

MIT.
