"""Prove exact installed-build selection for the packaged profile catalog.

Treat build detection as an arbitrary (version, build, arch, OS) identity. Compare the real
gate and loader with set membership for each possible packaged spool or none.
Also check session binding and Windows pair selection given arbitrary file digests. No claim
about the filesystem, hash implementation, live process, overrides or ABI.
"""
import logging
from pathlib import Path
from unittest.mock import patch

import z3
from fl_mcp import profile as p

if not __debug__:
    raise RuntimeError("The build proof requires Python assertions")
logging.disable(logging.CRITICAL)


def key(profile):
    meta = profile.meta
    return meta.fl_version, meta.fl_build, meta.arch, meta.os.partition(" ")[0]


files = p.packaged_profiles()
catalog = [p.parse_profile(d) for d in files.values()]
approved = {key(x) for x in catalog}
assert catalog and len(approved) == len(catalog)
assert set(files) == {f"fl-{v}-{b}-{a}.json" for v, b, a, _ in approved}
terms = (z3.String("version"), z3.Int("build"), z3.String("arch"), z3.String("system"))


def at(k):
    return z3.And(*(term == val for term, val in zip(terms, k)))


expected = z3.Or(*(at(k) for k in approved))


# Execute the actual Python comparisons on symbolic values, forking on every
# equality and discarding only infeasible paths. No AST reimplementation.
class Branch(Exception):
    pass


class Symbol:
    def __init__(self, expr):
        self.expr = expr

    def __eq__(self, val):
        assert type(val) in (str, int)
        return self._choose(self.expr == val)

    def __gt__(self, val):
        assert type(val) is int
        return self._choose(self.expr > val)

    @staticmethod
    def _choose(q):
        if len(conditions) == len(path):
            raise Branch(q)
        yes = path[len(conditions)]
        conditions.append(q if yes else z3.Not(q))
        return yes

    def __str__(self):
        raise TypeError("Unexpected conversion of symbolic build to prose")


def sat(*predicates):
    solver = z3.Solver()
    solver.add(*predicates)
    outcome = solver.check()
    assert outcome != z3.unknown
    return outcome == z3.sat


def explore(run):
    """Yield every feasible branch of a selector, with its path condition."""
    global path, conditions
    paths = [()]
    leaves = []
    while paths:
        path = paths.pop()
        conditions = []
        try:
            result = run()
        except Branch as fork:
            for yes in (True, False):
                if sat(*conditions, fork.args[0] if yes else z3.Not(fork.args[0])):
                    paths.append((*path, yes))
            continue
        assert len(conditions) == len(path)
        case = z3.And(*conditions)
        leaves.append(case)
        yield case, result
    assert not sat(z3.Not(z3.Or(*leaves)))


def select():
    check = p.check_build()
    accepted, detail = check.supported, check.detail
    assert type(accepted) is bool
    return accepted, detail, p.load_profile() if accepted else None


build = p.FLBuild(*(Symbol(t) for t in terms))
for spool in [None, *catalog]:
    with (
        patch.object(p, "detect_fl_version", return_value=build),
        patch.object(p.FLBuild, "label", return_value="detected build"),
        patch.object(
            p,
            "_spool_profile_path",
            return_value=Path("profile.json") if spool else None,
        ),
        patch.object(p, "_load_file", return_value=spool),
        patch.dict(p.os.environ, {}, clear=True),
    ):
        outcomes = list(explore(select))
        for case, (accepted, detail, selected) in outcomes:
            assert not sat(case, z3.Xor(expected, accepted)), (case, detail)
            if accepted:
                assert selected is not p.BUILTIN_FALLBACK
                assert not sat(case, z3.Not(at(key(selected))))
        print(
            "UNSAT: no classification, stale selection or coverage counterexample. Spool",
            key(spool) if spool else "absent",
            "paths",
            len(outcomes),
        )

# A supported installation does not make another session's profile valid.
# The offline fallback shares its version numbers with a packaged profile.
for active in [*catalog, p.BUILTIN_FALLBACK]:
    allowed = z3.BoolVal(False) if active is p.BUILTIN_FALLBACK else at(key(active))
    with (
        patch.object(p, "detect_fl_version", return_value=build),
        patch.object(p.FLBuild, "label", return_value="detected build"),
    ):
        for case, accepted in explore(lambda active=active: p.check_build(active).supported):
            assert not sat(case, z3.Xor(allowed, accepted))
print("UNSAT: no cross-build session or offline fallback accepted.")

# Independently compare each accepted pair with the same profile's two pins.
launcher, engine = z3.Strings("launcher engine")
pair = {Path("FL64.exe"): Symbol(launcher), Path("FLEngine_x64.dll"): Symbol(engine)}
windows = [item for item in catalog if item.meta.os == "Windows"]
assert windows and all(item.meta.launcher_sha256 for item in windows)
pairs = {
    key(item): z3.And(launcher == item.meta.launcher_sha256, engine == item.meta.engine_dylib_sha256)
    for item in windows
}
with (
    patch.object(p, "packaged_profiles", return_value=files),
    patch.object(p, "_file_stamp", return_value=(1,)),
    patch.object(p, "_file_sha256", side_effect=pair.__getitem__),
):
    outcomes = list(explore(lambda: p._windows_build(Path("FL64.exe"))))
    for case, found in outcomes:
        if found is None:
            assert not sat(case, z3.Or(*pairs.values()))
        else:
            assert not sat(case, z3.Not(pairs[found.version, found.build, found.arch, found.system]))
    print("UNSAT: no missing, mixed or wrongly selected Windows pair. Paths", len(outcomes))

# At the boundary after signature verification use the same arbitrary build
# identity to check each withdrawal, once from a stable cache and once when the
# new policy arrives between detection and the final admission decision.
for withdrawn in files:
    remaining = {name: doc for name, doc in files.items() if name != withdrawn}
    target = z3.Or(*(at(key(p.parse_profile(doc))) for doc in remaining.values()))
    with (
        patch.object(p, "detect_fl_version", return_value=build),
        patch.object(p.FLBuild, "label", return_value="detected build"),
        patch("fl_mcp.catalog.current", return_value=(2, remaining)) as read,
    ):
        for case, accepted in explore(lambda: p.check_build().supported):
            assert not sat(case, z3.Xor(target, accepted))

        def race():
            read.side_effect = [(1, files), (2, remaining)]
            return p.check_build().supported

        for case, accepted in explore(race):
            assert not accepted
print("UNSAT: no withdrawn or mixed-generation authorization for any single catalog withdrawal.")
