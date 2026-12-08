import asyncio
import logging
import os
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import aiosqlite
from dotenv import load_dotenv
from pydantic import BaseModel, Field

from aiogram import Bot, Dispatcher, F, types
from aiogram.filters import Command
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import InlineKeyboardMarkup, InlineKeyboardButton, ReplyKeyboardMarkup, KeyboardButton
from apscheduler.schedulers.asyncio import AsyncIOScheduler

from google import genai
from google.genai import types as genai_types

load_dotenv()

TELEGRAM_TOKEN = os.getenv("TELEGRAM_TOKEN")
GEMINI_API_KEY = os.getenv("GEMINI_API_KEY")
DB_PATH = os.getenv("DB_PATH", "data/plants.db")
PHOTO_DB_PATH = os.getenv("PHOTO_DB_PATH", "data/photo_archive.db")
PHOTOS_DIR = os.getenv("PHOTOS_DIR", "data/photos")
EXPORT_TOKEN = os.getenv("EXPORT_TOKEN", "")
EXPORT_PORT = int(os.getenv("PORT", "10000"))
DAILY_PHOTO_LIMIT = int(os.getenv("DAILY_PHOTO_LIMIT", "10"))
BOT_TIMEZONE = os.getenv("BOT_TIMEZONE", "Europe/Kyiv")
ADMIN_ID_RAW = os.getenv("ADMIN_ID", "").strip()
ADMIN_ID = int(ADMIN_ID_RAW) if ADMIN_ID_RAW.isdigit() else None

if not TELEGRAM_TOKEN or not GEMINI_API_KEY:
    raise RuntimeError("Не заданы TELEGRAM_TOKEN или GEMINI_API_KEY в файле .env или переменных окружения")

TZ = ZoneInfo(BOT_TIMEZONE)
os.makedirs(os.path.dirname(DB_PATH) or ".", exist_ok=True)

logging.basicConfig(level=logging.INFO)
bot = Bot(token=TELEGRAM_TOKEN)
dp = Dispatcher()
ai_client = genai.Client(api_key=GEMINI_API_KEY)
scheduler = AsyncIOScheduler(timezone=TZ)


class ScheduleEdit(StatesGroup):
    waiting_for_days = State()


class PlantAnalysis(BaseModel):
    is_plant: bool = Field(description="Есть ли на фото растение")
    name: str = Field(description="Назва рослини українською мовою")
    health_status: str = Field(description="Оцінка стану українською: Здорова, Потребує уваги або Хворіє")
    diagnosis: str = Field(description="Детальний аналіз зовнішнього вигляду, листя, шкідників або проблем українською мовою")
    care_advice: str = Field(description="Конкретні рекомендації щодо догляду та лікування українською мовою, якщо потрібно")
    water_interval_days: int = Field(description="Рекомендуемый интервал полива в днях (например, 7)")
    fertilize_interval_days: int = Field(description="Рекомендуемый интервал подкормки удобрениями в днях (например, 30)")
    extra_action: str = Field(description="Додаткова регулярна дія українською (наприклад: обприскування, протирання листя, розпушування) або 'Немає'")
    extra_interval_days: int = Field(description="Интервал для дополнительного действия в днях (0, если не требуется)")


def now_tz() -> datetime:
    return datetime.now(TZ)


def format_dt(dt: datetime) -> str:
    return dt.strftime("%Y-%m-%d %H:%M")


async def init_db():
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("""
            CREATE TABLE IF NOT EXISTS plants (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER,
                name TEXT,
                health_status TEXT,
                care_advice TEXT,
                water_days INTEGER,
                next_water TEXT,
                fert_days INTEGER,
                next_fert TEXT,
                extra_action TEXT,
                extra_days INTEGER,
                next_extra TEXT
            )
        """)
        await db.execute("CREATE INDEX IF NOT EXISTS idx_plants_user_id ON plants(user_id)")
        await db.execute("""
            CREATE TABLE IF NOT EXISTS daily_usage (
                user_id INTEGER,
                usage_date TEXT,
                photo_count INTEGER DEFAULT 0,
                PRIMARY KEY (user_id, usage_date)
            )
        """)
        await db.execute("""
            CREATE TABLE IF NOT EXISTS users (
                user_id INTEGER PRIMARY KEY,
                first_seen TEXT
            )
        """)
        await db.commit()


