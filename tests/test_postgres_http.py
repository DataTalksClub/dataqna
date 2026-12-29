"""Opt-in local PostgreSQL, HTTP and DynamoDB reverse-replay rehearsals."""

from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from decimal import Decimal
import json
from math import ceil
import os
from pathlib import Path
from secrets import token_bytes, token_urlsafe
from socket import socket
from socketserver import ThreadingMixIn
import subprocess
import sys
from tempfile import TemporaryDirectory
import threading
import time
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4
from wsgiref.simple_server import WSGIRequestHandler, WSGIServer, make_server

import boto3
import pytest
import requests

from dataqna import config, security, store

pytestmark = pytest.mark.skipif(
    os.environ.get("DATAQNA_TEST_POSTGRES") != "1",
    reason="set DATAQNA_TEST_POSTGRES=1 for the disposable PostgreSQL rehearsal",
)

OWNER = "host@example.invalid"
OTHER = "guest@example.invalid"
ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture(scope="module")
def postgres():
    import psycopg

    session = os.environ.get("DATAQNA_TEST_SESSION", "")
    if not session:
        pytest.fail("Set DATAQNA_TEST_SESSION to the coordination session ID")
    name = f"dataqna-rehearsal-{uuid4().hex[:12]}"
    with TemporaryDirectory(prefix=".postgres-test-", dir=ROOT) as temp:
        socket = Path(temp, "socket")
        socket.mkdir()
        socket.chmod(0o777)
        try:
            subprocess.run(
                ["docker", "run", "--detach", "--rm", "--pull=never", "--name", name,
                 "--label", f"agent.session={session}", "--network", "none",
                 "--tmpfs", "/var/lib/postgresql/data",
                 "--mount", f"type=bind,source={socket},target=/rehearsal",
                 "--env", "POSTGRES_HOST_AUTH_METHOD=trust",
                 "postgres:16-alpine",
                 "postgres", "-c", "unix_socket_directories=/run/postgresql,/rehearsal", "-c", "listen_addresses="],
                check=True, stdout=subprocess.DEVNULL, timeout=30,
            )
            root_dsn = f"host={socket} dbname=postgres user=postgres connect_timeout=2"
            deadline = time.monotonic() + 25
            while True:
                pid_one = subprocess.run(
                    ["docker", "exec", name, "cat", "/proc/1/comm"],
                    capture_output=True, text=True, timeout=5,
                )
                if pid_one.stdout.strip() == "postgres":
                    try:
                        with psycopg.connect(root_dsn, autocommit=True) as conn:
                            with conn.transaction():
                                conn.execute("CREATE ROLE dataqna_app LOGIN")
                                conn.execute("CREATE ROLE dataqna_admin LOGIN")
                        break
                    except psycopg.OperationalError:
                        pass
                if time.monotonic() >= deadline:
                    pytest.fail("Disposable PostgreSQL did not start")
                time.sleep(0.1)
            yield f"host={socket} connect_timeout=2"
        finally:
            subprocess.run(
                ["docker", "stop", "--time", "3", name], check=False,
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=15,
            )


@pytest.fixture
def database(postgres):
    import psycopg
    from psycopg import sql

    from local_runtime import migration

    name = f"qna_{uuid4().hex}"
    with psycopg.connect(f"{postgres} dbname=postgres user=postgres", autocommit=True) as root:
        root.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(name)))
    with psycopg.connect(f"{postgres} dbname={name} user=postgres", autocommit=True) as owner:
        migration.install(owner)
        owner.execute("GRANT USAGE ON SCHEMA dataqna TO dataqna_app")
        owner.execute("GRANT SELECT, INSERT, UPDATE, DELETE ON dataqna.items TO dataqna_app")
        owner.execute("GRANT SELECT ON dataqna.writer TO dataqna_app")
        owner.execute("GRANT USAGE ON SCHEMA dataqna TO dataqna_admin")
        owner.execute("GRANT SELECT ON dataqna.items, dataqna.writer TO dataqna_admin")
        yield owner, f"{postgres} dbname={name} user=dataqna_app"


