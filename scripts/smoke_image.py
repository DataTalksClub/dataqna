"""Exercise a loaded DataQnA image with disposable PostgreSQL on a private network."""

import argparse
from contextlib import ExitStack
import json
import os
import secrets
import signal
import subprocess
import time
from uuid import uuid4

POSTGRES = "postgres:16.15-alpine@sha256:aa6cb33cf4c19c765cefcf48d96176258800870a9a1e930ad126200f9d825139"
SNAPSHOT = '{"Item":{"PK":{"S":"IMAGE-SMOKE"},"SK":{"S":"IMAGE-SMOKE"},"value":{"N":"1.01"}}}\n'
LOCKDOWN = [
    "--read-only", "--tmpfs", "/tmp:rw,noexec,nosuid,nodev,size=16m",
    "--cap-drop=ALL", "--security-opt=no-new-privileges",
]

PROBE = """
import http.client
import json
import os
from pathlib import Path
import time

import psycopg
from dataqna import config, security
from public_handler import ASSETS

role = os.environ["DATAQNA_ROLE"]
assert os.geteuid() == 65532
assert {path.name for path in Path("/app").iterdir()} == {"src", "local_runtime"}
assert all((Path("/app/src/web") / asset).is_file() for asset in ASSETS)
assert Path("/app/src/web/dakit/fonts/LICENSE.md").is_file()

def request(path, headers=None):
    connection = http.client.HTTPConnection("127.0.0.1", 8080, timeout=4)
    try:
        connection.request("GET", path, headers=headers or {})
        response = connection.getresponse()
        return response.status, response.getheader("Cache-Control"), response.read()
    finally:
        connection.close()

for attempt in range(25):
    try:
        health = request("/health")
        if health[0] == 200:
            break
    except OSError:
        pass
    time.sleep(0.5)
else:
    raise RuntimeError("Origin did not become ready")
assert health[1] == "no-store" and json.loads(health[2]) == {"status": "ok"}

with psycopg.connect(os.environ["DATABASE_URL"]) as conn:
    user, items, item_write, writer_read, writer_write, journal_read = conn.execute('''
        SELECT current_user,
               has_table_privilege('dataqna.items', 'SELECT'),
               has_table_privilege('dataqna.items', 'INSERT, UPDATE, DELETE, TRUNCATE'),
               has_table_privilege('dataqna.writer', 'SELECT'),
               has_table_privilege('dataqna.writer', 'INSERT, UPDATE, DELETE, TRUNCATE'),
               has_table_privilege('dataqna.reverse_journal', 'SELECT')
    ''').fetchone()
    assert user == {"public": "dataqna_app", "admin": "dataqna_admin"}[role]
    assert items and writer_read and not (item_write or writer_write or journal_read)
    assert conn.execute("SELECT rolconnlimit FROM pg_roles WHERE rolname = current_user").fetchone() == (5,)
    assert conn.execute("SELECT count(*) FROM dataqna.items").fetchone() == (1,)
    assert conn.execute("SELECT enabled FROM dataqna.writer").fetchone() == (False,)

if role == "public":
    assert request("/")[:2] == (200, "no-store")
    css = request("/assets/app.css")
    assert css[0] == 200 and css[1].startswith("public") and css[2]
    assert request("/admin")[:2] == (404, "no-store")
else:
    assert request("/admin")[:2] == (302, "no-store")
    token = security.new_session_token("canary@example.invalid")
    assert request("/admin", {"Cookie": f"{config.SESSION_COOKIE}={token}"})[:2] == (200, "no-store")
    assert request("/api/v1/rooms")[:2] == (404, "no-store")
"""

CHECK_WRITE = """
import os
import sys

import psycopg

with psycopg.connect(os.environ["DATABASE_URL"], autocommit=True) as conn:
    try:
        conn.execute("SELECT enabled FROM dataqna.writer FOR SHARE")
    except psycopg.errors.InsufficientPrivilege:
        pass
    else:
        raise AssertionError("The runtime login should not lock the writer row directly")
    try:
        result = conn.execute("UPDATE dataqna.items SET expires_at = expires_at")
    except psycopg.Error as error:
        assert sys.argv[1] == "closed" and error.sqlstate == "DQ001"
    else:
        assert sys.argv[1] == "open" and result.rowcount == 1
"""


def docker(*args, stdin=None, env=None, check=True, timeout=40):
    # Some tools include connection arguments in error diagnostics. Emit only
    # our step name and error class, keeping child stdout and stderr private.
    return subprocess.run(
        ["docker", *args], input=stdin, env=env, check=check, timeout=timeout,
        text=True, capture_output=True,
    )


