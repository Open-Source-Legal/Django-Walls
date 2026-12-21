"""The admin's object-permission screens, side by side.

The two libraries ship different templates (a documented difference), so the
HTML is not compared. What is compared is what the screens *do*: who gets
in, where a submission leads, what it stores, and which objects a narrowed
change list shows.
"""

from __future__ import annotations

import itertools
import uuid

import pytest
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group, Permission
from django.test import Client, RequestFactory
from django.urls import reverse

from parity.admin_sites import SITES
from parity.conftest import SEED
from parity.harness import ops as ops_module
from parity.harness.choosers import RandomChooser
from parity.harness.ops import exception_name, opening_moves
from parity.harness.probes import stored_rows
from parity.harness.sides import GUARDIAN, MODEL_BACKEND, SIDES, WALLS, Side
from parity.harness.world import World, WorldSpec, create_user
from parity.parityapp import models as app

pytestmark = pytest.mark.django_db

SPEC = WorldSpec(
    models=("case", "folder", "doc", "label"), users=3, groups=2, objects=2
)


@pytest.fixture
def world():
    chooser = RandomChooser(f"{SEED}:admin")
    world = World.build(SPEC)
    for op in opening_moves(SPEC, chooser, 25):
        outcomes = ops_module.apply(world, op)
        assert outcomes is None or outcomes[0] == outcomes[1]
    return world


@pytest.fixture
def staff():
    """Administrators of each kind the screens distinguish."""
    made = {
        "superuser": create_user("boss", is_staff=True, is_superuser=True),
        "staff": create_user("clerk", is_staff=True),
        "editor": create_user("editor", is_staff=True),
        "auditor": create_user("auditor", is_staff=True),
        "outsider": create_user("visitor"),
    }
    model_perms = Permission.objects.filter(
        content_type__app_label="parityapp",
        content_type__model__in=["case", "folder", "doc", "memo"],
    )
    made["editor"].user_permissions.set(model_perms)
    # django-guardian's own model permissions: the "reinforced" admin asks
    # for them, and Walls honours them under either app label.
    grants = Permission.objects.filter(
        content_type__app_label="guardian",
        codename__in=[
            "view_userobjectpermission",
            "view_groupobjectpermission",
            "change_userobjectpermission",
            "change_groupobjectpermission",
        ],
    )
    made["auditor"].user_permissions.set([*model_perms, *grants])
    return made


def url(side: Side, name: str, *args) -> str:
    return reverse(f"{side.name}_admin:parityapp_{name}", args=args)


def request_as(side: Side, user, method: str, path: str, data=None):
    client = Client()
    if user is not None:
        client.force_login(user, backend=MODEL_BACKEND)
    try:
        with side.installed():
            response = getattr(client, method)(path, data or {})
    except Exception as exc:  # noqa: BLE001 - a view that raises is an answer too
        return None, ("raises", exception_name(exc))
    location = response.headers.get("Location", "")
    return response, (
        response.status_code,
        location.replace(f"/{side.name}/", "/<site>/"),
    )


def both(user, method: str, name: str, args: tuple, data=None) -> tuple:
    return tuple(
        request_as(side, user, method, url(side, name, *args), data) for side in SIDES
    )


def perms_in_context(response, variable: str) -> list:
    """``{user or group: [codenames]}`` from a rendered screen, comparably."""
    mapping = response.context[variable]
    return sorted(
        (holder.pk, sorted(codenames)) for holder, codenames in mapping.items()
    )


# --------------------------------------------------------------- who gets in
@pytest.mark.parametrize("model", ["case", "folder", "doc"])
def test_who_may_open_the_screens(world, staff, model):
    obj_pk = world.pk(model, 0)
    target_user, target_group = world.user(1).pk, world.group(0).pk
    screens = [
        ("permissions", (obj_pk,)),
        ("permissions_manage_user", (obj_pk, target_user)),
        ("permissions_manage_group", (obj_pk, target_group)),
    ]
    seen = set()
    for (name, args), (role, user), method in itertools.product(
        screens, [*staff.items(), ("anonymous", None)], ("get", "post")
    ):
        (_, theirs), (_, ours) = both(user, method, f"{model}_{name}", args)
        assert theirs == ours, (model, name, role, method)
        seen.add((role, ours[0]))
    assert ("superuser", 200) in seen and ("anonymous", 302) in seen
    if model == "doc":
        # Reinforced: an editor of the model is not enough; an auditor is.
        assert ("editor", 302) in seen and ("auditor", 200) in seen


