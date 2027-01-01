"""Probes: the questions both libraries are asked.

Like operations, a probe is a plain tuple. :func:`ask` puts one probe to one
library and returns the answer in a normal form that hides everything the two
are allowed to differ in (list order, the class of the rows returned) and
nothing else. :func:`compare` asks both and reports a disagreement.

Probe kinds
-----------
``perms``    ``get_perms`` / ``get_user_perms`` / ``get_group_perms``
``checker``  a fresh ``ObjectPermissionChecker``, optionally prefetched
``kept``     a checker that lives across operations (stale-cache behaviour)
``backend``  the authentication backend, called directly
``django``   ``user.has_perm`` and friends with the library's backend installed
``gofu``     ``get_objects_for_user``
``gofg``     ``get_objects_for_group``
``guwp``     ``get_users_with_perms``
``ggwp``     ``get_groups_with_perms``
``tag``      the ``get_obj_perms`` template tag
``rows``     the grants each library has actually stored
"""

from __future__ import annotations

import itertools
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any

from django.contrib.auth.models import AnonymousUser, Permission
from django.db import transaction
from django.db.models import Manager
from django.template import Context, engines

from parity.harness import divergences, reference
from parity.harness.ops import Skip, exception_name, ident_arg, target_arg, target_info
from parity.harness.sides import GUARDIAN, SIDES, WALLS, Side
from parity.harness.world import APP, MODEL_KEYS, MODELS, ModelInfo, World, WorldSpec
from parity.parityapp.models import ClosedCase

Probe = tuple

USE_GROUPS, ANY_PERM, WITH_SUPERUSER, GLOBAL_PERMS = range(4)


# --------------------------------------------------------------- normalising
def _attempt(call: Any) -> Any:
    """The value of ``call()``, or how it failed. Never leaves a broken
    transaction behind."""
    try:
        with transaction.atomic():
            return call()
    except Skip:
        raise
    except Exception as exc:  # noqa: BLE001 - the failure is the answer
        return ("raises", exception_name(exc))


def _names(values: Iterable[str]) -> list[str]:
    """Codenames as a sorted set. Whether a library repeats a codename is not
    compared here (see ``divergences``)."""
    return sorted(set(values))


def _keys(objects: Iterable[Any]) -> list[str]:
    """Primary keys as sorted text; a duplicate row stays a duplicate."""
    return sorted(str(obj.pk) for obj in objects)


# ----------------------------------------------------------------- resolving
def _klass(world: World, ref: tuple) -> Any:
    """What ``get_objects_for_*`` is given as ``klass``."""
    kind = ref[0]
    if kind == "none":
        return None
    if kind == "proxy":
        return ClosedCase
    info = MODELS[ref[1]]
    if info.key not in world.objects:
        raise Skip("model is not part of this world")
    model = info.model
    if kind == "model":
        return model
    if kind == "manager":
        return model._default_manager
    variant, indexes = ref[2], ref[3]
    pks = [world.pk(info.key, k) for k in indexes]
    queryset = model.objects.all()
    if variant == "all":
        return queryset
    if variant == "subset":
        return queryset.filter(pk__in=pks)
    if variant == "exclude":
        return queryset.exclude(pk__in=pks)
    if variant == "ordered":
        return queryset.order_by("-pk")
    if variant == "distinct":
        return queryset.distinct()
    if variant == "empty":
        return queryset.none()
    if variant == "sliced":
        return queryset.order_by("pk")[:2]
    if variant == "only":
        return queryset.only("pk")
    if variant == "values":
        return queryset.values("pk")
    raise ValueError(f"unknown queryset variant {variant!r}")


def _perms_arg(ref: tuple) -> Any:
    return ref[1] if ref[0] == "one" else list(ref[1])


def _user_for_read(world: World, ref: tuple, side: Side) -> Any:
    if ref[0] == "anon":
        return AnonymousUser()
    return world.reader(side.name, ref[1])


