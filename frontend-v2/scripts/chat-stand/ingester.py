"""Only the reader of the chat journals. In the app it runs in the worker,
together with much that a test stand must not start."""
import asyncio
import logging

from app.services.chat_core.ingest import journal_ingester


async def main():
    logging.basicConfig(level=logging.INFO)
    await journal_ingester.start()
    await asyncio.Event().wait()


asyncio.run(main())
