"""Guards on the front-ends' image (demo/Dockerfile, web.py) against the code it depends on.

Each of these can drift without any test in its own place noticing:

1. The API image growing the front-ends back. They are the web image's alone.
2. Where each bundle lands. web.py serves /srv/smart-avvik/<page> for each of web.PAGES, and that
   directory must be the app's Vite `base`, or every asset URL in its index.html 404s.
3. The dev icon swap: every name in web.DEV_ICONS must be a file make_icons.py wrote.
4. What the image ships: web.py's sibling modules, and the `web` dependency group.

Read as text and ASTs, not imported. test_web.py covers web.py's behaviour, and demo/check.sh the
built image's.

Run: uv run python test_web_image.py  (or pytest)
"""

from __future__ import annotations

import ast
import re
from pathlib import Path

_API = Path(__file__).resolve().parent
_REPO = _API.parents[1]
_DEMO = _REPO / "demo"


def _apps(dockerfile: Path) -> list[str]:
    return re.findall(r"pnpm --filter (\S+) build", dockerfile.read_text())


def _node_from(dockerfile: Path) -> str:
    lines = re.findall(r"^FROM (node:\S+) AS frontends$", dockerfile.read_text(), re.MULTILINE)
    assert len(lines) == 1, (dockerfile, lines)
    return lines[0]


def _assigned_literal(path: Path, name: str):
    for node in ast.walk(ast.parse(path.read_text())):
        if isinstance(node, ast.Assign) and any(
            isinstance(t, ast.Name) and t.id == name for t in node.targets
        ):
            return ast.literal_eval(node.value)
    raise AssertionError(f"{name} is not assigned a literal in {path.name}")


def test_the_api_image_builds_no_front_end():
    root = (_REPO / "Dockerfile").read_text()
    assert not re.search(r"^FROM node", root, re.MULTILINE), "the root Dockerfile builds node again"
    assert re.search(r"^demo/$", (_REPO / ".dockerignore").read_text(), re.MULTILINE)
    apps = _apps(_DEMO / "Dockerfile")
    assert len(apps) == 6, apps
    # Pinned, so a rebuild cannot silently resolve to a different image.
    assert "@sha256:" in _node_from(_DEMO / "Dockerfile")


def test_the_apps_are_one_pnpm_workspace():
    """demo/ is one pnpm workspace, so Dependabot opens one PR per bump for every app, and a range
    more than one app uses is written once, in the catalog. An app built in the Dockerfile but left
    out of the workspace, a lockfile of its own, or a shared range written in an app would each
    undo part of that."""
    import json

    workspace = (_DEMO / "pnpm-workspace.yaml").read_text()
    packages = re.search(r"^packages:\n((?:  - \S+\n)+)", workspace, re.MULTILINE)
    assert packages, "pnpm-workspace.yaml has no packages list"
    apps = re.findall(r"  - (\S+)", packages.group(1))
    assert sorted(apps) == sorted(_apps(_DEMO / "Dockerfile")), apps
    # One YAML document: a leading one (pnpm 12's own version) hid the whole lockfile from GitHub's
    # dependency graph, and so from Dependabot alerts. pmOnFail: ignore keeps pnpm from writing it.
    lockfile = (_DEMO / "pnpm-lock.yaml").read_text()
    assert not re.search(r"^---$", lockfile, re.MULTILINE), "pnpm-lock.yaml has several documents"
    assert re.search(r"^pmOnFail: ignore$", workspace, re.MULTILINE)
    assert not (_DEMO / "package-lock.json").exists()
    assert json.loads((_DEMO / "package.json").read_text())["packageManager"].startswith("pnpm@")
    declared: dict[str, list[str]] = {}
    for app in apps:
        assert not (_DEMO / app / "package-lock.json").exists(), app
        assert f"COPY demo/{app}/package.json {app}/" in (_DEMO / "Dockerfile").read_text(), app
        manifest = json.loads((_DEMO / app / "package.json").read_text())
        for section in ("dependencies", "devDependencies"):
            for name, spec in manifest.get(section, {}).items():
                declared.setdefault(name, []).append(spec)
    for name, specs in declared.items():
        if len(specs) > 1:
            assert set(specs) == {"catalog:"}, (name, specs)
    dependabot = (_REPO / ".github" / "dependabot.yml").read_text()
    assert '- "/demo"\n' in dependabot
    assert not re.search(r'- "/demo/', dependabot), "a demo app is listed on its own again"


