"""Optional verified TLS for ACGC's MySQL (aiomysql) connections.

Enabled by MYSQL_SSL_CA (a PEM CA bundle path, e.g. the RDS global bundle baked
into the image at /app/certs/rds-global-bundle.pem). Unset, nothing changes:
no ``ssl``/``cursorclass`` kwargs are added and connections stay plaintext, as
local docker-compose and CI's mysql:8 expect.

Set, every connection is opened with an ``ssl.create_default_context`` built
from that bundle (CERT_REQUIRED + hostname check against the configured host),
and is guarded against a silent plaintext fallback: aiomysql only upgrades to
TLS when the server advertises it and otherwise carries on unencrypted. The
guard is a ``cursorclass`` passed through aiomysql's public connection kwargs,
so it applies to every connection a pool opens (at startup, on growth and on
recycle) with no global patching: opening a cursor on an unencrypted
connection raises before any statement runs. ``verify_pool_tls`` additionally
confirms at pool creation, server-side, that the session is encrypted.
"""
from __future__ import annotations

import logging
import ssl
from typing import Any, Dict

import aiomysql

logger = logging.getLogger(__name__)


class MySQLTLSError(RuntimeError):
    """MYSQL_SSL_CA is set but TLS could not be configured or was not in effect."""


def build_ssl_context(ca_path: str) -> ssl.SSLContext:
    """A verifying client context (CERT_REQUIRED, check_hostname) trusting ``ca_path``.

    Raises MySQLTLSError if the bundle is missing, unreadable or not a CA bundle,
    so a misconfiguration fails at pool creation instead of falling back to plaintext.
    """
    try:
        context = ssl.create_default_context(cafile=ca_path)
    except (OSError, ssl.SSLError) as exc:
        raise MySQLTLSError(
            f"MYSQL_SSL_CA={ca_path!r} could not be loaded as a CA bundle: {exc}"
        ) from exc
    # create_default_context already sets these; asserted so a future default
    # change can't quietly weaken verification.
    context.verify_mode = ssl.CERT_REQUIRED
    context.check_hostname = True
    return context


def connection_is_encrypted(conn: Any) -> bool:
    """Whether ``conn``'s transport is TLS (aiomysql exposes no public flag for this)."""
    writer = getattr(conn, "_writer", None)
    transport = getattr(writer, "transport", None)
    if transport is None:
        return False
    return transport.get_extra_info("ssl_object") is not None


class TLSRequiredCursor(aiomysql.Cursor):
    """Default cursor for TLS-configured connections: refuses an unencrypted one.

    aiomysql proceeds in plaintext when the server doesn't advertise TLS; this
    makes such a connection unusable instead of silently sending data in clear.
    """

    def __init__(self, connection: Any, echo: bool = False):
        if not connection_is_encrypted(connection):
            raise MySQLTLSError(
                "MYSQL_SSL_CA is set but this MySQL connection is not encrypted "
                "(the server did not offer TLS); refusing to use it in plaintext"
            )
        super().__init__(connection, echo)


def mysql_tls_kwargs(ca_path: str) -> Dict[str, Any]:
    """Extra aiomysql connect/create_pool kwargs for MYSQL_SSL_CA.

    Empty when ``ca_path`` is empty, so callers' kwargs are unchanged. Build
    once per pool/connection, not per query: the context is shared by every
    connection the pool opens.
    """
    if not ca_path:
        return {}
    return {"ssl": build_ssl_context(ca_path), "cursorclass": TLSRequiredCursor}


async def verify_pool_tls(pool: Any) -> str:
    """Confirm server-side that a pool connection is encrypted; return the cipher.

    Raises MySQLTLSError if the session reports no ``Ssl_cipher``.
    """
    async with pool.acquire() as conn:
        async with conn.cursor() as cursor:
            await cursor.execute("SHOW SESSION STATUS LIKE 'Ssl_cipher'")
            row = await cursor.fetchone()
    cipher = row[1] if row and len(row) > 1 else ""
    if not cipher:
        raise MySQLTLSError(
            "MYSQL_SSL_CA is set but the MySQL session reports no Ssl_cipher; "
            "the connection is not encrypted"
        )
    logger.info("MySQL TLS verified (Ssl_cipher=%s)", cipher)
    return cipher
