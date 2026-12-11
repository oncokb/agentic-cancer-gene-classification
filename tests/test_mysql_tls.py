"""Unit tests for optional verified MySQL TLS (MYSQL_SSL_CA). No network or DB."""
from __future__ import annotations

import datetime as dt
import ssl

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID

from src.config import Settings, settings
from src.mysql_tls import (
    MySQLTLSError,
    TLSRequiredCursor,
    mysql_tls_kwargs,
    verify_pool_tls,
)
from src.pipeline.run_store import RunStore, _mysql_connection_kwargs


@pytest.fixture
def ca_file(tmp_path):
    """A throwaway self-signed CA certificate in PEM form."""
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "acgc-test-ca")])
    now = dt.datetime.now(dt.timezone.utc)
    cert = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - dt.timedelta(days=1))
        .not_valid_after(now + dt.timedelta(days=1))
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
        .sign(key, hashes.SHA256())
    )
    path = tmp_path / "ca.pem"
    path.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    return str(path)


# --- fakes -------------------------------------------------------------------


class _Transport:
    def __init__(self, encrypted: bool):
        self._ssl_object = object() if encrypted else None

    def get_extra_info(self, name, default=None):
        return self._ssl_object if name == "ssl_object" else default


class _Writer:
    def __init__(self, encrypted: bool):
        self.transport = _Transport(encrypted)


class _FakeConnection:
    """Just enough of aiomysql.Connection for Cursor construction."""

    loop = None

    def __init__(self, encrypted: bool):
        self._writer = _Writer(encrypted)


class _FakeCursor:
    def __init__(self, row):
        self._row = row
        self.executed = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def execute(self, sql):
        self.executed.append(sql)

    async def fetchone(self):
        return self._row


class _FakePoolConn:
    def __init__(self, row):
        self.cursor_obj = _FakeCursor(row)

    def cursor(self):
        return self.cursor_obj


class _Acquire:
    def __init__(self, conn):
        self._conn = conn

    async def __aenter__(self):
        return self._conn

    async def __aexit__(self, *exc):
        return False


class _FakePool:
    def __init__(self, row):
        self.conn = _FakePoolConn(row)
        self.closed = False

    def acquire(self):
        return _Acquire(self.conn)

    def close(self):
        self.closed = True

    async def wait_closed(self):
        pass


def _capture_create_pool(monkeypatch, pool):
    passed = {}

    async def fake_create_pool(**kwargs):
        passed.update(kwargs)
        return pool

    monkeypatch.setattr("src.pipeline.run_store.aiomysql.create_pool", fake_create_pool)
    return passed


# --- settings / kwargs ---------------------------------------------------------


def test_mysql_ssl_ca_defaults_to_empty():
    assert Settings.model_fields["mysql_ssl_ca"].default == ""


def test_mysql_ssl_ca_read_from_env(monkeypatch, ca_file):
    monkeypatch.setenv("MYSQL_SSL_CA", ca_file)
    assert Settings().mysql_ssl_ca == ca_file


def test_no_tls_kwargs_when_unset(monkeypatch):
    monkeypatch.setattr(settings, "mysql_ssl_ca", "")
    assert mysql_tls_kwargs("") == {}
    kwargs = _mysql_connection_kwargs()
    assert set(kwargs) == {"host", "port", "user", "password", "db"}


async def test_create_pool_gets_no_ssl_kwarg_when_unset(monkeypatch):
    monkeypatch.setattr(settings, "mysql_ssl_ca", "")
    pool = _FakePool(row=None)
    passed = _capture_create_pool(monkeypatch, pool)

    async def skip_schema(self):
        pass

    monkeypatch.setattr(RunStore, "_ensure_schema", skip_schema)
    await RunStore.create()
    assert "ssl" not in passed
    assert "cursorclass" not in passed
    # No server-side TLS check when TLS isn't configured.
    assert pool.conn.cursor_obj.executed == []


def test_tls_kwargs_verify_certificate_and_hostname(monkeypatch, ca_file):
    monkeypatch.setattr(settings, "mysql_ssl_ca", ca_file)
    kwargs = _mysql_connection_kwargs()
    context = kwargs["ssl"]
    assert isinstance(context, ssl.SSLContext)
    assert context.verify_mode == ssl.CERT_REQUIRED
    assert context.check_hostname is True
    assert context.cert_store_stats()["x509_ca"] == 1
    assert kwargs["cursorclass"] is TLSRequiredCursor