def test_every_bundle_is_served_at_its_vite_base():
    copies = dict(
        re.findall(
            r"^COPY --from=frontends /build/demo/(\w+)/dist /srv/smart-avvik/(\S+)$",
            (_DEMO / "Dockerfile").read_text(),
            re.MULTILINE,
        )
    )
    built = {}
    for app in _apps(_DEMO / "Dockerfile"):
        config = (_DEMO / app / "vite.config.ts").read_text()
        out = re.search(r"outDir: '([^']+)'", config)
        base = re.search(r"base: '/([^/']+)/'", config)
        assert out and base, app
        assert out.group(1) == "dist", (app, out.group(1))
        built[app] = base.group(1)
    assert copies == built, (copies, built)
    pages = _assigned_literal(_API / "web.py", "PAGES")
    assert sorted(pages) == sorted(copies.values()), (pages, copies)


def test_the_dev_icon_swap_names_real_files():
    swaps = _assigned_literal(_API / "web.py", "DEV_ICONS")
    assert len(swaps) == 7, swaps
    public = _DEMO / "avviksvarsel" / "public"
    for prd_path, dev_path in swaps.items():
        prd_name = prd_path.removeprefix("/varsel/")
        dev_name = dev_path.removeprefix("/varsel/")
        assert prd_name != prd_path and dev_name != dev_path, (prd_path, dev_path)
        assert "-dev" in dev_name and "-dev" not in prd_name, (prd_name, dev_name)
        assert (public / prd_name).is_file(), prd_name
        assert (public / dev_name).is_file(), dev_name


def _sibling_imports(module: str) -> set[str]:
    """The disruptions/api modules `module` imports, directly or through each other."""
    found, todo = set(), [module]
    while todo:
        tree = ast.parse((_API / f"{todo.pop()}.py").read_text())
        names = {a.name for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names}
        names |= {n.module for n in ast.walk(tree) if isinstance(n, ast.ImportFrom) and n.module}
        for name in names:
            if name not in found and (_API / f"{name}.py").is_file():
                found.add(name)
                todo.append(name)
    return found


def test_the_image_ships_what_web_imports():
    """web.py runs on the distroless base with only its own COPY lines and the `web` group: a
    sibling module it needs but the image leaves out fails at startup, not in CI's tests."""
    siblings = sorted(_sibling_imports("web") - {"web"})
    assert siblings == ["logging_setup", "sso", "static_files"], siblings
    dockerfile = (_DEMO / "Dockerfile").read_text()
    shipped = re.search(r"^COPY (disruptions/api/\S+(?: disruptions/api/\S+)*) \./$", dockerfile, re.MULTILINE)
    assert shipped, "demo/Dockerfile copies no module from disruptions/api"
    names = sorted(Path(p).stem for p in shipped.group(1).split())
    assert names == sorted(["web", *siblings]), names
    ignore = (_DEMO / "Dockerfile.dockerignore").read_text().splitlines()
    for name in names:
        assert f"!disruptions/api/{name}.py" in ignore, name
    assert "--only-group web" in dockerfile
    assert re.search(r'^CMD \["-m", "uvicorn", "web:app"', dockerfile, re.MULTILINE)
    # The runtime is the distroless Python base, pinned by digest. Not compared with the root
    # Dockerfile's: Dependabot bumps each directory in its own PR.
    base = re.findall(r"^FROM (gcr\.io/distroless/python3\S*)", dockerfile, re.MULTILINE)
    assert len(base) == 1 and "@sha256:" in base[0], base


def test_the_gate_defaults_on():
    """check.sh always sets SSO_REQUIRED, so only this sees the image's own default."""
    dockerfile = (_DEMO / "Dockerfile").read_text()
    assert re.findall(r"^ENV SSO_REQUIRED=(\S+)$", dockerfile, re.MULTILINE) == ["true"]


def _run():
    tests = sorted(
        (name, fn) for name, fn in globals().items() if name.startswith("test_") and callable(fn)
    )
    for name, fn in tests:
        fn()
        print(f"  ok  {name}")
    print(f"\n{len(tests)} web-image checks passed.")


if __name__ == "__main__":
    _run()