def _queryset_answer(queryset: Any, post: str, ordered: bool) -> Any:
    """Evaluate a returned queryset the way calling code might."""
    if isinstance(queryset, Manager):
        # django-guardian hands a manager back untouched on its early-return
        # paths (``manager-klass-returns-queryset``).
        queryset = queryset.all()
    if post == "count":
        return ("count", queryset.count())
    if post == "exists":
        return ("exists", queryset.exists())
    if post == "chain":
        first = queryset.order_by("pk").first()
        rest = queryset.exclude(pk=first.pk) if first is not None else queryset
        return ("chain", None if first is None else str(first.pk), _keys(rest))
    if post == "values":
        return (
            "values",
            sorted(str(pk) for pk in queryset.values_list("pk", flat=True)),
        )
    if ordered:
        return ("ordered", [str(obj.pk) for obj in queryset])
    return ("keys", _keys(queryset))


# ------------------------------------------------------------------- asking
def ask(side: Side, world: World, probe: Probe) -> Any:
    """Put ``probe`` to ``side``. Raises :class:`Skip` if it does not apply."""
    return _ASKERS[probe[0]](side, world, probe)


def _ask_perms(side: Side, world: World, probe: Probe) -> Any:
    _, ident, target = probe
    shortcuts = side.shortcuts

    def one(function: Any) -> Any:
        who = ident_arg(world, ident)
        obj = target_arg(world, target)
        return _attempt(lambda: _names(function(who, obj)))

    return {
        "get_perms": one(shortcuts.get_perms),
        "get_user_perms": one(shortcuts.get_user_perms),
        "get_group_perms": one(shortcuts.get_group_perms),
    }


def _checker_answers(
    checker: Any, obj_for: Any, indexes: Iterable[int], names: Iterable[str]
) -> Any:
    answers: dict[str, Any] = {}
    for index in indexes:
        answers[f"get_perms[{index}]"] = _attempt(
            lambda: _names(checker.get_perms(obj_for(index)))
        )
        for name in names:
            answers[f"has_perm[{index}, {name}]"] = _attempt(
                lambda: checker.has_perm(name, obj_for(index))
            )
        answers[f"get_user_perms[{index}]"] = _attempt(
            lambda: _names(checker.get_user_perms(obj_for(index)))
        )
        answers[f"get_group_perms[{index}]"] = _attempt(
            lambda: _names(checker.get_group_perms(obj_for(index)))
        )
    return answers


def _perm_names(info: ModelInfo) -> list[str]:
    """Every codename of the model, plus ways of asking that should not match."""
    first = info.codenames[0]
    return [*info.codenames, f"{APP}.{first}", f"elsewhere.{first}", "nope", ""]


def _few_names(info: ModelInfo, probe: Probe) -> list[str]:
    """A handful of ways to name a permission, rotating with the probe.

    Each ``has_perm`` through a backend builds a new checker and costs two
    queries; the checker probes are the ones that try every codename.
    """
    codes = info.codenames
    turn = sum(part for part in probe[-1] if isinstance(part, int)) if probe[-1] else 0
    first, second = codes[turn % len(codes)], codes[(turn + 3) % len(codes)]
    return [f"{APP}.{first}", second, f"elsewhere.{first}", f"{APP}.nope"]


def _ask_checker(side: Side, world: World, probe: Probe) -> Any:
    _, ident, key, indexes, prefetch = probe
    info = MODELS[key]
    if key not in world.objects:
        raise Skip("model is not part of this world")
    who = ident_arg(world, ident)

    def run() -> Any:
        checker = side.core.ObjectPermissionChecker(who)
        answers: dict[str, Any] = {}
        if prefetch == "list":
            answers["prefetch"] = bool(
                checker.prefetch_perms([world.obj(key, k) for k in indexes])
            )
        elif prefetch == "queryset":
            pks = [world.pk(key, k) for k in indexes]
            answers["prefetch"] = bool(
                checker.prefetch_perms(info.model.objects.filter(pk__in=pks))
            )
        elif prefetch == "all":
            answers["prefetch"] = bool(checker.prefetch_perms(info.model.objects.all()))
        answers.update(
            _checker_answers(
                checker,
                lambda index: world.obj(key, index),
                range(len(world.objects[key])),
                _perm_names(info),
            )
        )
        return answers

    return _attempt(run)


