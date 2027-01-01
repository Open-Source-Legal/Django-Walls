"""Decorators, view mixins and the template tag, side by side.

The fuzzers settle what each library *knows*. These tests settle what a view
built on it *does*: redirect, 403, 404, raise or let the request through.
Every case is run once with django-guardian's backend installed and its
decorator or mixin, and once with Walls'.
"""

from __future__ import annotations

import itertools

import pytest
from asgiref.sync import async_to_sync
from django.contrib.auth.models import AnonymousUser
from django.db import transaction
from django.http import HttpResponse
from django.test import RequestFactory, override_settings
from django.views.generic import ListView, View

from parity.conftest import SEED, scaled
from parity.harness import ops as ops_module
from parity.harness.choosers import RandomChooser
from parity.harness.ops import exception_name, opening_moves
from parity.harness.sides import GUARDIAN, SIDES, WALLS, Side, library_settings
from parity.harness.world import APP, World, WorldSpec
from parity.parityapp import models as app

pytestmark = pytest.mark.django_db

SPEC = WorldSpec(models=("case", "folder"), users=3, groups=2, objects=2)
USERS = [("u", 0), ("u", 1), ("u", 2), ("u", 3), ("anon",)]


def a_world(seed: str) -> World:
    """Grants, memberships, a model-level permission, a superuser, an
    inactive user: enough for every kind of answer to occur."""
    chooser = RandomChooser(seed)
    world = World.build(SPEC)
    superuser, inactive, active = (
        chooser.boolean(),
        chooser.integer(1, 3),
        chooser.boolean(0.7),
    )
    # User 2 may see every case, unless it is the one who is inactive: then
    # somebody else has to be let through.
    others = [1] if inactive == 2 else []
    history = opening_moves(SPEC, chooser, 14) + [
        *(
            ("assign", ("s", f"{APP}.view_case"), ("u", holder), ("none",))
            for holder in [2, *others]
        ),
        ("assign", ("s", f"{APP}.change_folder"), ("g", 0), ("none",)),
        ("flag", 3, "is_superuser", superuser),
        ("flag", inactive, "is_active", active),
    ]
    for op in history:
        outcomes = ops_module.apply(world, op)
        assert outcomes is None or outcomes[0] == outcomes[1], (op, outcomes)
    return world


def test_every_world_lets_somebody_through():
    """Otherwise the tests below compare refusals only."""
    for number in range(60):
        with transaction.atomic():
            world = a_world(f"{SEED}:somebody:{number}")
            users = [world.user(ref[1]) for ref in USERS if ref[0] == "u"]
            assert any(u.is_active and u.has_perm(f"{APP}.view_case") for u in users)
            transaction.set_rollback(True)


def user_for(world: World, ref: tuple):
    return AnonymousUser() if ref[0] == "anon" else world.user(ref[1])


def answer(side: Side, world: World, user_ref: tuple, call) -> tuple:
    """What a view answered, in a form the two libraries can be compared by."""
    with side.installed():
        request = RequestFactory().get("/somewhere/?page=2")
        request.user = user_for(world, user_ref)
        try:
            with transaction.atomic():
                response = call(request)
        except Exception as exc:  # noqa: BLE001 - the failure is the answer
            return ("raises", exception_name(exc))
    return (
        response.status_code,
        response.headers.get("Location"),
        response.content.decode(),
    )


def both(world: World, user_ref: tuple, build) -> tuple:
    """``build(side)`` returns the callable to run for that library."""
    return tuple(answer(side, world, user_ref, build(side)) for side in SIDES)


def sample(grid: list, seed, size: int = 1000) -> list:
    """A seeded sample of a grid of cases: the full products run to
    thousands of requests per world, and every world draws a different
    sample."""
    size = min(scaled(size), len(grid))
    return RandomChooser(f"{SEED}:grid:{seed}").subset(grid, size, size)


def ok(request, **kwargs):
    return HttpResponse("let through")


