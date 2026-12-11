"""Optional verified TLS for ACGC's MySQL (aiomysql) connections.

Enabled by MYSQL_SSL_CA (a PEM CA bundle path, e.g. the RDS global bundle baked
into the image at /app/certs/rds-global-bundle.pem). Unset, nothing changes:
``mysql_tls_kwargs`` adds no ``ssl`` kwarg and ``create_mysql_pool`` is exactly
``aiomysql.create_pool`` with the default Pool/Connection classes, so local
docker-compose and CI's mysql:8 keep their plaintext connections.

Set, every connection uses an ``ssl.create_default_context`` built from that
bundle (CERT_REQUIRED + hostname check against the configured host). aiomysql
only upgrades to TLS when the server's greeting advertises CLIENT.SSL and
otherwise carries on, authenticating and querying in plaintext. So pools are
built from:

- ``TLSRequiredConnection``: rejects a greeting without CLIENT.SSL with
  MySQLTLSError *before any authentication data is written*, and re-checks
  that the transport is TLS once connected. Both run inside ``_connect()``, the
  one path aiomysql uses to open a connection, including in-place reconnects
  from ``ping(reconnect=True)``.
- ``TLSPool``: an aiomysql Pool whose connections (startup, growth, recycle)
  are all ``TLSRequiredConnection``.

No aiomysql module state is patched. ``verify_pool_tls`` additionally confirms
server-side at pool creation that the session is encrypted.
"""
from __future__ import annotations

import asyncio
import logging
import ssl
from typing import Any, Dict, Mapping

import aiomysql
from pymysql.constants import CLIENT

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


def mysql_tls_kwargs(ca_path: str) -> Dict[str, Any]:
    """The ``ssl`` connection kwarg for MYSQL_SSL_CA, or ``{}`` when it is empty.

    Built once per pool (the context is shared by every connection the pool
    opens), not per query. Pass the result to ``create_mysql_pool``: a plain
    ``aiomysql.create_pool``/``connect`` would use the context but would not
    refuse a server that doesn't offer TLS.
    """
    if not ca_path:
        return {}
    return {"ssl": build_ssl_context(ca_path)}


def connection_is_encrypted(conn: Any) -> bool:
    """Whether ``conn``'s transport is TLS (aiomysql exposes no public flag for this)."""
    writer = getattr(conn, "_writer", None)
    transport = getattr(writer, "transport", None)
    if transport is None:
        return False
    return transport.get_extra_info("ssl_object") is not None


class TLSRequiredConnection(aiomysql.Connection):
    """An aiomysql Connection that never authenticates or runs SQL without TLS.

    Only used when an ``ssl`` context is configured (see ``create_mysql_pool``).
    """

    async def _request_authentication(self) -> None:
        # Runs right after the server greeting is parsed and before the driver
        # writes anything: the upstream method writes the SSL request (when the
        # server offers TLS) or, otherwise, the plaintext auth response.
        if self._ssl_context and not (self.server_capabilities & CLIENT.SSL):
            raise MySQLTLSError(
                f"MYSQL_SSL_CA is set but the MySQL server at {self._host!r} did not "
                "offer TLS; refusing to authenticate in plaintext"
            )
        await super()._request_authentication()

    async def _connect(self) -> None:
        await super()._connect()
        # Defense in depth: with CLIENT.SSL offered, upstream always upgrades
        # (or raises), so this should never fire.
        if self._ssl_context and not connection_is_encrypted(self):
            self.close()
            raise MySQLTLSError(
                "MYSQL_SSL_CA is set but the MySQL connection is not encrypted"
            )