def _ask_kept(side: Side, world: World, probe: Probe) -> Any:
    """A checker created on first use and kept: both libraries promise that it
    never notices a grant made after it first looked at an object."""
    _, ident, key, index = probe
    if key not in world.objects:
        raise Skip("model is not part of this world")
    slot = (side.name, ident)
    if slot not in world.checkers:
        who = ident_arg(world, ident)
        made = _attempt(lambda: side.core.ObjectPermissionChecker(who))
        if isinstance(made, tuple) and made[:1] == ("raises",):
            return made
        world.checkers[slot] = made
    checker = world.checkers[slot]
    info = MODELS[key]
    return _checker_answers(
        checker, lambda i: world.obj(key, i), [index], info.codenames
    )


def _ask_backend(side: Side, world: World, probe: Probe) -> Any:
    _, user_ref, target = probe
    backend = side.backends.ObjectPermissionBackend()
    info = target_info(target)

    def obj() -> Any:
        if target == ("nonmodel",):
            return "not a model instance"
        return target_arg(world, target)

    if info is None:
        names = [f"{APP}.view_case", "view_case"]
    else:
        names = _few_names(info, probe)
    answers: dict[str, Any] = {}
    for name in names:
        answers[f"has_perm[{name}]"] = _attempt(
            lambda: backend.has_perm(_user_for_read(world, user_ref, side), name, obj())
        )
    answers["get_all_permissions"] = _attempt(
        lambda: _names(
            backend.get_all_permissions(_user_for_read(world, user_ref, side), obj())
        )
    )
    answers["get_group_permissions"] = _attempt(
        lambda: _names(
            backend.get_group_permissions(_user_for_read(world, user_ref, side), obj())
        )
    )
    return answers


def _ask_django(side: Side, world: World, probe: Probe) -> Any:
    """Through Django: ``ModelBackend`` plus this library's backend."""
    _, user_ref, target = probe
    info = target_info(target)
    assert info is not None
    names = _few_names(info, probe)
    answers: dict[str, Any] = {}
    with side.installed():
        user = _user_for_read(world, user_ref, side)
        obj = target_arg(world, target)
        for name in names:
            answers[f"has_perm[{name}]"] = _attempt(lambda: user.has_perm(name, obj))
        answers["has_perms[first two]"] = _attempt(
            lambda: user.has_perms(names[:2], obj)
        )
        answers["get_all_permissions"] = _attempt(
            lambda: _names(user.get_all_permissions(obj))
        )
        answers["get_group_permissions"] = _attempt(
            lambda: _names(user.get_group_permissions(obj))
        )
    return answers


def _ask_gofu(side: Side, world: World, probe: Probe) -> Any:
    _, user_ref, perms, klass, flags, post = probe

    def run() -> Any:
        queryset = side.shortcuts.get_objects_for_user(
            _user_for_read(world, user_ref, side),
            _perms_arg(perms),
            klass=_klass(world, klass),
            use_groups=flags[USE_GROUPS],
            any_perm=flags[ANY_PERM],
            with_superuser=flags[WITH_SUPERUSER],
            accept_global_perms=flags[GLOBAL_PERMS],
        )
        ordered = klass[0] == "qs" and klass[2] == "ordered"
        return _queryset_answer(queryset, post, ordered)

    return _attempt(run)


def _ask_gofg(side: Side, world: World, probe: Probe) -> Any:
    _, group_index, perms, klass, any_perm, accept_global_perms, post = probe
    if not world.groups:
        raise Skip("no groups")

    def run() -> Any:
        queryset = side.shortcuts.get_objects_for_group(
            world.group(group_index),
            _perms_arg(perms),
            klass=_klass(world, klass),
            any_perm=any_perm,
            accept_global_perms=accept_global_perms,
        )
        ordered = klass[0] == "qs" and klass[2] == "ordered"
        return _queryset_answer(queryset, post, ordered)

    return _attempt(run)


def _ask_guwp(side: Side, world: World, probe: Probe) -> Any:
    _, target, attach, with_superusers, with_group_users, only = probe

    def run() -> Any:
        result = side.shortcuts.get_users_with_perms(
            target_arg(world, target),
            attach_perms=attach,
            with_superusers=with_superusers,
            with_group_users=with_group_users,
            only_with_perms_in=None if only is None else list(only),
        )
        if attach:
            return sorted(
                (str(user.pk), _names(perms)) for user, perms in result.items()
            )
        return _keys(result)

    return _attempt(run)


