"""The only way into the stand's closed network: one TCP port, passed on."""
import asyncio
import sys

HOST, PORT = sys.argv[1], int(sys.argv[2])


async def pipe(reader, writer):
    try:
        while data := await reader.read(65536):
            writer.write(data)
            await writer.drain()
    except OSError:
        pass
    finally:
        writer.close()


async def passed_on(reader, writer):
    try:
        there = await asyncio.open_connection(HOST, PORT)
    except OSError:
        return writer.close()
    await asyncio.gather(pipe(reader, there[1]), pipe(there[0], writer))


async def main():
    async with await asyncio.start_server(passed_on, "0.0.0.0", PORT) as server:
        await server.serve_forever()


asyncio.run(main())
