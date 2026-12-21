# Changelog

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