def _ask_ggwp(side: Side, world: World, probe: Probe) -> Any:
    _, target, attach, only = probe

    def run() -> Any:
        result = side.shortcuts.get_groups_with_perms(
            target_arg(world, target),
            attach_perms=attach,
            only_with_perms_in=None if only is None else list(only),
        )
        if attach:
            return sorted(
                (str(group.pk), sorted(perms)) for group, perms in result.items()
            )
        return _keys(result)

    return _attempt(run)


def _ask_tag(side: Side, world: World, probe: Probe) -> Any:
    _, ident, target, reuse_checker = probe

    def run() -> Any:
        who = ident_arg(world, ident)
        context = Context({"who": who, "obj": target_arg(world, target)})
        tail = ""
        if reuse_checker:
            context["checker"] = side.core.ObjectPermissionChecker(who)
            tail = " checker"
        template = engines["django"].from_string(
            "{% load " + side.tag_library + " %}"
            '{% get_obj_perms who for obj as "perms"' + tail + " %}"
        )
        rendered = template.template.render(context)
        return (rendered, _names(context.get("perms", ["<unset>"])))

    return _attempt(run)


def stored_rows(side: Side, world: World) -> list[tuple]:
    """Every grant ``side`` has stored, in a library-neutral form."""
    rows: set[tuple] = set()
    seen: set[Any] = set()
    for kind in ("user", "group"):
        generic = side.perm_model(kind, None)
        for content_type, who, permission, object_pk in generic.objects.values_list(
            "content_type_id", f"{kind}_id", "permission_id", "object_pk"
        ):
            rows.add(
                (
                    "generic",
                    kind,
                    content_type,
                    who,
                    world.codename(permission),
                    object_pk,
                )
            )
        for key in world.objects:
            model = side.perm_model(kind, MODELS[key].model)
            if model is generic or model in seen:
                continue
            seen.add(model)
            for who, permission, target in model.objects.values_list(
                f"{kind}_id", "permission_id", "content_object_id"
            ):
                rows.add(
                    ("direct", kind, key, who, world.codename(permission), str(target))
                )
    return sorted(rows, key=repr)


def _ask_rows(side: Side, world: World, probe: Probe) -> Any:
    return stored_rows(side, world)


_ASKERS = {
    "perms": _ask_perms,
    "checker": _ask_checker,
    "kept": _ask_kept,
    "backend": _ask_backend,
    "django": _ask_django,
    "gofu": _ask_gofu,
    "gofg": _ask_gofg,
    "guwp": _ask_guwp,
    "ggwp": _ask_ggwp,
    "tag": _ask_tag,
    "rows": _ask_rows,
}


# ---------------------------------------------------------------- comparing
@dataclass(frozen=True)
class Disagreement:
    """One question the two libraries answered differently."""

    probe: Probe
    guardian: Any
    walls: Any

    def detail(self) -> str:
        lines = [f"  probe    {self.probe!r}"]
        if isinstance(self.guardian, dict) and isinstance(self.walls, dict):
            for key in sorted(set(self.guardian) | set(self.walls)):
                ours, theirs = self.walls.get(key), self.guardian.get(key)
                if ours != theirs:
                    lines.append(f"    {key}")
                    lines.append(f"      guardian {theirs!r}")
                    lines.append(f"      walls    {ours!r}")
        elif (
            isinstance(self.guardian, list)
            and isinstance(self.walls, list)
            and self.probe[0] == "rows"
        ):
            theirs, ours = set(self.guardian), set(self.walls)
            for row in sorted(theirs - ours, key=repr):
                lines.append(f"    only guardian stores {row!r}")
            for row in sorted(ours - theirs, key=repr):
                lines.append(f"    only walls stores    {row!r}")
        else:
            lines.append(f"    guardian {self.guardian!r}")
            lines.append(f"    walls    {self.walls!r}")
        return "\n".join(lines)


def compare(world: World, probe: Probe) -> Disagreement | None:
    """Ask both libraries; ``None`` when they agree (or the probe is moot)."""
    try:
        theirs = ask(GUARDIAN, world, probe)
        ours = ask(WALLS, world, probe)
    except Skip:
        return None
    if probe[0] in ("gofu", "gofg"):
        return _compare_lists(world, probe, theirs, ours)
    if theirs == ours:
        return None
    return Disagreement(probe, theirs, ours)