class _QuietHandler(WSGIRequestHandler):
    def log_message(self, *_):
        pass


class _ThreadedServer(ThreadingMixIn, WSGIServer):
    daemon_threads = True


@contextmanager
def _origin(role, app_dsn):
    from psycopg_pool import ConnectionPool

    from local_runtime.wsgi import application

    with ConnectionPool(app_dsn, min_size=1, max_size=8, kwargs={"autocommit": True}) as pool:
        with make_server("127.0.0.1", 0, application(role, pool),
                         server_class=_ThreadedServer, handler_class=_QuietHandler) as server:
            thread = threading.Thread(target=server.serve_forever)
            thread.start()
            try:
                yield f"http://127.0.0.1:{server.server_port}"
            finally:
                server.shutdown()
                thread.join(timeout=5)


def _cookies(email):
    return {config.SESSION_COOKIE: security.new_session_token(email)}


def test_public_admin_http_isolation_and_atomic_writes(database, monkeypatch):
    from psycopg.conninfo import make_conninfo

    from local_runtime import migration

    owner, app_dsn = database
    migration.set_writer(owner, True)
    monkeypatch.setattr(security, "_secret_cache", token_bytes(32))
    host = _cookies(OWNER)
    other = _cookies(OTHER)

    admin_dsn = make_conninfo(app_dsn, user="dataqna_admin")
    with _origin("public", app_dsn) as public, _origin("admin", admin_dsn) as admin:
        def request(origin, method, path, **kwargs):
            with requests.Session() as session:
                session.trust_env = False
                return session.request(method, f"{origin}{path}", timeout=5,
                                       allow_redirects=False, **kwargs)

        def create_room():
            return request(public, "POST", "/api/v1/rooms", cookies=host, json={
                "title": "Synthetic session", "state": "open", "idempotency_key": "fixture",
            })

        for origin, invalid in ((public, "/admin"), (public, "/auth/callback"),
                                (admin, "/api/v1/rooms"), (admin, "/assets/app.css")):
            response = request(origin, "GET", invalid)
            assert response.status_code == 404
            assert response.headers["Cache-Control"] == "no-store"
        assert request(public, "GET", "/health").status_code == 200
        assert request(admin, "GET", "/admin").headers["Location"].startswith("/auth/login")
        denied = request(admin, "GET", "/auth/callback?code=fixture&state=invalid")
        assert denied.status_code == 303
        assert denied.headers["Location"] == "/auth/error"
        login = request(admin, "GET", "/auth/login?next=/admin")
        assert login.status_code == 302
        oidc_token = login.cookies[config.OIDC_COOKIE]
        query = parse_qs(urlsplit(login.headers["Location"]).query)
        pending = security.verify(oidc_token, kind="oidc")
        assert query["code_challenge_method"] == ["S256"]
        assert query["state"] == [pending["state"]]
        monkeypatch.setattr("dataqna.oidc._exchange", lambda *_: {"id_token": "fixture"})
        monkeypatch.setattr("dataqna.oidc._claims",
                            lambda _: {"email": OWNER, "nonce": pending["nonce"]})
        callback = request(admin, "GET", f"/auth/callback?code=fixture&state={pending['state']}",
                           cookies={config.OIDC_COOKIE: oidc_token})
        assert callback.status_code == 302
        assert callback.headers["Location"] == "/admin"
        assert callback.headers["Cache-Control"] == "no-store"
        cookies = callback.raw.headers.getlist("Set-Cookie")
        assert len(cookies) == 2 and all("Secure" in cookie and "HttpOnly" in cookie for cookie in cookies)

        with ThreadPoolExecutor(max_workers=2) as concurrency:
            created, retried = concurrency.map(lambda _: create_room(), range(2))
        assert sorted([created.status_code, retried.status_code]) == [200, 201]
        room = created.json()
        assert room["room_id"] == retried.json()["room_id"]
        room_id, slug = room["room_id"], room["slug"]
        room_api = f"/api/v1/rooms/{room_id}"

        host_room = request(public, "GET", f"/r/{slug}", cookies=host)
        audience = request(public, "GET", f"/r/{slug}")
        assert host_room.status_code == audience.status_code == 200
        assert host_room.headers["Cache-Control"] == audience.headers["Cache-Control"] == "no-store"
        assert f"/admin/rooms/{room_id}" in host_room.text
        assert f"/admin/rooms/{room_id}" not in audience.text
        assert "Secure" in audience.headers["Set-Cookie"]
        png = request(public, "GET", f"/r/{slug}/qr.png?size=128", cookies=host)
        assert png.content.startswith(b"\x89PNG")
        assert png.headers["Cache-Control"] == "public, max-age=3600"
        assert "Set-Cookie" not in png.headers
        asset = request(public, "GET", "/assets/dakit/fonts/inter-var.woff2")
        assert asset.content.startswith(b"wOF2")
        assert asset.headers["Cache-Control"].startswith("public,")
        head_asset = request(public, "HEAD", "/assets/dakit/fonts/inter-var.woff2")
        assert head_asset.content == b""
        assert int(head_asset.headers["Content-Length"]) == len(asset.content)

        presentation = f"/admin/rooms/{room_id}/present"
        assert request(admin, "GET", presentation, cookies=host).status_code == 200
        assert request(admin, "GET", presentation, cookies=other).status_code == 403
        assert request(public, "PATCH", room_api, cookies=other, json={"title": "Denied"}).status_code == 403

        # Auth is rechecked on API key use and on every co-host page.
        key = request(public, "POST", "/api/v1/api-keys", cookies=host,
                      json={"name": "Fixture", "room_id": room_id})
        assert key.status_code == 201
        token = key.json()["key"]
        bearer = {"Authorization": f"Bearer {token}"}
        assert request(public, "GET", room_api, headers=bearer).status_code == 200
        assert request(public, "DELETE", f"/api/v1/api-keys/{key.json()['key_id']}",
                       cookies=host).status_code == 200
        assert request(public, "GET", room_api, headers=bearer).status_code == 401

        invite = request(public, "POST", f"{room_api}/cohosts", cookies=host, json={"name": "fixture"})
        assert invite.status_code == 201
        invite_id = invite.json()["invite_id"]
        redeemed = request(public, "POST", f"/r/{slug}/cohost/fixture",
                           data={"passcode": invite.json()["passcode"]})
        assert redeemed.status_code == 302
        cohost = {config.COHOST_COOKIE: redeemed.cookies[config.COHOST_COOKIE]}
        assert request(admin, "GET", presentation, cookies=cohost).status_code == 200
        assert request(public, "DELETE", f"{room_api}/cohosts/{invite_id}", cookies=host).status_code == 200
        assert request(admin, "GET", presentation, cookies=cohost).status_code == 302

        participant = {config.PARTICIPANT_COOKIE: audience.cookies[config.PARTICIPANT_COOKIE]}
        questions = f"{room_api}/questions"
        asked = request(public, "POST", questions, cookies=participant, json={"text": "Question?"})
        assert asked.status_code == 201
        question_id = asked.json()["question_id"]
        vote = f"{questions}/{question_id}/vote"
        assert request(public, "POST", vote, cookies=participant).json()["score"] == 1
        assert request(public, "DELETE", vote, cookies=participant).json()["score"] == 0
        assert request(public, "PATCH", f"{questions}/{question_id}", cookies=host,
                       json={"status": "answered"}).status_code == 200

        listing = request(public, "GET", "/api/v1/rooms", cookies=host)
        assert [item["room_id"] for item in listing.json()["items"]] == [room_id]
        watermark = migration.set_writer(owner, False)
        assert request(public, "GET", room_api).status_code == 200
        frozen = request(public, "PATCH", room_api, cookies=host, json={"title": "Blocked"})
        assert frozen.status_code == 503
        assert frozen.headers["Retry-After"] == "1"
        assert migration.set_writer(owner, False) == watermark