async def test_create_pool_gets_one_ssl_context_and_verifies(monkeypatch, ca_file):
    monkeypatch.setattr(settings, "mysql_ssl_ca", ca_file)
    pool = _FakePool(row=("Ssl_cipher", "TLS_AES_256_GCM_SHA384"))
    passed = _capture_create_pool(monkeypatch, pool)
    schema_calls = []

    async def record_schema(self):
        schema_calls.append(True)

    monkeypatch.setattr(RunStore, "_ensure_schema", record_schema)
    store = await RunStore.create()

    assert store._pool is pool
    assert isinstance(passed["ssl"], ssl.SSLContext)
    assert passed["ssl"].verify_mode == ssl.CERT_REQUIRED
    assert passed["ssl"].check_hostname is True
    assert passed["cursorclass"] is TLSRequiredCursor
    assert pool.conn.cursor_obj.executed == ["SHOW SESSION STATUS LIKE 'Ssl_cipher'"]
    assert schema_calls == [True]


@pytest.mark.parametrize("make_path", [
    lambda tmp: str(tmp / "missing.pem"),  # absent
    lambda tmp: str(tmp),  # a directory, not a file
])
async def test_unloadable_ca_fails_at_pool_creation(monkeypatch, tmp_path, make_path):
    monkeypatch.setattr(settings, "mysql_ssl_ca", make_path(tmp_path))
    pool = _FakePool(row=None)
    passed = _capture_create_pool(monkeypatch, pool)

    with pytest.raises(MySQLTLSError, match="MYSQL_SSL_CA"):
        await RunStore.create()
    assert passed == {}  # never reached create_pool, so no plaintext pool


def test_garbage_ca_file_raises(tmp_path):
    bad = tmp_path / "bad.pem"
    bad.write_text("not a certificate\n")
    with pytest.raises(MySQLTLSError):
        mysql_tls_kwargs(str(bad))


# --- plaintext guard ---------------------------------------------------------


def test_guard_cursor_refuses_unencrypted_connection():
    with pytest.raises(MySQLTLSError, match="not encrypted"):
        TLSRequiredCursor(_FakeConnection(encrypted=False))


def test_guard_cursor_refuses_connection_without_transport():
    conn = _FakeConnection(encrypted=True)
    conn._writer = None
    with pytest.raises(MySQLTLSError):
        TLSRequiredCursor(conn)


def test_guard_cursor_allows_encrypted_connection():
    conn = _FakeConnection(encrypted=True)
    cursor = TLSRequiredCursor(conn)
    assert cursor.connection is conn


@pytest.mark.parametrize("row", [None, ("Ssl_cipher", ""), ("Ssl_cipher", None)])
async def test_verify_pool_tls_raises_for_unencrypted_session(row):
    with pytest.raises(MySQLTLSError, match="Ssl_cipher"):
        await verify_pool_tls(_FakePool(row=row))


async def test_create_fails_and_closes_pool_when_session_unencrypted(monkeypatch, ca_file):
    monkeypatch.setattr(settings, "mysql_ssl_ca", ca_file)
    pool = _FakePool(row=("Ssl_cipher", ""))
    _capture_create_pool(monkeypatch, pool)

    async def fail_schema(self):  # must not run on an unencrypted pool
        raise AssertionError("schema ran over plaintext")

    monkeypatch.setattr(RunStore, "_ensure_schema", fail_schema)
    with pytest.raises(MySQLTLSError):
        await RunStore.create()
    assert pool.closed


# --- expression-context pool shares the same TLS settings --------------------


def test_expression_context_kwargs_include_tls_when_set(monkeypatch, ca_file):
    from src.expression_context.store import mysql_connection_kwargs

    monkeypatch.setattr(settings, "mysql_ssl_ca", ca_file)
    kwargs = mysql_connection_kwargs(settings)
    assert kwargs["ssl"].verify_mode == ssl.CERT_REQUIRED
    assert kwargs["cursorclass"] is TLSRequiredCursor

    monkeypatch.setattr(settings, "mysql_ssl_ca", "")
    assert "ssl" not in mysql_connection_kwargs(settings)


async def test_expression_context_create_fails_and_closes_when_unencrypted(
    monkeypatch, ca_file
):
    from src.expression_context.store import MySQLExpressionContextStore

    monkeypatch.setattr(settings, "mysql_ssl_ca", ca_file)
    pool = _FakePool(row=None)
    passed = {}

    async def fake_create_pool(**kwargs):
        passed.update(kwargs)
        return pool

    monkeypatch.setattr("aiomysql.create_pool", fake_create_pool)
    with pytest.raises(MySQLTLSError):
        await MySQLExpressionContextStore.create()
    assert isinstance(passed["ssl"], ssl.SSLContext)
    assert pool.closed