def _compare_lists(
    world: World, probe: Probe, theirs: Any, ours: Any
) -> Disagreement | None:
    """``get_objects_for_user`` / ``_for_group``: two libraries and a reference.

    Where both libraries answer, they must agree, and the reference (see
    :mod:`parity.harness.reference`) must agree with them - that is what
    entitles it to stand in for django-guardian where guardian fails in one
    of the documented ways.
    """
    wanted = reference.expected(world, probe)
    if isinstance(wanted, tuple):  # an error, whatever is done with the result
        if ours != wanted:
            return Disagreement(probe, ("the reference says", wanted), ours)
        if theirs == ours or divergences.guardian_cannot_answer(world, probe, theirs):
            return None
        return Disagreement(probe, theirs, ours)
    if theirs == ours:
        if wanted is not None and theirs[0] in ("keys", "values", "ordered"):
            if sorted(theirs[1]) != sorted(wanted):
                return Disagreement(
                    probe, theirs, ("the reference says", sorted(wanted))
                )
        return None
    if not divergences.guardian_cannot_answer(world, probe, theirs):
        return Disagreement(probe, theirs, ours)
    if wanted is None:
        return Disagreement(
            probe, ("guardian failed and the reference has no answer", theirs), ours
        )
    plain = ask(WALLS, world, (*probe[:-1], "values"))
    if plain == ("values", sorted(wanted)):
        return None
    return Disagreement(probe, ("the reference says", sorted(wanted)), plain)


def compare_all(world: World, probes: Iterable[Probe]) -> list[Disagreement]:
    found = []
    for probe in probes:
        disagreement = compare(world, probe)
        if disagreement is not None:
            found.append(disagreement)
    return found


# --------------------------------------------------------------- generating
QUERYSET_VARIANTS = (
    "all",
    "subset",
    "exclude",
    "ordered",
    "distinct",
    "empty",
    "only",
    "sliced",
    "values",
)
POSTS = ("keys", "count", "exists", "chain", "values")
ALL_FLAGS = tuple(itertools.product((True, False), repeat=4))