def test_typed_copy_ttl_and_retryable_dynamo_reverse_replay(database, table):
    import psycopg

    from local_runtime import migration, typed_items
    from local_runtime.postgres import PostgresTable

    owner, app_dsn = database
    before = {
        "PK": "fixture#\x00", "SK": "META",
        "GSI1PK": "fixture", "GSI1SK": "order",
        "decimal": Decimal("12345678901234567890123.456789012345"),
        "raw": b"\x00\xff", "binary_set": {b"a", b"b"},
        "number_set": {Decimal("0.000000000001"), Decimal("-1E+27")},
        "string_set": {"a", "Ω"}, "null": None,
        "nested": [True, {"text": "sample\x00text", "raw": b"\x00"}],
    }
    expired = {"PK": "expired", "SK": "META", "ttl": int(time.time()) - 1}
    fresh = {"PK": "fresh", "SK": "META", "ttl": int(time.time()) + 600}
    fixtures = [before, expired, fresh]
    lines = [json.dumps({"Item": typed_items.encode(item)}) for item in fixtures]
    assert migration.import_baseline(owner, lines) == len(fixtures)
    assert migration.import_baseline(owner, lines) == len(fixtures)
    assert migration.verify_baseline(owner, lines) == len(fixtures)
    with pytest.raises(migration.ReplayConflict):
        migration.verify_baseline(owner, lines[:-1])
    with pytest.raises(psycopg.errors.UniqueViolation):
        migration.import_baseline(owner, [*lines, lines[0]])
    assert owner.execute("SELECT count(*) FROM dataqna.items").fetchone()[0] == 3
    assert owner.execute("SELECT count(*) FROM dataqna.reverse_journal").fetchone()[0] == 0

    client = boto3.client("dynamodb")
    for item in fixtures:
        client.put_item(TableName=table.name, Item=typed_items.deserialize_typed(typed_items.encode(item)))

    with psycopg.connect(app_dsn, autocommit=True) as app_conn:
        backend = PostgresTable(app_conn)
        round_trip = typed_items.encode(backend.get_item(Key=before)["Item"])
        assert typed_items.equal(round_trip, typed_items.encode(before))
        assert "missing" not in round_trip and round_trip["null"] == {"NULL": True}
        assert not backend.get_item(Key=expired)
        assert backend.get_item(Key=fresh)
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            app_conn.execute("UPDATE dataqna.writer SET enabled = true")
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            app_conn.execute("SELECT * FROM dataqna.reverse_journal")

        migration.set_writer(owner, True)
        with pytest.raises(RuntimeError, match="never opened"):
            migration.import_baseline(owner, lines)
        with pytest.raises(RuntimeError, match="Close"):
            migration.rollback_plan(owner, 0)
        app_conn.execute("SET default_transaction_isolation = 'serializable'")
        with app_conn.transaction(), store.using_table(backend):
            backend.patch(before, {"change": "final"}, (), {}, True)
            backend.put_item(Item={"PK": "new", "SK": "META", "value": "new item"})
        with pytest.raises(RuntimeError, match="drop transaction"):
            with app_conn.transaction():
                backend.put_item(Item={"PK": "uncommitted", "SK": "META"})
                raise RuntimeError("drop transaction")
        assert migration.purge_expired(owner, limit=1) == 1

    last = migration.set_writer(owner, False)
    with pytest.raises(RuntimeError, match="watermark"):
        migration.rollback_plan(owner, last + 1)
    assert len(migration.rollback_plan(owner, last)) == 3

    def dynamo_put(item):
        client.put_item(TableName=table.name, Item=typed_items.deserialize_typed(typed_items.encode(item)))

    dynamo_put({**before, "change": "conflicting source edit"})
    with pytest.raises(migration.ReplayConflict):
        migration.reverse_replay(owner, last, client, table.name)
    assert client.get_item(TableName=table.name, Key={"PK": {"S": "new"}, "SK": {"S": "META"}}).get("Item") is None
    dynamo_put(before)

    class InterruptedReplay:
        get_item = client.get_item
        delete_item = client.delete_item

        def put_item(self, **args):
            client.put_item(**args)
            raise ConnectionError("simulated lost acknowledgement")

    with pytest.raises(ConnectionError):
        migration.reverse_replay(owner, last, InterruptedReplay(), table.name)
    assert migration.reverse_replay(owner, last, client, table.name) == 1
    assert migration.reverse_replay(owner, last, client, table.name) == 0
    source_rows = client.scan(TableName=table.name)["Items"]
    assert {item["PK"]["S"] for item in source_rows} == {"fixture#\x00", "fresh", "new"}