def run_image(options):
    label = f"agent.session={options.session}"
    prefix = f"dataqna-image-{uuid4().hex[:12]}"
    db = f"{prefix}-db"
    image = options.image
    stage = "image metadata"
    try:
        metadata = json.loads(docker("image", "inspect", image).stdout)[0]
        config = metadata["Config"]
        labels = config.get("Labels") or {}
        assert labels["org.opencontainers.image.source"] == options.source
        assert labels["org.opencontainers.image.revision"] == options.revision
        assert config["User"] == "65532:65532"
        assert not any(key.startswith(("AWS_", "AUTH_", "SESSION_SECRET", "DATABASE_URL"))
                       for key in config["Env"])
        image = metadata["Id"]

        with ExitStack() as cleanup:
            def container(name, *args, **kwargs):
                cleanup.callback(docker, "stop", "--time", "2", name, check=False)
                return docker("run", "--rm", "--pull=never", "--label", label,
                              "--name", name, "--network", prefix, *args, **kwargs).stdout.strip()

            def sql(command, *, database="postgres", role="postgres"):
                return docker("exec", "-i", db, "psql", "-Xq", "-v", "ON_ERROR_STOP=1",
                              "-U", role, "-d", database, stdin=command).stdout

            def app_env(role):
                return dict(os.environ, DATABASE_URL=f"postgresql://{role}:{passwords[role]}@{db}/dataqna"
                            "?connect_timeout=3")

            def command(role, step, *args, stdin=None):
                return container(f"{prefix}-{step}", "-i", *LOCKDOWN, "-e", "DATABASE_URL",
                                 image, "python", *args, stdin=stdin, env=app_env(role))

            def migration(step, *args, expected, stdin=None):
                assert command("dataqna_owner", step, "-m", "local_runtime", *args,
                               stdin=stdin) == expected

            stage = "private PostgreSQL startup"
            docker("pull", POSTGRES, timeout=180)
            cleanup.callback(docker, "network", "rm", prefix, check=False)
            docker("network", "create", "--internal", "--label", label, prefix)
            passwords = {role: secrets.token_hex(24) for role in
                         ("postgres", "dataqna_owner", "dataqna_app", "dataqna_admin")}
            container(db, "-d", "--tmpfs", "/var/lib/postgresql/data",
                      "-e", "POSTGRES_PASSWORD", POSTGRES,
                      env=dict(os.environ, POSTGRES_PASSWORD=passwords["postgres"]))
            for attempt in range(30):
                # The entrypoint briefly starts a socket-only server as a child.
                process = docker("exec", db, "cat", "/proc/1/comm", check=False)
                ready = docker("exec", db, "pg_isready", "-q", "-U", "postgres", check=False)
                if process.stdout.strip() == "postgres" and ready.returncode == 0:
                    break
                time.sleep(0.5)
            else:
                raise RuntimeError("Database did not become ready")

            stage = "migration and restricted grants"
            sql(f"""
                CREATE ROLE dataqna_owner LOGIN PASSWORD '{passwords["dataqna_owner"]}';
                CREATE ROLE dataqna_app LOGIN CONNECTION LIMIT 5 PASSWORD '{passwords["dataqna_app"]}';
                CREATE ROLE dataqna_admin LOGIN CONNECTION LIMIT 5 PASSWORD '{passwords["dataqna_admin"]}';
                CREATE DATABASE dataqna OWNER dataqna_owner;
                REVOKE ALL ON DATABASE dataqna FROM PUBLIC;
                GRANT CONNECT ON DATABASE dataqna TO dataqna_app, dataqna_admin;
            """)
            migration("init", "init", expected="Schema ready")
            migration("copy", "copy", expected="Copied rows 1", stdin=SNAPSHOT)
            migration("verify-copy", "verify-copy", expected="Verified rows 1", stdin=SNAPSHOT)
            sql("""
                GRANT USAGE ON SCHEMA dataqna TO dataqna_app, dataqna_admin;
                GRANT SELECT ON dataqna.items, dataqna.writer TO dataqna_app, dataqna_admin;
            """, database="dataqna", role="dataqna_owner")
            print("Migration init, copy and verify-copy passed", flush=True)

            stage = "public and admin containers"
            session_secret = secrets.token_hex(32)
            for origin, role in (("public", "dataqna_app"), ("admin", "dataqna_admin")):
                name = f"{prefix}-{origin}"
                env = dict(app_env(role), SESSION_SECRET=session_secret)
                container(name, "-d", *LOCKDOWN, "-e", "DATABASE_URL", "-e", "SESSION_SECRET",
                          "-e", f"DATAQNA_ROLE={origin}", "-e", "SITE_URL=https://canary.example.invalid",
                          "-e", "ROOT_ADMIN=canary@example.invalid", image, env=env)
                assert docker("port", name).stdout == ""
                docker("exec", "-i", name, "python", "-", stdin=PROBE)
            print("Both read-only origins passed health, route and privilege checks", flush=True)

            stage = "restricted app writes and writer fence"
            sql("GRANT INSERT, UPDATE, DELETE ON dataqna.items TO dataqna_app;",
                database="dataqna", role="dataqna_owner")
            command("dataqna_app", "write-closed", "-", "closed", stdin=CHECK_WRITE)
            migration("open", "fence", "open", expected="Journal watermark 0")
            command("dataqna_app", "write-open", "-", "open", stdin=CHECK_WRITE)
            migration("purge", "purge", "--limit", "1", expected="Expired rows purged 0")
            migration("close", "fence", "close", expected="Journal watermark 1")
            migration("watermark", "verify-watermark", "1", expected="Journal keys at watermark 1")
            print("Restricted app writes respected the fence and produced the expected journal", flush=True)
    except Exception as error:
        raise SystemExit(f"DataQnA image check failed at {stage} ({type(error).__name__})") from None


def main():
    if not __debug__:
        raise SystemExit("Run the image verification with Python assertions enabled")
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("image", help="already loaded image")
    parser.add_argument("--source", required=True, help="expected OCI source URL")
    parser.add_argument("--revision", required=True, help="expected OCI revision")
    parser.add_argument("--session", required=True, help="coordination label for disposable resources")
    options = parser.parse_args()

    def cancel(*_):
        raise SystemExit("DataQnA image check interrupted")

    signal.signal(signal.SIGTERM, cancel)
    run_image(options)


if __name__ == "__main__":
    main()