class ProbeGenerator:
    """Draws probes for a world of a given shape."""

    def __init__(self, spec: WorldSpec, chooser: Any) -> None:
        self.spec = spec
        self.c = chooser
        self.infos = spec.infos()

    def info(self) -> ModelInfo:
        return self.c.choice(self.infos)

    def user_ref(self) -> tuple:
        if self.c.boolean(0.1):
            return ("anon",)
        return ("u", self.c.integer(0, self.spec.users))

    def ident(self) -> tuple:
        if self.spec.groups and self.c.boolean(0.35):
            return ("g", self.c.integer(0, self.spec.groups - 1))
        return self.user_ref()

    def target(self, info: ModelInfo) -> tuple:
        index = self.c.integer(0, self.spec.objects - 1)
        if info.key == "case" and self.c.boolean(0.1):
            return ("proxy", index)
        return ("o", info.key, index)

    def codes(self, info: ModelInfo, *, labelled: bool) -> tuple:
        """``perms`` for ``get_objects_for_*``: none, one or several."""
        picked = self.c.subset(list(info.codenames), 0, 3)
        if self.c.boolean(0.08):
            other = MODELS[self.c.choice(MODEL_KEYS)]
            picked.append(self.c.choice([*other.codenames, "nope"]))
        if self.c.boolean(0.05) and picked:
            picked.append(picked[0])  # the same permission twice
        style = self.c.choice(["bare", "label", "mixed"])
        if labelled:
            style = "label"
        named = []
        for position, code in enumerate(picked):
            dotted = style == "label" or (style == "mixed" and position % 2 == 0)
            named.append(f"{APP}.{code}" if dotted else code)
        if len(named) == 1 and self.c.boolean(0.5):
            return ("one", named[0])
        return ("many", tuple(named))

    def klass(self, info: ModelInfo) -> tuple:
        indexes = tuple(self.c.subset(list(range(self.spec.objects)), 0, 3))
        options: list[tuple[tuple, int]] = [
            (("model", info.key), 5),
            (("none",), 3),
            (("manager", info.key), 2),
            (("qs", info.key, self.c.choice(QUERYSET_VARIANTS), indexes), 6),
        ]
        if info.key == "case":
            options.append((("proxy",), 1))
        if self.c.boolean(0.05):
            other = self.c.choice(self.infos)
            options.append((("model", other.key), 3))
        return self.c.weighted(options)

    def only(self, info: ModelInfo) -> tuple | None:
        if self.c.boolean(0.5):
            return None
        picked = self.c.subset(list(info.codenames), 0, 2)
        if self.c.boolean(0.1):
            picked.append(
                self.c.choice(["nope", *MODELS[self.c.choice(MODEL_KEYS)].codenames])
            )
        return tuple(picked)

    def probe(self) -> Probe:
        kind = self.c.weighted(
            [
                ("gofu", 10),
                ("checker", 4),
                ("guwp", 4),
                ("gofg", 4),
                ("perms", 3),
                ("ggwp", 2),
                ("backend", 2),
                ("django", 2),
                ("kept", 2),
                ("tag", 1),
                ("rows", 1),
            ]
        )
        info = self.info()
        if kind == "gofu":
            klass = self.klass(info)
            flags = self.c.choice(ALL_FLAGS)
            return (
                "gofu",
                self.user_ref(),
                self.codes(info, labelled=klass == ("none",) and self.c.boolean(0.9)),
                klass,
                flags,
                self.c.choice(POSTS),
            )
        if kind == "gofg":
            klass = self.klass(info)
            return (
                "gofg",
                self.c.integer(0, max(self.spec.groups - 1, 0)),
                self.codes(info, labelled=klass == ("none",) and self.c.boolean(0.9)),
                klass,
                self.c.boolean(),
                self.c.boolean(),
                self.c.choice(POSTS),
            )
        if kind == "checker":
            indexes = tuple(self.c.subset(list(range(self.spec.objects)), 0, 3))
            prefetch = self.c.choice(["none", "list", "queryset", "all"])
            return ("checker", self.ident(), info.key, indexes, prefetch)
        if kind == "kept":
            return (
                "kept",
                self.ident(),
                info.key,
                self.c.integer(0, self.spec.objects - 1),
            )
        if kind == "perms":
            return ("perms", self.ident(), self.target(info))
        if kind == "backend":
            target = self.c.weighted(
                [(self.target(info), 8), (("none",), 1), (("nonmodel",), 1)]
            )
            return ("backend", self.user_ref(), target)
        if kind == "django":
            return ("django", self.user_ref(), self.target(info))
        if kind == "guwp":
            return (
                "guwp",
                self.target(info),
                self.c.boolean(),
                self.c.boolean(),
                self.c.boolean(),
                self.only(info),
            )
        if kind == "ggwp":
            return ("ggwp", self.target(info), self.c.boolean(), self.only(info))
        if kind == "tag":
            return ("tag", self.ident(), self.target(info), self.c.boolean(0.3))
        return ("rows",)


def full_battery(spec: WorldSpec, *, flags: Iterable[tuple] = ALL_FLAGS) -> list[Probe]:
    """Every question worth asking about a world: no sampling.

    Covers each identity against each object for the per-object APIs, and for
    ``get_objects_for_user`` each user against every subset of up to two of
    the model's codenames under every combination of the four switches.
    """
    probes: list[Probe] = [("rows",)]
    user_refs: list[tuple] = [("u", i) for i in range(spec.users + 1)] + [("anon",)]
    group_refs: list[tuple] = [("g", j) for j in range(spec.groups)]
    for info in spec.infos():
        codes = info.codenames
        # The model's own permissions: view, change, the first custom one.
        focus = [codes[3], codes[1], codes[-1]]
        perm_sets: list[tuple] = [("many", ())]
        perm_sets += [("one", code) for code in focus]
        perm_sets += [("many", pair) for pair in itertools.combinations(focus, 2)]
        perm_sets.append(("many", tuple(focus)))
        for ident in [*user_refs, *group_refs]:
            probes.append(("checker", ident, info.key, (), "none"))
            probes.append(("checker", ident, info.key, (), "all"))
        for index in range(spec.objects):
            target = ("o", info.key, index)
            for ident in [*user_refs, *group_refs]:
                probes.append(("perms", ident, target))
            for user_ref in user_refs:
                probes.append(("backend", user_ref, target))
                probes.append(("django", user_ref, target))
            for attach, with_superusers, with_group_users in itertools.product(
                (False, True), repeat=3
            ):
                for only in (None, (), (focus[0],), (focus[0], focus[2])):
                    probes.append(
                        (
                            "guwp",
                            target,
                            attach,
                            with_superusers,
                            with_group_users,
                            only,
                        )
                    )
            for attach in (False, True):
                for only in (None, (), (focus[0],), (focus[0], focus[2])):
                    probes.append(("ggwp", target, attach, only))
        for user_ref in user_refs:
            for perms in perm_sets:
                for flag_set in flags:
                    probes.append(
                        ("gofu", user_ref, perms, ("model", info.key), flag_set, "keys")
                    )
        for group_index in range(spec.groups):
            for perms in perm_sets:
                for any_perm, accept_global_perms in itertools.product(
                    (True, False), repeat=2
                ):
                    probes.append(
                        (
                            "gofg",
                            group_index,
                            perms,
                            ("model", info.key),
                            any_perm,
                            accept_global_perms,
                            "keys",
                        )
                    )
    return probes


