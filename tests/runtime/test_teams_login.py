from types import SimpleNamespace
from unittest.mock import Mock
import sys

import pytest

from scripts import teams_login


@pytest.mark.parametrize("invalid", [None, "aud", "tid", "oid", "scope", "changed"])
def test_login_validates_identity_before_keychain(tmp_path, monkeypatch, invalid):
    reader = teams_login.reader
    cfg = {"user": "member", "tenant": "sample", "client_id": "client"}
    claims = {"aud": "client", "tid": "sample", "oid": "member"}
    if invalid in claims:
        claims[invalid] = "other"
    auth = {
        "access_token": object(),
        "id_token_claims": claims,
        "scope": "" if invalid == "scope" else " ".join(reader.SCOPES),
    }
    app = Mock()
    app.acquire_token_interactive.return_value = auth
    cache = object()
    monkeypatch.setitem(
        sys.modules, "msal", SimpleNamespace(SerializableTokenCache=lambda: cache)
    )
    monkeypatch.setattr(reader, "_client", lambda config, data: app)
    monkeypatch.setattr(
        reader, "settings", Mock(side_effect=[cfg, {} if invalid == "changed" else cfg])
    )
    save, verify = Mock(), Mock()
    monkeypatch.setattr(reader, "_save", save)
    monkeypatch.setattr(reader, "_token", verify)
    if invalid:
        with pytest.raises(PermissionError):
            teams_login.connect(tmp_path)
        save.assert_not_called()
        verify.assert_not_called()
    else:
        teams_login.connect(tmp_path)
        save.assert_called_once_with(cfg, cache)
        verify.assert_called_once_with(cfg)