async def check_and_increment_limit(user_id: int) -> tuple[bool, int]:
    today_str = now_tz().strftime("%Y-%m-%d")
    async with aiosqlite.connect(DB_PATH) as db:
        async with db.execute(
            "SELECT photo_count FROM daily_usage WHERE user_id = ? AND usage_date = ?",
            (user_id, today_str)
        ) as cursor:
            row = await cursor.fetchone()

        current_count = row[0] if row else 0
        if current_count >= DAILY_PHOTO_LIMIT:
            return False, 0

        if row:
            await db.execute(
                "UPDATE daily_usage SET photo_count = photo_count + 1 WHERE user_id = ? AND usage_date = ?",
                (user_id, today_str)
            )
        else:
            await db.execute(
                "INSERT INTO daily_usage (user_id, usage_date, photo_count) VALUES (?, ?, 1)",
                (user_id, today_str)
            )
        await db.commit()

    return True, DAILY_PHOTO_LIMIT - (current_count + 1)


def main_menu_keyboard() -> ReplyKeyboardMarkup:
    return ReplyKeyboardMarkup(
        keyboard=[
            [
                KeyboardButton(text="🌿 Мій сад"),
                KeyboardButton(text="💧 Полив"),
            ],
            [
                KeyboardButton(text="📸 Додати рослину"),
            ],
        ],
        resize_keyboard=True,
    )
def plant_card_keyboard(plant_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(text="🗓 Змінити графік", callback_data=f"edit_{plant_id}"),
            InlineKeyboardButton(text="🗑 Видалити", callback_data=f"askdel_{plant_id}")
        ]
    ])


def schedule_type_keyboard(plant_id: int, extra_action: str) -> InlineKeyboardMarkup:
    extra_label = extra_action if extra_action and extra_action not in ("Нет", "Немає") else "Дод. догляд"
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="💧 Полив", callback_data=f"settype_{plant_id}_water")],
        [InlineKeyboardButton(text="🧪 Добриво", callback_data=f"settype_{plant_id}_fert")],
        [InlineKeyboardButton(text=f"✨ {extra_label}", callback_data=f"settype_{plant_id}_extra")],
        [InlineKeyboardButton(text="⬅️ Назад", callback_data="back_to_list")]
    ])


def format_days_until(next_dt_str: str | None) -> str:
    if not next_dt_str:
        return "не вказано"
    try:
        target_dt = datetime.strptime(next_dt_str, "%Y-%m-%d %H:%M").replace(tzinfo=TZ)
    except ValueError:
        return next_dt_str.split(" ")[0]
    today_date = now_tz().date()
    target_date = target_dt.date()
    diff_days = (target_date - today_date).days
    if diff_days > 0:
        return f"через {diff_days} дн. (`{target_date.isoformat()}`)"
    if diff_days == 0:
        return f"**сьогодні** (`{target_date.isoformat()}`)"
    return f"**прострочено на {abs(diff_days)} дн.** (`{target_date.isoformat()}`)"


async def render_watering_schedule(user_id: int, target_message: types.Message):
    async with aiosqlite.connect(DB_PATH) as db:
        async with db.execute(
            """
            SELECT id, name, water_days, next_water
            FROM plants
            WHERE user_id = ?
            ORDER BY id ASC
            """,
            (user_id,)
        ) as cursor:
            rows = await cursor.fetchall()

    if not rows:
        await target_message.answer("Твій сад поки порожній. Надішли фото рослини, щоб почати відлік поливу! 🪴")
        return

    lines = ["💧 **Графік поливу (відлік від дня додавання / останнього поливу):**\n"]
    for p_id, name, w_days, n_water in rows:
        status_str = format_days_until(n_water)
        lines.append(f"• **{name}** (`#{p_id}`, кожні {w_days} дн.) — {status_str}")

    await target_message.answer("\n".join(lines), parse_mode="Markdown")


