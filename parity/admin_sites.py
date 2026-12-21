"""The same models registered with each library's admin classes.

``/guardian/...`` is an ``AdminSite`` whose model admins extend
django-guardian's ``GuardedModelAdmin``; ``/walls/...`` is the same with
Walls'. ``parity/tests/test_admin.py`` sends both the same requests.
"""

from __future__ import annotations

import importlib
from typing import Any

from django.contrib.admin import AdminSite

from parity.parityapp import models as app


def build(library: str) -> AdminSite:
    lib: Any = importlib.import_module(f"{library}.admin")
    site = AdminSite(name=f"{library}_admin")

    class CaseAdmin(lib.GuardedModelAdmin):
        pass

    class FolderAdmin(lib.GuardedModelAdmin):
        pass

    class DocAdmin(lib.ReinforcedGuardedModelAdmin):
        pass

    class LabelAdmin(lib.GuardedModelAdmin):
        include_object_permissions_urls = False

    class MemoAdmin(lib.GuardedModelAdmin):
        user_can_access_owned_objects_only = True
        user_owned_objects_field = "owner"

    site.register(app.Case, CaseAdmin)
    site.register(app.Folder, FolderAdmin)
    site.register(app.Doc, DocAdmin)
    site.register(app.Label, LabelAdmin)
    site.register(app.Memo, MemoAdmin)
    return site


SITES = {library: build(library) for library in ("guardian", "walls")}
