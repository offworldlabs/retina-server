"""The app vhost serves the console at its root.

Asserted on the RENDERED config: `location /` and the regex cache locations
arrive through spa.conf, so location precedence only exists after expansion.
"""

from __future__ import annotations

import re

import pytest

from routes.auth import router as auth_router
from tests.nginx_helpers import REPO, VALUES, locations, render, servers


@pytest.fixture(scope="module")
def app_vhost() -> str:
    rendered = render()
    start = rendered.index(f"server_name {VALUES['HOST_APP']};")
    end = rendered.find("\nserver {", start)
    return rendered[start : end if end != -1 else len(rendered)]


def test_the_console_is_the_root(app_vhost):
    assert "root /app/dashboard/dist;" in app_vhost
    assert "root /app/frontend/dist" not in app_vhost


def test_nothing_is_served_from_the_old_mount(app_vhost):
    assert "dist-dash" not in app_vhost
    assert "alias" not in app_vhost


def test_data_is_the_consoles_own_page(app_vhost):
    """An exact `location = /data` outranks everything and would bounce the
    console's own Data Explorer on every direct load, reload and shared link."""
    assert "location = /data" not in app_vhost


def test_app_link_files_go_to_the_backend(app_vhost):
    """Left to spa.conf they answer 200 with index.html, which a phone reads as a broken association."""
    served = {header.strip(): body for header, body in locations(app_vhost)}
    for path in ("/.well-known/apple-app-site-association", "/.well-known/assetlinks.json"):
        assert "proxy_pass http://127.0.0.1:8000;" in served.get(f"location = {path}", "")


def test_no_vhost_serves_the_deleted_map():
    """frontend/ is gone, so a root or alias into its dist is a 404 site."""
    assert "/app/frontend/dist" not in render()


def test_websocket_locations_log_without_the_query_string():
    """API keys travel as `?apikey=` on websocket URLs; the format they log with
    must carry the path but none of the variables that hold the query."""
    rendered = render()
    assert rendered.count("location /ws/ {") == 4
    for header, body in locations(rendered):
        if header.strip() == "location /ws/":
            assert "access_log /var/log/nginx/access.log path_only;" in body

    security = (REPO / "deploy" / "nginx-security.conf").read_text()
    fmt = re.search(r"log_format path_only ([^;]*);", security).group(1)
    assert '"$request_method $uri $server_protocol"' in fmt
    assert not re.search(r"\$request\b(?!_)|\$request_uri|\$args|\$arg_|\$query_string|\$is_args", fmt)


@pytest.mark.parametrize("tls", ["true", "false"])
def test_every_server_block_logs_with_the_masked_format(tls):
    """A block without an access_log takes the `combined` one of the image's nginx.conf."""
    for server in servers(render({**VALUES, "TLS_ENABLED": tls})):
        logs = re.findall(r"^( *)access_log /var/log/nginx/access.log (\w+);$", server, re.MULTILINE)
        sockets = [(" " * 8, "path_only")] * server.count("location /ws/ {")
        assert logs == [(" " * 4, "masked"), *sockets], server.splitlines()[:6]


def test_the_part_of_an_address_that_signs_somebody_in_is_masked():
    """The two maps' pattern, read with `re`. The word here is short, so that the
    path or the name before it is what masks it."""
    security = (REPO / "deploy" / "nginx-security.conf").read_text()
    maps = dict(re.findall(r'^map (\$\w+) \$logged_\w+ \{.*?"~\*(.*?)"\n', security, re.MULTILINE | re.DOTALL))
    assert maps["$request"] == maps["$http_referer"]

    def logged(line: str) -> str:
        found = re.match(maps["$request"], line, re.IGNORECASE)
        return f"{found[1]}[masked]" if found else line

    console = re.findall(r'path="(/[^"]*):token"', (REPO / "dashboard" / "src" / "App.tsx").read_text())
    paths = console + [r.path.removesuffix("{token}") for r in auth_router.routes if r.path.endswith("{token}")]
    assert len(paths) >= 6
    for path in [
        *paths,
        "/auth/link%2F",
        "//auth//claim/",
        "/AUTH/Email/",
        "/auth/me/../link/",
        "/v1/aircraft?apikey=",
        "/link/",
        "/api/link/",
    ]:
        assert logged(f"GET {path}made-up HTTP/1.1") == f"GET {path}[masked]"
    assert logged("GET /%61uth/l%69nk/made-up HTTP/1.1") == "GET /[masked]"
    for path in (
        "/api/auth/claim/consume",
        "/api/auth/magic-link/code",
        "/v1/nodes/link/poll",
        "/v1/nodes/link/register",
        "/api/auth/me/claims/nde1/resend",
        "/login?next=/nodes/nde1",
        "/a%2Fb?q=%D0%BA",
    ):
        assert logged(f"POST {path} HTTP/1.1") == f"POST {path} HTTP/1.1"


def test_the_error_log_quotes_no_address_with_a_token_or_a_key():
    """It has no format to mask with, so the locations those addresses reach write none."""
    rendered = render()
    quiet = [
        header.split()[-1]
        for header, body in locations(rendered)
        if "error_log /var/log/nginx/error.log emerg;" in body
    ]
    everywhere = ["/api/link/", "/ws/"] * 4 + ["/api/auth/", "/auth/", "/link/"] * 3
    assert sorted(quiet) == sorted([*everywhere, "^/api/auth/(?!me/)[^/]+/"])
