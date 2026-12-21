"""Bind the configured delegated account to the local macOS Keychain."""

import logging
import sys

from agent import teams_reader as reader
from marlow_constants import get_marlow_home


def connect(home):
    import msal

    cfg = reader.settings(home)
    cache = msal.SerializableTokenCache()
    app = reader._client(cfg, cache)
    auth = app.acquire_token_interactive(
        scopes=reader.SCOPES,
        timeout=240,
        success_template="Authentication received. Check the terminal for verification.",
        error_template="Sign-in incomplete. You may close this tab.",
    )
    claims = auth.get("id_token_claims") or {}
    if not (
        auth.get("access_token")
        and claims.get("aud") == cfg["client_id"]
        and claims.get("tid") == cfg["tenant"]
        and claims.get("oid") == cfg["user"]
        and set(reader.SCOPES) <= set(auth.get("scope", "").split())
        and reader.settings(home) == cfg
    ):
        raise PermissionError("Account or permissions do not match the connector")
    reader._save(cfg, cache)
    reader._token(cfg)


def main():
    if sys.platform != "darwin":
        raise SystemExit("This connector requires macOS Keychain.")
    logging.disable(logging.CRITICAL)
    try:
        connect(get_marlow_home())
    except Exception:
        raise SystemExit(
            "Unable to verify Teams sign-in. Check the private profile and account."
        ) from None
    print("Teams identity, read scopes and silent sign-in verified.")


if __name__ == "__main__":
    main()