def test_missing_objects_and_holders(world, staff):
    boss = staff["superuser"]
    # A well-formed key that belongs to nobody, whatever the user's key type.
    nobody = type(boss.pk)(987654) if isinstance(boss.pk, int) else uuid.uuid4()
    for name, args in [
        ("case_permissions", (987654,)),
        ("case_permissions_manage_user", (987654, world.user(1).pk)),
        ("case_permissions_manage_user", (world.pk("case", 0), nobody)),
        ("case_permissions_manage_group", (world.pk("case", 0), 987654)),
        ("folder_permissions_manage_group", (987654, world.group(0).pk)),
    ]:
        (_, theirs), (_, ours) = both(boss, "get", name, args)
        assert theirs == ours == (404, ""), (name, args)
    # Keys that are not keys at all: whatever happens, happens in both.
    for name, args in [
        ("case_permissions", ("not-a-key",)),
        ("case_permissions_manage_user", (world.pk("case", 0), "not-a-key")),
        ("case_permissions_manage_group", (world.pk("case", 0), "not-a-key")),
        ("doc_permissions", ("not-a-uuid",)),
    ]:
        (_, theirs), (_, ours) = both(boss, "get", name, args)
        assert theirs == ours, (name, args)


def test_screens_can_be_switched_off(world, staff):
    from django.urls import NoReverseMatch

    for side in SIDES:
        with pytest.raises(NoReverseMatch):
            url(side, "label_permissions", world.pk("label", 0))


# ------------------------------------------------------------ what they show
@pytest.mark.parametrize("model", ["case", "folder", "doc"])
def test_the_overview_lists_the_same_grants(world, staff, model):
    for index in (0, 1):
        (theirs, _), (ours, _) = both(
            staff["superuser"], "get", f"{model}_permissions", (world.pk(model, index),)
        )
        for variable in ("users_perms", "groups_perms"):
            assert perms_in_context(theirs, variable) == perms_in_context(
                ours, variable
            ), (model, variable)
        assert [holder.pk for holder in theirs.context["users_perms"]] == [
            holder.pk for holder in ours.context["users_perms"]
        ], "users are listed in a different order"


# --------------------------------------------------------------- what they do
def test_choosing_a_user_or_group(world, staff):
    boss = staff["superuser"]
    case = world.pk("case", 0)
    submissions = [
        {"submit_manage_user": "1", "user": "parity-user-1"},
        {"submit_manage_user": "1", "user": "nobody-by-that-name"},
        {"submit_manage_user": "1", "user": ""},
        {"submit_manage_group": "1", "group": "parity-group-0"},
        {"submit_manage_group": "1", "group": "no-such-group"},
        {"submit_manage_group": "1"},
        {"user": "parity-user-1"},  # no submit button: nothing happens
    ]
    statuses = set()
    for data in submissions:
        (theirs_response, theirs), (ours_response, ours) = both(
            boss, "post", "case_permissions", (case,), data
        )
        assert theirs == ours, data
        statuses.add(ours[0])
        if ours[0] == 200:
            for form in ("user_form", "group_form"):
                assert sorted(theirs_response.context[form].errors) == sorted(
                    ours_response.context[form].errors
                ), (data, form)
    assert statuses == {200, 302}


@pytest.mark.parametrize("model", ["case", "folder", "doc"])
@pytest.mark.parametrize("kind", ["user", "group"])
def test_saving_permissions_stores_the_same_grants(world, staff, model, kind):
    from parity.harness.world import MODELS

    codes = list(MODELS[model].codenames)
    holder = world.user(1).pk if kind == "user" else world.group(0).pk
    obj = world.pk(model, 0)
    submissions = [
        codes[:2],
        codes[1:4],
        [],
        codes,
        [codes[0], "not-a-permission"],
        [codes[-1]],
    ]
    for picked in submissions:
        (theirs_response, theirs), (ours_response, ours) = both(
            staff["superuser"],
            "post",
            f"{model}_permissions_manage_{kind}",
            (obj, holder),
            {"permissions": picked},
        )
        assert theirs == ours, picked
        assert stored_rows(GUARDIAN, world) == stored_rows(WALLS, world), picked
        if ours[0] == 200:  # rejected: the same field complained
            assert sorted(theirs_response.context["form"].errors) == sorted(
                ours_response.context["form"].errors
            )
    who = world.user(1) if kind == "user" else world.group(0)
    for side in SIDES:
        held = (
            side.shortcuts.get_user_perms(who, world.obj(model, 0))
            if kind == "user"
            else side.shortcuts.get_group_perms(who, world.obj(model, 0))
        )
        assert list(held) == [codes[-1]], side


