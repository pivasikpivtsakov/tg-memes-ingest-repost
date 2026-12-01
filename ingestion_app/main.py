import asyncio
import logging
import sys

from telethon import TelegramClient

from ingestion_app.config import config
from ingestion_app.handlers.message import media_service, register_message_handler
from shared.logger import setup_logging

logger = logging.getLogger(__name__)


async def main() -> None:
    client = TelegramClient(
        config.session_name,
        config.api_id,
        config.api_hash
    )

    logger.info("Starting Telegram client...")

    try:
        async with client:
            logger.info("Client started successfully!")

            me = await client.get_me()
            username = f"@{me.username}" if me.username else "No username"
            logger.info(f"Logged in as: {me.first_name} {username} (ID: {me.id})")

            register_message_handler(client)

            logger.info("Listening for incoming messages... Press Ctrl+C to stop.")
            await client.run_until_disconnected()

        logger.info("Shutting down client...")

    except Exception as e:
        logger.error(f"Error in main loop: {e}", exc_info=True)
        raise
    finally:
        await media_service.dispose()


def run() -> None:
    setup_logging(log_format=config.log_format)
    
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        logger.info("Application stopped by user")
    except Exception as e:
        logger.error(f"Application error: {e}", exc_info=True)
        sys.exit(1)


if __name__ == '__main__':
    run()
