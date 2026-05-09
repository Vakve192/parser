"""
Telegram Media Group Forwarder Bot
Forwards messages from SOURCE_CHANNEL_ID to TARGET_CHANNEL_ID
Properly handles media groups (albums) by forwarding them as single messages
"""
import sys

# Примусово встановлюємо UTF-8 для консолі Windows
if sys.platform == "win32":
    sys.stdout.reconfigure(encoding='utf-8')
    sys.stderr.reconfigure(encoding='utf-8')

import asyncio
import logging
import re
from typing import Optional, List, Dict, Any

from aiogram import Bot, Dispatcher, Router, F, BaseMiddleware
from aiogram.types import Message, ChatMemberUpdated, TelegramObject
from aiogram.filters import ChatMemberUpdatedFilter, MEMBER, LEFT, Command
from aiogram.enums import ParseMode

from config import BOT_TOKEN, SOURCE_CHANNEL_ID, TARGET_CHANNEL_ID
from logger_config import logger
from media_group_handler import MediaGroupCollector

# 1. Middleware для збору альбомів
class AlbumMiddleware(BaseMiddleware):
    def __init__(self, latency: float = 0.5):
        self.latency = latency
        self.album_data: Dict[str, List[Message]] = {}

    async def __call__(self, handler, event: Message, data: Dict[str, Any]):
        if not event.media_group_id:
            return await handler(event, data)

        mid = event.media_group_id
        if mid not in self.album_data:
            self.album_data[mid] = [event]
            await asyncio.sleep(self.latency)
            data["album"] = self.album_data.pop(mid)
            return await handler(event, data)
        
        self.album_data[mid].append(event)
        return

# Initialize bot and dispatcher
bot = Bot(token=BOT_TOKEN)
dispatcher = Dispatcher()

# Initialize media group collector
media_group_collector: Optional[MediaGroupCollector] = None

# Create router
router = Router()
router.channel_post.middleware(AlbumMiddleware()) # Реєструємо Middleware

# Ваше цільове посилання
TARGET_LINK = "https://t.me/vash_kanal"


# ============================================================================
# Message Handlers
# ============================================================================

@router.channel_post(F.chat.id == int(SOURCE_CHANNEL_ID))
async def handle_channel_message(message: Message, album: List[Message] = None):
    # Якщо це альбом, беремо всі повідомлення, якщо ні - тільки одне
    messages_to_process = album if album else [message]
    
    # Визначаємо спільний group_id для всіх частин альбому
    group_id = message.media_group_id or f"single_{message.message_id}"
    
    for msg in messages_to_process:
        source_html = msg.html_text if (msg.text or msg.caption) else ""
        processed_html = ""
        
        if source_html:
            # Заміна посилань
            url_pattern = r'(https?://\S+|t\.me/\S+)'
            processed_html = re.sub(url_pattern, TARGET_LINK, source_html)
        
        # Додаємо кожне відео в базу, але з однаковим group_id
        await media_group_collector.add_message(
            msg, 
            custom_caption=processed_html, 
            custom_group_id=group_id
        )


@router.edited_channel_post(F.chat.id == int(SOURCE_CHANNEL_ID))
async def handle_edited_channel_post(message: Message) -> None:
    """
    Викликається автоматично, коли ви змінюєте текст або посилання у вже опублікованому пості.
    """
    if media_group_collector:
        # Передаємо повідомлення в спеціальний метод оновлення
        await media_group_collector.update_message_in_db(message)
        logger.info(f"Текст повідомлення {message.message_id} оновлено в черзі.")


@router.message(Command("send"))
async def manual_send_command(message: Message) -> None:
    """
    Команда /send для моментальної відправки першого об'єкта з черги.
    """
    if media_group_collector:
        logger.info(f"Ручний запуск відправки користувачем {message.from_user.id}")
        await media_group_collector.send_one_from_queue()
        await message.answer("✅ Запит на відправку з черги виконано.")
    else:
        await message.answer("❌ Помилка: Collector не ініціалізований.")


@router.message()
async def handle_other_messages(message: Message) -> None:
    """
    Ignore messages from other channels/chats.
    """
    pass


# ============================================================================
# Bot Lifecycle Handlers
# ============================================================================

@router.my_chat_member(ChatMemberUpdatedFilter(member_status_changed=MEMBER))
async def on_bot_added_to_channel(event: ChatMemberUpdated) -> None:
    """
    Called when bot is added to a channel.
    """
    logger.info(f"Bot added to chat {event.chat.id} ({event.chat.title})")


@router.my_chat_member(ChatMemberUpdatedFilter(member_status_changed=LEFT))
async def on_bot_removed_from_channel(event: ChatMemberUpdated) -> None:
    """
    Called when bot is removed from a channel.
    """
    logger.info(f"Bot removed from chat {event.chat.id} ({event.chat.title})")


# ============================================================================
# Bot Setup and Cleanup
# ============================================================================

async def setup_bot() -> None:
    """
    Initialize bot settings and handlers.
    """
    global media_group_collector

    try:
        # Get bot info
        bot_info = await bot.get_me()
        logger.info(f"Bot started: @{bot_info.username} (ID: {bot_info.id})")

        # Initialize media group collector with database
        media_group_collector = MediaGroupCollector(
            bot=bot,
            target_channel_id=TARGET_CHANNEL_ID,
            db_path="queue.db"
        )
        
        # Initialize database connection and create table
        await media_group_collector.initialize()

        logger.info(f"Forwarding messages from {SOURCE_CHANNEL_ID} to {TARGET_CHANNEL_ID}")

    except Exception as e:
        logger.error(f"Failed to setup bot: {e}")
        raise


async def cleanup_bot() -> None:
    """
    Clean up bot resources.
    """
    global media_group_collector

    if media_group_collector:
        await media_group_collector.cleanup()
        logger.info("Media group collector cleaned up")

    await bot.session.close()
    logger.info("Bot session closed")


# ============================================================================
# Main Entry Point
# ============================================================================

async def main() -> None:
    """
    Main function to run the bot.
    """
    # Include router in dispatcher
    dispatcher.include_router(router)

    # Setup bot
    await setup_bot()

    try:
        # Start polling
        logger.info("Starting bot polling...")
        await dispatcher.start_polling(
            bot,
            allowed_updates=["message", "channel_post", "edited_channel_post", "my_chat_member"],
            skip_updates=True
        )
    except KeyboardInterrupt:
        logger.info("Bot interrupted by user")
    except Exception as e:
        logger.error(f"Bot error: {e}")
    finally:
        await cleanup_bot()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        logger.info("Bot stopped")
    except Exception as e:
        logger.error(f"Fatal error: {e}")
