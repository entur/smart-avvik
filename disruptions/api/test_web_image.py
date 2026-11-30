"""Guards on the front-ends' nginx image (demo/Dockerfile, demo/nginx/) against the code it mirrors.

The web image restates four things that live elsewhere, and each copy can drift without any test
in its own place noticing:

1. The six node build stages, which the root Dockerfile still carries while the API image serves
   the bundles too. A seventh app or a node bump in one file only builds and passes everywhere.
2. Where each bundle lands. nginx serves /srv/smart-avvik/<dir>, and that directory must be the
   app's Vite `base`, or every asset URL in its index.html 404s.
3. The dev icon swap: demo/nginx/swaps-dev.conf against main._DEV_VARSEL_ASSETS.
4. The SSO page gate: demo/nginx/sso-true.conf against sso.PROTECTED_PREFIXES.

Read as text and ASTs, not imported: main pulls in every client library, and nothing here needs it
to run. demo/nginx/check.sh covers the image's behaviour; this covers its sources.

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
    return re.findall(r"^WORKDIR /build/demo/(\S+)$", dockerfile.read_text(), re.MULTILINE)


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


def test_both_dockerfiles_build_the_same_apps_on_the_same_node():
    root, web = _REPO / "Dockerfile", _DEMO / "Dockerfile"
    assert _apps(root) == _apps(web), (_apps(root), _apps(web))
    assert len(_apps(web)) == 6, _apps(web)
    assert _node_from(root) == _node_from(web)
    # Pinned, so the two can't silently resolve to different images on different days.
    assert "@sha256:" in _node_from(web), _node_from(web)


def test_every_bundle_is_served_at_its_vite_base():
    copies = dict(
        re.findall(
            r"^COPY --from=frontends /build/disruptions/api/(\w+_static) /srv/smart-avvik/(\S+)$",
            (_DEMO / "Dockerfile").read_text(),
            re.MULTILINE,
        )
    )
    built = {}
    for app in _apps(_DEMO / "Dockerfile"):
        config = (_DEMO / app / "vite.config.ts").read_text()
        out = re.search(r"outDir: '\.\./\.\./disruptions/api/(\w+_static)'", config)
        base = re.search(r"base: '/([^/']+)/'", config)
        assert out and base, app
        built[out.group(1)] = base.group(1)
    assert copies == built, (copies, built)


def test_the_dev_icon_swap_matches_the_api_and_names_real_files():
    expected = _assigned_literal(_API / "main.py", "_DEV_VARSEL_ASSETS")
    conf = (_DEMO / "nginx" / "swaps-dev.conf").read_text()
    swaps = dict(
        re.findall(r"^location = /varsel/(\S+) \{.*try_files /varsel/(\S+) =404; \}$", conf, re.MULTILINE)
    )
    assert swaps == expected, (swaps, expected)
    public = _DEMO / "avviksvarsel" / "public"
    for prd_name, dev_name in swaps.items():
        assert (public / prd_name).is_file(), prd_name
        assert (public / dev_name).is_file(), dev_name


def test_the_nginx_page_gate_covers_exactly_the_sso_pages():
    prefixes = _assigned_literal(_API / "sso.py", "PROTECTED_PREFIXES")
    pages = sorted(p.lstrip("/") for p in prefixes if not p.endswith("-api"))
    conf = (_DEMO / "nginx" / "sso-true.conf").read_text()
    gate = re.search(r"^location ~ \^/\(([\w|]+)\)\(/\|\$\) \{$", conf, re.MULTILINE)
    assert gate, "sso-true.conf has no gated location"
    assert sorted(gate.group(1).split("|")) == pages, (gate.group(1), pages)
    # The cookie the gate looks for is the one sso.py sets.
    cookie = _assigned_literal(_API / "sso.py", "_COOKIE_NAME")
    assert f"$cookie_{cookie} = \"\"" in conf, cookie


def test_the_gate_is_included_after_the_assets_and_switched_by_sso_required():
    """Regex locations match in file order: included before the assets location, the gate would
    send every bundle request of a signed-out browser to login."""
    template = (_DEMO / "nginx" / "default.conf.template").read_text()
    assets = template.index("location ~ ^/[^/]+/assets/")
    include = template.index("include /etc/nginx/smart-avvik/sso-${SSO_REQUIRED}.[c]onf;")
    assert assets < include
    dockerfile = (_DEMO / "Dockerfile").read_text()
    assert re.search(r"^ENV SSO_REQUIRED=true$", dockerfile, re.MULTILINE), "the gate must default on"
    assert "nginx/sso-true.conf" in dockerfile


def test_nginx_reads_sso_required_as_the_api_does():
    """sso.required() accepts several spellings; the template includes sso-${SSO_REQUIRED}.conf,
    which only exists for "true". sso-required.envsh reduces the value first, so a spelling the
    API reads as on can't leave the pages ungated while their APIs answer 401."""
    truthy = _assigned_literal(_API / "sso.py", "_TRUTHY")
    script = (_DEMO / "nginx" / "sso-required.envsh").read_text()
    on = re.search(r"^\s*([\w|]+)\) SSO_REQUIRED=true ;;$", script, re.MULTILINE)
    assert on, "sso-required.envsh has no case arm setting SSO_REQUIRED=true"
    assert sorted(on.group(1).split("|")) == sorted(truthy), (on.group(1), truthy)
    # Sourced only if executable, and only before the templates are rendered (20-envsubst-...).
    install = re.search(
        r"^COPY --chmod=0755 nginx/sso-required\.envsh /docker-entrypoint\.d/(\d+)-[\w.-]+\.envsh$",
        (_DEMO / "Dockerfile").read_text(),
        re.MULTILINE,
    )
    assert install and int(install.group(1)) < 20, "sso-required.envsh must run before 20-envsubst"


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
