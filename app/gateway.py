from aiogram import Bot, Dispatcher, F
from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError
from aiogram.fsm.context import FSMContext
from aiogram.fsm.storage.base import DefaultKeyBuilder
from aiogram.fsm.storage.redis import RedisStorage
from aiogram.fsm.strategy import FSMStrategy
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message, WebAppInfo
from redis.asyncio import Redis

from .commands import command, ticket
from .callbacks import issue
from .security import UserContext
from .polling import poll


async def serve(pool, settings):
    storage = RedisStorage(Redis.from_url(settings.redis), key_builder=DefaultKeyBuilder(with_bot_id=True),
                           state_ttl=300, data_ttl=300)
    dispatcher = Dispatcher(storage=storage, fsm_strategy=FSMStrategy.USER_IN_TOPIC,
                            events_isolation=storage.create_isolation())
    bot = Bot(settings.token)

    @dispatcher.message(F.chat.type == "private", F.text)
    async def receive(message: Message, state: FSMContext, event_update):
        if not message.from_user or message.from_user.id != message.chat.id:
            return
        ctx = UserContext(bot.id, message.from_user.id, message.chat.id, message.message_thread_id or 0,
                          event_update.update_id)
        if ctx.user_id not in settings.allowed:
            await message.answer("Hồ sơ chưa được cấp quyền.")
            return
        text = message.text.strip()
        if text == "/configure":
            await state.set_state("preferences")
            await message.answer("Nhập mode quota delay, ví dụ: mixed 2 15. /cancel để thoát.")
            return
        if await state.get_state() == "preferences":
            if not text.startswith("/"):
                text = "/settings " + text
            if text == "/cancel":
                await state.clear()
                await message.answer("Đã thoát cấu hình.")
                return
        reply = await command(pool, ctx, text, settings)
        await state.clear()
        keyboard = None
        if text == "/connect" and reply.startswith("Mở cổng"):
            url = settings.portal + "/connect#" + ticket(ctx, settings)
            keyboard = InlineKeyboardMarkup(inline_keyboard=[[
                InlineKeyboardButton(text="Kết nối tài khoản", web_app=WebAppInfo(url=url))]])
        elif text in {"/deleteaccount", "/logout"} and ctx.user_id in settings.allowed:
            token = await issue(pool, ctx, "/deleteaccount confirm")
            reply = "Xác nhận xóa hồ sơ, lịch sử và credential của bạn?"
            keyboard = InlineKeyboardMarkup(inline_keyboard=[[
                InlineKeyboardButton(text="Xác nhận xóa", callback_data=token)]])
        await message.answer(reply, reply_markup=keyboard)

    @dispatcher.callback_query()
    async def callback(query: CallbackQuery, event_update):
        if (not isinstance(query.message, Message) or query.message.chat.type != "private"
                or query.message.chat.id != query.from_user.id or query.from_user.id not in settings.allowed):
            await query.answer()
            return
        ctx = UserContext(bot.id, query.from_user.id, query.message.chat.id, query.message.message_thread_id or 0,
                          event_update.update_id)
        reply = await command(pool, ctx, "/callback", settings, callback=query.data or "")
        try:
            await query.answer()
        except TelegramBadRequest:
            pass  # A slow/replayed update may already have lost its callback spinner.
        await query.message.answer(reply)

    try:
        # A blocked chat or expired callback cannot pin the global polling offset.
        @dispatcher.errors()
        async def permanent_delivery_error(event):
            if isinstance(event.exception, (TelegramForbiddenError, TelegramBadRequest)):
                return True
            raise event.exception

        await poll(pool, bot, dispatcher)
    finally:
        await storage.close()
        await bot.session.close()
