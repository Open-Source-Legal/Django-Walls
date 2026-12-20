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