class TLSPool(aiomysql.Pool):
    """aiomysql Pool whose every connection is a ``TLSRequiredConnection``.

    aiomysql's Pool opens connections only in ``_fill_free_pool`` (startup,
    growth on acquire, and replacing recycled/dead connections) via the
    module-level ``aiomysql.connection.connect``, with no factory hook. This
    override is the upstream aiomysql 0.3.2 method with that one call swapped
    for ``_open_connection``; tests/test_mysql_tls.py pins the upstream
    source so an aiomysql upgrade forces a re-check.
    """

    async def _open_connection(self) -> TLSRequiredConnection:
        conn = TLSRequiredConnection(echo=self._echo, loop=self._loop, **self._conn_kwargs)
        await conn._connect()
        return conn

    async def _fill_free_pool(self, override_min):
        # iterate over free connections and remove timed out ones
        free_size = len(self._free)
        n = 0
        while n < free_size:
            conn = self._free[-1]
            if conn._reader.at_eof() or conn._reader.exception():
                self._free.pop()
                conn.close()

            # On MySQL 8.0 a timed out connection sends an error packet before
            # closing the connection, preventing us from relying on at_eof().
            elif conn._reader.eof_received:
                self._free.pop()
                conn.close()

            elif (self._recycle > -1 and
                  self._loop.time() - conn.last_usage > self._recycle):
                self._free.pop()
                conn.close()

            else:
                self._free.rotate()
            n += 1

        while self.size < self.minsize:
            self._acquiring += 1
            try:
                conn = await self._open_connection()
                # raise exception if pool is closing
                self._free.append(conn)
                self._cond.notify()
            finally:
                self._acquiring -= 1
        if self._free:
            return

        if override_min and (not self.maxsize or self.size < self.maxsize):
            self._acquiring += 1
            try:
                conn = await self._open_connection()
                # raise exception if pool is closing
                self._free.append(conn)
                self._cond.notify()
            finally:
                self._acquiring -= 1


async def create_mysql_pool(**kwargs: Any) -> aiomysql.Pool:
    """``aiomysql.create_pool``, enforcing TLS when an ``ssl`` context is given.

    Without ``ssl`` this is exactly ``aiomysql.create_pool(**kwargs)``, kwargs
    passed through untouched. With it, the pool is a ``TLSPool`` (mirroring
    aiomysql's ``_create_pool``, with the same defaults).
    """
    if not kwargs.get("ssl"):
        return await aiomysql.create_pool(**kwargs)
    minsize = kwargs.pop("minsize", 1)
    pool = TLSPool(
        minsize=minsize,
        maxsize=kwargs.pop("maxsize", 10),
        echo=kwargs.pop("echo", False),
        pool_recycle=kwargs.pop("pool_recycle", -1),
        loop=asyncio.get_running_loop(),
        **kwargs,
    )
    if minsize > 0:
        try:
            async with pool._cond:
                await pool._fill_free_pool(False)
        except BaseException:
            pool.close()
            await pool.wait_closed()
            raise
    return pool


async def connect_mysql(**kwargs: Any) -> aiomysql.Connection:
    """One standalone connection under the same policy as ``create_mysql_pool``.

    Without ``ssl`` this is exactly ``aiomysql.connect(**kwargs)``. With it,
    the connection is a ``TLSRequiredConnection`` (opened the way aiomysql's
    ``connect`` does), so a server that doesn't offer TLS is refused before
    any authentication data is written, and a connection that ends up
    unencrypted is closed and refused.
    """
    if not kwargs.get("ssl"):
        return await aiomysql.connect(**kwargs)
    kwargs.setdefault("loop", asyncio.get_running_loop())
    conn = TLSRequiredConnection(**kwargs)
    try:
        await conn._connect()
    except BaseException:
        conn.close()
        raise
    return conn


async def verify_pool_tls(pool: Any) -> str:
    """Confirm server-side that a pool connection is encrypted; return the cipher.

    Raises MySQLTLSError if the session reports no ``Ssl_cipher``.
    """
    async with pool.acquire() as conn:
        # Plain tuple cursor regardless of the connection's default cursorclass.
        async with conn.cursor(aiomysql.Cursor) as cursor:
            await cursor.execute("SHOW SESSION STATUS LIKE 'Ssl_cipher'")
            row = await cursor.fetchone()
    if isinstance(row, Mapping):
        cipher = row.get("Value")
    else:
        cipher = row[1] if row and len(row) > 1 else None
    if not cipher:
        raise MySQLTLSError(
            "MYSQL_SSL_CA is set but the MySQL session reports no Ssl_cipher; "
            "the connection is not encrypted"
        )
    logger.info("MySQL TLS verified (Ssl_cipher=%s)", cipher)
    return cipher
