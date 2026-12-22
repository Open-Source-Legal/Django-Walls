"""What the wall filter costs ``get_objects_for_user`` when no wall is defined.

    python benchmarks/wall_filter.py

Walls are enforced by default, so every call carries the filter that takes
walled rows off the result. With no walls in the database the filter finds
nothing, but it still has to be built and compiled, in Python, on every
call. This script measures that: the median time to build, compile and run
the query for one to five permissions, with enforcement on and off.

It needs nothing but Django (SQLite in memory, the package's test app) and
measures CPU time in this process, so the database hardly matters.
"""

import os
import statistics
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
os.environ.setdefault("DJANGO_SETTINGS_MODULE", "walls.tests.settings")

import django  # noqa: E402

django.setup()

from django.contrib.auth.models import Group, User  # noqa: E402
from django.db import connection  # noqa: E402
from django.test import override_settings  # noqa: E402
from django.test.utils import setup_databases  # noqa: E402

from walls.shortcuts import assign_perm, get_objects_for_user  # noqa: E402
from walls.testapp.models import Matter, Note  # noqa: E402

RUNS = 120


def measure(call):
    """Median milliseconds to build, compile and execute ``call()``'s query."""
    call()
    build, compile_, execute = [], [], []
    for _ in range(RUNS):
        started = time.perf_counter()
        queryset = call()
        built = time.perf_counter()
        sql, params = queryset.query.sql_with_params()
        compiled = time.perf_counter()
        with connection.cursor() as cursor:
            cursor.execute(sql, params)
            cursor.fetchall()
        done = time.perf_counter()
        build.append(built - started)
        compile_.append(compiled - built)
        execute.append(done - compiled)
    return tuple(
        statistics.median(times) * 1000 for times in (build, compile_, execute)
    )


def main():
    setup_databases(verbosity=0, interactive=False)
    user = User.objects.create(username="reader")
    team = Group.objects.create(name="team")
    user.groups.add(team)
    cases = {
        "direct tables": (
            Matter,
            [Matter.objects.create(name=str(i)) for i in range(50)],
        ),
        "generic tables": (Note, [Note.objects.create(text=str(i)) for i in range(50)]),
    }
    for model, objects in cases.values():
        name = model._meta.model_name
        for obj in objects[:10]:
            assign_perm(f"view_{name}", user, obj)
        for obj in objects[10:20]:
            assign_perm(f"change_{name}", team, obj)

    columns = f"{'build':>7}{'compile':>9}{'run':>7}{'total':>8}"
    print(f"{'':46}{'walls enforced':>31}  {'not enforced':>31}")
    print(f"{'':46}{columns}  {columns}")
    for label, (model, _) in cases.items():
        name = model._meta.model_name
        codes = [f"{action}_{name}" for action in ("view", "change", "delete", "add")]
        for any_perm in (False, True):
            for count in (1, 2, 3, 4):
                perms = codes[:count]

                def call():
                    return get_objects_for_user(user, perms, model, any_perm=any_perm)

                enforced = measure(call)
                with override_settings(WALLS_ENFORCE_WALLS=False):
                    plain = measure(call)
                mode = "any of" if any_perm else "all of"
                row = f"{label}, {mode} {count} permission{'s' if count > 1 else ''}"
                cells = "  ".join(
                    f"{b:7.2f}{c:9.2f}{r:7.2f}{b + c + r:8.2f}"
                    for b, c, r in (enforced, plain)
                )
                print(f"{row:46}{cells}")


if __name__ == "__main__":
    main()