def test_closing_fence_drains_prior_writers(database):
    import psycopg

    from local_runtime import migration
    from local_runtime.postgres import PostgresTable

    owner, app_dsn = database
    migration.set_writer(owner, True)
    ready = threading.Event()

    def close_fence():
        with psycopg.connect(owner.info.dsn, autocommit=True) as fence_owner:
            ready.set()
            return migration.set_writer(fence_owner, False)

    with ThreadPoolExecutor(max_workers=1) as threads:
        with psycopg.connect(app_dsn, autocommit=True) as app_conn:
            backend = PostgresTable(app_conn)
            with app_conn.transaction():
                app_conn.execute("SET TRANSACTION ISOLATION LEVEL SERIALIZABLE")
                backend.put_item(Item={"PK": "fixture", "SK": "META"})
                fence = threads.submit(close_fence)
                assert ready.wait(2)
                with pytest.raises(TimeoutError):
                    fence.result(timeout=0.1)
            assert fence.result(timeout=5) == 1
            with pytest.raises(psycopg.Error) as fenced:
                backend.put_item(Item={"PK": "too-late", "SK": "META"})
            assert fenced.value.sqlstate == "DQ001"
    assert len(migration.rollback_plan(owner, 1)) == 1


@contextmanager
def _gunicorn_origin(role, dsn, secret, *, threads=2):
    from psycopg.conninfo import make_conninfo

    env = dict(os.environ, DATAQNA_ROLE=role, SITE_URL="https://qna.example.invalid",
               SESSION_SECRET=secret, ROOT_ADMIN=OWNER, PYTHONPATH="src:.")
    if role == "admin":
        dsn = make_conninfo(dsn, user="dataqna_admin")
        env.update(AUTH_BASE_URL="https://auth.example.invalid", AUTH_CLIENT_ID="fixture",
                   AUTH_ISSUER="https://issuer.example.invalid",
                   AUTH_JWKS_URL="https://issuer.example.invalid/.well-known/jwks.json")
    else:
        for name in ("AUTH_CLIENT_ID", "AUTH_ISSUER", "AUTH_JWKS_URL"):
            env.pop(name, None)
    env.pop("GUNICORN_CMD_ARGS", None)
    env["DATABASE_URL"] = dsn
    with socket() as listener:
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]
        fd = listener.fileno()
        process = subprocess.Popen(
            [sys.executable, "-m", "gunicorn", "--bind", f"fd://{fd}", "--threads", str(threads),
             "--no-control-socket", "--worker-tmp-dir", "/tmp", "--graceful-timeout", "2",
             "local_runtime.wsgi:create_app()"],
            cwd=ROOT, env=env, pass_fds=(fd,), stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        try:
            yield f"http://127.0.0.1:{port}"
        finally:
            process.terminate()
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=5)


