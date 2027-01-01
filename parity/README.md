# Parity with django-guardian

Django Walls says it is a drop-in replacement for django-guardian. This
directory is where that claim is checked.

Both libraries are installed in one Django project. They are given the *same*
models, users, groups and `Permission` rows; each keeps its grants in its own
tables. Every operation is put through both, every question is put to both,
and the answers have to match. Where they are meant to differ, the difference
is named, documented and pinned by a test. Nothing else is excused.

```bash
pip install -e ".[parity]"
python -m pytest parity -n auto --dist worksteal
```

SQLite in memory by default. For PostgreSQL:

```bash
WALLS_TEST_DATABASE_URL=postgres://user:password@localhost:5432/walls \
    python -m pytest parity -n auto
```

Most projects have their own user model. The whole suite also runs with one
whose primary key is a UUID and whose `USERNAME_FIELD` is an e-mail address
(`members/models.py`):

```bash
python -m pytest parity -n auto --ds=parity.settings_members
```

## What runs

| Module | Technique | What it settles |
| --- | --- | --- |
| `test_fuzz_sequences` | Seeded random sequences, at volume | Long histories of grants, revocations, bulk calls, memberships, flags, deleted and re-created rows, misuse. Stored grants are compared after every operation, sampled questions after each one and at the end. |
| `test_hypothesis_sequences` | Property-based search | The same generators driven by Hypothesis, which looks for inputs it has not tried and shrinks a failure to a few operations. Also runs each storage variant on its own, and with `AUTO_PREFETCH`. |
| `test_exhaustive_lattice` | Exhaustive enumeration | One user, one group, one object, two permissions: all combinations of direct grant, group grant, membership, model-level permission, superuser and inactive, walked in Gray-code order, each asked under all 16 combinations of the `get_objects_for_user` switches. |
| `test_views` | Grid sampling | `permission_required`, `PermissionRequiredMixin` (sync and async), `PermissionListMixin`, `LoginRequiredMixin`, `get_40x_or_None`: redirect, 403, 404, raise or let through. |
| `test_orphans` | Parameter grid over random worlds | `clean_orphan_obj_perms` and its management command remove the same rows however the run is batched, skipped and resumed. |
| `test_noncanonical_keys` | Table of hostile inputs | Keys the API never writes but a table can contain: `"01"`, `"+1"`, upper-case UUIDs, out-of-range integers. |
| `test_stray_rows` | Planted data | Grants of another model's permission, which guardian's bulk calls can store and a migrated database can contain, change no answer. |
| `test_admin` | Same requests to two admin sites | The object-permission screens: who gets in, where a submission leads, what it stores, what a narrowed change list shows. |
| `test_migration_import` | Fuzzed guardian histories | After `walls.0002` has copied guardian's tables, Walls answers as guardian does from the originals. |
| `test_switch` | A real switch, a process per step | A project with guardian alone, then Walls alone: what becomes of the tables whose models are gone. |
| `test_walls_inert` | Seeded random sequences | A database full of walls that are in nobody's way (inactive, expired, about other people) changes no answer. |
| `test_divergences` | One test per entry | Each documented difference, shown from both sides. |
| `test_corpus` | Replay | Every disagreement found so far, kept as a regression test. |
| `test_harness` | Mutation | The comparison is real: each library writes only its own tables, and a deliberately broken Walls is caught by the fuzzers. |

The target models (`parityapp/models.py`) cover every way grants are stored
and keyed: direct and generic tables and a mix of the two; auto, 64-bit, UUID
and text keys; a multi-table-inheritance child; a proxy; and one custom
codename shared by two models.

## How a disagreement is reported

```
django-guardian and Walls disagree.
seed: '0:1837'
world: WorldSpec(models=('ledger',), users=1, groups=0, objects=4, key_offset=5)
after 1 operation(s):
    0  ('assign', ('s', 'view_ledger'), ('u', 1), ('oall', 'ledger'))
1 probe(s) answered differently:
  probe    ('gofu', ('u', 1), ('one', 'view_ledger'), ('model', 'ledger'), (True, False, True, True), 'keys')
    guardian ('keys', ['-9223372036854775808', '1000000000000000000', ...])
    walls    ('keys', [])
to keep as a regression test, save under parity/corpus/:
{"spec": {...}, "ops": [...], "probes": [...]}
```

Operations and probes are plain tuples (the notation is at the top of
`harness/ops.py` and `harness/probes.py`), so a failure is a script: it is
shrunk automatically, and the last line can be saved in `corpus/` as it is.

To see everything a change broke instead of the first failure:

```bash
python -m parity.explore --episodes 500 --seed anything
```

## Volume

| Variable | Default | Meaning |
| --- | --- | --- |
| `PARITY_SCALE` | `1` | Multiplies the number of fuzz episodes and Hypothesis examples. Below `1` the exhaustive tests cover one model per storage variant; from `2` every model gets every test. CI runs `0.5` on each push and the nightly soak `5`. |
| `PARITY_SEED` | `0` | Base seed. The default is fixed so that CI is reproducible; any other value explores different sequences (and lets Hypothesis choose its own). |

At scale 1 the suite takes each library through about 1,200 separate
histories and 15,000 operations, and asks about 200,000 questions (a question
is one call such as `get_objects_for_user(...)`, or one checker asked about
every permission of a model). pytest prints the totals at the end of a run.
That is about ten minutes on four cores with SQLite and twice that with
PostgreSQL; `--dist worksteal` helps, because a few tests are much longer
than the rest. The scheduled soak
(`.github/workflows/parity-soak.yml`) runs at a higher scale with a new seed
every night.

## When the two are meant to differ

`harness/divergences.py` is the complete list, mirrored in the README under
"Differences from django-guardian". Each entry is handled in one of two ways
so that the fuzzers can keep going past it:

- **steered around** - the generators' call is not made (a `Permission` of
  another model in a bulk grant);
- **checked against the reference** - where django-guardian fails outright
  (`DataError` on PostgreSQL for UUID keys), Walls is compared with
  `harness/reference.py`: the rule written out a third
  time in plain Python over the stored grants. The reference has to agree
  with django-guardian every time guardian does answer, which is what
  entitles it to stand in when guardian does not.

A new divergence needs an entry there, a line in the README and a test in
`tests/test_divergences.py`; `test_the_catalogue_is_documented` keeps the
first two in step.

## A new django-guardian release

The `parity` extra pins the exact guardian release the suite documents,
because even a patch release changes answers. To move to a new one: change
the pin in `pyproject.toml`, run `python -m parity.explore` to see every kind
of disagreement at once, then for each either change Walls or add it to the
list. Entries guardian has fixed are retired the same way: 3.5.4 settled three
(bulk grants by stored rows, mixed-storage models, a missing anonymous user),
and `tests/test_divergences.py` now holds both libraries to one answer there.

## Why not twin models

Comparing `GuardianCase` with `WallsCase` would mean mapping one set of
objects and codenames onto another, and every mapping is a place for a
difference to hide. Here both libraries answer about the very same rows.
django-guardian's stock generic models share their class names with Walls',
so guardian is pointed (through its own `GUARDIAN_USER_OBJ_PERMS_MODEL`
setting) at subclasses of its abstract generic models under other names; see
`settings.py`. `tests/test_harness.py` checks that neither library can see
the other's grants.
