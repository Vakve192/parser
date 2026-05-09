import asyncio
import aiosqlite
from datetime import datetime
from typing import Optional, List, Tuple
from aiogram import Bot
from aiogram.types import Message, InputMediaVideo, InputMediaPhoto
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger
from config import SOURCE_CHANNEL_ID
from logger_config import logger


class MediaGroupCollector:
    def __init__(self, bot: Bot, target_channel_id: int, db_path: str = "queue.db"):
        self.bot = bot
        self.target_channel_id = target_channel_id
        self.db_path = db_path
        self.db: Optional[aiosqlite.Connection] = None
        
        # Налаштування планувальника
        self.scheduler = AsyncIOScheduler()
        
        # Використовуємо CronTrigger для точного часу
        # Відправка кожні 30 хвилин
        self.scheduler.add_job(
            self.send_one_from_queue,
            CronTrigger(minute="*/30")  # Спрацьовує на 0-й та 30-й хвилині кожної години
        )
        
        self.scheduler.start()
        logger.info("Планувальник запущено: відправка за розкладом (кожні 30 хвилин)")

    async def initialize(self) -> None:
        """
        Інітіалізація підключення до БД та створення таблиці.
        Цей метод повинен викликатись після створення об'єкту.
        """
        try:
            self.db = await aiosqlite.connect(self.db_path)
            await self._create_table()
            logger.info(f"Підключення до БД встановлено: {self.db_path}")
        except Exception as e:
            logger.error(f"Помилка при інітіалізації БД: {e}")
            raise

    async def _create_table(self) -> None:
        """
        Створює таблицю queue, якщо вона не існує.
        """
        if not self.db:
            raise RuntimeError("Database connection not initialized")
        
        create_table_sql = """
        CREATE TABLE IF NOT EXISTS queue (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            media_group_id TEXT NOT NULL,
            origin_msg_id INTEGER,
            file_id TEXT NOT NULL,
            file_type TEXT NOT NULL,
            caption TEXT,
            added_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
        """
        await self.db.execute(create_table_sql)
        await self.db.commit()
        logger.info("Таблиця queue готова")

    async def add_message(self, message: Message, custom_caption: str, custom_group_id: str) -> None:
        if not self.db: return

        try:
            file_id = ""
            file_type = ""
            if message.video:
                file_id = message.video.file_id
                file_type = "video"
            elif message.photo:
                file_id = message.photo[-1].file_id
                file_type = "photo"
            else: return

            # Використовуємо переданий group_id, щоб відео не розліталися
            insert_sql = """
            INSERT INTO queue (media_group_id, origin_msg_id, file_id, file_type, caption)
            VALUES (?, ?, ?, ?, ?)
            """
            await self.db.execute(insert_sql, (custom_group_id, message.message_id, file_id, file_type, custom_caption))
            await self.db.commit()
        except Exception as e:
            logger.error(f"Помилка БД: {e}")

    async def update_message_in_db(self, message: Message) -> None:
        """
        Знаходить запис у базі за origin_msg_id та оновлює текст (HTML).
        """
        if not self.db:
            return

        # Отримуємо новий HTML текст
        new_caption = message.html_text if (message.text or message.caption) else ""
        
        # Оновлюємо опис для всіх рядків, які належать цьому повідомленню
        update_sql = "UPDATE queue SET caption = ? WHERE origin_msg_id = ?"
        
        try:
            await self.db.execute(update_sql, (new_caption, message.message_id))
            await self.db.commit()
        except Exception as e:
            logger.error(f"Помилка при оновленні бази: {e}")

    async def delete_from_queue(self, original_message_id: int) -> None:
        """
        Видаляє запис з черги за original_message_id.
        """
        if not self.db:
            logger.error("Database connection not initialized")
            return

        try:
            delete_sql = "DELETE FROM queue WHERE origin_msg_id = ?"
            await self.db.execute(delete_sql, (original_message_id,))
            await self.db.commit()
            logger.info(f"Запис для повідомлення {original_message_id} видалено з БД")
        except Exception as e:
            logger.error(f"Помилка при видаленні повідомлення: {e}")

    async def send_one_from_queue(self) -> None:
        if not self.db:
            return

        try:
            # 1. Отримуємо найстарішу групу
            cursor = await self.db.execute(
                "SELECT DISTINCT media_group_id FROM queue ORDER BY added_at ASC LIMIT 1"
            )
            result = await cursor.fetchone()
            if not result:
                return

            group_id = result[0]
            
            # 2. Отримуємо всі файли цієї групи
            cursor = await self.db.execute(
                "SELECT file_id, file_type, caption FROM queue WHERE media_group_id = ? ORDER BY id ASC",
                (group_id,)
            )
            rows = await cursor.fetchall()
            if not rows:
                return

            media_list = []
            # Важливо: опис (caption) додається ТІЛЬКИ до першого елемента альбому
            main_caption = rows[0][2] 

            for i, (file_id, file_type, _) in enumerate(rows):
                # Визначаємо, чи додавати опис до цього елемента
                current_caption = main_caption if i == 0 else None
                
                if file_type == "video":
                    media_list.append(InputMediaVideo(
                        media=file_id,
                        caption=current_caption,
                        parse_mode="HTML"
                    ))
                elif file_type == "photo":
                    media_list.append(InputMediaPhoto(
                        media=file_id,
                        caption=current_caption,
                        parse_mode="HTML"
                    ))

            # 3. ВІДПРАВКА ЯК НОВОГО ПОВІДОМЛЕННЯ (прибирає "Переслано від")
            try:
                await self.bot.send_media_group(
                    chat_id=self.target_channel_id,
                    media=media_list
                )
                logger.info(f"✅ Альбом {group_id} успішно відправлено без позначки пересилання")

                # 4. Видалення з бази
                await self.db.execute("DELETE FROM queue WHERE media_group_id = ?", (group_id,))
                await self.db.commit()
            except Exception as e:
                logger.error(f"❌ Помилка відправки альбому: {e}")

        except Exception as e:
            logger.error(f"Помилка у send_one_from_queue: {e}")

    async def cleanup(self) -> None:
        """
        Зупинка планувальника та закриття БД при вимкненні бота.
        """
        try:
            self.scheduler.shutdown()
            if self.db:
                await self.db.close()
            logger.info("Media group collector очищено")
        except Exception as e:
            logger.error(f"Помилка при очищенні collector: {e}")
