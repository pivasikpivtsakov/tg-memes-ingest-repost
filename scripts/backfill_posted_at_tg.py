#!/usr/bin/env python3
"""Mark memes matched to a target channel post as sent, dated by that post."""
import argparse
import asyncio
import logging
import sys
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from itertools import batched
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))

from telethon import TelegramClient
from telethon.tl.types import Message

from sender_tg_app.config import config
from shared.channel_posts import post_media_type
from shared.db.models import MediaType
from shared.db.repositories.media import MediaRepository
from shared.db.session import AsyncDatabaseManager
from shared.db.time import to_db_time
from shared.logger import setup_logging

logger = logging.getLogger(__name__)

_BATCH_SIZE = 100


@dataclass
class _Report:
    total: int
    checked: int = 0
    written: int = 0
    changed_meanwhile: int = 0
    missing: list[int] = field(default_factory=list)
    mismatched: list[int] = field(default_factory=list)


def _post_dates(
    *,
    messages: Sequence[Message | None],
    media_types: Mapping[int, MediaType],
    report: _Report,
) -> dict[int, datetime]:
    found = {message.id: message for message in messages if message is not None}
    dates: dict[int, datetime] = {}
    for message_id, media_type in media_types.items():
        message = found.get(message_id)
        if message is None:
            report.missing.append(message_id)
        elif post_media_type(message) != media_type:
            report.mismatched.append(message_id)
        else:
            dates[message_id] = to_db_time(message.date)
    return dates


def _log_summary(report: _Report) -> None:
    logger.info(f"Written: {report.written}, changed meanwhile: {report.changed_meanwhile}")
    logger.info(f"Deleted from the channel: {len(report.missing)}")
    if report.missing:
        logger.info(f"Deleted post ids: {', '.join(map(str, report.missing))}")
    logger.info(f"Media type differs from the post: {len(report.mismatched)}")
    if report.mismatched:
        logger.info(f"Mismatched post ids: {', '.join(map(str, report.mismatched))}")


async def main(*, chat_id: int) -> int:
    db = AsyncDatabaseManager(config.database_url)
    medias = MediaRepository(db)
    try:
        pending = await medias.list_by_where("posted_message_id IS NOT NULL AND posted_at_tg IS NULL")
        media_types = {
            media.posted_message_id: media.media_type
            for media in pending
            if media.posted_message_id is not None
        }
        if not media_types:
            logger.info("Nothing to backfill")
            return 0
        report = _Report(total=len(media_types))

        client = TelegramClient(config.session_name, config.api_id, config.api_hash)
        client.flood_sleep_threshold = 24 * 3600
        async with client:
            entity = await client.get_entity(chat_id)
            for batch in batched(sorted(media_types), _BATCH_SIZE, strict=False):
                messages = await client.get_messages(entity, ids=list(batch))
                dates = _post_dates(
                    messages=messages,
                    media_types={message_id: media_types[message_id] for message_id in batch},
                    report=report,
                )
                written = await medias.mark_sent_at_post_dates(dates)
                report.checked += len(batch)
                report.written += written
                report.changed_meanwhile += len(dates) - written
                logger.info(f"Checked {report.checked}/{report.total} posts, {report.written} written")
        _log_summary(report)
        return 0
    finally:
        await db.dispose()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--chat", type=int, default=int(config.target_chat_id))
    args = parser.parse_args()
    setup_logging(logging.INFO)
    sys.exit(asyncio.run(main(chat_id=args.chat)))
