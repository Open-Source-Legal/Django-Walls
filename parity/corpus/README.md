# Corpus

Sequences that once made django-guardian and Walls disagree, kept so they
never do again. `parity/tests/test_corpus.py` replays every file here.

When a fuzzer reports a disagreement it prints the shrunk sequence as one
line of JSON. Save it in this directory as `<what-it-shows>.json` and add a
`"note"` saying what went wrong.

```json
{
 "note": "what the two libraries disagreed about",
 "spec": {"models": ["folder"], "users": 1, "groups": 1, "objects": 2},
 "ops": [["assign", ["s", "view_folder"], ["u", 1], ["o", "folder", 0]]],
 "probes": [["perms", ["u", 1], ["o", "folder", 0]]]
}
```

`ops` and `probes` use the notation documented at the top of
`parity/harness/ops.py` and `parity/harness/probes.py`. After the operations,
the listed probes and a general battery of questions are asked of both
libraries; every answer must match.
