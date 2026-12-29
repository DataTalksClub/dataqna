"""HTTP origins for the existing public and admin handlers."""

import base64
import ipaddress
import logging
import os
import random
import time
from http import HTTPStatus
from urllib.parse import parse_qsl

import psycopg
from psycopg_pool import ConnectionPool, PoolTimeout

import admin_handler
import public_handler
from dataqna import http, store

from .postgres import PostgresTable

LOG = logging.getLogger(__name__)
MAX_BODY = 10 * 1024 * 1024
RETRIES = 6


def _route(path, method, role):
    if path == "/health":
        return method in ("GET", "HEAD")
    if role == "admin":
        return method in ("GET", "HEAD") and (
            path == "/admin" or path.startswith(("/admin/", "/auth/"))
        )
    if path.startswith(("/r/", "/api/v1/")):
        return True
    return method in ("GET", "HEAD") and (
        path in ("/", "/live") or path.startswith("/assets/")
    )


def _client_ip(environ, trusted_proxies):
    try:
        peer = ipaddress.ip_address(environ.get("REMOTE_ADDR", ""))
    except ValueError:
        return ""
    if any(peer in network for network in trusted_proxies):
        # The immediate trusted edge overwrites this header with one address.
        forwarded = environ.get("HTTP_X_FORWARDED_FOR", "")
        try:
            return str(ipaddress.ip_address(forwarded))
        except ValueError:
            pass
    return str(peer)


def _event(environ, path, method, trusted_proxies):
    try:
        length = int(environ.get("CONTENT_LENGTH") or "0")
    except ValueError:
        length = -1
    if length < 0:
        raise http.HttpError(400, "invalid_body", "Invalid request length.")
    if length > MAX_BODY:
        raise http.HttpError(413, "body_too_large", "Request body is too large.")
    if environ.get("wsgi.input_terminated"):
        # Gunicorn supports dechunked input. Bound the read when there is no
        # Content-Length, and never wait for EOF on a generic WSGI server.
        body = environ["wsgi.input"].read(MAX_BODY + 1)
    else:
        body = environ["wsgi.input"].read(length) if length else b""
    if len(body) > MAX_BODY:
        raise http.HttpError(413, "body_too_large", "Request body is too large.")
    query = {}
    for key, value in parse_qsl(environ.get("QUERY_STRING", ""), keep_blank_values=True):
        query[key] = f"{query[key]},{value}" if key in query else value
    headers = {
        key[5:].replace("_", "-").lower(): value
        for key, value in environ.items() if key.startswith("HTTP_")
    }
    if environ.get("CONTENT_TYPE"):
        headers["content-type"] = environ["CONTENT_TYPE"]
    return {
        "rawPath": path,
        "queryStringParameters": query,
        "headers": headers,
        "body": base64.b64encode(body).decode("ascii"),
        "isBase64Encoded": True,
        "requestContext": {"http": {"method": method, "sourceIp": _client_ip(environ, trusted_proxies)}},
    }


def _emit(start_response, result, public_cacheable, head, *, anonymous_asset):
    status = result["statusCode"]
    headers = dict(result.get("headers", {}))
    cookies = result.get("cookies", ())
    public_success = (public_cacheable and status == 200 and not cookies
                      and headers.get("cache-control", "").startswith("public,"))
    public_asset_miss = (anonymous_asset and status == 404 and not cookies
                         and not any(name.lower() == "set-cookie" for name in headers))
    if not (public_success or public_asset_miss):
        headers["cache-control"] = "no-store"
    body = result.get("body", "")
    body = base64.b64decode(body) if result.get("isBase64Encoded") else body.encode("utf-8")
    if status not in (204, 304):
        headers["content-length"] = str(len(body))
    wire_headers = list(headers.items()) + [("Set-Cookie", cookie) for cookie in cookies]
    start_response(f"{status} {HTTPStatus(status).phrase}", wire_headers)
    return [b"" if head or status in (204, 304) else body]


def _unavailable():
    return http.json_response(503, {"error": {"code": "unavailable", "message": "Try again shortly."}},
                              headers={"retry-after": "1"})


