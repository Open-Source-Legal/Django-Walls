"""Target models for the guardian-parity suite.

Every model is a target for *both* libraries at once. Where a model has
direct permission tables it has two sets - one built on django-guardian's
abstract bases, one on Walls' - so each library finds its own and stores the
grants for the very same rows, users, groups and ``Permission`` objects.

=============  ==========================  ==================================
Model          Primary key                 Storage (identical in both)
=============  ==========================  ==================================
``Case``       auto integer                direct user + direct group tables
``Evidence``   UUID                        direct user + direct group tables
``Brief``      text                        direct user + direct group tables
``Hybrid``     auto integer                direct user table, generic groups
``Folder``     auto integer                generic tables
``Doc``        UUID                        generic tables
``Label``      text                        generic tables
``Ledger``     explicit 64-bit integer     generic tables
``Filing``     ``Case`` (multi-table       generic tables
               inheritance child)
``ClosedCase`` proxy of ``Case``           whatever ``Case`` uses
=============  ==========================  ==================================

``Case`` and ``Folder`` share the custom codename ``share`` on purpose: a
codename is only unique within one content type.
"""

import uuid

from django.conf import settings
from django.db import models
from guardian.models import GroupObjectPermissionAbstract as GuardianGenericGroupBase
from guardian.models import GroupObjectPermissionBase as GuardianGroupBase
from guardian.models import UserObjectPermissionAbstract as GuardianGenericUserBase
from guardian.models import UserObjectPermissionBase as GuardianUserBase

from walls.models import GroupObjectPermissionBase as WallsGroupBase
from walls.models import UserObjectPermissionBase as WallsUserBase


# --------------------------------------------- guardian's generic storage
class GuardianGenericUser(GuardianGenericUserBase):
    """django-guardian's generic user table, under a name of its own.

    Same fields, manager and constraints as ``guardian.UserObjectPermission``
    (it extends the same abstract model). Only the class name differs, so its
    reverse names cannot collide with ``walls.UserObjectPermission``.
    """

    class Meta(GuardianGenericUserBase.Meta):
        abstract = False


class GuardianGenericGroup(GuardianGenericGroupBase):
    """django-guardian's generic group table, under a name of its own."""

    class Meta(GuardianGenericGroupBase.Meta):
        abstract = False


# ------------------------------------------------------------- direct tables
class Case(models.Model):
    name = models.CharField(max_length=100, default="")

    class Meta:
        permissions = [("review_case", "Can review case"), ("share", "Can share case")]


class GuardianCaseUser(GuardianUserBase):
    content_object = models.ForeignKey(Case, on_delete=models.CASCADE)


class GuardianCaseGroup(GuardianGroupBase):
    content_object = models.ForeignKey(Case, on_delete=models.CASCADE)


class WallsCaseUser(WallsUserBase):
    content_object = models.ForeignKey(Case, on_delete=models.CASCADE)


class WallsCaseGroup(WallsGroupBase):
    content_object = models.ForeignKey(Case, on_delete=models.CASCADE)


class ClosedCase(Case):
    """A proxy: same rows and content type as ``Case``, own permissions."""

    class Meta:
        proxy = True


class Evidence(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    name = models.CharField(max_length=100, default="")

    class Meta:
        permissions = [("seal_evidence", "Can seal evidence")]


class GuardianEvidenceUser(GuardianUserBase):
    content_object = models.ForeignKey(Evidence, on_delete=models.CASCADE)


class GuardianEvidenceGroup(GuardianGroupBase):
    content_object = models.ForeignKey(Evidence, on_delete=models.CASCADE)


class WallsEvidenceUser(WallsUserBase):
    content_object = models.ForeignKey(Evidence, on_delete=models.CASCADE)


class WallsEvidenceGroup(WallsGroupBase):
    content_object = models.ForeignKey(Evidence, on_delete=models.CASCADE)


class Brief(models.Model):
    slug = models.CharField(max_length=80, primary_key=True)

    class Meta:
        permissions = [("file_brief", "Can file brief")]


class GuardianBriefUser(GuardianUserBase):
    content_object = models.ForeignKey(Brief, on_delete=models.CASCADE)


class GuardianBriefGroup(GuardianGroupBase):
    content_object = models.ForeignKey(Brief, on_delete=models.CASCADE)


class WallsBriefUser(WallsUserBase):
    content_object = models.ForeignKey(Brief, on_delete=models.CASCADE)


class WallsBriefGroup(WallsGroupBase):
    content_object = models.ForeignKey(Brief, on_delete=models.CASCADE)


class Hybrid(models.Model):
    """Direct user table, generic group table."""

    name = models.CharField(max_length=100, default="")

    class Meta:
        permissions = [("merge_hybrid", "Can merge hybrid")]


class GuardianHybridUser(GuardianUserBase):
    content_object = models.ForeignKey(Hybrid, on_delete=models.CASCADE)


class WallsHybridUser(WallsUserBase):
    content_object = models.ForeignKey(Hybrid, on_delete=models.CASCADE)


# ------------------------------------------------------------ generic tables
class Folder(models.Model):
    name = models.CharField(max_length=100, default="")

    class Meta:
        permissions = [("share", "Can share folder")]


class Doc(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    name = models.CharField(max_length=100, default="")

    class Meta:
        permissions = [("sign_doc", "Can sign doc")]


class Label(models.Model):
    slug = models.CharField(max_length=80, primary_key=True)

    class Meta:
        permissions = [("pin_label", "Can pin label")]


class Ledger(models.Model):
    """Keys are chosen by the caller: negative, zero and near the 64-bit limits."""

    number = models.BigIntegerField(primary_key=True)

    class Meta:
        permissions = [("audit_ledger", "Can audit ledger")]


class Filing(Case):
    """Multi-table inheritance: the primary key is a foreign key to ``Case``."""

    court = models.CharField(max_length=100, default="")

    class Meta:
        permissions = [("serve_filing", "Can serve filing")]


# -------------------------------------------------------------- admin only
class Memo(models.Model):
    """Has an owner and a team, for the admin's "owned objects only" options.
    Not a target of the fuzzers."""

    name = models.CharField(max_length=100, default="")
    owner = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.CASCADE,
        related_name="+",
    )
    team = models.ForeignKey(
        "auth.Group", null=True, blank=True, on_delete=models.CASCADE, related_name="+"
    )