# ----------------------------------------------------- narrowed change lists
def narrowed(side: Side, user, **options) -> list:
    import importlib

    library = importlib.import_module(f"{side.name}.admin")
    model = options.pop("model", app.Memo)
    admin_class = type("Narrowed", (library.GuardedModelAdmin,), options)
    request = RequestFactory().get("/")
    request.user = user
    with side.installed():
        return sorted(
            admin_class(model, SITES[side.name])
            .get_queryset(request)
            .values_list("pk", flat=True)
        )


def test_change_list_narrowing(world, staff):
    clerk, editor = staff["staff"], staff["editor"]
    team = Group.objects.create(name="team")
    clerk.groups.add(team)
    app.Memo.objects.create(name="mine", owner=clerk)
    app.Memo.objects.create(name="ours", team=team)
    app.Memo.objects.create(name="both", owner=clerk, team=team)
    app.Memo.objects.create(name="theirs", owner=editor)
    for side in SIDES:
        for folder in app.Folder.objects.all()[:1]:
            side.shortcuts.assign_perm("view_folder", clerk, folder)
            side.shortcuts.assign_perm("change_folder", team, folder)
    option_sets = [
        {},
        {
            "user_can_access_owned_objects_only": True,
            "user_owned_objects_field": "owner",
        },
        {
            "user_can_access_owned_by_group_objects_only": True,
            "group_owned_objects_field": "team",
        },
        {
            "user_can_access_owned_objects_only": True,
            "user_owned_objects_field": "owner",
            "user_can_access_owned_by_group_objects_only": True,
            "group_owned_objects_field": "team",
        },
    ]
    permitted = [
        {"permitted_objects_perms": "view_folder"},
        {"permitted_objects_perms": ["view_folder", "change_folder"]},
        {
            "permitted_objects_perms": ["view_folder", "change_folder"],
            "permitted_objects_any_perm": False,
        },
        {
            "permitted_objects_perms": ("delete_folder",),
            "permitted_objects_accept_global_perms": True,
        },
        {"permitted_objects_perms": ()},
    ]
    option_sets += [
        {"model": app.Folder, "user_can_access_permitted_objects_only": True, **extra}
        for extra in permitted
    ]
    sizes = set()
    for options, user in itertools.product(
        option_sets, [clerk, editor, staff["superuser"]]
    ):
        theirs, ours = (narrowed(side, user, **dict(options)) for side in SIDES)
        assert theirs == ours, (options, str(user))
        sizes.add(len(ours))
    assert len(sizes) > 2, "narrowing never narrowed"


def test_inline_permissions(world, staff):
    import importlib

    answers = set()
    for side in SIDES:
        library = importlib.import_module(f"{side.name}.admin")
        from django.contrib import admin

        inline_class = type(
            "Inline",
            (library.GuardedInlineAdminMixin, admin.TabularInline),
            {"model": app.Folder},
        )
        inline = inline_class(app.Folder, SITES[side.name])
        for role, obj_index, action in itertools.product(
            staff, (None, 0, 1), ("add", "view", "change", "delete")
        ):
            request = RequestFactory().get("/")
            request.user = get_user_model().objects.get(pk=staff[role].pk)
            obj = None if obj_index is None else world.obj("folder", obj_index)
            with side.installed():
                answers.add(
                    (
                        side.name,
                        role,
                        obj_index,
                        action,
                        getattr(inline, f"has_{action}_permission")(request, obj),
                    )
                )
    for name, *rest in [a for a in answers if a[0] == "walls"]:
        assert ("guardian", *rest) in answers, rest
    assert {a[-1] for a in answers} == {True, False}
