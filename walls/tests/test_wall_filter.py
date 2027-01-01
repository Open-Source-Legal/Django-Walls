"""The wall filter of ``get_objects_for_user``, checked against the rule.

``get_objects_for_user`` takes walls off its result in SQL, with one filter
for the whole call however many permissions are asked about. That is the
fast way to say something simple, and these tests say the simple thing
instead: for every object and every permission on its own, is it granted,
and does ``barriers.blocked_q`` (one user, one permission) say a wall is in
the way? Random walls, grants and questions; both must agree every time.
"""

import random

from django.contrib.auth.models import Group, Permission
from django.contrib.contenttypes.models import ContentType
from django.test import override_settings

from walls import barriers
from walls.shortcuts import (
    assign_perm,
    get_group_perms,
    get_objects_for_user,
    get_user_perms,
)
from walls.testapp.models import Artifact, Matter, Memo, Note, Tag
from walls.tests.base import WallsTestCase, make_user, permission

APP = "walls_testapp"
MODELS = (Matter, Artifact, Note, Tag, Memo)


def codenames(model):
    meta = model._meta
    return [f"{action}_{meta.model_name}" for action in meta.default_permissions] + [
        code for code, _ in meta.permissions
    ]


class Scenario:
    """Random grants and walls over a handful of users and objects."""

    def __init__(self, case, seed, *, cascades):
        rng = self.rng = random.Random(seed)
        self.users = [case.associate, case.partner, case.outsider, case.admin]
        self.groups = [case.team, case.other_team]
        self.objects = {model: list(model.objects.all()) for model in MODELS}
        if cascades:
            barriers.register_cascade(Artifact, Matter, via="matter")
            barriers.register_cascade(Note, Artifact, via="artifact")
            case.addCleanup(barriers.unregister_cascade, Artifact)
            case.addCleanup(barriers.unregister_cascade, Note)

        for model, objects in self.objects.items():
            for obj in objects:
                for holder in rng.sample(
                    self.users[:3] + self.groups, rng.randint(0, 3)
                ):
                    for code in rng.sample(codenames(model), rng.randint(1, 3)):
                        assign_perm(code, holder, obj)
        # A model-level permission, for the paths that return everything.
        case.partner.user_permissions.add(permission("view_matter"))
        case.other_team.permissions.add(permission("change_note"))

        everything = [obj for objects in self.objects.values() for obj in objects]
        scopes = [f"{APP}.{code}" for model in MODELS for code in codenames(model)]
        for number in range(rng.randint(2, 6)):
            build = rng.choice([barriers.screen, barriers.screen, barriers.restrict])
            build(
                f"wall-{seed}-{number}",
                parties=rng.sample(self.users + self.groups, rng.randint(0, 3)),
                objects=rng.sample(everything, rng.randint(1, 5)),
                # Half the walls block everything; the others name
                # permissions, of the protected model or of another one.
                permissions=rng.sample(scopes, rng.choice([0, 0, 1, 2, 4])),
                is_active=rng.random() < 0.9,
            )
        # And one about a permission that is deleted afterwards: no obstacle.
        retired = Permission.objects.create(
            codename=f"walls-retired-{seed}",
            name="Retired",
            content_type=ContentType.objects.get_for_model(Matter),
        )
        barriers.hold(f"wall-{seed}-retired", everything, [retired])
        retired.delete()
        self._walled = {}

    def walled(self, user, obj, code):
        """Is ``user`` walled off from ``obj`` for this one permission?"""
        key = (user.pk, type(obj), code)
        if key not in self._walled:
            blocked = barriers.blocked_q(user, type(obj), code)
            self._walled[key] = set(
                type(obj).objects.filter(blocked).values_list("pk", flat=True)
            )
        return obj.pk in self._walled[key]

    def held(self, user, obj, use_groups):
        codes = set(get_user_perms(user, obj))
        if use_groups:
            codes |= set(get_group_perms(user, obj))
        return codes

    def expected(
        self,
        user,
        codes,
        model,
        *,
        use_groups,
        any_perm,
        with_superuser,
        accept_global_perms,
    ):
        """``get_objects_for_user``, one object and one permission at a time."""
        objects = self.objects[model]

        def open_to(names):
            names = names or [None]
            combine = any if any_perm else all
            return {
                o
                for o in objects
                if combine(not self.walled(user, o, n) for n in names)
            }

        if with_superuser and user.is_superuser:
            return open_to(codes)
        held_globally = set()
        if accept_global_perms and with_superuser:
            held_globally = {c for c in codes if user.has_perm(f"{APP}.{c}")}
            if held_globally and (any_perm or held_globally == set(codes)):
                return open_to(sorted(held_globally) if any_perm else codes)
        needed = [c for c in codes if c not in held_globally]
        result = set()
        for obj in objects:
            held = self.held(user, obj, use_groups)
            if not needed:  # perms=[]: any grant at all
                keep = bool(held) and not self.walled(user, obj, None)
            elif any_perm:
                keep = any(c in held and not self.walled(user, obj, c) for c in needed)
            else:
                keep = all(c in held for c in needed) and not any(
                    self.walled(user, obj, c) for c in codes
                )
            if keep:
                result.add(obj)
        return result