async def render_plants_list(user_id: int, target_message: types.Message, edit_existing: bool = False):
    async with aiosqlite.connect(DB_PATH) as db:
        async with db.execute(
            """
            SELECT id, name, health_status, water_days, next_water,
                   fert_days, next_fert, extra_action, extra_days, next_extra
            FROM plants WHERE user_id = ?
            ORDER BY id ASC
            """,
            (user_id,)
        ) as cursor:
            rows = await cursor.fetchall()

    if not rows:
        empty_text = "Твій сад поки порожній. Надішли мені фото першої рослини! 🪴"
        if edit_existing:
            await target_message.edit_text(empty_text)
        else:
            await target_message.answer(empty_text)
        return

    header = "🌿 **Твій сад:**\nОбери дію під потрібною рослиною:"
    if edit_existing:
        await target_message.edit_text(header, parse_mode="Markdown")
    else:
        await target_message.answer(header, parse_mode="Markdown")

    for row in rows:
        p_id, name, status, w_days, n_water, f_days, n_fert, e_act, e_days, n_extra = row
        water_date = n_water.split(" ")[0] if n_water else "—"
        fert_date = n_fert.split(" ")[0] if n_fert else "—"

        card = (
            f"🔹 **#{p_id} {name}** — _{status}_\n"
            f"💧 Полив ({w_days} дн.): `{water_date}`\n"
            f"🧪 Добриво ({f_days} дн.): `{fert_date}`"
        )
        if e_days and e_days > 0 and n_extra:
            card += f"\n✨ {e_act} ({e_days} дн.): `{n_extra.split(' ')[0]}`"

        await target_message.answer(card, reply_markup=plant_card_keyboard(p_id), parse_mode="Markdown")


@dp.message(Command("start"))
async def cmd_start(message: types.Message, state: FSMContext):
    await state.clear()
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            "INSERT OR IGNORE INTO users (user_id, first_seen) VALUES (?, ?)",
            (message.from_user.id, format_dt(now_tz())),
        )
        await db.commit()
    await message.answer(
        "Вітаю у твоєму зеленому просторі! 🌱\n\nЯ допоможу розпізнати рослину за фото, оцінити її стан і підказати, як за нею доглядати. Кожна додана рослина потрапляє до твого саду, а відлік поливу починається з дня її додавання або останнього поливу.\n\n**Що можна зробити вже зараз:**\n• Надіслати фото рослини просто в чат або натиснути **«📸 Додати рослину»**\n• Переглянути свої квіти через **«🌿 Мій сад»**\n• Перевірити дні до наступного поливу в **«💧 Полив»** (у день поливу я надішлю нагадування!)",
        reply_markup=main_menu_keyboard(),
        parse_mode="Markdown",
    )
@dp.message(Command("cancel"))
async def cmd_cancel(message: types.Message, state: FSMContext):
    if await state.get_state() is None:
        await message.answer("Немає активних дій для скасування.")
        return
    await state.clear()
    await message.answer("Дію скасовано.")


