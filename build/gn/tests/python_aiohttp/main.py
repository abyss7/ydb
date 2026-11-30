"""Run with a test certificate and key for IP:127.0.0.1."""
import asyncio
import importlib
import ssl
import sys

import aiohttp
from aiohttp import web


async def post(request):
    return web.json_response({"echo": await request.json()})


async def websocket(request):
    ws = web.WebSocketResponse()
    await ws.prepare(request)
    await ws.send_bytes(await ws.receive_bytes())
    await ws.close()
    return ws


async def smoke(cert, key):
    for name in ("aiohttp._http_parser", "aiohttp._http_writer",
                 "aiohttp._websocket.mask", "multidict._multidict",
                 "yarl._quoting_c", "frozenlist._frozenlist", "propcache._helpers_c"):
        assert importlib.import_module(name).__spec__.origin == "built-in", name
    assert aiohttp.__spec__.origin == "frozen"

    server_tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    server_tls.load_cert_chain(cert, key)
    client_tls = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    client_tls.load_verify_locations(cafile=cert)

    app = web.Application()
    app.add_routes([web.post("/echo", post), web.get("/ws", websocket)])
    runner = web.AppRunner(app)
    await runner.setup()
    try:
        await web.TCPSite(runner, "127.0.0.1", 0).start()
        http = f"http://127.0.0.1:{runner.addresses[0][1]}"
        await web.TCPSite(runner, "127.0.0.1", 0, ssl_context=server_tls).start()
        https = f"https://127.0.0.1:{runner.addresses[1][1]}"
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=10)) as client:
            for url, ctx in ((http, True), (https, client_tls)):
                async with client.post(url + "/echo", json=["aiohttp"], ssl=ctx) as response:
                    assert response.status == 200
                    assert await response.json() == {"echo": ["aiohttp"]}
            try:
                async with client.post(https + "/echo", json=[]):
                    raise AssertionError("untrusted test certificate accepted")
            except aiohttp.ClientConnectorCertificateError:
                pass
            async with client.ws_connect(http + "/ws") as ws:
                await ws.send_bytes(b"masked websocket payload")
                assert await ws.receive_bytes() == b"masked websocket payload"
    finally:
        await runner.cleanup()


asyncio.run(smoke(*sys.argv[1:]))
print("PASS:", aiohttp.__version__, "native extensions, HTTP, HTTPS, WebSocket")