class WallFilterTests(WallsTestCase):
    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        cls.admin = make_user("admin", is_superuser=True)
        cls.other_team = Group.objects.create(name="walls-other-team")
        cls.outsider.groups.add(cls.other_team)
        cls.associate.groups.add(cls.team)
        for number in range(2):
            Matter.objects.create(name=f"Matter {number}")
            Memo.objects.create(title=f"Memo {number}")
            Tag.objects.create(slug=f"tag-{number}")
        for matter in Matter.objects.all()[:3]:
            Artifact.objects.create(matter=matter, title=f"Exhibit for {matter}")
        for artifact in Artifact.objects.all()[:3]:
            Note.objects.create(artifact=artifact, text=f"Note on {artifact}")

    def questions(self, rng, count):
        for _ in range(count):
            model = rng.choice(MODELS)
            # Mostly several permissions: that is where the filter is shared.
            codes = rng.sample(codenames(model), rng.choice([0, 1, 2, 2, 3, 3, 4]))
            yield model, codes, {
                "use_groups": rng.random() < 0.8,
                "any_perm": rng.random() < 0.5,
                "with_superuser": rng.random() < 0.8,
                "accept_global_perms": rng.random() < 0.5,
            }

    def check(self, seed, *, cascades, questions=20):
        scenario = Scenario(self, seed, cascades=cascades)
        asked = filtered = 0
        for model, codes, options in self.questions(scenario.rng, questions):
            for user in scenario.rng.sample(scenario.users, 2):
                found = set(get_objects_for_user(user, codes, model, **options))
                wanted = scenario.expected(user, codes, model, **options)
                self.assertEqual(
                    found,
                    wanted,
                    f"seed {seed}: {user} {codes} {model.__name__} {options}",
                )
                asked += 1
                with override_settings(WALLS_ENFORCE_WALLS=False):
                    unwalled = set(get_objects_for_user(user, codes, model, **options))
                self.assertLessEqual(found, unwalled, "a wall only ever takes away")
                filtered += found != unwalled
        return asked, filtered

    def test_random_walls_without_cascades(self):
        totals = [self.check(seed, cascades=False) for seed in range(5)]
        # The walls really were in the way of a good share of the answers.
        self.assertGreater(sum(f for _, f in totals), sum(a for a, _ in totals) // 10)

    def test_random_walls_with_cascades(self):
        totals = [self.check(seed, cascades=True) for seed in range(100, 103)]
        self.assertGreater(sum(f for _, f in totals), sum(a for a, _ in totals) // 10)

    def test_anonymous_visitors(self):
        from django.contrib.auth.models import AnonymousUser

        from walls.utils import get_anonymous_user

        scenario = Scenario(self, 7, cascades=False)
        row = get_anonymous_user()
        for obj in scenario.objects[Matter]:
            assign_perm("view_matter", row, obj)
            assign_perm("change_matter", row, obj)
        barriers.screen("Not for visitors", [row], scenario.objects[Matter][:2])
        barriers.screen(
            "Visitors do not edit",
            [row],
            scenario.objects[Matter][2:3],
            permissions=[f"{APP}.change_matter"],
        )
        codes = ["view_matter", "change_matter"]
        for any_perm in (False, True):
            options = {
                "use_groups": True,
                "any_perm": any_perm,
                "with_superuser": True,
                "accept_global_perms": False,
            }
            found = set(get_objects_for_user(AnonymousUser(), codes, Matter, **options))
            self.assertEqual(found, scenario.expected(row, codes, Matter, **options))
        self.assertNotIn(scenario.objects[Matter][0], found)
        self.assertIn(scenario.objects[Matter][2], found)  # may still view it


class OneFilterPerCallTests(WallsTestCase):
    """The cost of the wall filter does not grow with the permissions asked."""

    def wall_lookups(self, codes, model=Matter, **options):
        queryset = get_objects_for_user(self.associate, codes, model, **options)
        return str(queryset.query).count('FROM "walls_wall" ')

    def test_all_permissions_required(self):
        one = self.wall_lookups(["view_matter"])
        self.assertEqual(one, 1)
        for count in (2, 3, 5):
            self.assertEqual(self.wall_lookups(codenames(Matter)[:count]), one)
        self.assertEqual(self.wall_lookups(codenames(Note)[:4], Note), one)

    def test_any_permission_is_enough(self):
        two = self.wall_lookups(codenames(Matter)[:2], any_perm=True)
        for count in (3, 5):
            many = self.wall_lookups(codenames(Matter)[:count], any_perm=True)
            self.assertEqual(many, two)
        # One for the user's grants, one for the groups'.
        self.assertEqual(two, 2)
        without_groups = self.wall_lookups(
            codenames(Matter), any_perm=True, use_groups=False
        )
        self.assertEqual(without_groups, 1)
        self.assertEqual(self.wall_lookups(codenames(Tag), Tag, any_perm=True), 2)

    def test_superusers_and_model_level_holders(self):
        admin = make_user("admin", is_superuser=True)
        queryset = get_objects_for_user(admin, codenames(Matter), Matter)
        self.assertEqual(str(queryset.query).count('FROM "walls_wall" '), 1)

    def test_no_query_is_spent_on_building_the_filter(self):
        assign_perm("view_matter", self.associate, self.acme)
        get_objects_for_user(self.associate, ["view_matter"], Matter).count()  # warm
        with self.assertNumQueries(1):
            found = list(
                get_objects_for_user(
                    self.associate, codenames(Matter), Matter, any_perm=True
                )
            )
        self.assertEqual(found, [self.acme])

    @override_settings(WALLS_ENFORCE_WALLS=False)
    def test_no_wall_lookup_at_all_when_walls_are_off(self):
        self.assertEqual(self.wall_lookups(codenames(Matter)), 0)
        self.assertEqual(self.wall_lookups(codenames(Matter), any_perm=True), 0)
