"""Compare django-guardian and Django Walls on the same PostgreSQL database.

    pip install django django-guardian psycopg2-binary
    BENCH_DATABASE_URL=postgres://user:pw@localhost:5432/bench python benchmarks/compare.py

Run from the repository root. For every operation the script prints the
number of queries and the median wall time of several runs.

* Writes run inside a transaction that is rolled back, so both libraries
  always start from identical data.
* Reads run against committed grants, after ``ANALYZE``, so the planner
  works from real statistics as it would in production.
"""

import os
import statistics
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(HERE), str(HERE.parent)]
os.environ.setdefault("DJANGO_SETTINGS_MODULE", "settings")

import django  # noqa: E402

django.setup()

from django.contrib.auth.models import Group, User  # noqa: E402
from django.core.management import call_command  # noqa: E402
from django.db import connection, reset_queries, transaction  # noqa: E402
from django.test.utils import CaptureQueriesContext  # noqa: E402

import guardian.core  # noqa: E402
import guardian.shortcuts as g  # noqa: E402
from benchapp.models import Folder, GuardianCase, WallsCase  # noqa: E402

import walls.core  # noqa: E402
import walls.shortcuts as w  # noqa: E402

RUNS = 9
OBJECTS = 200_000
PERMS = ["view", "change", "delete", "add", "review", "sign", "file"]


def timed(fn):
    """(queries, milliseconds) for one call of fn()."""
    reset_queries()
    with CaptureQueriesContext(connection) as captured:
        start = time.perf_counter()
        fn()
        elapsed = (time.perf_counter() - start) * 1000
    return len(captured), elapsed


def rolled_back(fn):
    """Measure a write: run it in a transaction and undo it."""

    def run():
        with transaction.atomic():
            result = timed(fn)
            transaction.set_rollback(True)
        return result

    return run


def report(title, guardian_fn, walls_fn):
    results = {"g": [], "w": []}
    for _ in range(RUNS):  # interleaved, so drift affects both equally
        results["g"].append(guardian_fn())
        results["w"].append(walls_fn())
    gq, wq = results["g"][0][0], results["w"][0][0]
    gt = statistics.median(ms for _, ms in results["g"])
    wt = statistics.median(ms for _, ms in results["w"])
    print(f"{title:<56} {gq:>6} {gt:>9.2f}   {wq:>6} {wt:>9.2f}   {gt / wt:>5.1f}x")


def main():
    # benchapp has no migrations and points at auth tables, so those first.
    for app in ("contenttypes", "auth", "guardian", "walls"):
        call_command("migrate", app, verbosity=0)
    call_command("migrate", run_syncdb=True, verbosity=0)
    for model in (GuardianCase, WallsCase, Folder):
        missing = OBJECTS - model.objects.count()
        if missing > 0:
            model.objects.bulk_create(
                [model(name=f"{i}") for i in range(missing)], batch_size=10_000
            )

    User.objects.filter(username__startswith="bench").delete()
    Group.objects.filter(name__startswith="bench").delete()
    user = User.objects.create(username="bench")
    group = Group.objects.create(name="bench")
    user.groups.add(group)
    others = User.objects.bulk_create([User(username=f"bench{i}") for i in range(50)])
    gcases = list(GuardianCase.objects.order_by("pk")[:400])
    wcases = list(WallsCase.objects.order_by("pk")[:400])
    folders = list(Folder.objects.order_by("pk")[:400])

    # Warm every process-level cache in both libraries.
    with transaction.atomic():
        for lib, case in ((g, gcases[0]), (w, wcases[0])):
            lib.assign_perm(f"view_{case._meta.model_name}", user, case)
            lib.assign_perm("view_folder", user, folders[0])
            lib.get_perms(user, case)
        transaction.set_rollback(True)

    print(f"{OBJECTS:,} rows per model, PostgreSQL {connection.pg_version}")
    print(f"{'':<56} {'guardian':>16}   {'walls':>16}")
    print(
        f"{'operation':<56} {'queries':>6} {'ms':>9}   {'queries':>6} {'ms':>9}   speedup"
    )

    # ----------------------------------------------------------------- writes
    report(
        "assign_perm x200, direct tables",
        rolled_back(
            lambda: [g.assign_perm("view_guardiancase", user, c) for c in gcases[:200]]
        ),
        rolled_back(
            lambda: [w.assign_perm("view_wallscase", user, c) for c in wcases[:200]]
        ),
    )
    report(
        "assign_perm x200, generic tables",
        rolled_back(
            lambda: [g.assign_perm("view_folder", user, f) for f in folders[:200]]
        ),
        rolled_back(
            lambda: [w.assign_perm("view_folder", user, f) for f in folders[:200]]
        ),
    )
    report(
        "7 permissions on each of 100 objects",
        rolled_back(
            lambda: [
                g.assign_perm(f"{p}_guardiancase", user, c)
                for c in gcases[:100]
                for p in PERMS
            ]
        ),
        rolled_back(
            lambda: [
                w.assign_perms([f"{p}_wallscase" for p in PERMS], user, c)
                for c in wcases[:100]
            ]
        ),
    )

    # ------------------------------------------------------------------ reads
    # 400 objects carry "view" for the user; 200 of them "change" for the group.
    for lib, cases, name in ((g, gcases, "guardiancase"), (w, wcases, "wallscase")):
        lib.assign_perm(f"view_{name}", user, cases)
        lib.assign_perm(f"change_{name}", group, cases[:200])
        lib.assign_perm("view_folder", user, folders[:10])
        for other in others:
            lib.assign_perm(f"view_{name}", other, cases[0])
    with connection.cursor() as cursor:
        cursor.execute("ANALYZE")

    report(
        "get_perms, first check of 200 objects",
        lambda: timed(
            lambda: [
                guardian.core.ObjectPermissionChecker(user).get_perms(c)
                for c in gcases[:200]
            ]
        ),
        lambda: timed(
            lambda: [
                walls.core.ObjectPermissionChecker(user).get_perms(c)
                for c in wcases[:200]
            ]
        ),
    )

    def objects_for_user(lib, model, perms):
        def run():
            found = list(
                lib.get_objects_for_user(user, perms, model, accept_global_perms=False)
            )
            assert found, "the benchmark fixture should always match rows"

        return lambda: timed(run)

    report(
        "get_objects_for_user, 1 perm, user + groups",
        objects_for_user(g, GuardianCase, "view_guardiancase"),
        objects_for_user(w, WallsCase, "view_wallscase"),
    )
    report(
        "get_objects_for_user, 2 perms required",
        objects_for_user(g, GuardianCase, ["view_guardiancase", "change_guardiancase"]),
        objects_for_user(w, WallsCase, ["view_wallscase", "change_wallscase"]),
    )
    report(
        "get_objects_for_user, generic tables",
        objects_for_user(g, Folder, "view_folder"),
        objects_for_user(w, Folder, "view_folder"),
    )

    def holders(lib, case):
        def run():
            users = lib.get_users_with_perms(case, attach_perms=True)
            groups = lib.get_groups_with_perms(case, attach_perms=True)
            assert len(users) >= 51 and len(groups) == 1

        return lambda: timed(run)

    report(
        "users + groups with perms on an object, attached",
        holders(g, gcases[0]),
        holders(w, wcases[0]),
    )

    User.objects.filter(username__startswith="bench").delete()
    Group.objects.filter(name__startswith="bench").delete()


if __name__ == "__main__":
    main()
