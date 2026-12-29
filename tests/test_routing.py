"""Routing: a page the app renders must be reachable through API Gateway.

Handler tests call `lambda_handler` directly, so they pass whether or not the
gateway would ever hand the request over. The co-host passcode gate shipped
that way once — the page rendered, the form posted, and API Gateway answered
`{"message": "Not Found"}` because `/r/{proxy+}` was declared GET-only.
"""

import pathlib
import re
from wsgiref.util import setup_testing_defaults

import pytest

import public_handler
from dataqna import render, rooms

ROOT = pathlib.Path(__file__).resolve().parent.parent
TEMPLATE = ROOT / "template.yaml"

# The intrinsic tags (!Ref) make the template unloadable by a plain YAML
# parser, and the routes are one-line flow mappings, so read them as text.
ROUTE = re.compile(r"Path:\s*'?([^,']+)'?\s*,\s*Method:\s*(\w+)")

FORM = re.compile(r'<form[^>]*method="POST"[^>]*action="([^"]+)"', re.IGNORECASE)


def routes():
    return [(path, method) for path, method in ROUTE.findall(TEMPLATE.read_text())]


def matches(route, path):
    """API Gateway greedy proxy matching: `/r/{proxy+}` covers `/r/anything/at/all`."""
    if route.endswith("/{proxy+}"):
        return path.startswith(route[: -len("{proxy+}")])
    return route == path


def accepts_post(path):
    return any(
        method in ("POST", "ANY") and matches(route, path) for route, method in routes()
    )


def test_the_template_declares_routes_at_all():
    """A regex that silently stops matching would make every check below vacuous."""
    assert len(routes()) >= 8


def test_every_rendered_form_posts_to_a_declared_route():
    room = {"room_id": "01K3", "slug": "tonight", "title": "Tonight", "state": "open"}
    pages = [render.cohost_page(room, name="ivan")]

    actions = [action for page in pages for action in FORM.findall(page["body"])]
    assert actions, "no POST forms found — the extraction broke, not the routing"
    for action in actions:
        assert accepts_post(action), f"nothing in template.yaml accepts POST {action}"


def test_room_pages_accept_post():
    """The co-host gate lives under /r/, so that route cannot be GET-only."""
    assert accepts_post("/r/tonight/cohost/ivan")


@pytest.mark.parametrize("method", ["GET", "HEAD"])
@pytest.mark.parametrize("trailing_slash", ["", "/"])
def test_mediagen_room_redirects_to_the_native_series_room(method, trailing_slash):
    response = public_handler.lambda_handler(
        {
            "rawPath": f"/r/production-ai-agents-for-generative-media{trailing_slash}",
            "requestContext": {"http": {"method": method}},
            "rawQueryString": "next=https://example.com/",
        },
        None,
    )

    assert response["statusCode"] == 302
    assert response["headers"]["location"] == (
        "https://datatalks.club/events/series/qna/d57bdb7e-c833-4609-8766-1796d17e8c89/"
    )
    assert response["headers"]["cache-control"] == "no-store"


def test_other_rooms_keep_their_own_page(table):
    rooms.create({"title": "Office hours", "slug": "other-room", "state": "open"}, "alexey@datatalks.club")

    response = public_handler.lambda_handler({"rawPath": "/r/other-room"}, None)

    assert response["statusCode"] == 200
    assert "Office hours" in response["body"]


@pytest.mark.parametrize(
    ("role", "method", "request_headers", "cache_control"),
    [
        ("public", "GET", {}, None),
        ("public", "HEAD", {}, None),
        ("public", "GET", {"HTTP_COOKIE": "session=test"}, "no-store"),
        ("public", "GET", {"HTTP_AUTHORIZATION": "Bearer test"}, "no-store"),
        ("public", "POST", {}, "no-store"),
        ("admin", "GET", {}, "no-store"),
    ],
)
def test_missing_static_asset_cache_policy(role, method, request_headers, cache_control):
    pytest.importorskip("psycopg")
    pytest.importorskip("psycopg_pool")
    from local_runtime.wsgi import application

    environ = {
        "REQUEST_METHOD": method,
        "PATH_INFO": "/assets/does-not-exist.css",
        **request_headers,
    }
    setup_testing_defaults(environ)
    response = {}

    def start_response(status, headers):
        response.update(status=status, headers={key.lower(): value for key, value in headers})

    body = b"".join(application(role, pool=None)(environ, start_response))

    assert response["status"] == "404 Not Found"
    assert response["headers"]["content-type"] == "text/plain; charset=utf-8"
    assert response["headers"].get("cache-control") == cache_control
    assert "set-cookie" not in response["headers"]
    assert body == (b"" if method == "HEAD" else b"Not found")
