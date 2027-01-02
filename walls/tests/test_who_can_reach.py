"""``get_users_with_perms`` names who can use a permission, not who was given it.

A wall limited to certain permissions takes those away and leaves the others, so
everybody has to be judged by each permission on its own.
"""

import itertools
import random

from django.contrib.contenttypes.models import ContentType
from django.db import connection
from django.test import override_settings
from django.test.utils import CaptureQueriesContext

from walls import barriers
from walls.shortcuts import assign_perm, get_perms, get_users_with_perms
from walls.testapp.models import Artifact, Matter, Note
from walls.tests.base import WallsTestCase, make_group, make_user

APP = "walls_testapp"
VIEW, CHANGE, DELETE = (f"{verb}_matter" for verb in ("view", "change", "delete"))


def listed(obj, *asked, **options):
    """Who is listed, in both forms: they have to agree."""
    options["only_with_perms_in"] = list(asked) or None
    found = list(get_users_with_perms(obj, **options))
    assert len(found) == len(set(found))
    attached = get_users_with_perms(obj, attach_perms=True, **options)
    assert set(found) == set(attached), (found, attached)
    return set(found)


class LimitedWallTests(WallsTestCase):
    """The associate holds grants directly, the partner through the team."""

    def setUp(self):
        super().setUp()
        for holder in (self.associate, self.team):
            for codename in (VIEW, CHANGE):
                assign_perm(codename, holder, self.acme)
        self.everybody = {self.associate, self.partner}

    def test_a_legal_hold(self):
        barriers.hold("Hold", [self.acme], [f"{APP}.{CHANGE}", f"{APP}.{DELETE}"])
        self.assertEqual(listed(self.acme, CHANGE), set())
        self.assertEqual(listed(self.acme, CHANGE, DELETE), set())
        self.assertEqual(listed(self.acme, VIEW), self.everybody)
        self.assertEqual(listed(self.acme, CHANGE, VIEW), self.everybody)
        self.assertEqual(listed(self.acme), self.everybody)
        self.assertEqual(listed(self.acme, CHANGE, respect_walls=False), self.everybody)

    def test_a_screen_for_one_person_or_a_group(self):
        for party, left in (
            (self.associate, self.partner),
            (self.team, self.associate),
        ):
            wall = barriers.screen("S", [party], [self.acme], [f"{APP}.{CHANGE}"])
            self.assertEqual(listed(self.acme, CHANGE), {left})
            self.assertEqual(listed(self.acme, VIEW), self.everybody)
            wall.delete()

    def test_a_restricted_wall(self):
        barriers.restrict("R", [self.team], [self.acme], [f"{APP}.{CHANGE}"])
        self.assertEqual(listed(self.acme, CHANGE), {self.partner})
        self.assertEqual(listed(self.acme), self.everybody)

    def test_the_grant_and_the_way_past_the_wall_must_be_for_one_permission(self):
        """Holds the blocked one; the open one was never granted."""
        assign_perm(CHANGE, self.outsider, self.acme)
        barriers.hold("Hold", [self.acme], [f"{APP}.{CHANGE}"])
        self.assertEqual(listed(self.acme, CHANGE, DELETE), set())
        self.assertEqual(listed(self.acme, VIEW, CHANGE), self.everybody)
        # Nothing is left of what they hold.
        self.assertEqual(listed(self.acme), self.everybody)

    def test_walls_that_overlap(self):
        barriers.screen("One", [self.associate], [self.acme], [f"{APP}.{CHANGE}"])
        barriers.screen("Two", [self.team], [self.acme], [f"{APP}.{CHANGE}"])
        barriers.screen("Three", [self.team], [self.acme], [f"{APP}.{VIEW}"])
        self.assertEqual(listed(self.acme, CHANGE), set())
        self.assertEqual(listed(self.acme, VIEW), {self.associate})
        self.assertEqual(listed(self.acme), {self.associate})
        barriers.screen("All", [self.associate], [self.acme])
        self.assertEqual(listed(self.acme), set())

    def test_superusers(self):
        boss = make_user("boss", is_superuser=True)
        barriers.hold("Hold", [self.acme], [f"{APP}.{CHANGE}"])
        self.assertEqual(listed(self.acme, CHANGE, with_superusers=True), set())
        everybody = {*self.everybody, boss}
        self.assertEqual(listed(self.acme, VIEW, with_superusers=True), everybody)
        self.assertEqual(listed(self.acme, with_superusers=True), everybody)
        with override_settings(WALLS_SUPERUSER_BYPASSES_WALLS=True):
            self.assertEqual(listed(self.acme, CHANGE, with_superusers=True), {boss})
        # Granted the blocked one, they still hold the others.
        assign_perm(CHANGE, boss, self.acme)
        self.assertEqual(listed(self.acme), everybody)
        self.assertEqual(listed(self.acme, CHANGE), set())
        self.assertEqual(listed(self.acme, with_group_users=False), {self.associate})

    def test_superusers_when_every_permission_is_blocked_by_name(self):
        boss = make_user("boss", is_superuser=True)
        ctype = ContentType.objects.get_for_model(Matter)
        barriers.hold("Hold", [self.acme], list(ctype.permission_set.all()))
        self.assertEqual(listed(self.acme, with_superusers=True), set())
        self.assertEqual(get_perms(boss, self.acme), [])

    def test_inactive_people_are_judged_by_their_grants(self):
        dormant = make_user("dormant", is_active=False)
        assign_perm(CHANGE, dormant, self.acme)
        self.assertIn(dormant, listed(self.acme))
        barriers.hold("Hold", [self.acme], [f"{APP}.{CHANGE}"])
        self.assertNotIn(dormant, listed(self.acme))
        assign_perm(VIEW, dormant, self.acme)
        self.assertIn(dormant, listed(self.acme))

    def test_a_wall_around_the_parent_and_generic_tables(self):
        barriers.register_cascade(Artifact, Matter, via="matter")
        barriers.register_cascade(Note, Artifact, via="artifact")
        self.addCleanup(barriers.unregister_cascade, Artifact)
        self.addCleanup(barriers.unregister_cascade, Note)
        for codename in ("view_note", "change_note"):
            assign_perm(codename, self.associate, self.acme_note)
        barriers.hold("Hold", [self.acme], [f"{APP}.change_note", f"{APP}.{VIEW}"])
        self.assertEqual(listed(self.acme_note, "change_note"), set())
        self.assertEqual(listed(self.acme_note, "view_note"), {self.associate})
        self.assertEqual(listed(self.acme_note), {self.associate})

    def test_permissions_that_do_not_exist(self):
        boss = make_user("boss", is_superuser=True)
        barriers.hold("Hold", [self.acme], [f"{APP}.{CHANGE}"])
        self.assertEqual(listed(self.acme, "sign_matter"), set())
        found = get_users_with_perms(self.acme, only_with_perms_in=[])
        self.assertEqual(set(found), set())
        # A superuser is asked for nothing, and is listed as without walls.
        self.assertEqual(listed(self.acme, "sign_matter", with_superusers=True), {boss})

    def test_a_name_that_matches_no_grant_lets_no_superuser_in(self):
        """With an app label, or misspelled next to a real one."""
        boss = make_user("boss", is_superuser=True)
        barriers.hold("Hold", [self.acme], [f"{APP}.{CHANGE}"])
        for options in ({"with_superusers": True}, {}):
            if not options:
                assign_perm(CHANGE, boss, self.acme)
            for asked in (
                [f"{APP}.{CHANGE}"],
                [CHANGE, "chnage_matter"],
                [CHANGE, f"{APP}.{CHANGE}"],
                [CHANGE, f"elsewhere.{VIEW}"],
            ):
                with self.subTest(asked=asked, **options):
                    self.assertNotIn(boss, listed(self.acme, *asked, **options))
        # What is open to them is still found.
        for asked in ([f"{APP}.{VIEW}"], [CHANGE, VIEW], [CHANGE, f"{APP}.{VIEW}"]):
            self.assertIn(boss, listed(self.acme, *asked, with_superusers=True))

    def test_asking_for_nothing_finds_superusers_unless_they_are_walled_off(self):
        boss = make_user("boss", is_superuser=True)
        nothing = {"only_with_perms_in": [], "with_superusers": True}
        barriers.hold("Hold", [self.acme], [f"{APP}.{CHANGE}"])
        self.assertIn(boss, get_users_with_perms(self.acme, **nothing))
        barriers.screen("All", [boss], [self.acme])
        self.assertNotIn(boss, get_users_with_perms(self.acme, **nothing))

    def test_people_on_a_wall_are_in_the_query_once(self):
        """SQLite limits the number of parameters, and a wall can be long."""
        crowd = [make_user() for _ in range(40)]
        barriers.restrict("Team", [*crowd, self.associate], [self.acme])

        def parameters():
            users = get_users_with_perms(self.acme, with_superusers=True)
            self.assertIn(self.associate, users)
            return len(users.query.sql_with_params()[1])

        before = parameters()
        for number, codename in enumerate((VIEW, CHANGE, DELETE)):
            barriers.screen(str(number), [crowd[0]], [self.acme], [f"{APP}.{codename}"])
        self.assertLess(parameters(), before + len(crowd))

    def test_permissions_may_come_from_a_generator(self):
        barriers.hold("Hold", [self.acme], [f"{APP}.{CHANGE}"])
        for codename, expected in ((VIEW, self.everybody), (CHANGE, set())):
            asked = (code for code in [codename])
            found = get_users_with_perms(self.acme, only_with_perms_in=asked)
            self.assertEqual(set(found), expected)

    def test_the_number_of_queries_does_not_depend_on_the_people(self):
        barriers.screen("One", [self.associate], [self.acme], [f"{APP}.{CHANGE}"])
        barriers.hold("Two", [self.acme], [f"{APP}.{DELETE}"])

        def queries():
            counts = []
            for attach, asked in itertools.product((False, True), (None, [CHANGE])):
                with CaptureQueriesContext(connection) as captured:
                    list(
                        get_users_with_perms(
                            self.acme, attach_perms=attach, only_with_perms_in=asked
                        )
                    )
                counts.append(len(captured))
            return counts

        queries()  # warms the lookups
        few = queries()
        for _ in range(5):
            assign_perm(CHANGE, make_user(), self.acme)
            self.team.user_set.add(make_user())
        self.assertEqual(queries(), few)

    def test_without_a_wall_it_costs_what_it_did(self):
        assign_perm(CHANGE, self.associate, self.merger)
        listed(self.merger, CHANGE)
        with self.assertNumQueries(2):  # the walls and the people
            list(get_users_with_perms(self.merger, only_with_perms_in=[CHANGE]))


