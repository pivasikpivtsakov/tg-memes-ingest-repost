from collections.abc import Awaitable, Callable
import logging
from typing import Any

from aiogram import BaseMiddleware
from aiogram.types import TelegramObject, Update, User
from aiogram.utils.i18n import gettext as _

from shared.logger import bind_user_id
from shared.services import AdminsService

logger = logging.getLogger(__name__)


class AccessMiddleware(BaseMiddleware):
    def __init__(self, *, admins: AdminsService) -> None:
        self._admins = admins

    async def __call__(
        self,
        handler: Callable[[TelegramObject, dict[str, Any]], Awaitable[Any]],
        event: TelegramObject,
        data: dict[str, Any],
    ) -> Any:
        user: User | None = data.get("event_from_user")
        if user is None:
            return None
        with bind_user_id(user.id):
            is_super_admin = await self._admins.is_super(user_id=user.id)
            if not is_super_admin:
                is_admin = await self._admins.contains(user_id=user.id)
                if not is_admin:
                    logger.warning("Access denied", extra={"category": "access"})
                    await _reject(event)
                    return None
            data["is_super_admin"] = is_super_admin
            result = await handler(event, data)
            return result


async def _reject(event: TelegramObject) -> None:
    text = _("access.denied")
    if not isinstance(event, Update):
        return
    if event.message is not None:
        await event.message.answer(text)
    elif event.callback_query is not None:
        await event.callback_query.answer(text, show_alert=True)