# ----------------------------------------------------------------- decorators
DECORATOR_OPTIONS = [
    {},
    {"return_403": True},
    {"return_404": True},
    {"accept_global_perms": True},
    {"return_403": True, "accept_global_perms": True},
    {"return_403": True, "return_404": True},
    {"login_url": "/custom-login/", "redirect_field_name": "then"},
]
LIBRARY_SETTINGS = [
    {},
    {"RAISE_403": True},
    {"RENDER_403": True},
    {"RAISE_404": True},
    {"RENDER_404": True},
]


@pytest.mark.parametrize("seed", range(scaled(2)))
def test_permission_required_decorator(seed):
    world = a_world(f"{SEED}:views:{seed}")
    lookups = {
        "model": lambda: (app.Case, "pk", "pk"),
        "label": lambda: (f"{APP}.Case", "pk", "pk"),
        "queryset": lambda: (app.Case.objects.all(), "pk", "pk"),
        "none": lambda: None,
    }
    grid = list(
        itertools.product(
            LIBRARY_SETTINGS,
            DECORATOR_OPTIONS,
            (f"{APP}.view_case", f"{APP}.change_case", "view_case"),
            lookups.items(),
            USERS,
            (0, 1),
        )
    )
    answers = set()
    for settings_, options, perm, (lookup_name, lookup), user_ref, index in sample(
        grid, seed
    ):
        pk = world.pk("case", index)

        def build(side, options=options, perm=perm, lookup=lookup, pk=pk):
            view = side.decorators.permission_required(perm, lookup(), **options)(ok)
            return lambda request: view(request, pk=pk)

        with library_settings(**settings_):
            theirs, ours = both(world, user_ref, build)
        assert theirs == ours, (settings_, options, perm, lookup_name, user_ref, index)
        answers.add(theirs[0])
    # Let through, redirected, forbidden, not found, and raised: all occur.
    assert {200, 302, 403, 404, "raises"} <= answers, answers


@pytest.mark.parametrize(
    "name", ["permission_required_or_403", "permission_required_or_404"]
)
def test_permission_required_shortcuts(name):
    world = a_world(f"{SEED}:views:shortcuts")
    for perm, user_ref, index, accept in itertools.product(
        (f"{APP}.view_folder", f"{APP}.change_folder"), USERS, (0, 1), (False, True)
    ):
        pk = world.pk("folder", index)

        def build(side, perm=perm, pk=pk, accept=accept):
            decorator = getattr(side.decorators, name)
            view = decorator(
                perm, (app.Folder, "pk", "pk"), accept_global_perms=accept
            )(ok)
            return lambda request: view(request, pk=pk)

        theirs, ours = both(world, user_ref, build)
        assert theirs == ours, (perm, user_ref, index, accept)


def test_decorator_misuse_fails_the_same_way():
    world = a_world(f"{SEED}:views:misuse")
    pk = world.pk("case", 0)
    cases = {
        "object does not exist": lambda side: (
            lambda request: side.decorators.permission_required(
                f"{APP}.view_case", (app.Case, "pk", "pk")
            )(ok)(request, pk=-1)
        ),
        "lookup is not a model": lambda side: (
            lambda request: side.decorators.permission_required(
                f"{APP}.view_case", (object(), "pk", "pk")
            )(ok)(request, pk=pk)
        ),
        "label without an app": lambda side: (
            lambda request: side.decorators.permission_required(
                f"{APP}.view_case", ("Case", "pk", "pk")
            )(ok)(request, pk=pk)
        ),
        "unknown model label": lambda side: (
            lambda request: side.decorators.permission_required(
                f"{APP}.view_case", (f"{APP}.Nope", "pk", "pk")
            )(ok)(request, pk=pk)
        ),
        "odd number of lookups": lambda side: (
            lambda request: side.decorators.permission_required(
                f"{APP}.view_case", (app.Case, "pk")
            )(ok)(request, pk=pk)
        ),
        "view argument missing": lambda side: (
            lambda request: side.decorators.permission_required(
                f"{APP}.view_case", (app.Case, "pk", "other")
            )(ok)(request, pk=pk)
        ),
        "permission of another app": lambda side: (
            lambda request: side.decorators.permission_required(
                "elsewhere.view_case", (app.Case, "pk", "pk")
            )(ok)(request, pk=pk)
        ),
        "permission is not a string": lambda side: (
            lambda request: side.decorators.permission_required(
                ["not", "a", "string"], (app.Case, "pk", "pk")
            )(ok)(request, pk=pk)
        ),
    }
    seen = set()
    for label, build in cases.items():
        for user_ref in (("u", 1), ("anon",)):
            theirs, ours = both(world, user_ref, build)
            assert theirs == ours, label
            seen.add(theirs[:2])
    # The table is not vacuous: errors of both libraries' own class and Django's.
    assert ("raises", "GuardianError") in seen and ("raises", "Http404") in seen