@dp.message(F.photo)
async def handle_plant_photo(message: types.Message, state: FSMContext):
    await state.clear()

    allowed, remaining = await check_and_increment_limit(message.from_user.id)
    if not allowed:
        await message.answer(
            f"⏳ Ви вичерпали денний ліміт ({DAILY_PHOTO_LIMIT} фото на добу). Повертайтеся завтра!"
        )
        return

    wait_msg = await message.answer("🔍 Розглядаю фотографію, оцінюю листя та підбираю догляд...")

    photo = message.photo[-1]
    file_info = await bot.get_file(photo.file_id)
    photo_bytes = await bot.download_file(file_info.file_path)
    image_data = photo_bytes.read()

    prompt = (
        "Ты профессиональный ботаник и фитопатолог. Проанализируй изображение. "
        "Определи растение, оцени его здоровье по внешнему виду (цвет листьев, пятна, тургор). "
        "Дай четкие рекомендации по уходу и составь график регулярных действий."
    )

    try:
        response = ai_client.models.generate_content(
            model="gemini-3.5-flash-lite",
            contents=[
                genai_types.Part.from_bytes(data=image_data, mime_type="image/jpeg"),
                prompt
            ],
            config=genai_types.GenerateContentConfig(
                response_mime_type="application/json",
                response_schema=PlantAnalysis,
                temperature=0.2
            )
        )

        result = PlantAnalysis.model_validate_json(response.text)

        if not result.is_plant:
            await wait_msg.edit_text("🤔 Здається, на цьому фото немає рослини. Спробуй сфотографувати рослину ближче!")
            return

        now = now_tz()
        water_days = max(1, result.water_interval_days)
        fert_days = max(1, result.fertilize_interval_days)
        extra_days = max(0, result.extra_interval_days)
        extra_action = result.extra_action if extra_days > 0 else "Немає"

        next_water = format_dt(now + timedelta(days=water_days))
        next_fert = format_dt(now + timedelta(days=fert_days))
        next_extra = format_dt(now + timedelta(days=extra_days)) if extra_days > 0 else None

        async with aiosqlite.connect(DB_PATH) as db:
            cursor = await db.execute("""
                INSERT INTO plants (
                    user_id, name, health_status, care_advice,
                    water_days, next_water, fert_days, next_fert,
                    extra_action, extra_days, next_extra
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """, (
                message.from_user.id, result.name, result.health_status, result.care_advice,
                water_days, next_water, fert_days, next_fert,
                extra_action, extra_days, next_extra
            ))
            plant_id = cursor.lastrowid
            await db.commit()

        extra_text = f"\n✨ **{extra_action}:** каждые {extra_days} дн." if extra_days > 0 else ""

        reply_text = (
            f"🌱 **Рослина:** {result.name} (`#{plant_id}`)\n"
            f"🩺 **Стан:** {result.health_status}\n\n"
            f"📋 **Діагностика:**\n{result.diagnosis}\n\n"
            f"💡 **Рекомендації щодо догляду:**\n{result.care_advice}\n\n"
            f"🗓 **Графік додано до твого саду:**\n"
            f"💧 Полив: кожні {water_days} дн.\n"
            f"🧪 Добриво: кожні {fert_days} дн."
            f"{extra_text}\n\n"
            f"_Залишилося розпізнавань сьогодні: {remaining}_"
        )
        await wait_msg.edit_text(reply_text, reply_markup=plant_card_keyboard(plant_id), parse_mode="Markdown")

    except Exception as e:
        logging.error(f"Ошибка при анализе: {e}")
        await wait_msg.edit_text("Сталася помилка під час обробки фото. Спробуй ще раз пізніше.")


@dp.message(Command("my_plants"))
async def cmd_my_plants(message: types.Message, state: FSMContext):
    await state.clear()
    await render_plants_list(message.from_user.id, message, edit_existing=False)


@dp.message(F.text == "🌿 Мій сад")
async def btn_my_garden(message: types.Message, state: FSMContext):
    await state.clear()
    await render_plants_list(message.from_user.id, message, edit_existing=False)


@dp.message(F.text == "💧 Полив")
async def btn_watering_schedule(message: types.Message, state: FSMContext):
    await state.clear()
    await render_watering_schedule(message.from_user.id, message)


@dp.message(F.text == "🌿 Мой сад")
async def btn_my_garden(message: types.Message, state: FSMContext):
    await state.clear()
    await render_plants_list(message.from_user.id, message, edit_existing=False)


@dp.callback_query(F.data.startswith("edit_"))
async def cb_choose_schedule_type(callback: types.CallbackQuery):
    plant_id = int(callback.data.split("_")[1])

    async with aiosqlite.connect(DB_PATH) as db:
        async with db.execute(
            "SELECT name, extra_action FROM plants WHERE id = ? AND user_id = ?",
            (plant_id, callback.from_user.id)
        ) as cursor:
            plant = await cursor.fetchone()

    if not plant:
        await callback.answer("Рослину не знайдено.", show_alert=True)
        return

    name, extra_action = plant
    await callback.message.edit_text(
        f"🗓 Обери дію для **{name} (`#{plant_id}`)**, інтервал якої хочеш змінити:",
        reply_markup=schedule_type_keyboard(plant_id, extra_action),
        parse_mode="Markdown"
    )
    await callback.answer()


