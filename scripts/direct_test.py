"""Direct async test of the relay. Bypasses the sync client to confirm
the server is OK."""
import asyncio
import json
import websockets


async def main():
    print("connecting…")
    async with websockets.connect("ws://127.0.0.1:9333") as ws:
        print("connected, sending ping…")
        await ws.send(json.dumps({"id": 1, "cmd": "ping", "args": {}}))
        print("awaiting response…")
        resp = await asyncio.wait_for(ws.recv(), timeout=5)
        print("got:", resp)


if __name__ == "__main__":
    asyncio.run(main())
