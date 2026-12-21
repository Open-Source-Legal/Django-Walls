"""The two libraries under comparison, behind one interface."""

from __future__ import annotations

import importlib
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from types import ModuleType
from typing import Any
from unittest import mock

from django.test import override_settings

MODEL_BACKEND = "django.contrib.auth.backends.ModelBackend"


@dataclass(frozen=True)
class Side:
    """One library: its modules, and how to make it the active backend."""

    name: str
    package: str

    def module(self, name: str) -> ModuleType:
        return importlib.import_module(f"{self.package}.{name}")

    # Modules with the same names and (where aligned) the same contents.
    @property
    def shortcuts(self) -> Any:
        return self.module("shortcuts")

    @property
    def core(self) -> Any:
        return self.module("core")

    @property
    def backends(self) -> Any:
        return self.module("backends")

    @property
    def utils(self) -> Any:
        return self.module("utils")

    @property
    def mixins(self) -> Any:
        return self.module("mixins")

    @property
    def decorators(self) -> Any:
        return self.module("decorators")

    @property
    def forms(self) -> Any:
        return self.module("forms")

    @property
    def exceptions(self) -> Any:
        return self.module("exceptions")

    @property
    def backend_path(self) -> str:
        return f"{self.package}.backends.ObjectPermissionBackend"

    @property
    def tag_library(self) -> str:
        """Name of this library's template tags in ``parity.settings``."""
        return f"parity_{self.name}"

    @property
    def user_mixin(self) -> Any:
        return self.mixins.GuardianUserMixin

    @property
    def group_mixin(self) -> Any:
        return self.mixins.GuardianGroupMixin

    # ------------------------------------------------------------- storage
    def perm_model(self, kind: str, target: Any) -> Any:
        """The model that stores ``kind`` ("user"/"group") grants on ``target``."""
        if kind == "user":
            return self.utils.get_user_obj_perms_model(target)
        return self.utils.get_group_obj_perms_model(target)

    # -------------------------------------------------------------- backend
    @contextmanager
    def installed(self) -> Iterator[None]:
        """Make this library the one ``user.has_perm(perm, obj)`` asks."""
        with override_settings(
            AUTHENTICATION_BACKENDS=[MODEL_BACKEND, self.backend_path]
        ):
            yield

    def __repr__(self) -> str:
        return self.name


GUARDIAN = Side("guardian", "guardian")
WALLS = Side("walls", "walls")
SIDES = (GUARDIAN, WALLS)


@contextmanager
def library_settings(**values: Any) -> Iterator[None]:
    """Set e.g. ``RAISE_403=True`` on both libraries.

    django-guardian reads its settings once, at import, into attributes of
    ``guardian.conf.settings``, so those are patched; Walls reads Django's
    settings on every access.
    """
    with ExitStack() as stack:
        for name, value in values.items():
            stack.enter_context(mock.patch(f"guardian.conf.settings.{name}", value))
            stack.enter_context(override_settings(**{f"WALLS_{name}": value}))
        yield


@contextmanager
def auto_prefetch(enabled: bool = True) -> Iterator[None]:
    """Switch ``AUTO_PREFETCH`` on both libraries.

    django-guardian reads its settings once, at import, so its module
    attribute is patched; Walls reads Django's settings on every access.
    """
    with (
        mock.patch("guardian.conf.settings.AUTO_PREFETCH", enabled),
        override_settings(WALLS_AUTO_PREFETCH=enabled),
    ):
        yield