@dp.callback_query(F.data.startswith("settype_"))
async def cb_ask_days(callback: types.CallbackQuery, state: FSMContext):
    _, plant_id_str, action_type = callback.data.split("_")
    plant_id = int(plant_id_str)

    async with aiosqlite.connect(DB_PATH) as db:
        async with db.execute(
            "SELECT name FROM plants WHERE id = ? AND user_id = ?",
            (plant_id, callback.from_user.id)
        ) as cursor:
            plant = await cursor.fetchone()

    if not plant:
        await callback.answer("Рослину не знайдено.", show_alert=True)
        return

    await state.set_state(ScheduleEdit.waiting_for_days)
    await state.update_data(plant_id=plant_id, action_type=action_type, plant_name=plant[0])

    hint = "Введи кількість днів (від `0`, щоб вимкнути)." if action_type == "extra" else "Введи кількість днів (від `1`)."
    await callback.message.edit_text(
        f"✏️ Вкажи новий інтервал для **{plant[0]} (`#{plant_id}`)**.\n{hint}\n\nДля скасування надішли /cancel",
        parse_mode="Markdown"
    )
    await callback.answer()


@dp.message(ScheduleEdit.waiting_for_days)
async def process_new_days(message: types.Message, state: FSMContext):
    try:
        days = int((message.text or "").strip())
    except ValueError:
        await message.answer("Будь ласка, введи ціле число днів (наприклад, `7`) або /cancel для скасування.", parse_mode="Markdown")
        return

    data = await state.get_data()
    plant_id = data["plant_id"]
    action_type = data["action_type"]
    plant_name = data["plant_name"]

    if action_type in ("water", "fert") and days < 1:
        await message.answer("Інтервал поливу та добрива має бути не менше 1 дня. Спробуй ще раз:")
        return

    if action_type == "extra" and days < 0:
        await message.answer("Інтервал не може бути від'ємним. Спробуй ще раз:")
        return

    next_dt_str = format_dt(now_tz() + timedelta(days=days))

    async with aiosqlite.connect(DB_PATH) as db:
        if action_type == "water":
            await db.execute(
                "UPDATE plants SET water_days = ?, next_water = ? WHERE id = ? AND user_id = ?",
                (days, next_dt_str, plant_id, message.from_user.id)
            )
            label = f"поливу: кожні {days} дн. (наст. `{next_dt_str.split(' ')[0]}`)"
        elif action_type == "fert":
            await db.execute(
                "UPDATE plants SET fert_days = ?, next_fert = ? WHERE id = ? AND user_id = ?",
                (days, next_dt_str, plant_id, message.from_user.id)
            )
            label = f"підживлення: кожні {days} дн. (наст. `{next_dt_str.split(' ')[0]}`)"
        else:
            if days == 0:
                await db.execute(
                    "UPDATE plants SET extra_days = 0, next_extra = NULL WHERE id = ? AND user_id = ?",
                    (plant_id, message.from_user.id)
                )
                label = "дод. дії: вимкнено"
            else:
                async with db.execute("SELECT extra_action FROM plants WHERE id = ?", (plant_id,)) as cur:
                    row = await cur.fetchone()
                act_name = row[0] if row and row[0] and row[0] not in ("Нет", "Немає") else "Додатковий догляд"
                await db.execute(
                    "UPDATE plants SET extra_action = ?, extra_days = ?, next_extra = ? WHERE id = ? AND user_id = ?",
                    (act_name, days, next_dt_str, plant_id, message.from_user.id)
                )
                label = f"{act_name}: кожні {days} дн. (наст. `{next_dt_str.split(' ')[0]}`)"

        await db.commit()

    await state.clear()
    await message.answer(f"✅ Графік для **{plant_name} (`#{plant_id}`)** оновлено — {label}.", parse_mode="Markdown")


@dp.callback_query(F.data.startswith("askdel_"))
async def cb_ask_delete(callback: types.CallbackQuery):
    plant_id = int(callback.data.split("_")[1])
    kb = InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="✅ Так, видалити", callback_data=f"confdel_{plant_id}"),
        InlineKeyboardButton(text="❌ Скасувати", callback_data="back_to_list")
    ]])
    await callback.message.edit_text(
        f"🗑 Видалити рослину `#{plant_id}` із саду?",
        reply_markup=kb,
        parse_mode="Markdown"
    )
    await callback.answer()


