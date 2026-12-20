"""Twin models: one set stores grants with django-guardian, one with Walls."""

from django.db import models
from guardian.models import GroupObjectPermissionBase as GGroupBase
from guardian.models import UserObjectPermissionBase as GUserBase

from walls.models import GroupObjectPermissionBase as WGroupBase
from walls.models import UserObjectPermissionBase as WUserBase


class GuardianCase(models.Model):
    """Direct permission tables, managed by django-guardian."""

    name = models.CharField(max_length=50)

    class Meta:
        permissions = [("review_guardiancase", "review"), ("sign_guardiancase", "sign"), ("file_guardiancase", "file")]


class GuardianCaseUser(GUserBase):
    content_object = models.ForeignKey(GuardianCase, on_delete=models.CASCADE)


class GuardianCaseGroup(GGroupBase):
    content_object = models.ForeignKey(GuardianCase, on_delete=models.CASCADE)


class WallsCase(models.Model):
    """Direct permission tables, managed by Walls."""

    name = models.CharField(max_length=50)

    class Meta:
        permissions = [("review_wallscase", "review"), ("sign_wallscase", "sign"), ("file_wallscase", "file")]


class WallsCaseUser(WUserBase):
    content_object = models.ForeignKey(WallsCase, on_delete=models.CASCADE)


class WallsCaseGroup(WGroupBase):
    content_object = models.ForeignKey(WallsCase, on_delete=models.CASCADE)


class Folder(models.Model):
    """No direct tables: both libraries fall back to their generic tables."""

    name = models.CharField(max_length=50)
