"""A local TLS probe cannot send a page request or certify a downstream error."""

import io
import json
import socket
import ssl
import urllib.request
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock

import pytest

from tools import browser_tool as browser


URL = "https://news.example.org/secret-path?q=unshared"
HOST = "news.example.org"
ERROR = "Navigation failed: net::ERR_CERT_AUTHORITY_INVALID"
PROXY = "http://127.0.0.1:8999"


@pytest.fixture
def route(monkeypatch):
    # No real DNS, sockets, browser sessions or proxy discovery.
    addr = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 0))]
    r = SimpleNamespace(
        session={"features": {"local": True}, "_first_nav": False},
        policy=Mock(return_value=None),
        proxies=Mock(return_value={}),
        bypass=Mock(return_value=False),
        resolve=Mock(return_value=addr),
        connect=MagicMock(),
        context=MagicMock(),
        command=Mock(return_value={"success": False, "error": ERROR}),
    )
    r.connect.return_value.makefile.return_value = io.BytesIO(
        b"HTTP/1.1 200 OK\r\n\r\n"
    )
    monkeypatch.setattr(socket, "getaddrinfo", r.resolve)
    monkeypatch.setattr(socket, "create_connection", r.connect)
    monkeypatch.setattr(urllib.request, "getproxies", r.proxies)
    monkeypatch.setattr(urllib.request, "proxy_bypass", r.bypass)
    monkeypatch.setattr(ssl, "create_default_context", r.context)
    monkeypatch.setattr(browser, "_last_active_session_key", {})
    monkeypatch.setattr(browser, "_get_session_info", lambda key: r.session)
    monkeypatch.setattr(browser, "check_website_access", r.policy)
    monkeypatch.setattr(browser, "_run_browser_command", r.command)
    return r


def navigate(url=URL):
    with browser.owner_navigation_preflight():
        return json.loads(browser.browser_navigate(url))


@pytest.mark.parametrize("proxy", [False, True])
def test_certificate_failure_precedes_browser_and_sends_no_page_request(route, proxy):
    if proxy:
        route.proxies.return_value = {"https": PROXY}
    context = route.context.return_value
    context.wrap_socket.side_effect = ssl.SSLCertVerificationError()
    assert navigate() == {"success": False, "error": ERROR, "navigation_started": False}
    route.command.assert_not_called()
    route.context.assert_called_once_with()
    assert context.wrap_socket.call_args.kwargs["server_hostname"] == HOST
    route.connect.assert_called_once()
    assert route.connect.call_args.args[0] == (
        ("127.0.0.1", 8999) if proxy else ("93.184.216.34", 443)
    )
    sock = route.connect.return_value
    if proxy:
        route.resolve.assert_not_called()
        wire = b"".join(call.args[0] for call in sock.sendall.call_args_list)
        assert wire.startswith(b"CONNECT news.example.org:443 HTTP/")
        assert b"secret" not in wire and b"unshared" not in wire and b"GET " not in wire
    else:
        sock.sendall.assert_not_called()
        route.resolve.assert_called_once()
    sock.close.assert_called_once()


@pytest.mark.parametrize("proxy", [False, True])
@pytest.mark.parametrize("failure", [None, TimeoutError, ssl.SSLError, ConnectionError])
def test_no_false_evidence_for_redirect_or_unavailable_probe(route, failure, proxy):
    if proxy:
        route.proxies.return_value = {"https": PROXY}
    route.context.return_value.wrap_socket.side_effect = failure
    assert navigate() == {"success": False, "error": ERROR}
    route.command.assert_called_once()
    route.context.return_value.wrap_socket.assert_called_once()
    route.connect.assert_called_once()


@pytest.mark.parametrize(
    "proxy",
    [
        "http://192.168.0.1:8080",
        "http://proxy.example.org:8080",
        "socks5://127.0.0.1:1080",
        "https://127.0.0.1:9999",
        "http://a:b@127.0.0.1:8080",
        "http://127.0.0.1",
        "http://127.0.0.1:8080/path",
    ],
)
def test_unsupported_proxy_never_retried_directly(route, proxy):
    route.proxies.return_value = {"https": proxy}
    assert "navigation_started" not in navigate()
    route.connect.assert_not_called()
    route.resolve.assert_not_called()


@pytest.mark.parametrize(
    "url",
    [
        "http://news.example.org",
        "https://news.example.org:9443",
        "https://user:pw@news.example.org",
        "https://127.0.0.1",
        "https://localhost",
        "https://169.254.169.254",
        "https://metadata.google.internal",
        "https://metadata.goog",
        "https://news.example.org%0D%0AHost:evil",
        "https://[::1]",
    ],
)
def test_unprobeable_targets_do_not_connect(route, url):
    assert "navigation_started" not in navigate(url)
    route.connect.assert_not_called()


def test_protected_dns_result_and_browser_policy_skip_tls(route):
    route.resolve.return_value.append((
        socket.AF_INET,
        socket.SOCK_STREAM,
        6,
        "",
        ("10.1.1.1", 0),
    ))
    assert "navigation_started" not in navigate()
    route.connect.assert_not_called()
    route.policy.return_value = {
        "message": "blocked",
        "host": HOST,
        "rule": "deny",
        "source": "test",
    }
    route.command.reset_mock()
    assert "blocked_by_policy" in navigate()
    route.connect.assert_not_called()
    route.command.assert_not_called()


def test_cdp_never_uses_client_network(route):
    route.session["features"] = {"cdp_override": True}
    assert "navigation_started" not in navigate()
    route.resolve.assert_not_called()
    route.connect.assert_not_called()


def test_dns_failure_retained_and_context_not_leaked(route):
    route.resolve.side_effect = socket.gaierror(socket.EAI_NONAME, "unresolved")
    assert navigate() == {
        "success": False,
        "error": "Navigation failed: net::ERR_NAME_NOT_RESOLVED",
        "navigation_started": False,
    }
    route.command.assert_not_called()
    route.resolve.side_effect = None
    assert "navigation_started" not in json.loads(browser.browser_navigate(URL))
    route.connect.assert_not_called()
    route.command.assert_called_once()


def test_connect_rejected_no_direct_retry(route):
    route.proxies.return_value = {"https": PROXY}
    route.connect.return_value.makefile.return_value = io.BytesIO(
        b"HTTP/1.1 403 Denied\r\n\r\n"
    )
    assert "navigation_started" not in navigate()
    route.connect.assert_called_once()
    route.resolve.assert_not_called()
    route.context.return_value.wrap_socket.assert_not_called()


def test_downstream_browser_error_cannot_claim_preflight_proof(route):
    route.command.return_value = {
        "success": False,
        "error": ERROR,
        "navigation_started": False,
    }
    assert navigate() == {"success": False, "error": ERROR}
    route.command.assert_called_once()


def test_explicit_browser_proxy_is_not_bypassed(route, monkeypatch):
    monkeypatch.setenv("AGENT_BROWSER_PROXY", "http://proxy.example.org:8080")
    assert "navigation_started" not in navigate()
    route.connect.assert_not_called()


def test_ordinary_navigation_is_untouched_without_explicit_opt_in(route):
    route.proxies.return_value = {"https": PROXY}
    with pytest.raises(RuntimeError), browser.owner_navigation_preflight():
        raise RuntimeError()
    assert "navigation_started" not in json.loads(browser.browser_navigate(URL))
    route.connect.assert_not_called()
    route.resolve.assert_not_called()
    route.command.assert_called_once()