def _dispatch(pool, handler, event, *, read_only):
    isolation = "SET TRANSACTION ISOLATION LEVEL SERIALIZABLE"
    if read_only:
        isolation += " READ ONLY"
    for attempt in range(RETRIES):
        try:
            with pool.connection() as conn, conn.transaction():
                conn.execute(isolation)
                with store.using_table(PostgresTable(conn)):
                    result = handler(event, None)
                if result["statusCode"] >= 500:
                    raise RuntimeError("DataQnA handler returned a server error")
                return result
        except (psycopg.errors.SerializationFailure, psycopg.errors.DeadlockDetected):
            if attempt + 1 == RETRIES:
                return _unavailable()
            time.sleep(random.uniform(0, min(0.1, 0.01 * (2 ** attempt))))
        except (psycopg.OperationalError, PoolTimeout):
            return _unavailable()
        except Exception as error:
            if getattr(error, "sqlstate", None) == "DQ001":
                return _unavailable()
            LOG.error("DataQnA request failed (%s)", type(error).__name__)
            return http.json_response(500, {"error": {"code": "internal_error",
                                                     "message": "Unexpected error."}})


def application(role, pool, trusted_proxies=()):
    if role not in ("public", "admin"):
        raise ValueError("DATAQNA_ROLE must be public or admin")
    handler = public_handler.lambda_handler if role == "public" else admin_handler.lambda_handler

    def serve(environ, start_response):
        method = environ["REQUEST_METHOD"].upper()
        raw_uri = environ.get("RAW_URI")
        path = raw_uri.split("?", 1)[0] if raw_uri else environ.get("PATH_INFO", "/")
        public_read = role == "public" and method in ("GET", "HEAD")
        public_asset = public_read and path.startswith("/assets/")
        cacheable = public_asset or (
            public_read and path.startswith("/r/") and path.endswith(("/qr.png", "/qr.svg"))
        )
        anonymous_asset = (public_asset and "HTTP_COOKIE" not in environ
                           and "HTTP_AUTHORIZATION" not in environ)
        if not _route(path, method, role):
            result = http.response(404, "Not found")
        else:
            try:
                event = _event(environ, path, method, trusted_proxies)
                if path == "/health":
                    with pool.connection() as conn:
                        conn.execute("SELECT enabled FROM dataqna.writer WHERE singleton").fetchone()
                    result = http.json_response(200, {"status": "ok"})
                elif role == "admin" and path.startswith("/auth/"):
                    # OIDC exchanges are external and must never be retried as
                    # part of a SQL transaction.
                    result = handler(event, None)
                elif path.startswith("/assets/"):
                    result = handler(event, None)
                else:
                    result = _dispatch(pool, handler, event, read_only=role == "admin")
            except http.HttpError as error:
                result = http.error_response(error)
            except (psycopg.Error, PoolTimeout):
                result = _unavailable()
        return _emit(start_response, result, cacheable, method == "HEAD", anonymous_asset=anonymous_asset)
    return serve


def create_app():
    role = os.environ.get("DATAQNA_ROLE", "")
    if role not in ("public", "admin"):
        raise ValueError("DATAQNA_ROLE must be public or admin")
    if not os.environ.get("SESSION_SECRET", "").strip():
        raise ValueError("SESSION_SECRET is required")
    if not os.environ.get("SITE_URL", "").strip():
        raise ValueError("SITE_URL is required")
    if "ROOT_ADMIN" not in os.environ:
        raise ValueError("Set ROOT_ADMIN explicitly, or set it empty to disable bootstrap grants")
    if role == "public":
        # The public origin validates local cookies and API keys only.
        if any(os.environ.get(name) for name in ("AUTH_CLIENT_ID", "AUTH_ISSUER", "AUTH_JWKS_URL")):
            raise ValueError("OIDC settings belong to the admin origin")
    proxies = tuple(
        ipaddress.ip_network(part.strip()) for part in
        os.environ.get("DATAQNA_TRUSTED_PROXIES", "").split(",") if part.strip()
    )
    pool = ConnectionPool(
        os.environ["DATABASE_URL"], min_size=0, max_size=5, timeout=2,
        kwargs={"autocommit": True}, open=False,
    )
    pool.open()
    return application(role, pool, proxies)
