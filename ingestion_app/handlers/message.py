import logging
import os
from telethon import events, TelegramClient
from telethon.tl.types import (
    Channel,
    Document,
    DocumentAttributeFilename,
    DocumentAttributeSticker,
    DocumentAttributeVideo,
    User,
)
from telethon.tl.custom.message import Message

from ingestion_app.config import config
from shared.db.models import MediaType
from shared.redis import create_redis
from shared.services import AllowedChatsService, MediaService

logger = logging.getLogger(__name__)

# Video size limit: 50 MB
MAX_VIDEO_SIZE_BYTES = 50 * 1024 * 1024

media_service = MediaService(
    config.database_url,
    config.minio_endpoint,
    config.minio_access_key,
    config.minio_secret_key,
    config.minio_bucket,
    config.minio_secure
)

redis_client = create_redis(config.redis_url)
allowed_chats = AllowedChatsService(redis=redis_client)


def get_sender_name(sender: User | Channel) -> str:
    if getattr(sender, 'first_name', None) and getattr(sender, 'last_name', None):
        return f"{sender.first_name} {sender.last_name}"
    if getattr(sender, 'title', None):
        return sender.title
    return 'Unknown'


def extract_video_attributes(
    video: Document,
) -> tuple[int, int, float, str | None, bool | None, bool, str | None]:
    """Extract width, height, duration, codec, round/sticker flags, and filename from video attributes."""
    video_attrs = []
    filename: str | None = None
    video_sticker = False
    for attr in video.attributes:
        if isinstance(attr, DocumentAttributeVideo):
            video_attrs.append(attr)
        elif isinstance(attr, DocumentAttributeFilename):
            filename = attr.file_name
        elif isinstance(attr, DocumentAttributeSticker):
            video_sticker = True
    video_attr = video_attrs[-1]
    if not video_sticker and video.mime_type.lower() == 'video/webm':
        video_sticker = True
    return (
        video_attr.w,
        video_attr.h,
        video_attr.duration,
        video_attr.video_codec,
        video_attr.round_message,
        video_sticker,
        filename,
    )


def determine_video_extension(video: Document, filename: str | None) -> str:
    """Determine video file extension from filename or mime_type."""
    file_ext = 'mp4'
    if filename:
        _, ext = os.path.splitext(filename)
        if ext and len(ext) > 1:
            file_ext = ext[1:].lower()
    elif video.mime_type:
        mime_parts = video.mime_type.lower().split('/')
        if len(mime_parts) == 2 and mime_parts[1] in ['mp4', 'webm', 'mov', 'avi', 'mkv', 'quicktime']:
            file_ext = 'mov' if mime_parts[1] == 'quicktime' else mime_parts[1]
    return file_ext


def _ingest_log(
    *,
    chat_id: int | None = None,
    user_id: int | None = None,
) -> logging.LoggerAdapter[logging.Logger]:
    return logging.LoggerAdapter(
        logger=logger,
        extra={"category": "ingest", "chat_id": chat_id, "user_id": user_id},
        merge_extra=True,
    )


async def save_media_from_message(
    client: TelegramClient,
    message: Message,
    *,
    chat_id: int,
    sender_id: int,
    sender_name: str,
    chat_title: str,
    grouped_id: int | None = None,
    album_position: int | None = None,
) -> None:
    """Download and persist photo/video from a Telegram message."""
    message_id = message.id
    log = _ingest_log(chat_id=chat_id, user_id=sender_id)

    if message.photo:
        photo = message.photo
        log.info(
            f"Message #{message_id} contains a photo (ID: {photo.id})",
            extra={"media_type": MediaType.PHOTO},
        )

        media_bytes = await client.download_media(message, file=bytes)

        largest_size = max(photo.sizes, key=lambda s: getattr(s, 'size', 0))
        width = getattr(largest_size, 'w', None)
        height = getattr(largest_size, 'h', None)

        media_type = MediaType.PHOTO
        telegram_id = photo.id
        duration = None
        video_codec = None
        round_message = None
        video_sticker = False
        mime_type = 'image/jpeg'
        file_extension = 'jpg'
        created_at = photo.date
    elif message.video:
        video = message.video

        log.info(
            f"Message #{message_id} contains a video (ID: {video.id}, "
            f"Size: {video.size / (1024 * 1024):.2f} MB)",
            extra={"media_type": MediaType.VIDEO},
        )

        media_bytes = await client.download_media(message, file=bytes)

        width, height, duration, video_codec, round_message, video_sticker, filename = extract_video_attributes(video)
        file_extension = determine_video_extension(video, filename)

        media_type = MediaType.VIDEO
        telegram_id = video.id
        mime_type = video.mime_type
        created_at = video.date
    else:
        return

    file_path, is_duplicate = await media_service.save_media(
        media_type=media_type,
        media_data=media_bytes,
        chat_id=chat_id,
        message_id=message_id,
        sender_id=sender_id,
        sender_name=sender_name,
        chat_title=chat_title,
        caption=message.text or None,
        telegram_id=telegram_id,
        width=width,
        height=height,
        duration=duration,
        mime_type=mime_type,
        file_extension=file_extension,
        created_at=created_at,
        video_codec=video_codec,
        round_message=round_message,
        video_sticker=video_sticker,
        grouped_id=grouped_id,
        album_position=album_position,
    )

    log.info(
        f"{media_type.capitalize()} {'duplicate' if is_duplicate else 'saved'}: {file_path}",
        extra={"media_type": media_type},
    )