@dp.callback_query(F.data.startswith("confdel_"))
async def cb_confirm_delete(callback: types.CallbackQuery):
    plant_id = int(callback.data.split("_")[1])
    async with aiosqlite.connect(DB_PATH) as db:
        async with db.execute(
            "SELECT name FROM plants WHERE id = ? AND user_id = ?",
            (plant_id, callback.from_user.id)
        ) as cursor:
            row = await cursor.fetchone()

        if not row:
            await callback.answer("Рослину не знайдено.", show_alert=True)
            return

        await db.execute("DELETE FROM plants WHERE id = ? AND user_id = ?", (plant_id, callback.from_user.id))
        await db.commit()

    await callback.message.edit_text(f"🗑 Рослину **{row[0]} (`#{plant_id}`)** видалено.", parse_mode="Markdown")
    await callback.answer()


@dp.callback_query(F.data == "back_to_list")
async def cb_back_to_list(callback: types.CallbackQuery, state: FSMContext):
    await state.clear()
    await render_plants_list(callback.from_user.id, callback.message, edit_existing=True)
    await callback.answer()


@dp.callback_query(F.data.startswith("done_"))
async def process_task_done(callback: types.CallbackQuery):
    _, action_type, plant_id = callback.data.split("_")
    plant_id = int(plant_id)
    now = now_tz()

    async with aiosqlite.connect(DB_PATH) as db:
        async with db.execute(
            "SELECT name, water_days, fert_days, extra_days FROM plants WHERE id = ? AND user_id = ?",
            (plant_id, callback.from_user.id)
        ) as cursor:
            plant = await cursor.fetchone()

        if not plant:
            await callback.answer("Рослину не знайдено в базі.", show_alert=True)
            return

        name, w_days, f_days, e_days = plant

        if action_type == "water":
            next_date = format_dt(now + timedelta(days=w_days))
            await db.execute("UPDATE plants SET next_water = ? WHERE id = ?", (next_date, plant_id))
            msg = f"Чудово! Полив для **{name}** відмічено. Наступний через {w_days} дн."
        elif action_type == "fert":
            next_date = format_dt(now + timedelta(days=f_days))
            await db.execute("UPDATE plants SET next_fert = ? WHERE id = ?", (next_date, plant_id))
            msg = f"Супер! Підживлення для **{name}** відмічено. Наступне через {f_days} дн."
        elif action_type == "extra":
            next_date = format_dt(now + timedelta(days=e_days))
            await db.execute("UPDATE plants SET next_extra = ? WHERE id = ?", (next_date, plant_id))
            msg = f"Готово! Догляд за **{name}** відмічено. Наступний через {e_days} дн."

        await db.commit()

    await callback.message.edit_text(f"✅ {msg}", parse_mode="Markdown")
    await callback.answer()


async def check_reminders():
    now = now_tz()
    now_str = format_dt(now)
    snooze_str = format_dt(now + timedelta(days=1))

    async with aiosqlite.connect(DB_PATH) as db:
        async with db.execute(
            "SELECT id, user_id, name, next_water, next_fert, extra_action, next_extra FROM plants"
        ) as cursor:
            plants = await cursor.fetchall()

        for p_id, user_id, name, n_water, n_fert, e_act, n_extra in plants:
            if n_water and now_str >= n_water:
                kb = InlineKeyboardMarkup(inline_keyboard=[[
                    InlineKeyboardButton(text="✅ Полив(ла)", callback_data=f"done_water_{p_id}")
                ]])
                try:
                    await bot.send_message(
                        user_id,
                        f"💧 **Сьогодні день поливу рослини {name}** (`#{p_id}`)! Не забудь полити та натиснути кнопку нижче.",
                        reply_markup=kb,
                        parse_mode="Markdown"
                    )
                    remind_again_str = format_dt(now + timedelta(hours=12))
                    await db.execute("UPDATE plants SET next_water = ? WHERE id = ?", (remind_again_str, p_id))
                except Exception as e:
                    logging.error(f"Не удалось отправить уведомление (полив): {e}")

            if n_fert and now_str >= n_fert:
                kb = InlineKeyboardMarkup(inline_keyboard=[[
                    InlineKeyboardButton(text="✅ Підживив(ла)", callback_data=f"done_fert_{p_id}")
                ]])
                try:
                    await bot.send_message(
                        user_id,
                        f"🧪 **Час підживлення:** час підживити {name} (`#{p_id}`)!",
                        reply_markup=kb,
                        parse_mode="Markdown"
                    )
                    await db.execute("UPDATE plants SET next_fert = ? WHERE id = ?", (snooze_str, p_id))
                except Exception as e:
                    logging.error(f"Не удалось отправить уведомление (удобрение): {e}")

            if n_extra and now_str >= n_extra:
                kb = InlineKeyboardMarkup(inline_keyboard=[[
                    InlineKeyboardButton(text="✅ Виконано", callback_data=f"done_extra_{p_id}")
                ]])
                try:
                    await bot.send_message(
                        user_id,
                        f"✨ **Нагадування щодо догляду за {name} (`#{p_id}`):** {e_act}",
                        reply_markup=kb,
                        parse_mode="Markdown"
                    )
                    await db.execute("UPDATE plants SET next_extra = ? WHERE id = ?", (snooze_str, p_id))
                except Exception as e:
                    logging.error(f"Не удалось отправить уведомление (доп. уход): {e}")

        await db.commit()