class EveryAnswerTests(WallsTestCase):
    """Random grants and walls against the rule, one person, one permission."""

    def expected(self, people, obj, held, asked, options):
        """``held`` maps people to ``{source: codenames}``."""
        everything = set(
            ContentType.objects.get_for_model(type(obj)).permission_set.values_list(
                "codename", flat=True
            )
        )
        result = set()
        for person in people:
            granted = set(held[person]["user"])
            if options["with_group_users"]:
                granted |= held[person]["group"]
            if asked:
                granted &= set(asked)
            effective = options["with_group_users"] or options["with_superusers"]
            if person.is_superuser and effective:
                if granted or options["with_superusers"]:
                    granted = set(asked or everything)
            if any(not barriers.is_walled(person, obj, code) for code in granted):
                result.add(person)
        return result

    def test_random_grants_and_walls(self):
        names = [VIEW, CHANGE, DELETE, "review_matter"]
        left_out = 0
        for seed in range(12):
            rng = random.Random(seed)
            matter = Matter.objects.create(name=f"Random {seed}")
            groups = [make_group() for _ in range(2)]
            people = [make_user(is_superuser=number == 0) for number in range(5)]
            held = {person: {"user": set(), "group": set()} for person in people}
            granted = {group: set() for group in groups}
            for group in groups:
                for person in rng.sample(people, 2):
                    person.groups.add(group)
                for code in rng.sample(names, rng.randint(0, 2)):
                    assign_perm(code, group, matter)
                    granted[group].add(code)
            for person in people:
                for code in rng.sample(names, rng.randint(0, 2)):
                    assign_perm(code, person, matter)
                    held[person]["user"].add(code)
                for group in person.groups.all():
                    held[person]["group"] |= granted[group]
            for number in range(rng.randint(1, 3)):
                rng.choice([barriers.screen, barriers.restrict])(
                    f"random-{seed}-{number}",
                    rng.sample(people + groups, rng.randint(0, 3)),
                    [matter],
                    [
                        f"{APP}.{code}"
                        for code in rng.sample(names, rng.choice([0, 1, 2, 2]))
                    ],
                )
            if seed % 3 == 0:  # lost its permissions: in nobody's way
                empty = barriers.hold(f"empty-{seed}", [matter], [f"{APP}.{VIEW}"])
                empty.permissions.through.objects.filter(wall=empty).delete()
                empty.refresh_from_db()
                self.assertTrue(empty.is_limited)
            for asked, group_users, superusers in itertools.product(
                ([], [VIEW], [CHANGE], [VIEW, CHANGE], names),
                (True, False),
                (True, False),
            ):
                options = {
                    "with_group_users": group_users,
                    "with_superusers": superusers,
                }
                found = listed(matter, *asked, **options)
                wanted = self.expected(people, matter, held, asked, options)
                everybody = listed(matter, *asked, respect_walls=False, **options)
                # Not the superusers of earlier rounds, or of a host project.
                found &= set(people)
                self.assertEqual(found, wanted, (seed, asked, options))
                left_out += len(everybody & set(people) - found)
        self.assertGreater(left_out, 100)
