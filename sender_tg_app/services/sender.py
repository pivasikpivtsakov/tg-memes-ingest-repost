import asyncio
import logging
from dataclasses import dataclass
from io import BytesIO
from typing import Any

from telethon import TelegramClient, utils
from telethon.errors import FileReferenceExpiredError, FloodWaitError, MediaEmptyError
from telethon.tl.types import (
    Channel,
    Chat,
    DocumentAttributeSticker,
    DocumentAttributeVideo,
    InputMediaUploadedDocument,
    InputStickerSetEmpty,
    User,
)

from sender_tg_app.services.video_thumbnail import generate_video_thumbnail, needs_own_thumbnail
from shared.db.models import MediaType
from shared.services.media import MediaMetadata, MediaService

logger = logging.getLogger(__name__)

# Telegram albums hold at most 10 items. A longer list goes out in pages.
_ALBUM_LIMIT = 10


@dataclass
class _MemeFile:
    media: MediaMetadata
    kwargs: dict[str, Any]


class MemesSender:
    def __init__(
        self, 
        client: TelegramClient, 
        media_service: MediaService,
        target_chat_id: str,
        include_caption: bool = True,
    ) -> None:
        self.client = client
        self.media_service = media_service
        self.target_chat_id = target_chat_id
        self.include_caption = include_caption
        self._resolved_entity = None
        self._log = self._make_log()

    def _make_log(self, **extra: object) -> logging.LoggerAdapter[logging.Logger]:
        return logging.LoggerAdapter(
            logger=logger,
            extra={"category": "send", "target_chat_id": self.target_chat_id, **extra},
            merge_extra=True,
        )

    def _media_log(self, media: MediaMetadata) -> logging.LoggerAdapter[logging.Logger]:
        return self._make_log(
            media_id=media.id,
            media_type=media.media_type,
            chat_id=media.chat_id,
        )
    
    async def _resolve_target_chat(self) -> User | Chat | Channel:
        """Resolve the destination chat once."""
        if self._resolved_entity is None:
            try:
                entity_id = int(self.target_chat_id)
                self._log.info(f"Resolving entity for: {entity_id}")
                self._resolved_entity = await self.client.get_entity(entity_id)
                self._log.info(f"Successfully resolved entity: {self._resolved_entity.title if hasattr(self._resolved_entity, 'title') else entity_id}")
            except Exception as e:
                self._log.error(f"Failed to resolve entity {self.target_chat_id}: {e}")
                raise
        return self._resolved_entity
    
    async def send_meme(self) -> bool | None:
        """
        Send one unsent meme to the configured channel.

        Returns:
            True if sent, False if send failed, None if there is nothing to send.
        """
        self._log.info(f"Attempting to send a meme to {self.target_chat_id}")
        
        await self._resolve_target_chat()

        media = await self.media_service.get_unsent_media()

        if media is None:
            self._log.info("No unsent memes found in database")
            return None

        self._media_log(media).info(f"Found unsent {media.media_type} #{media.id} to send")
        return await self._send_meme_or_album(media)

    async def _send_meme_or_album(self, media: MediaMetadata) -> bool:
        """Send a standalone media item or the unsent remainder of its album."""
        if media.grouped_id is None:
            return await self._send_single_meme(media)

        siblings = await self.media_service.get_unsent_album_siblings(
            chat_id=media.chat_id,
            grouped_id=media.grouped_id,
        )
        if len(siblings) >= 2:
            self._log.info(
                f"Sending album grouped_id={media.grouped_id} "
                f"({len(siblings)} unsent items)",
                extra={"chat_id": media.chat_id},
            )
            return await self._send_album(siblings)
        if len(siblings) == 1:
            return await self._send_single_meme(siblings[0])
        return await self._send_single_meme(media)
    
    def _log_send_error(
        self,
        log: logging.LoggerAdapter[logging.Logger],
        what: str,
        exc: Exception,
    ) -> bool:
        # Leave the row unsent. The next run retries it.
        if isinstance(exc, FloodWaitError):
            log.error(
                f'FloodWaitError: Telegram requires waiting {exc.seconds} seconds. '
                f'{what} NOT marked as sent. Please try again later.'
            )
        elif isinstance(exc, (FileReferenceExpiredError, MediaEmptyError)):
            log.error(
                f'Telegram media error for {what}: {exc}. '
                'NOT marked as sent, will retry on next run.'
            )
        else:
            log.error(f'Failed to send {what}: {exc}. NOT marked as sent, will retry on next run.')
        return False

    async def _load_meme(self, media: MediaMetadata) -> _MemeFile | None:
        log = self._media_log(media)
        try:
            data = self.media_service.get_media_data(media.file_path)
        except Exception as e:
            log.warning(
                f'{media.media_type.capitalize()} #{media.id} could not be retrieved from MinIO '
                f'(key: {media.file_path}): {e}. NOT marked as sent, will retry on next run.'
            )
            return None

        # The name is the extension. Without it Telethon sends the bytes as a document.
        file_buffer = BytesIO(data)
        file_buffer.name = media.file_path
        kwargs: dict[str, Any] = {
            'file': file_buffer,
            'caption': media.caption if self.include_caption and media.caption else None,
            # A photo stays a photo.
            'force_document': False,
        }
        if media.media_type != MediaType.VIDEO:
            return _MemeFile(media=media, kwargs=kwargs)

        # The client plays the video instead of downloading it first.
        kwargs['supports_streaming'] = True
        is_round = bool(media.round_message)
        if is_round:
            kwargs['video_note'] = True
        if media.video_sticker:
            kwargs['mime_type'] = media.mime_type or 'video/webm'
            kwargs['nosound_video'] = True
        width = media.width or 0
        height = media.height or 0
        # Width and height are ours. Telethon and Telegram guess them wrong.
        if width > 1 and height > 1:
            attributes: list[Any] = [
                DocumentAttributeVideo(
                    duration=media.duration or 0,
                    w=width,
                    h=height,
                    supports_streaming=True,
                    video_codec=media.video_codec,
                    round_message=is_round,
                    nosound=True if media.video_sticker else None,
                )
            ]
            if media.video_sticker:
                attributes.append(DocumentAttributeSticker(alt='', stickerset=InputStickerSetEmpty()))
            kwargs['attributes'] = attributes
        # Telegram draws no preview for a video of 10 MB or more.
        if needs_own_thumbnail(len(data)):
            try:
                thumb_data = await asyncio.to_thread(generate_video_thumbnail, data)
            except Exception as e:
                log.warning(
                    f'Failed to generate thumbnail for video #{media.id}: {e}. Sending without thumbnail'
                )
            else:
                thumb = BytesIO(thumb_data)
                thumb.name = 'thumb.jpg'
                kwargs['thumb'] = thumb
                log.info(f'Generated own thumbnail for video #{media.id} ({len(thumb_data)} bytes)')
        return _MemeFile(media=media, kwargs=kwargs)

    async def _send_one_file(self, meme_file: _MemeFile) -> bool:
        media = meme_file.media
        log = self._media_log(media)
        caption = meme_file.kwargs.get('caption')
        caption_preview = ''
        if isinstance(caption, str) and caption:
            shown = caption if len(caption) <= 50 else f'{caption[:50]}...'
            caption_preview = f" with caption: '{shown}'"
        log.info(
            f'Sending {media.media_type} #{media.id} ({media.file_path}) '
            f'to {self.target_chat_id}{caption_preview}'
        )
        try:
            message = await self.client.send_file(entity=self._resolved_entity, **meme_file.kwargs)
        except Exception as e:
            return self._log_send_error(log, f'{media.media_type.capitalize()} #{media.id}', e)
        await self.media_service.mark_media_as_sent(media.id, posted_message_id=message.id)
        log.info(
            f'✓ Successfully sent {media.media_type} #{media.id} '
            f'(message ID: {message.id}, chat: {self.target_chat_id})'
        )
        return True

    async def _send_single_meme(self, media: MediaMetadata) -> bool:
        item = await self._load_meme(media)
        if item is None:
            return False
        return await self._send_one_file(item)

    async def _send_album(self, medias: list[MediaMetadata]) -> bool:
        """Load album items, then post them together. A missing MinIO object is skipped."""
        items: list[_MemeFile] = []
        for media in medias:
            item = await self._load_meme(media)
            if item is not None:
                items.append(item)
        if not items:
            return False

        # A round or a video sticker cannot sit in an album. It goes out alone, in place.
        pending: list[_MemeFile] = []

        async def send_batch() -> bool:
            group = list(pending)
            pending.clear()
            if len(group) == 1:
                return await self._send_one_file(group[0])
            return await self._send_files_as_album(group)

        for item in items:
            alone = bool(item.media.round_message or item.media.video_sticker)
            if not alone:
                pending.append(item)
                continue
            if pending and not await send_batch():
                return False
            if not await self._send_one_file(item):
                return False
        if not pending:
            return True
        return await send_batch()

    async def _send_files_as_album(self, group: list[_MemeFile]) -> bool:
        """Send already loaded files as one Telegram album."""
        log = self._make_log(chat_id=group[0].media.chat_id)
        ids_preview = ', '.join(f'#{item.media.id}' for item in group)
        log.info(f'Sending album ({len(group)} files: {ids_preview}) to {self.target_chat_id}')

        for offset in range(0, len(group), _ALBUM_LIMIT):
            chunk = group[offset:offset + _ALBUM_LIMIT]
            # A leftover single cannot be its own album.
            if len(chunk) == 1:
                if not await self._send_one_file(chunk[0]):
                    return False
                continue
            chunk_ids = ', '.join(f'#{item.media.id}' for item in chunk)
            try:
                files = []
                captions = []
                for item in chunk:
                    kwargs = item.kwargs
                    captions.append(kwargs.get('caption') or '')
                    # A photo stays a stream so Telethon can compress it. A video is uploaded
                    # with its thumbnail: send_file's album path would otherwise drop both.
                    if item.media.media_type != MediaType.VIDEO:
                        files.append(kwargs['file'])
                        continue
                    attributes, mime_type = utils.get_attributes(
                        kwargs['file'],
                        mime_type=kwargs.get('mime_type'),
                        attributes=kwargs.get('attributes'),
                        supports_streaming=bool(kwargs.get('supports_streaming')),
                        thumb=kwargs.get('thumb'),
                    )
                    kwargs['file'].seek(0)
                    uploaded = await self.client.upload_file(kwargs['file'])
                    thumb = kwargs.get('thumb')
                    if thumb is not None:
                        thumb.seek(0)
                        thumb = await self.client.upload_file(thumb)
                    # nosound_video keeps a silent clip as a video. Sound is unaffected.
                    files.append(InputMediaUploadedDocument(
                        file=uploaded,
                        mime_type=mime_type,
                        attributes=attributes,
                        thumb=thumb,
                        nosound_video=True,
                    ))
                sent = await self.client.send_file(
                    entity=self._resolved_entity,
                    file=files,
                    caption=captions,
                    force_document=False,
                    supports_streaming=True,
                )
                messages = sent if isinstance(sent, list) else [sent]
                posted = {
                    item.media.id: message.id
                    for item, message in zip(chunk, messages, strict=False)
                    if message is not None
                }
                if len(posted) != len(chunk):
                    log.warning(
                        'Album send returned %s messages for %s files (%s)',
                        len(posted),
                        len(chunk),
                        chunk_ids,
                    )
                await self.media_service.mark_medias_as_sent(posted)
            except Exception as e:
                return self._log_send_error(log, f'Album ({chunk_ids})', e)

        log.info(f'✓ Successfully sent album ({ids_preview}) to {self.target_chat_id}')
        return True