def _await_health(probe):
    for _ in range(10):
        try:
            if probe().status_code == 200:
                return
        except requests.RequestException:
            pass
        time.sleep(0.1)
    pytest.fail("Gunicorn origin did not report healthy")


@pytest.mark.parametrize("role, path, status", [("public", "/", 200), ("admin", "/admin", 302)])
def test_gunicorn_factory(database, role, path, status):
    _, dsn = database
    with _gunicorn_origin(role, dsn, token_urlsafe(32)) as origin, requests.Session() as session:
        session.trust_env = False
        _await_health(lambda: session.get(f"{origin}/health", timeout=1))
        response = session.get(f"{origin}{path}", timeout=5, allow_redirects=False)
        assert response.status_code == status
        assert response.headers["Cache-Control"] == "no-store"
        if role == "public":
            response = session.post(f"{origin}/api/v1/rooms",
                                    json={"title": "Anonymous fixture"}, timeout=5)
            assert response.status_code == 401


def _latency(samples):
    ordered = sorted(samples)
    return {f"p{p}_ms": round(ordered[ceil(len(ordered) * p / 100) - 1] * 1000, 2)
            for p in (50, 95, 99)}


@pytest.mark.skipif(os.environ.get("DATAQNA_TEST_LOAD") != "1", reason="opt-in bounded load")
def test_bounded_synthetic_load(database, monkeypatch):
    from local_runtime import migration
    from local_runtime.postgres import PostgresTable

    clients, rounds, request_cap = 4, 2, 120
    owner, dsn = database
    migration.set_writer(owner, True)
    secret = token_urlsafe(32)
    monkeypatch.setattr(security, "_secret_cache", secret.encode())
    host = _cookies(OWNER)
    anchor_cookie = {config.PARTICIPANT_COOKIE: security.new_participant_token()}
    attempted = 0
    lock = threading.Lock()
    results = defaultdict(list)
    status_counts = Counter()
    start = threading.Barrier(clients + 1)

    def send(session, origin, method, path, *, route=None, status=200, cache="no-store", **kwargs):
        nonlocal attempted
        with lock:
            if attempted >= request_cap:
                raise RuntimeError("Synthetic request budget exhausted")
            attempted += 1
        cookies = kwargs.pop("cookies", None)
        if cookies:
            kwargs["headers"] = {
                **kwargs.get("headers", {}),
                "Cookie": "; ".join(f"{name}={value}" for name, value in cookies.items()),
            }
        before = time.perf_counter()
        response = session.request(method, origin + path, allow_redirects=False, timeout=3, **kwargs)
        elapsed = time.perf_counter() - before
        if status is not None:
            assert response.status_code == status, (route, response.status_code)
            assert response.headers["Cache-Control"].startswith(cache)
        if route:
            with lock:
                results[route].append(elapsed)
                status_counts[response.status_code] += 1
        return response

    def question_view(response, question_id):
        return next(item for item in response.json()["items"] if item["question_id"] == question_id)

    with (
        _gunicorn_origin("public", dsn, secret, threads=clients) as public,
        _gunicorn_origin("admin", dsn, secret, threads=clients) as admin,
        requests.Session() as setup,
    ):
        setup.trust_env = False
        for origin in (public, admin):
            _await_health(lambda: send(setup, origin, "GET", "/health", status=None))

        created = send(setup, public, "POST", "/api/v1/rooms", status=201, cookies=host,
                       json={"title": "Synthetic load room", "state": "open"})
        room_id, slug = created.json()["room_id"], created.json()["slug"]
        questions = f"/api/v1/rooms/{room_id}/questions"
        presentation = f"/admin/rooms/{room_id}/present"
        anchor = send(setup, public, "POST", questions, status=201, cookies=anchor_cookie,
                      json={"text": "Shared synthetic voting fixture"}).json()["question_id"]
        vote = f"{questions}/{anchor}/vote"
        refused = send(setup, admin, "GET", presentation, status=302)
        assert refused.headers["Location"].startswith("/auth/login")
        send(setup, public, "GET", questions, status=401,
             headers={"Authorization": "Bearer synthetic-invalid"})

        def client(index):
            is_host = index == 0
            identity = host if is_host else _cookies(OTHER)
            participant = {config.PARTICIPANT_COOKIE: security.new_participant_token()}
            with requests.Session() as session:
                session.trust_env = False
                start.wait(timeout=5)
                for _ in range(rounds):
                    room = send(session, public, "GET", f"/r/{slug}", route="public.room",
                                cookies={**identity, **participant})
                    assert (presentation in room.text) == is_host
                    cast = send(session, public, "POST", vote, route="public.vote_add",
                                cookies=participant).json()
                    assert cast["voted"] and 2 <= cast["score"] <= clients + 1
                    listing = send(session, public, "GET", questions, route="public.questions",
                                   cookies=participant)
                    assert question_view(listing, anchor)["voted"] is True
                    send(session, admin, "GET", presentation, cookies=identity,
                         route="admin.present", status=200 if is_host else 403)
                    asset = send(session, public, "GET", "/assets/app.css", route="public.asset",
                                 cache="public,")
                    assert "Set-Cookie" not in asset.headers
                    qr = send(session, public, "GET", f"/r/{slug}/qr.svg", route="public.qr",
                              cache="public,")
                    assert qr.headers["Content-Type"] == "image/svg+xml"
                    assert "Set-Cookie" not in qr.headers
                    withdrew = send(session, public, "DELETE", vote, route="public.vote_remove",
                                    cookies=participant).json()
                    assert not withdrew["voted"] and 1 <= withdrew["score"] <= clients
                    listing = send(session, public, "GET", questions, route="public.questions",
                                   cookies=participant)
                    assert question_view(listing, anchor)["voted"] is False
                    if index % 2:
                        send(session, public, "GET", presentation, route="public.wrong_origin", status=404)
                    else:
                        send(session, admin, "GET", questions, route="admin.wrong_origin", status=404)
                asked = send(session, public, "POST", questions, route="public.ask", status=201,
                             json={"text": f"Synthetic concurrent question {index}"}, cookies=participant)
                return asked.json()["question_id"], participant

        with ThreadPoolExecutor(max_workers=clients) as executor:
            workers = [executor.submit(client, index) for index in range(clients)]
            before = time.perf_counter()
            start.wait(timeout=5)
            posted = [worker.result(timeout=30) for worker in workers]
            elapsed = time.perf_counter() - before

        anchored = send(setup, public, "GET", questions, cookies=anchor_cookie)
        assert anchored.json()["counts"]["visible"] == clients + 1
        assert {item["question_id"] for item in anchored.json()["items"]} == {
            anchor, *(question_id for question_id, _ in posted)
        }
        assert question_view(anchored, anchor)["score"] == 1
        assert question_view(anchored, anchor)["voted"] is True
        validator = {"If-None-Match": anchored.headers["ETag"]}
        same = send(setup, public, "GET", questions, cookies=anchor_cookie,
                    headers=validator, status=304)
        assert not same.content and "Content-Length" not in same.headers
        other = send(setup, public, "GET", questions, cookies=posted[0][1])
        assert question_view(other, anchor)["voted"] is False
        assert other.headers["ETag"] != validator["If-None-Match"]
        other_conditional = send(setup, public, "GET", questions, cookies=posted[0][1],
                                 headers=validator)
        assert other_conditional.headers["ETag"] == other.headers["ETag"]

    persisted = PostgresTable(owner)
    room = persisted.get_item(Key={"PK": f"ROOM#{room_id}", "SK": "META"})["Item"]
    assert room["q_total"] == clients + 1
    assert persisted.get_item(Key={
        "PK": f"ROOM#{room_id}", "SK": f"Q#{anchor}",
    })["Item"]["score"] == 1
    samples = [seconds for route_samples in results.values() for seconds in route_samples]
    assert len(samples) == clients * (rounds * 9 + 1)
    print(json.dumps({
        "clients": clients, "rounds": rounds, "request_cap": request_cap,
        "requests_including_setup_and_verification": attempted,
        "measured_requests": len(samples), "elapsed_seconds": round(elapsed, 3),
        "latency": _latency(samples), "statuses": dict(sorted(status_counts.items())),
        "routes": {route: {"requests": len(times), **_latency(times)}
                   for route, times in sorted(results.items())},
    }, sort_keys=True))
