# Benchmarks

`compare.py` runs the same operations through django-guardian and Django Walls
against one PostgreSQL database and prints, for each, the number of queries and
the median wall time.

```bash
pip install django django-guardian psycopg2-binary
BENCH_DATABASE_URL=postgres://user:password@localhost:5432/bench python benchmarks/compare.py
```

Method:

- Twin models (`benchapp/models.py`) give each library its own direct
  permission tables on otherwise identical data; `Folder` has none, so both
  fall back to their generic tables. Each model table holds 200,000 rows.
- Writes run inside a transaction that is rolled back, so both libraries start
  from the same state each time. Reads run against committed grants after
  `ANALYZE`, so the planner works from real statistics. Nine interleaved runs;
  the median is reported.
- Process-level caches are warmed first. Walls are switched off
  (`WALLS_ENFORCE_WALLS = False`) so that only like-for-like work is compared.

Query counts are exact and repeatable. Timings depend on the machine and on
the round-trip time to the database; on a networked database the difference
in round trips matters more than it does on localhost.

## The wall filter

`wall_filter.py` measures something else: what enforcing walls costs
`get_objects_for_user` when no wall is defined. The filter that takes walled
rows off a result finds nothing then, but it is still built and compiled, in
Python, on every call.

```bash
python benchmarks/wall_filter.py
```

It needs only Django (SQLite in memory, the package's test app) and prints
the median time to build, compile and run the query for one to four
permissions, with enforcement on and off. The filter is built once per call:
the "all of" rows should cost about the same whatever the number of
permissions, and the "any of" rows should level off at two lookups (the
user's grants and the groups').
