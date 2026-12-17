"""Shared encrypted PEZ tokens and MSSQL renewal lock for the three robots."""

from datetime import datetime, timedelta, timezone
import json

import requests
from cryptography.fernet import InvalidToken
from sqlalchemy import create_engine, text
from sqlalchemy.engine import URL
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.pool import NullPool

from OpenOrchestrator.common import crypto_util

# Each robot is deployed from its own repository.
if __package__:
    from .pez_auth import LoginError, PEZ, login_tokens, refresh_tokens, target
else:
    from pez_auth import LoginError, PEZ, login_tokens, refresh_tokens, target


CACHE_KEY = "PEZAccessToken"
EXPIRY_MARGIN = timedelta(seconds=90)
READ_TOKEN = text("""
    SELECT ExpiresAtUtc, EncryptedTokens
    FROM dbo.PEZTokenCache WHERE CacheKey = :key
""")
UPDATE_TOKEN = text("""
    UPDATE dbo.PEZTokenCache
    SET ExpiresAtUtc = :expires_at, EncryptedTokens = :encrypted_tokens
    WHERE CacheKey = :key
""")
INSERT_TOKEN = text("""
    INSERT INTO dbo.PEZTokenCache (CacheKey, ExpiresAtUtc, EncryptedTokens)
    VALUES (:key, :expires_at, :encrypted_tokens)
""")
ACQUIRE_LOCK = text("""
    SET NOCOUNT ON;
    -- The ODBC driver enables implicit transactions. Disable them before BEGIN
    -- so one commit publishes the cache and releases the application lock.
    SET IMPLICIT_TRANSACTIONS OFF;
    IF @@TRANCOUNT = 0 BEGIN TRANSACTION;
    DECLARE @result int;
    EXEC @result = sys.sp_getapplock @Resource=:key, @LockMode='Exclusive',
        @LockOwner='Transaction', @LockTimeout=90000, @DbPrincipal='public';
    SELECT @result;
""")


class PEZTokenCache:
    def __init__(self, orchestrator_connection):
        self.orchestrator_connection = orchestrator_connection
        self.local_token = None
        self.engine = None

    def _engine(self):
        if self.engine is None:
            server = self.orchestrator_connection.get_constant("SqlServer").value
            connection_string = (
                f"DRIVER={{SQL Server}};SERVER={server};DATABASE=PYORCHESTRATOR;Trusted_Connection=yes;"
            )
            url = URL.create("mssql+pyodbc", query={"odbc_connect": connection_string})
            self.engine = create_engine(url, poolclass=NullPool, hide_parameters=True)
        return self.engine

    @staticmethod
    def _read(connection):
        row = connection.execute(READ_TOKEN, {"key": CACHE_KEY}).one_or_none()
        if row is None:
            return None
        expiry, encrypted_tokens = row
        try:
            # The legacy SQL Server ODBC driver can return datetime2 as ISO text.
            if isinstance(expiry, str):
                expiry = datetime.fromisoformat(expiry)
            if not isinstance(expiry, datetime):
                raise ValueError
            if expiry.tzinfo is None:
                expiry = expiry.replace(tzinfo=timezone.utc)
            else:
                expiry = expiry.astimezone(timezone.utc)
        except (ValueError, OverflowError):
            raise LoginError("The PEZ cache has an invalid UTC expiry timestamp.") from None
        try:
            tokens = json.loads(crypto_util.decrypt_string(encrypted_tokens))
            if not isinstance(tokens, dict) or not isinstance(tokens.get("access_token"), str):
                raise ValueError
        except (ValueError, InvalidToken):
            raise LoginError("Could not read the encrypted PEZ cache. Check the shared OpenOrchestrator key.") from None
        return expiry, tokens

    @staticmethod
    def _usable(entry, rejected_token):
        if entry is None:
            return False
        expiry, tokens = entry
        token = tokens["access_token"]
        return bool(token and token != rejected_token and expiry > datetime.now(timezone.utc) + EXPIRY_MARGIN)

    def _renew(self, entry):
        previous_tokens = entry[1] if entry else {}
        previous_refresh = previous_tokens.get("refresh_token")
        started_at = datetime.now(timezone.utc)
        with requests.Session() as session:
            tokens = refresh_tokens(session, previous_refresh) if previous_refresh else None
            if tokens is None:
                credentials = self.orchestrator_connection.get_credential("PEZUI")
                secret = self.orchestrator_connection.get_credential("PEZUISecret").password
                tokens = login_tokens(session, credentials.username, credentials.password, secret)
            elif not tokens.get("refresh_token"):
                tokens["refresh_token"] = previous_refresh

        lifetime = tokens.get("expires_in")
        if isinstance(lifetime, str) and lifetime.isascii() and lifetime.isdecimal() and len(lifetime) <= 10:
            lifetime = int(lifetime)
        if type(lifetime) is not int or lifetime <= 0:
            raise LoginError("Visma returned no usable expires_in for the PEZ access token.")
        expires_at = started_at + timedelta(seconds=lifetime)
        if expires_at <= datetime.now(timezone.utc) + EXPIRY_MARGIN:
            raise LoginError("Visma returned a PEZ access token with insufficient time remaining.")
        return expires_at, {
            "access_token": tokens["access_token"],
            "refresh_token": tokens.get("refresh_token"),
        }

    def get_token(self, rejected_token=None):
        if self._usable(self.local_token, rejected_token):
            return self.local_token[1]["access_token"]

        renewed = False
        try:
            engine = self._engine()
            with engine.connect() as connection:
                entry = self._read(connection)
            if not self._usable(entry, rejected_token):
                # The transaction owns the lock and publishes the token before releasing it.
                with engine.begin() as connection:
                    status = connection.execute(ACQUIRE_LOCK, {"key": CACHE_KEY}).scalar_one()
                    if status < 0:
                        raise LoginError(f"Could not acquire the PEZ renewal lock (SQL result {status}).")
                    entry = self._read(connection)
                    if not self._usable(entry, rejected_token):
                        expires_at, tokens = self._renew(entry)
                        values = {
                            "key": CACHE_KEY,
                            "expires_at": expires_at.replace(tzinfo=None),
                            "encrypted_tokens": crypto_util.encrypt_string(json.dumps(tokens)),
                        }
                        connection.execute(UPDATE_TOKEN if entry else INSERT_TOKEN, values)
                        entry = expires_at, tokens
                        renewed = True
        except SQLAlchemyError:
            raise LoginError("PEZ cache SQL operation failed. Check dbo.PEZTokenCache and database permissions.") from None

        self.local_token = entry
        if renewed:
            self.orchestrator_connection.log_trace("PEZ token cache renewed in PYORCHESTRATOR.")
        return entry[1]["access_token"]

    def request(self, session, method, url, *, headers, **kwargs):
        if not target(url).startswith(PEZ + "/"):
            raise LoginError("The PEZ bearer token may only be sent to PEZ.")
        token = self.get_token()
        response = session.request(
            method, url, headers={**headers, "authorization": f"Bearer {token}"},
            allow_redirects=False, **kwargs,
        )
        if response.status_code == 401:
            token = self.get_token(rejected_token=token)
            response = session.request(
                method, url, headers={**headers, "authorization": f"Bearer {token}"},
                allow_redirects=False, **kwargs,
            )
            if response.status_code == 401:
                self.local_token = None
                raise LoginError("PEZ returned HTTP 401 after renewing the access token.")
        if 300 <= response.status_code < 400:
            raise LoginError(f"PEZ returned an unexpected redirect (HTTP {response.status_code}).")
        return response