import os
from aiohttp import web


async def _render_health_server() -> web.AppRunner:
    async def _health(request: web.Request) -> web.Response:
        return web.Response(text="OK", status=200)

    app = web.Application()
    app.router.add_get("/", _health)
    app.router.add_get("/health", _health)
    runner = web.AppRunner(app)
    await runner.setup()
    port = int(os.environ.get("PORT", 8080))
    await web.TCPSite(runner, host="0.0.0.0", port=port).start()
    return runner
async def handle_export_archive(request: web.Request) -> web.Response:
    token = request.headers.get("X-Export-Token") or request.query.get("token", "")
    if not EXPORT_TOKEN or token != EXPORT_TOKEN:
        return web.Response(status=401, text="Unauthorized")

    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        if os.path.exists(PHOTO_DB_PATH):
            tar.add(PHOTO_DB_PATH, arcname="photo_archive.db")
        if os.path.isdir(PHOTOS_DIR):
            tar.add(PHOTOS_DIR, arcname="photos")
    buf.seek(0)

    return web.Response(
        body=buf.getvalue(),
        status=200,
        headers={
            "Content-Type": "application/gzip",
            "Content-Disposition": 'attachment; filename="plant_bot_export.tar.gz"',
        },
    )


async def start_export_server() -> web.AppRunner:
    app = web.Application()
    app.router.add_get("/export-archive", handle_export_archive)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "0.0.0.0", EXPORT_PORT)
    await site.start()
    return runner

async def main():
    export_runner = await start_export_server()
    await init_db()
    scheduler.add_job(check_reminders, "interval", hours=1)
    scheduler.start()
    _health_runner = await _render_health_server()
    try:
        await dp.start_polling(bot)
    finally:
        await _health_runner.cleanup()




@dp.message(F.text == "📸 Додати рослину")
async def btn_add_plant(message: types.Message, state: FSMContext):
    await state.clear()
    await message.answer(
        "📸 Надішли фото рослини у чат — я визначу вид, оціню стан, складу графік догляду та додам її до твого саду.",
        reply_markup=main_menu_keyboard(),
    )




@dp.message(Command("stats"))
async def cmd_stats(message: types.Message):
    if ADMIN_ID is None or message.from_user.id != ADMIN_ID:
        return
    async with aiosqlite.connect(DB_PATH) as db:
        async with db.execute("SELECT COUNT(*) FROM users") as c:
            total_users = (await c.fetchone())[0]
        async with db.execute("SELECT COUNT(DISTINCT user_id) FROM plants") as c:
            active_users = (await c.fetchone())[0]
        async with db.execute("SELECT COUNT(*) FROM plants") as c:
            total_plants = (await c.fetchone())[0]
    await message.answer(
        "📊 **Статистика бота**\n"
        f"• Всього користувачів (`/start`): **{total_users}**\n"
        f"• Користувачів з рослинами: **{active_users}**\n"
        f"• Усього рослин у базі: **{total_plants}**",
        parse_mode="Markdown",
    )


if __name__ == "__main__":
    asyncio.run(main())

