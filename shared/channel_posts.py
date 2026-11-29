from telethon.tl.types import Message, MessageMediaPhoto

from shared.db.models import MediaType


def post_media_type(message: Message) -> MediaType | None:
    if message.fwd_from is not None:
        return None
    if isinstance(message.media, MessageMediaPhoto):
        return MediaType.PHOTO
    if message.video is not None:
        return MediaType.VIDEO
    return None