def test_the_decorated_view_keeps_its_identity():
    def my_view(request, pk):
        """Docstring."""

    for side in SIDES:
        wrapped = side.decorators.permission_required(
            f"{APP}.view_case", (app.Case, "pk", "pk")
        )(my_view)
        assert (wrapped.__name__, wrapped.__doc__) == ("my_view", "Docstring.")


# --------------------------------------------------------------------- mixins
MIXIN_ATTRIBUTES = [
    {},
    {"return_403": True},
    {"return_404": True},
    {"raise_exception": True},
    {"accept_global_perms": True},
    {"any_perm": True},
    {"any_perm": True, "accept_global_perms": True, "return_403": True},
    {
        "return_403": True,
        "raise_exception": True,
        "object_permission_denied_message": "no",
    },
]
REQUIRED = [
    f"{APP}.view_case",
    [f"{APP}.view_case", f"{APP}.change_case"],
    (f"{APP}.change_case", f"{APP}.delete_case"),
    [],
    None,
    "view_case",
]


def required_mixin_view(
    side: Side, world: World, index: int, required, attributes: dict, how: str
):
    calls = []
    obj = world.obj("case", index)

    class Protected(side.mixins.PermissionRequiredMixin, View):
        permission_required = required

        def get(self, request, *args, **kwargs):
            return HttpResponse("let through")

        def on_permission_check_fail(self, request, response, obj=None):
            calls.append(type(obj).__name__)

    if how == "permission_object":
        Protected.permission_object = obj
    elif how == "get_object":
        Protected.get_object = lambda self: obj
    elif how == "object":
        Protected.object = obj
    for name, value in attributes.items():
        setattr(Protected, name, value)
    view = Protected.as_view()

    def call(request):
        response = view(request)
        response.content = response.content + f" hook={calls}".encode()
        return response

    return call


@pytest.mark.parametrize("seed", range(scaled(2)))
def test_permission_required_mixin(seed):
    world = a_world(f"{SEED}:mixin:{seed}")
    grid = list(
        itertools.product(
            ({}, {"RAISE_403": True}, {"RENDER_403": True}, {"RAISE_404": True}),
            MIXIN_ATTRIBUTES,
            REQUIRED,
            ("permission_object", "get_object", "object", "nothing"),
            USERS,
            (0, 1),
        )
    )
    answers = set()
    for settings_, attributes, required, how, user_ref, index in sample(grid, seed):

        def build(side, attributes=attributes, required=required, how=how, index=index):
            return required_mixin_view(side, world, index, required, attributes, how)

        with library_settings(**settings_):
            theirs, ours = both(world, user_ref, build)
        assert theirs == ours, (settings_, attributes, required, how, user_ref)
        answers.add(theirs[0])
    assert {200, 302, 403, 404, "raises"} <= answers, answers


@pytest.mark.parametrize("seed", range(scaled(2)))
def test_permission_list_mixin(seed):
    world = a_world(f"{SEED}:list:{seed}")
    extras = [
        {},
        {"any_perm": True},
        {"use_groups": False},
        {"accept_global_perms": False},
        {"with_superuser": False},
        {"any_perm": True, "use_groups": False, "accept_global_perms": False},
    ]
    required_options = [
        f"{APP}.view_folder",
        "view_folder",
        [f"{APP}.view_folder", f"{APP}.change_folder"],
        [],
        None,
    ]
    for extra, required, user_ref in itertools.product(extras, required_options, USERS):

        def build(side, extra=extra, required=required):
            class Listing(side.mixins.PermissionListMixin, ListView):
                model = app.Folder
                permission_required = required
                get_objects_for_user_extra_kwargs = extra

                def render_to_response(self, context, **kwargs):
                    keys = sorted(str(obj.pk) for obj in context["object_list"])
                    return HttpResponse(",".join(keys))

            return Listing.as_view()

        theirs, ours = both(world, user_ref, build)
        assert theirs == ours, (extra, required, user_ref)