async def _handle_new_message(client: TelegramClient, event: events.NewMessage.Event) -> None:
    log = _ingest_log(chat_id=event.chat_id)
    try:
        # Album items arrive through the album handler.
        if event.message.grouped_id is not None:
            return

        chat_id = event.chat_id
        if not await allowed_chats.is_allowed(chat_id=chat_id):
            return

        sender = await event.get_sender()
        chat = await event.get_chat()
        sender_id = sender.id
        sender_name = get_sender_name(sender)
        chat_title = getattr(chat, 'title', 'Private Chat')
        log = _ingest_log(chat_id=chat_id, user_id=sender_id)

        message_text = event.message.text or '<non-text message>'
        message_id = event.message.id
        has_photo = bool(event.message.photo)
        has_video = bool(event.message.video)
        has_any_text = bool(event.message.text)
        is_repost = bool(event.message.fwd_from)
        has_markup = bool(event.message.reply_markup)
        should_save = (
            (has_photo or has_video)
            and not has_any_text
            and not is_repost
            and not has_markup
        )

        log.info(
            f"Message #{message_id} from {sender_name} (ID: {sender_id}) "
            f"in '{chat_title}' (Chat ID: {chat_id}): {message_text}",
        )

        eligible = _saveable_items([event.message], log=log)
        if not eligible:
            return

        if should_save:
            await save_media_from_message(
                client,
                event.message,
                chat_id=chat_id,
                sender_id=sender_id,
                sender_name=sender_name,
                chat_title=chat_title,
            )
    except Exception as e:
        log.error(f"Error handling message: {e}", exc_info=True)


def _saveable_items(
    messages: list[Message],
    *,
    log: logging.LoggerAdapter[logging.Logger],
) -> list[tuple[int, Message]]:
    eligible = []
    for position, message in enumerate(messages):
        if message.photo:
            eligible.append((position, message))
            continue
        if message.video is None:
            continue
        if message.video.size > MAX_VIDEO_SIZE_BYTES:
            log.info(
                f"Message #{message.id} video too large "
                f"({message.video.size / (1024 * 1024):.2f} MB > 50 MB). Skipping.",
                extra={"media_type": MediaType.VIDEO},
            )
            continue
        eligible.append((position, message))
    return eligible


async def _handle_album(client: TelegramClient, event: events.Album.Event) -> None:
    log = _ingest_log(chat_id=event.chat_id)
    try:
        chat_id = event.chat_id
        if not await allowed_chats.is_allowed(chat_id=chat_id):
            return

        sender = await event.get_sender()
        chat = await event.get_chat()
        sender_id = sender.id
        sender_name = get_sender_name(sender)
        chat_title = getattr(chat, 'title', 'Private Chat')
        grouped_id = event.grouped_id
        log = _ingest_log(chat_id=chat_id, user_id=sender_id)

        has_any_text = any(message.text for message in event.messages)
        is_repost = any(message.fwd_from for message in event.messages)
        has_markup = any(message.reply_markup for message in event.messages)

        log.info(
            f"Album {grouped_id} from {sender_name} (ID: {sender_id}) "
            f"in '{chat_title}' (Chat ID: {chat_id}): {len(event.messages)} items"
        )

        if has_any_text or is_repost or has_markup:
            log.info(
                f"Album {grouped_id} skipped "
                f"(text={bool(has_any_text)}, forward={is_repost}, markup={has_markup})"
            )
            return

        eligible = _saveable_items(event.messages, log=log)
        if not eligible:
            return

        use_album = len(eligible) >= 2
        for position, message in eligible:
            try:
                await save_media_from_message(
                    client,
                    message,
                    chat_id=chat_id,
                    sender_id=sender_id,
                    sender_name=sender_name,
                    chat_title=chat_title,
                    grouped_id=grouped_id if use_album else None,
                    album_position=position if use_album else None,
                )
            except Exception as e:
                log.error(
                    f"Error saving album {grouped_id} item #{message.id}: {e}",
                    exc_info=True,
                )
    except Exception as e:
        log.error(f"Error handling album: {e}", exc_info=True)


def register_message_handler(client: TelegramClient) -> None:
    """Register new message and album event handlers."""
    logger.info("Registering message handler", extra={"category": "ingest"})

    @client.on(events.NewMessage())
    async def handle_new_message(event: events.NewMessage.Event) -> None:
        await _handle_new_message(client, event)

    @client.on(events.Album())
    async def handle_album(event: events.Album.Event) -> None:
        await _handle_album(client, event)