def lean_battery(spec: WorldSpec) -> list[Probe]:
    """A few hundred queries' worth of questions touching every API.

    The full battery asks every combination and costs thousands of queries;
    this one asks each kind of question of every identity and object once,
    rotating through the switches so that across many worlds every
    combination still comes up. It is what the property-based tests ask
    after each generated history.
    """
    probes: list[Probe] = [("rows",)]
    user_refs: list[tuple] = [("u", i) for i in range(spec.users + 1)] + [("anon",)]
    group_refs: list[tuple] = [("g", j) for j in range(spec.groups)]
    turn = itertools.count()
    onlys = lambda focus: (None, (focus[0],), (), (focus[0], focus[2]))  # noqa: E731
    for info in spec.infos():
        codes = info.codenames
        focus = [codes[3], codes[1], codes[-1]]
        perm_sets: list[tuple] = [
            ("one", focus[0]),
            ("many", (focus[0], focus[1])),
            ("many", ()),
            ("one", f"{APP}.{focus[2]}"),
            ("many", tuple(focus)),
        ]
        for position, ident in enumerate([*user_refs, *group_refs]):
            prefetch = ("none", "all", "list", "queryset")[position % 4]
            indexes = tuple(range(spec.objects))
            probes.append(("checker", ident, info.key, indexes, prefetch))
        for position, user_ref in enumerate(user_refs):
            target = ("o", info.key, position % spec.objects)
            probes.append(("backend" if position % 2 else "django", user_ref, target))
            for perms in perm_sets:
                flags = ALL_FLAGS[next(turn) % len(ALL_FLAGS)]
                probes.append(
                    ("gofu", user_ref, perms, ("model", info.key), flags, "keys")
                )
            # ...and the defaults, which is what most callers use.
            probes.append(
                (
                    "gofu",
                    user_ref,
                    perm_sets[1],
                    ("model", info.key),
                    ALL_FLAGS[0],
                    "keys",
                )
            )
        for group_index in range(spec.groups):
            for perms in perm_sets:
                step = next(turn)
                probes.append(
                    (
                        "gofg",
                        group_index,
                        perms,
                        ("model", info.key),
                        bool(step % 2),
                        bool(step // 2 % 2),
                        "keys",
                    )
                )
        for index in range(spec.objects):
            target = ("o", info.key, index)
            for _ in range(3):
                step = next(turn)
                probes.append(
                    (
                        "guwp",
                        target,
                        bool(step % 2),
                        bool(step // 2 % 2),
                        bool(step // 4 % 2),
                        onlys(focus)[step // 8 % 4],
                    )
                )
            step = next(turn)
            probes.append(("ggwp", target, bool(step % 2), onlys(focus)[step // 2 % 4]))
    return probes


def permission_census() -> dict[str, list[str]]:
    """Codenames per model as the database has them (a harness self-check)."""
    census: dict[str, list[str]] = {}
    for key, info in MODELS.items():
        census[key] = sorted(
            Permission.objects.filter(
                content_type__app_label=APP,
                content_type__model=info.model._meta.model_name,
            ).values_list("codename", flat=True)
        )
    return census
