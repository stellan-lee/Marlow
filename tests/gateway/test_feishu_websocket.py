"""Feishu connection readiness and local HTTP proxy compatibility."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import pytest

from gateway.config import PlatformConfig
from gateway.platforms import feishu


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["HTTP/1.0 200 OK", "HTTP/1.1 200 OK", "HTTP/1.0 403 Denied"])
async def test_local_proxy_tunnel(status):
    requests = []
    closed = asyncio.Event()

    async def proxy(reader, writer):
        requests.append(await reader.readuntil(b"\r\n\r\n"))
        writer.write(f"{status}\r\n\r\n".encode())
        await writer.drain()
        await reader.read()
        writer.close()
        closed.set()

    server = await asyncio.start_server(proxy, "127.0.0.1", 0)
    address = "http://127.0.0.1:%d" % server.sockets[0].getsockname()[1]
    url = "wss://example.invalid/socket?private=query"
    connect = AsyncMock()
    async with server:
        with patch("websockets.uri.get_proxy", return_value=address):
            if "403" in status:
                with pytest.raises(OSError):
                    await feishu._connect_feishu_socket(connect, url)
                connect.assert_not_awaited()
            else:
                await feishu._connect_feishu_socket(connect, url, ping_interval=11)
                args, kwargs = connect.await_args
                assert args == (url,)
                assert kwargs["ping_interval"] == 11
                assert "ssl" not in kwargs and "server_hostname" not in kwargs
                sock = kwargs["sock"]
                assert sock.getpeername() == server.sockets[0].getsockname()
                sock.close()
        await asyncio.wait_for(closed.wait(), 2)
    assert len(requests) == 1
    assert requests[0].startswith(b"CONNECT example.invalid:443 ")
    assert b"private" not in requests[0]


@pytest.mark.asyncio
@pytest.mark.parametrize("proxy", [None, "http://proxy.example", "socks5://127.0.0.1",
                                   "http://user:password@localhost", "https://localhost"])
async def test_other_proxy_settings_stay_native(proxy):
    connect = AsyncMock()
    url = "wss://example.invalid/"
    with patch("websockets.uri.get_proxy", return_value=proxy):
        await feishu._connect_feishu_socket(connect, url, ping_timeout=9)
    connect.assert_awaited_once_with(url, ping_timeout=9)


@pytest.mark.asyncio
async def test_tunnel_cleanup_on_cancel():
    sock = Mock()
    with (
        patch("websockets.uri.get_proxy", return_value="http://localhost:8080"),
        patch.object(feishu, "_open_feishu_tunnel", return_value=sock),
        pytest.raises(asyncio.CancelledError),
    ):
        await feishu._connect_feishu_socket(
            AsyncMock(side_effect=asyncio.CancelledError), "wss://example.invalid/"
        )
    sock.close.assert_called_once()


@pytest.fixture
def adapter(monkeypatch, tmp_path):
    monkeypatch.setenv("MARLOW_HOME", str(tmp_path))
    monkeypatch.setenv("FEISHU_APP_ID", "test")
    monkeypatch.setenv("FEISHU_APP_SECRET", "test")
    monkeypatch.setattr(feishu, "FEISHU_AVAILABLE", True)
    monkeypatch.setattr(feishu, "acquire_scoped_lock", Mock(return_value=(True, None)))
    monkeypatch.setattr(feishu, "release_scoped_lock", Mock())
    adapter = feishu.FeishuAdapter(PlatformConfig())
    adapter._write_runtime_status_safe = Mock()
    adapter._ws_client = SimpleNamespace(_conn=None)
    adapter._connect_with_retry = AsyncMock()
    return adapter


@pytest.mark.asyncio
async def test_wait_for_handshake_and_track_sdk_reconnect(adapter):
    client = adapter._ws_client
    worker = adapter._ws_future = asyncio.get_running_loop().create_future()
    start = asyncio.create_task(adapter.connect())
    await asyncio.sleep(0)
    assert not start.done()
    adapter._write_runtime_status_safe.assert_not_called()
    client._conn = object()
    adapter._websocket_changed(client)
    assert await asyncio.wait_for(start, 1)
    client._conn = None
    adapter._websocket_changed(client)
    client._conn = object()
    adapter._websocket_changed(client)
    states = [c.kwargs["platform_state"] for c in adapter._write_runtime_status_safe.call_args_list]
    assert states == ["connected", "retrying", "connected"]
    worker.set_result(None)
    await asyncio.sleep(0)
    assert adapter.has_fatal_error and adapter.fatal_error_retryable
    await adapter.disconnect()
    adapter._websocket_changed(client)
    assert not adapter._running


@pytest.mark.asyncio
async def test_worker_exits_before_handshake(adapter):
    adapter._ws_future = asyncio.get_running_loop().create_future()
    adapter._ws_future.set_result(None)
    assert not await asyncio.wait_for(adapter.connect(), 1)
    assert adapter.has_fatal_error
    assert not adapter._running
    assert not any(c.kwargs["platform_state"] == "connected"
                   for c in adapter._write_runtime_status_safe.call_args_list)


@pytest.mark.asyncio
async def test_real_sdk_handshake_disconnect_and_reconnect(adapter, monkeypatch):
    pytest.importorskip("lark_oapi")
    import websockets
    from websockets.asyncio.server import serve

    del adapter._connect_with_retry
    adapter._hydrate_bot_identity = AsyncMock()
    adapter._build_lark_client = Mock()
    adapter._ws_reconnect_nonce = 0
    adapter._ws_reconnect_interval = 1
    original = websockets.connect
    peers = asyncio.Queue()
    states = asyncio.Queue()
    adapter._write_runtime_status_safe.side_effect = lambda _, **kw: states.put_nowait(kw["platform_state"])

    async def peer(ws):
        peers.put_nowait(ws)
        await ws.wait_closed()

    async with serve(peer, "127.0.0.1", 0) as server:
        port = server.sockets[0].getsockname()[1]
        url = f"ws://127.0.0.1:{port}/?device_id=test&service_id=1"
        monkeypatch.setattr(feishu.FeishuWSClient, "_get_conn_url", lambda self: url)
        monkeypatch.setattr("websockets.asyncio.client.get_proxy", lambda uri: None)
        try:
            assert await asyncio.wait_for(adapter.connect(), 4)
            assert websockets.connect is original
            assert await asyncio.wait_for(states.get(), 2) == "connected"
            first = await asyncio.wait_for(peers.get(), 2)
            await first.close()
            assert await asyncio.wait_for(states.get(), 3) == "retrying"
            assert await asyncio.wait_for(states.get(), 4) == "connected"
            second = await asyncio.wait_for(peers.get(), 2)
            await second.close()
        finally:
            await adapter.disconnect()
    assert adapter._ws_thread_loop is None


@pytest.mark.asyncio
async def test_startup_timeout_cleans_up_single_worker(adapter):
    worker = adapter._ws_future = asyncio.get_running_loop().create_future()
    client = adapter._ws_client
    start = asyncio.create_task(adapter.connect())
    await asyncio.sleep(0)
    start.cancel()
    asyncio.get_running_loop().call_soon(worker.set_result, None)
    with pytest.raises(asyncio.CancelledError):
        await start
    adapter._connect_with_retry.assert_awaited_once()
    assert not client._auto_reconnect and adapter._ws_future is None
    feishu.release_scoped_lock.assert_called_once()
    assert not adapter._running


def test_worker_excludes_overlapping_sdk_and_restores_modules():
    pytest.importorskip("lark_oapi")
    import lark_oapi.ws.client as sdk

    previous = sdk.loop, sdk.websockets, sdk.requests
    adapter = SimpleNamespace(
        _ws_reconnect_nonce=0, _ws_reconnect_interval=2, _ws_ping_interval=None
    )
    second = Mock()
    observed = []

    def run():
        observed.append(sdk.requests.post.keywords["timeout"])
        feishu._run_official_feishu_ws_client(second, adapter)

    client = SimpleNamespace(start=run, _auto_reconnect=True)
    feishu._run_official_feishu_ws_client(client, adapter)
    assert observed == [(3, 5)]
    second.start.assert_not_called()
    assert (sdk.loop, sdk.websockets, sdk.requests) == previous