def test_login_required_mixin():
    world = a_world(f"{SEED}:login")
    for user_ref, login_url in itertools.product(USERS, (None, "/elsewhere/")):

        def build(side, login_url=login_url):
            class Members(side.mixins.LoginRequiredMixin, View):
                def get(self, request):
                    return HttpResponse("let through")

            if login_url:
                Members.login_url = login_url
                Members.redirect_field_name = "back"
            return Members.as_view()

        theirs, ours = both(world, user_ref, build)
        assert theirs == ours, (user_ref, login_url)


def test_async_views_are_protected_the_same_way():
    world = a_world(f"{SEED}:async")
    for attributes, user_ref, how in itertools.product(
        ({}, {"return_403": True}, {"raise_exception": True}, {"any_perm": True}),
        USERS,
        ("permission_object", "async get_object"),
    ):
        obj = world.obj("case", 0)

        def build(side, attributes=attributes, how=how):
            class Protected(side.mixins.PermissionRequiredMixin, View):
                permission_required = [f"{APP}.view_case", f"{APP}.change_case"]

                async def get(self, request):
                    return HttpResponse("let through")

            if how == "permission_object":
                Protected.permission_object = obj
            else:

                async def get_object(self):
                    return obj

                Protected.get_object = get_object
            for name, value in attributes.items():
                setattr(Protected, name, value)
            return async_to_sync(Protected.as_view())

        theirs, ours = both(world, user_ref, build)
        assert theirs == ours, (attributes, user_ref, how)


# ------------------------------------------------------ get_40x_or_None itself
@pytest.mark.parametrize("seed", range(scaled(2)))
def test_get_40x_or_none(seed):
    world = a_world(f"{SEED}:40x:{seed}")
    perm_lists = [
        [f"{APP}.view_case"],
        [f"{APP}.view_case", f"{APP}.change_case"],
        [],
        ["view_case", f"{APP}.delete_case"],
    ]
    switches = list(itertools.product((False, True), repeat=4))
    grid = list(itertools.product(perm_lists, switches, USERS, (True, False)))
    for (
        perms,
        (return_403, return_404, accept_global, any_perm),
        user_ref,
        with_obj,
    ) in sample(grid, seed):

        def build(side):
            def call(request):
                response = side.utils.get_40x_or_None(
                    request,
                    perms=perms,
                    obj=world.obj("case", 0) if with_obj else None,
                    return_403=return_403,
                    return_404=return_404,
                    accept_global_perms=accept_global,
                    any_perm=any_perm,
                )
                return response if response is not None else HttpResponse("let through")

            return call

        theirs, ours = both(world, user_ref, build)
        assert theirs == ours, (
            perms,
            return_403,
            return_404,
            accept_global,
            any_perm,
            user_ref,
        )


def test_views_are_not_all_answering_the_same(django_assert_max_num_queries):
    """Guard against a vacuous comparison: across users the decorator must
    let some through, redirect some and forbid some."""
    seen = set()
    for seed in range(6):
        with transaction.atomic():
            world = a_world(f"{SEED}:spread:{seed}")
            for user_ref, index in itertools.product(USERS, (0, 1)):
                pk = world.pk("case", index)

                def build(side, pk=pk):
                    view = side.decorators.permission_required(
                        f"{APP}.view_case", (app.Case, "pk", "pk"), return_403=True
                    )(ok)
                    return lambda request: view(request, pk=pk)

                theirs, ours = both(world, user_ref, build)
                assert theirs == ours
                seen.add(theirs[0])
            transaction.set_rollback(True)
    assert seen == {200, 403}, seen
    assert GUARDIAN.decorators is not WALLS.decorators
