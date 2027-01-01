"""The generic tables a project keeps after it has left django-guardian.

``guardian_userobjectpermission`` and ``guardian_groupobjectpermission`` stay
in the database so that the switch to Walls can be undone. No installed model
describes them any more, and Django cascades a delete in Python, through
installed models only. Their foreign keys therefore have to do it themselves:
without ``ON DELETE CASCADE`` the database refuses to delete a user, group,
permission or content type that one of their rows still refers to.

Used by the ``walls.0003`` migration, the ``walls.W003`` system check and
``manage.py walls_drop_guardian_tables``.
"""

from __future__ import annotations

import logging
import re
from typing import Any

from django.apps import apps

TABLES = ("guardian_userobjectpermission", "guardian_groupobjectpermission")

#: Databases whose foreign keys :func:`set_cascade` knows how to change.
SUPPORTED_VENDORS = ("postgresql", "sqlite")

# One name, in any of the ways SQLite lets it be quoted.
_NAME = r"""(?:"(?:[^"]|"")+"|`(?:[^`]|``)+`|'(?:[^']|'')+'|\[[^\]]+\]|\w+\b)"""
_ON_DELETE = (
    r"\s*\bON\s+DELETE\s+(?:CASCADE|RESTRICT|NO\s+ACTION|SET\s+(?:NULL|DEFAULT))"
)
_SQLITE_REFERENCE = re.compile(
    rf"(\bREFERENCES(?:\s+|(?=[\"'`\[])){_NAME}(?:\s*\(\s*{_NAME}\s*\))?)"
    r"(?!\s*(?:\(|/\*|--))"  # something in between that is not understood here
    rf"((?:{_ON_DELETE}|\s+ON\s+UPDATE\s+\w+(?:\s+(?:NULL|DEFAULT|ACTION))?"
    r"|\s+MATCH\s+\w+)*)",
    re.IGNORECASE,
)

logger = logging.getLogger(__name__)


def present(connection: Any) -> list[str]:
    """Which of guardian's tables exist in this database."""
    with connection.cursor() as cursor:
        existing = set(connection.introspection.table_names(cursor))
    return [table for table in TABLES if table in existing]


def blocking_deletes(connection: Any) -> list[str]:
    """Tables whose rows can make the database refuse a delete.

    On a database this module does not know, that is every table there is:
    its foreign keys are as guardian's migrations made them.
    """
    tables = present(connection)
    if connection.vendor not in SUPPORTED_VENDORS:
        return tables
    return [table for table in tables if _keys_to_change(connection, table, True)]


def set_cascade(schema_editor: Any, cascade: bool) -> None:
    """Give the foreign keys of guardian's tables ``ON DELETE CASCADE``, or
    make them what guardian's own migrations make them.

    Names, indexes and rows stay as they are. Does nothing where the tables do
    not exist. Logs a warning about tables it has to leave as they are, which
    includes all of them on databases other than PostgreSQL and SQLite.
    """
    connection = schema_editor.connection
    tables = present(connection)
    if connection.vendor in SUPPORTED_VENDORS:
        _change_keys(schema_editor, tables, cascade)
    if not cascade or apps.is_installed("guardian"):
        return
    if left := blocking_deletes(connection):
        logger.warning(
            "The foreign keys of %s were not changed. Deleting a user, group, "
            "permission or content type that a row there refers to fails until "
            "you run 'manage.py walls_drop_guardian_tables --database %s --yes'.",
            " and ".join(left),
            connection.alias,
        )


def _change_keys(schema_editor: Any, tables: list[str], cascade: bool) -> None:
    connection = schema_editor.connection
    for table in tables:
        keys = _keys_to_change(connection, table, cascade)
        if not keys:
            continue
        if connection.vendor == "postgresql":
            _alter_postgresql(schema_editor, table, keys, cascade)
        else:
            _rebuild_sqlite(schema_editor, table, cascade)


def _keys_to_change(connection: Any, table: str, cascade: bool) -> list[tuple]:
    """Foreign keys of ``table`` that do not do what ``cascade`` asks for."""
    quoted = connection.ops.quote_name(table)
    with connection.cursor() as cursor:
        if connection.vendor == "sqlite":
            cursor.execute(f"PRAGMA foreign_key_list({quoted})")
            # id, seq, table, from, to, on_update, on_delete, match
            return [
                row for row in cursor.fetchall() if (row[6] == "CASCADE") != cascade
            ]
        cursor.execute(
            """
            SELECT key.conname, own.attname, key.confrelid::regclass::text, target.attname
            FROM pg_constraint key
            JOIN pg_attribute own
              ON own.attrelid = key.conrelid AND own.attnum = key.conkey[1]
            JOIN pg_attribute target
              ON target.attrelid = key.confrelid AND target.attnum = key.confkey[1]
            WHERE key.contype = 'f'
              AND key.conrelid = to_regclass(%s)
              AND (key.confdeltype = 'c') <> %s
            ORDER BY key.conname
            """,
            [quoted, cascade],
        )
        return cursor.fetchall()


def _alter_postgresql(
    schema_editor: Any, table: str, keys: list[tuple], cascade: bool
) -> None:
    quote = schema_editor.connection.ops.quote_name
    on_delete = " ON DELETE CASCADE" if cascade else ""
    changes = []
    for name, column, target, target_column in keys:
        changes.append(f"DROP CONSTRAINT {quote(name)}")
        # ``target`` comes out of a regclass cast: quoted, and qualified with
        # its schema, wherever that is needed.
        changes.append(
            f"ADD CONSTRAINT {quote(name)} FOREIGN KEY ({quote(column)}) "
            f"REFERENCES {target} ({quote(target_column)})"
            f"{on_delete} DEFERRABLE INITIALLY DEFERRED"
        )
    schema_editor.execute(f"ALTER TABLE {quote(table)} {', '.join(changes)}", None)


def _rebuild_sqlite(schema_editor: Any, table: str, cascade: bool) -> None:
    """SQLite cannot alter a foreign key, so the table is made anew from its
    own definition. Nothing refers to it, and the schema editor has switched
    foreign keys off while it works."""
    connection = schema_editor.connection
    quote = connection.ops.quote_name
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT type, sql FROM sqlite_master "
            "WHERE tbl_name = %s AND sql IS NOT NULL",
            [table],
        )
        definitions = cursor.fetchall()

    def rewrite(reference: re.Match) -> str:
        others = re.sub(_ON_DELETE, "", reference[2], flags=re.IGNORECASE)
        return reference[1] + others + (" ON DELETE CASCADE" if cascade else "")

    create_table = next(
        _SQLITE_REFERENCE.sub(rewrite, sql)
        for kind, sql in definitions
        if kind == "table"
    )
    rows = quote("walls_guardian_rows")
    for statement in (
        f"CREATE TEMPORARY TABLE {rows} AS SELECT * FROM {quote(table)}",
        f"DROP TABLE {quote(table)}",
        create_table,
        f"INSERT INTO {quote(table)} SELECT * FROM temp.{rows}",
        f"DROP TABLE temp.{rows}",
        *(sql for kind, sql in definitions if kind != "table"),
    ):
        schema_editor.execute(statement, None)
