"""A custom user model, for ``parity.settings_members``.

Most projects have one. This one differs from ``auth.User`` in the two ways
that reach into a permissions library: the primary key is a UUID (so every
``user_id`` column and every subquery over users changes type), and people
are identified by e-mail address (``USERNAME_FIELD``), which is how the
anonymous user row is found and how the admin looks somebody up.
"""

import uuid

from django.contrib.auth.models import (
    AbstractBaseUser,
    BaseUserManager,
    PermissionsMixin,
)
from django.db import models


class MemberManager(BaseUserManager):
    def create_user(self, email, password=None, **fields):
        member = self.model(email=email, **fields)
        member.set_password(password)
        member.save(using=self._db)
        return member

    def create_superuser(self, email, password=None, **fields):
        return self.create_user(
            email, password, is_staff=True, is_superuser=True, **fields
        )


class Member(AbstractBaseUser, PermissionsMixin):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    email = models.CharField(max_length=254, unique=True)
    is_active = models.BooleanField(default=True)
    is_staff = models.BooleanField(default=False)

    objects = MemberManager()

    USERNAME_FIELD = "email"

    def __str__(self):
        return self.email
