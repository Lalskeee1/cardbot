import asyncio
import html
import json
import logging
import os
import random
import sqlite3
import tempfile
import time
from pathlib import Path

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, InputMediaDocument, LabeledPrice, Update
from telegram.error import BadRequest, Forbidden, RetryAfter
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    PreCheckoutQueryHandler,
    TypeHandler,
    filters,
)

# ====== НАСТРОЙКИ ======
TOKEN = os.getenv("BOT_TOKEN")
if not TOKEN:
    raise RuntimeError("Не задана переменная BOT_TOKEN")

# ID админов через запятую (переменная окружения ADMIN_IDS), например: 123456789,987654321
ADMIN_IDS = {int(x) for x in os.getenv("ADMIN_IDS", "").split(",") if x.strip()}

# Путь к файлу базы данных (очки и коллекции игроков)
DB_PATH = os.getenv("DB_PATH", "data.db")

TRIGGER_WORDS = {"карточка", "/card", "брейнрот"}  # слова, на которые бот реагирует
COOLDOWN_SECONDS = 25  # пауза между попытками у одного человека в одном чате
IMAGES_DIR = Path("images")  # сюда кладёшь картинки: images/Tralalero Tralala.png
TOP_SIZE = 10  # сколько игроков показывать в /top

# ---- Звёзды Telegram (XTR): пожертвования ----
DONATE_PRESETS = (10, 50, 100)  # кнопки на /donate
SUPPORT_CONTACT = os.getenv("SUPPORT_CONTACT", "администратору бота")  # для /paysupport

# Редкости: (шанс в «весах», эмодзи). Чем больше число — тем чаще выпадает.
RARITIES = {
    "Common":       (35.5, "⚪"),
    "Rare":         (25,   "🔵"),
    "Epic":         (15,   "🟣"),
    "Legendary":    (10,   "🟡"),
    "Mythic":       (6,    "🔴"),
    "Brainrot God": (3.5,  "🌈"),
    "Secret":       (3,    "⬛"),
    "ULTRA":        (0.5,  "💎"),
    "OG":           (1.5,  "👑"),
}

# Сколько очков даёт карточка каждой редкости. Меняй как хочешь.
POINTS = {
    "Common":       5,
    "Rare":         7,
    "Epic":         8,
    "Legendary":    10,
    "Mythic":       16,
    "Brainrot God": 24,
    "Secret":       60,
    "ULTRA":        300,
    "OG":           200,
}

# ---- Обмен карточками между игроками ----
TRADE_EXCLUDED = {"Common"}   # эти редкости менять нельзя, все остальные можно
TRADE_TTL = 1800              # сколько секунд действует предложение обмена
TRADE_COOLDOWN = 30           # пауза между предложениями у одного игрока
MAX_TRADE_CARDS = 5           # сколько разных карточек можно положить в одну сторону обмена
TRADABLE = set(RARITIES) - TRADE_EXCLUDED

# ---- Ивенты: каждые EVENT_PERIOD_MIN минут на EVENT_DURATION_MIN минут шанс карточек вырастает ----
EVENT_PERIOD_MIN = 150        # раз в 2 часа 30 минут
EVENT_DURATION_MIN = 10       # сколько минут длится ивент
EVENT_LUCK = 2                # во сколько раз вырастает шанс выпадения
EVENT_BOOST_FROM = "Legendary"  # шанс растёт у этой редкости и у всех более редких
EVENT_ANNOUNCE = True         # объявлять начало ивента в группах

# ---- Сохранность данных: резервные копии базы в Telegram ----
# BACKUP_CHAT_ID — ID приватного канала (или чата), где бот хранит копию базы. Подробнее в инструкции.
try:
    BACKUP_CHAT_ID = int(os.getenv("BACKUP_CHAT_ID", "").strip() or 0) or None
except ValueError:
    BACKUP_CHAT_ID = None
BACKUP_INTERVAL = 600         # как часто (сек) проверять, есть ли что сохранять
backup_state = {"ready": False, "last_msg": None, "dirty": True, "warned": False}

# Карточки: редкость -> список персонажей. Добавляй и меняй как хочешь.
CARDS = {
    "Common": ["Noobini Pizzanini", "Lirili Larila", "Tim Cheese", "Fluriflura"],
    "Rare": ["Trippi Troppi", "Los TungTunTungcitos", "Gangster Footera", "Bandito Bobritto"],
    "Epic": ["Cappuccino Assassino", "Brr Brr Patapim", "Trulimero Trulicina", "Bambini Crostini"],
    "Legendary": ["Ballerina Cappuccina", "Chimpanzini Bananini", "Burbaloni Loliloli"],
    "Mythic": ["Bombardiro Crocodilo", "Tralalero Tralala", "Frigo Camelo",
               "Tortigunu Dragonfrutini", "Los Bros"],
    "Brainrot God": ["La Vacca Saturno Saturnita", "Los Tralaleritos", "Graipuss Medussi"],
    "Secret": ["La Grande Combinasion", "Garama and Madundung", "Dragon Cannelloni",
               "Capytano Moby", "Carberus", "Los Admins", "Signore Carapace"],
    "ULTRA": ["Los OG", "Strawberry Headless Horseman"],
    "OG": ["Strawberry Elephant", "Skibidi Toilet", "Meowl", "John Pork", "Polaroidini"],
}

# ========================

logging.basicConfig(level=logging.WARNING)
last_try: dict[tuple[int, int], float] = {}
giveaways: dict[int, dict] = {}  # chat_id -> данные розыгрыша
ALL_CARDS = {n.lower(): n for names in CARDS.values() for n in names}
CARD_RARITY = {n: r for r, names in CARDS.items() for n in names}
TOTAL_CARDS = len(CARD_RARITY)


# ---------- база данных ----------
db = sqlite3.connect(DB_PATH, check_same_thread=False)


def init_db():
    db.execute(
        """CREATE TABLE IF NOT EXISTS scores (
            chat_id INTEGER, user_id INTEGER, name TEXT,
            points INTEGER DEFAULT 0, cards INTEGER DEFAULT 0,
            PRIMARY KEY (chat_id, user_id))"""
    )
    db.execute(
        """CREATE TABLE IF NOT EXISTS inventory (
            chat_id INTEGER, user_id INTEGER, card TEXT,
            cnt INTEGER DEFAULT 0,
            PRIMARY KEY (chat_id, user_id, card))"""
    )
    db.execute("CREATE TABLE IF NOT EXISTS chats (chat_id INTEGER PRIMARY KEY, kind TEXT, title TEXT, last_seen INTEGER)")
    db.execute(
        "INSERT OR IGNORE INTO chats (chat_id, kind, title, last_seen) "
        "SELECT DISTINCT chat_id, CASE WHEN chat_id < 0 THEN 'group' ELSE 'private' END, '', 0 FROM scores"
    )
    db.execute(
        """CREATE TABLE IF NOT EXISTS payments (
            id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER, name TEXT,
            kind TEXT, amount INTEGER, charge_id TEXT, ts INTEGER)"""
    )
    db.execute(
        """CREATE TABLE IF NOT EXISTS collection (
            user_id INTEGER, card TEXT, cnt INTEGER DEFAULT 0,
            PRIMARY KEY (user_id, card))"""
    )
    db.execute("CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT)")
    db.execute("CREATE TABLE IF NOT EXISTS users (user_id INTEGER PRIMARY KEY, username TEXT, name TEXT)")
    db.execute(
        """CREATE TABLE IF NOT EXISTS trades (
            id INTEGER PRIMARY KEY AUTOINCREMENT, chat_id INTEGER,
            from_id INTEGER, from_name TEXT, to_id INTEGER, to_name TEXT,
            give TEXT, want TEXT, status TEXT, ts INTEGER, dm INTEGER DEFAULT 0)"""
    )
    try:  # для баз, где таблица обменов уже была без этой колонки
        db.execute("ALTER TABLE trades ADD COLUMN dm INTEGER DEFAULT 0")
    except sqlite3.OperationalError:
        pass
    # Один раз переносим старые коллекции (раздельные по чатам) в общую коллекцию игрока
    if not db.execute("SELECT 1 FROM meta WHERE key = 'collection_migrated'").fetchone():
        db.execute(
            "INSERT INTO collection (user_id, card, cnt) "
            "SELECT user_id, card, SUM(cnt) FROM inventory GROUP BY user_id, card"
        )
        db.execute(
            "INSERT OR IGNORE INTO users (user_id, username, name) "
            "SELECT user_id, '', MAX(name) FROM scores GROUP BY user_id"
        )
        db.execute("INSERT INTO meta (key, value) VALUES ('collection_migrated', '1')")
    db.commit()


init_db()


def save_roll(chat_id: int, user_id: int, name: str, card: str, points: int):
    db.execute(
        """INSERT INTO scores (chat_id, user_id, name, points, cards)
           VALUES (?, ?, ?, ?, 1)
           ON CONFLICT(chat_id, user_id) DO UPDATE SET
             name = excluded.name,
             points = points + excluded.points,
             cards = cards + 1""",
        (chat_id, user_id, name, points),
    )
    db.execute(
        """INSERT INTO collection (user_id, card, cnt) VALUES (?, ?, 1)
           ON CONFLICT(user_id, card) DO UPDATE SET cnt = cnt + 1""",
        (user_id, card),
    )
    db.commit()
    backup_state["dirty"] = True


# ---------- выпадение карточек ----------
def event_weights() -> dict:
    """Веса редкостей во время ивента. Шанс выпадения редких (от EVENT_BOOST_FROM и реже) вырастает
    ровно в EVENT_LUCK раз, а у остальных редкостей пропорционально уменьшается."""
    base = {r: w for r, (w, _) in RARITIES.items()}
    threshold = RARITIES[EVENT_BOOST_FROM][0]
    boosted = {r for r, w in base.items() if w <= threshold}
    w_boost = sum(base[r] for r in boosted)
    w_rest = sum(base.values()) - w_boost
    denom = w_rest - (EVENT_LUCK - 1) * w_boost
    k = EVENT_LUCK * w_rest / denom if denom > 0 else EVENT_LUCK * 3
    return {r: (w * k if r in boosted else w) for r, w in base.items()}


def roll_card():
    weights_by_rarity = event_weights() if event_info()[0] else {r: w for r, (w, _) in RARITIES.items()}
    names = list(RARITIES)
    weights = [weights_by_rarity[r] for r in names]
    rarity = random.choices(names, weights=weights, k=1)[0]
    return rarity, random.choice(CARDS[rarity])


def find_image(name: str):
    for ext in ("png", "jpg", "jpeg", "webp"):
        p = IMAGES_DIR / f"{name}.{ext}"
        if p.exists():
            return p
    return None


async def give_card(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg = update.effective_message
    user = update.effective_user
    chat = update.effective_chat
    key = (chat.id, user.id)

    now = time.time()
    wait = COOLDOWN_SECONDS - (now - last_try.get(key, 0))
    if wait > 0:
        await msg.reply_text(f"⏳ Подожди ещё {int(wait) + 1} сек.")
        return
    last_try[key] = now

    rarity, name = roll_card()
    emoji = RARITIES[rarity][1]
    pts = POINTS[rarity]
    save_roll(chat.id, user.id, user.full_name, name, pts)

    caption = (
        f"{emoji} {html.escape(user.first_name)} получил карточку!\n\n"
        f"<b>{name}</b>\nРедкость: <b>{rarity}</b>\n"
        f"Очки: <b>+{pts}</b>"
    )

    if event_info()[0]:
        caption += f"\n🔥 Ивент: шанс редких ×{EVENT_LUCK}"

    sent = False
    img = find_image(name)
    if img:
        try:
            with open(img, "rb") as f:
                await msg.reply_photo(f, caption=caption, parse_mode="HTML")
            sent = True
        except Exception as e:  # слишком большая картинка, сбой сети и т. п.
            logging.warning("Не удалось отправить картинку %s: %s", img, e)
    if not sent:
        await msg.reply_text(caption, parse_mode="HTML")

    # Проверка победителя розыгрыша
    gw = giveaways.get(chat.id)
    if gw and gw["card"] == name:
        del giveaways[chat.id]
        await msg.reply_text(
            f"🏆 {user.mention_html()} выбил(а) <b>{html.escape(name)}</b> "
            f"и выигрывает: <b>{html.escape(gw['prize'])}</b>!\n"
            f"Админ свяжется для выдачи приза.",
            parse_mode="HTML",
        )
        try:
            uname = f"@{user.username}" if user.username else "без username"
            await context.bot.send_message(
                gw["admin"],
                f"Победитель розыгрыша в чате «{chat.title}»: "
                f"{user.full_name} ({uname}, id {user.id}). Приз: {gw['prize']}",
            )
        except Exception:
            pass


async def on_text(update: Update, context: ContextTypes.DEFAULT_TYPE):
    text = (update.effective_message.text or "").strip().lower()
    if text in TRIGGER_WORDS:
        await give_card(update, context)


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    words = ", ".join(sorted(TRIGGER_WORDS))
    await update.effective_message.reply_text(
        f"Привет! Напиши одно из слов: {words} — или команду /card, и я выдам случайную карточку.\n\n"
        f"/top — таблица лидеров чата\n"
        f"/me — твоя статистика\n"
        f"/points — сколько очков даёт каждая редкость\n"
        f"/inv — твоя коллекция (общая во всех чатах)\n"
        f"/trade — обмен карточками с игроком\n"
        f"/event — ивент удачи\n"
        f"/donate — поддержать бота звёздами\n"
        f"/help — подробное объяснение всех команд"
    )


# ---------- лидерборд и статистика ----------
async def top(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat_id = update.effective_chat.id
    rows = db.execute(
        "SELECT name, points, cards FROM scores WHERE chat_id = ? "
        "ORDER BY points DESC, cards DESC LIMIT ?",
        (chat_id, TOP_SIZE),
    ).fetchall()
    if not rows:
        await update.effective_message.reply_text("Пока никто не получал карточек. Напиши «карточка»!")
        return

    medals = ["🥇", "🥈", "🥉"]
    lines = ["🏆 <b>Таблица лидеров</b>\n"]
    for i, (name, points, cards) in enumerate(rows):
        place = medals[i] if i < 3 else f"{i + 1}."
        lines.append(f"{place} {html.escape(name)} — <b>{points}</b> очк. ({cards} карт.)")
    await update.effective_message.reply_text("\n".join(lines), parse_mode="HTML")


async def me(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat_id = update.effective_chat.id
    user = update.effective_user
    row = db.execute(
        "SELECT points, cards FROM scores WHERE chat_id = ? AND user_id = ?",
        (chat_id, user.id),
    ).fetchone()
    if not row:
        await update.effective_message.reply_text("У тебя пока нет карточек. Напиши «карточка»!")
        return

    points, cards = row
    inv = db.execute(
        "SELECT card, cnt FROM collection WHERE user_id = ?", (user.id,)
    ).fetchall()
    unique = len(inv)
    rank = db.execute(
        "SELECT COUNT(*) + 1 FROM scores WHERE chat_id = ? AND points > ?",
        (chat_id, points),
    ).fetchone()[0]

    # самая редкая карточка из коллекции
    best = min(inv, key=lambda x: RARITIES[CARD_RARITY.get(x[0], "Common")][0])[0] if inv else "—"

    await update.effective_message.reply_text(
        f"📊 <b>{html.escape(user.full_name)}</b>\n\n"
        f"Место в топе: <b>{rank}</b>\n"
        f"Очки: <b>{points}</b>\n"
        f"Всего карточек: <b>{cards}</b>\n"
        f"Уникальных: <b>{unique}/{TOTAL_CARDS}</b>\n"
        f"Самая редкая: <b>{html.escape(best)}</b>\n"
        f"Твой ID для обмена: <code>{user.id}</code>",
        parse_mode="HTML",
    )


async def help_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    text = (
        "📖 <b>Помощь</b>\n\n"
        "🃏 <b>Карточки</b>\n"
        f"/card — получить случайную карточку. То же самое делают слова «карточка» и «брейнрот». "
        f"Пауза между попытками — {COOLDOWN_SECONDS} сек.\n"
        "/inv — твоя коллекция. Она общая во всех чатах. Карточки, которые можно менять, помечены 🔄.\n"
        "/points — сколько очков даёт каждая редкость.\n\n"
        "🏆 <b>Очки и рейтинг</b>\n"
        "/top — таблица лидеров этого чата.\n"
        "/me — твоя статистика: место в топе, очки, число карточек, уникальные, самая редкая, твой ID.\n"
        "Очки начисляются за выпавшие карточки: чем реже, тем больше. "
        "У каждого чата свой рейтинг.\n\n"
        "🔄 <b>Обмен</b>\n"
        "Менять можно все карточки, кроме Common.\n"
        "В этом чате: ответь на сообщение игрока командой /trade, больше писать ничего не нужно. "
        "Откроется окно: сначала выбери карточки игрока, которые хочешь получить, "
        f"потом свои, которые отдаёшь (можно несколько, до {MAX_TRADE_CARDS}).\n"
        "С игроком из другого чата: <code>/trade @username</code> или <code>/trade ID</code> "
        "(ID виден у игрока в /me). Предложение придёт ему в личку бота, ему нужно один раз нажать Start.\n"
        f"Предложение действует {TRADE_TTL // 60} мин.\n\n"
        "🔥 <b>Ивенты</b>\n"
        f"Каждые {fmt_minutes(EVENT_PERIOD_MIN)} на {fmt_minutes(EVENT_DURATION_MIN)} включается ивент: "
        f"шанс карточек {EVENT_BOOST_FROM} и более редких ×{EVENT_LUCK}. /event — когда следующий.\n\n"
        "🎁 <b>Розыгрыши</b>\n"
        "Когда админ объявляет розыгрыш, выбей названную карточку первым и забери приз.\n\n"
        "⭐ <b>Поддержка бота</b>\n"
        "/donate — пожертвование звёздами Telegram (можно указать сумму: /donate 25).\n"
        "/paysupport — помощь с оплатой и возвратом.\n"
    )
    if update.effective_user.id in ADMIN_IDS:
        text += (
            "\n🛠 <b>Для админов</b>\n"
            "<code>/giveaway Название карточки | Приз</code> — запустить розыгрыш в этом чате.\n"
            "/stopgiveaway — отменить розыгрыш в этом чате.\n"
            "/broadcast текст — рассылка игрокам в личные сообщения (в личке с ботом). "
            "Либо ответь командой /broadcast на своё сообщение, и бот скопирует его.\n"
            "<code>/refund user_id charge_id</code> — вернуть звёзды за платёж.\n"
            "<code>/give @username Название | 3</code> — выдать карточки. Можно ответом на сообщение: "
            "<code>/give Название | 3</code>; без игрока карточка выдаётся тебе.\n"
            "<code>/event start 30</code> — запустить ивент вручную на 30 мин.\n"
            "/backup — прислать файл базы (в личке). /restore — ответом на файл базы восстановить данные.\n"
        )
    await update.effective_message.reply_text(text, parse_mode="HTML")


async def points_info(update: Update, context: ContextTypes.DEFAULT_TYPE):
    lines = ["💰 <b>Очки за карточки</b>\n"]
    for rarity, (_, emoji) in RARITIES.items():
        lines.append(f"{emoji} {rarity}: <b>{POINTS[rarity]}</b>")
    await update.effective_message.reply_text("\n".join(lines), parse_mode="HTML")


# ---------- коллекция и обмен ----------
last_trade_offer: dict[int, float] = {}
CARD_LIST = [c for names in CARDS.values() for c in names]  # стабильный порядок карточек для кнопок
CARD_INDEX = {c: i for i, c in enumerate(CARD_LIST)}
trade_sessions: dict[int, dict] = {}  # sid -> окно выбора карточек для обмена


def inv_count(user_id: int, card: str) -> int:
    row = db.execute(
        "SELECT cnt FROM collection WHERE user_id = ? AND card = ?", (user_id, card)
    ).fetchone()
    return row[0] if row else 0


def inv_add(user_id: int, card: str, delta: int):
    db.execute(
        """INSERT INTO collection (user_id, card, cnt) VALUES (?, ?, ?)
           ON CONFLICT(user_id, card) DO UPDATE SET cnt = cnt + excluded.cnt""",
        (user_id, card, delta),
    )
    db.execute("DELETE FROM collection WHERE cnt <= 0")
    backup_state["dirty"] = True


def parse_card(text: str):
    return ALL_CARDS.get(" ".join(text.split()).lower())


def card_label(card: str) -> str:
    return f"{RARITIES[CARD_RARITY[card]][1]} <b>{html.escape(card)}</b>"


def cards_text(cards) -> str:
    return ", ".join(card_label(c) for c in cards) if cards else "—"


def sorted_cards(cards):
    """Сначала самые редкие."""
    return sorted(cards, key=lambda c: (RARITIES[CARD_RARITY[c]][0], c))


def owned_tradable(user_id: int) -> dict:
    rows = db.execute("SELECT card, cnt FROM collection WHERE user_id = ?", (user_id,)).fetchall()
    return {c: n for c, n in rows if CARD_RARITY.get(c) in TRADABLE}


def resolve_user(token: str):
    """@username или числовой ID -> (user_id, имя) среди игроков, которых бот уже видел."""
    token = token.strip()
    if token.startswith("@"):
        row = db.execute(
            "SELECT user_id, name FROM users WHERE username = ?", (token[1:].lower(),)
        ).fetchone()
        return (row[0], row[1]) if row else None
    if token.isdigit():
        row = db.execute("SELECT user_id, name FROM users WHERE user_id = ?", (int(token),)).fetchone()
        return (row[0], row[1]) if row else None
    return None


def remember_user(u):
    """Запоминает игрока (нужно, чтобы потом находить его по @username)."""
    if u and not u.is_bot:
        db.execute(
            "INSERT INTO users (user_id, username, name) VALUES (?, ?, ?) "
            "ON CONFLICT(user_id) DO UPDATE SET username = excluded.username, name = excluded.name",
            (u.id, (u.username or "").lower(), u.full_name),
        )
        db.commit()


async def inv_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    rows = db.execute("SELECT card, cnt FROM collection WHERE user_id = ?", (user.id,)).fetchall()
    if not rows:
        await update.effective_message.reply_text("Коллекция пуста. Напиши «карточка»!")
        return
    have = dict(rows)
    lines = [f"🗂 <b>Коллекция</b> ({len(have)}/{TOTAL_CARDS}), общая во всех чатах\n"]
    for rarity in sorted(RARITIES, key=lambda r: RARITIES[r][0]):
        owned = [(c, have[c]) for c in CARDS[rarity] if c in have]
        if owned:
            items = ", ".join(html.escape(c) + (f" ×{n}" if n > 1 else "") for c, n in owned)
            mark = " 🔄" if rarity in TRADABLE else ""
            lines.append(f"{RARITIES[rarity][1]} <b>{rarity}</b>{mark}: {items}")
    lines.append("\n🔄 — можно обменивать (все, кроме Common)")
    await update.effective_message.reply_text("\n".join(lines), parse_mode="HTML")


def trade_usage() -> str:
    return (
        "🔄 Обмен карточками (можно менять все, кроме Common)\n\n"
        "В этом чате: ответь на сообщение игрока командой /trade, больше писать ничего не нужно.\n\n"
        "С игроком из другого чата: /trade @username или /trade ID "
        "(ID виден у игрока в /me). Предложение придёт ему в личку бота, "
        "ему нужно один раз нажать Start."
    )


def render_builder(sid: int):
    """Окно выбора карточек: сначала что хочешь получить (карточки другого игрока), потом что отдаёшь."""
    s = trade_sessions[sid]
    to_name = html.escape(s["to_name"])
    if s["step"] == "want":
        pool, sel, act = owned_tradable(s["to_id"]), s["want"], "w"
        text = (
            f"🔄 <b>Обмен с {to_name}</b>\n\n"
            f"<b>Шаг 1 из 2.</b> Вот карточки игрока, которые можно менять. Выбери те, что хочешь "
            f"<b>получить</b> (можно несколько, до {MAX_TRADE_CARDS}). "
            f"Нажми на карточку ещё раз, чтобы снять выбор.\n\n"
            f"Выбрано: {cards_text(sorted_cards(sel))}"
        )
        controls = [
            InlineKeyboardButton("➡️ Дальше", callback_data=f"tb:{sid}:n"),
            InlineKeyboardButton("✖️ Отмена", callback_data=f"tb:{sid}:x"),
        ]
    else:
        pool, sel, act = owned_tradable(s["owner"]), s["give"], "g"
        text = (
            f"🔄 <b>Обмен с {to_name}</b>\n\n"
            f"Ты получишь: {cards_text(sorted_cards(s['want']))}\n\n"
            f"<b>Шаг 2 из 2.</b> Вот твои карточки, которые можно менять. Выбери те, что "
            f"<b>отдаёшь</b> (до {MAX_TRADE_CARDS}).\n\n"
            f"Выбрано: {cards_text(sorted_cards(sel))}"
        )
        controls = [
            InlineKeyboardButton("⬅️ Назад", callback_data=f"tb:{sid}:b"),
            InlineKeyboardButton("📨 Отправить", callback_data=f"tb:{sid}:s"),
            InlineKeyboardButton("✖️ Отмена", callback_data=f"tb:{sid}:x"),
        ]
    rows, row = [], []
    for c in sorted_cards(pool):
        n = pool[c]
        label = ("✅ " if c in sel else "") + RARITIES[CARD_RARITY[c]][1] + " " + c + (f" ×{n}" if n > 1 else "")
        row.append(InlineKeyboardButton(label, callback_data=f"tb:{sid}:{act}:{CARD_INDEX[c]}"))
        if len(row) == 2:
            rows.append(row)
            row = []
    if row:
        rows.append(row)
    rows.append(controls)
    return text, InlineKeyboardMarkup(rows)


async def trade_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg = update.effective_message
    chat = update.effective_chat
    user = update.effective_user

    args_text = (msg.text or "").partition(" ")[2].strip()
    first = args_text.split(" ", 1)[0] if args_text else ""
    dm = False
    if first.startswith("@") or first.isdigit():
        target = resolve_user(first)
        if not target:
            await msg.reply_text(
                "Не нашёл такого игрока. Он должен хотя бы раз написать боту "
                "или быть в чате, где работает бот. Можно указать его ID из /me."
            )
            return
        dm = True
    else:
        reply = msg.reply_to_message
        if not reply or not reply.from_user or reply.from_user.is_bot:
            await msg.reply_text(trade_usage())
            return
        remember_user(reply.from_user)
        target = (reply.from_user.id, reply.from_user.full_name)
    to_id, to_name = target

    if to_id == user.id:
        await msg.reply_text("Нельзя обмениваться с самим собой.")
        return
    if not owned_tradable(user.id):
        await msg.reply_text("У тебя пока нет карточек для обмена (Common менять нельзя). Выбей что-нибудь покруче!")
        return
    if not owned_tradable(to_id):
        await msg.reply_text(f"У игрока {to_name} пока нет карточек для обмена.")
        return

    while True:
        sid = random.randint(100000, 9999999)
        if sid not in trade_sessions:
            break
    now = time.time()
    for k in [k for k, v in trade_sessions.items() if now - v["ts"] > TRADE_TTL]:
        del trade_sessions[k]
    trade_sessions[sid] = {
        "owner": user.id, "from_name": user.full_name, "to_id": to_id, "to_name": to_name,
        "chat_id": chat.id, "dm": dm, "want": set(), "give": set(), "step": "want", "ts": now,
    }
    text, kb = render_builder(sid)
    await msg.reply_text(text, parse_mode="HTML", reply_markup=kb)


async def trade_builder_button(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    user = q.from_user
    parts = q.data.split(":")
    try:
        sid, act = int(parts[1]), parts[2]
    except (IndexError, ValueError):
        await q.answer()
        return
    s = trade_sessions.get(sid)
    if not s:
        await q.answer("Окно устарело, начни заново: /trade", show_alert=True)
        return
    if user.id != s["owner"]:
        await q.answer("Это не твоё окно обмена", show_alert=True)
        return
    s["ts"] = time.time()

    async def refresh():
        text, kb = render_builder(sid)
        try:
            await q.edit_message_text(text, parse_mode="HTML", reply_markup=kb)
        except BadRequest:
            pass

    if act in ("w", "g"):
        if (act == "w") != (s["step"] == "want"):  # нажали кнопку с прошлого шага
            await q.answer()
            await refresh()
            return
        try:
            card = CARD_LIST[int(parts[3])]
        except (IndexError, ValueError):
            await q.answer()
            return
        owner_of_pool = s["to_id"] if act == "w" else s["owner"]
        if card not in owned_tradable(owner_of_pool):
            await q.answer("Этой карточки уже нет", show_alert=True)
            await refresh()
            return
        sel = s["want"] if act == "w" else s["give"]
        if card in sel:
            sel.discard(card)
        elif len(sel) >= MAX_TRADE_CARDS:
            await q.answer(f"Можно выбрать не больше {MAX_TRADE_CARDS}", show_alert=True)
            return
        else:
            sel.add(card)
        await q.answer()
        await refresh()
        return

    if act == "n":
        if not s["want"]:
            await q.answer("Выбери хотя бы одну карточку", show_alert=True)
            return
        s["step"] = "give"
        await q.answer()
        await refresh()
        return

    if act == "b":
        s["step"] = "want"
        await q.answer()
        await refresh()
        return

    if act == "x":
        trade_sessions.pop(sid, None)
        await q.answer()
        await q.edit_message_text("❌ Обмен отменён.")
        return

    if act != "s":
        await q.answer()
        return

    # ----- отправка предложения -----
    if s["step"] != "give" or not s["want"] or not s["give"]:
        await q.answer("Выбери хотя бы одну свою карточку, которую отдаёшь", show_alert=True)
        return
    wait = TRADE_COOLDOWN - (time.time() - last_trade_offer.get(user.id, 0))
    if wait > 0:
        await q.answer(f"Подожди {int(wait) + 1} сек. перед следующим предложением", show_alert=True)
        return
    mine, theirs = owned_tradable(s["owner"]), owned_tradable(s["to_id"])
    if not all(c in mine for c in s["give"]) or not all(c in theirs for c in s["want"]):
        s["want"], s["give"], s["step"] = set(), set(), "want"
        await q.answer("Коллекция изменилась, выбери заново", show_alert=True)
        await refresh()
        return

    give, want = sorted_cards(s["give"]), sorted_cards(s["want"])
    db.execute("UPDATE trades SET status = 'cancelled' WHERE from_id = ? AND status = 'open'", (s["owner"],))
    cur = db.execute(
        "INSERT INTO trades (chat_id, from_id, from_name, to_id, to_name, give, want, status, ts, dm) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, 'open', ?, ?)",
        (s["chat_id"], s["owner"], s["from_name"], s["to_id"], s["to_name"],
         json.dumps(give, ensure_ascii=False), json.dumps(want, ensure_ascii=False),
         int(time.time()), int(s["dm"])),
    )
    trade_id = cur.lastrowid
    db.commit()

    kb = InlineKeyboardMarkup(
        [[
            InlineKeyboardButton("✅ Принять", callback_data=f"tr:y:{trade_id}"),
            InlineKeyboardButton("❌ Отклонить", callback_data=f"tr:n:{trade_id}"),
        ]]
    )
    ttl_min = TRADE_TTL // 60
    if not s["dm"]:
        await q.message.reply_text(
            f"🔄 <b>Обмен</b>\n\n"
            f"{html.escape(s['from_name'])} отдаёт: {cards_text(give)}\n"
            f"{html.escape(s['to_name'])} отдаёт: {cards_text(want)}\n\n"
            f"{html.escape(s['to_name'])}, принимаешь? Предложение действует {ttl_min} мин.",
            parse_mode="HTML",
            reply_markup=kb,
        )
        done_text = "📨 Предложение отправлено в чат."
    else:
        try:
            await context.bot.send_message(
                s["to_id"],
                f"🔄 <b>Предложение обмена</b> от {html.escape(s['from_name'])}\n\n"
                f"Ты получишь: {cards_text(give)}\n"
                f"Ты отдашь: {cards_text(want)}\n\n"
                f"Предложение действует {ttl_min} мин.",
                parse_mode="HTML",
                reply_markup=kb,
            )
        except (Forbidden, BadRequest):
            db.execute("UPDATE trades SET status = 'cancelled' WHERE id = ?", (trade_id,))
            db.commit()
            trade_sessions.pop(sid, None)
            me_bot = await context.bot.get_me()
            await q.answer()
            await q.edit_message_text(
                f"Не могу написать игроку {s['to_name']}: ему нужно один раз открыть бота и нажать Start: "
                f"https://t.me/{me_bot.username}"
            )
            return
        done_text = f"📨 Предложение отправлено игроку {s['to_name']}. Я сообщу, когда он ответит."
    last_trade_offer[user.id] = time.time()
    trade_sessions.pop(sid, None)
    await q.answer("Отправлено!")
    await q.edit_message_text(done_text)


def load_cards(raw: str) -> list:
    try:
        v = json.loads(raw)
    except ValueError:
        v = [raw]
    return [c for c in (v if isinstance(v, list) else [v]) if c in CARD_RARITY]


async def trade_button(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Кнопки «Принять» / «Отклонить» у готового предложения."""
    q = update.callback_query
    user = q.from_user
    try:
        _, action, tid = q.data.split(":")
        tid = int(tid)
    except ValueError:
        await q.answer()
        return
    row = db.execute(
        "SELECT from_id, from_name, to_id, to_name, give, want, status, ts, dm FROM trades WHERE id = ?",
        (tid,),
    ).fetchone()
    if not row:
        await q.answer("Обмен не найден", show_alert=True)
        return
    from_id, from_name, to_id, to_name, give_raw, want_raw, status, ts, dm = row
    give, want = load_cards(give_raw), load_cards(want_raw)
    if status != "open":
        await q.answer("Это предложение уже закрыто", show_alert=True)
        return

    def close(new_status):
        db.execute("UPDATE trades SET status = ? WHERE id = ?", (new_status, tid))
        db.commit()

    async def tell_proposer(text):
        if dm:
            try:
                await context.bot.send_message(from_id, text, parse_mode="HTML")
            except Exception:
                pass

    if action == "n":
        if user.id not in (from_id, to_id):
            await q.answer("Это не твой обмен", show_alert=True)
            return
        close("cancelled")
        await q.answer()
        await q.edit_message_text(f"❌ Обмен отменён ({html.escape(user.full_name)}).", parse_mode="HTML")
        if user.id == to_id:
            await tell_proposer(
                f"❌ {html.escape(to_name)} отклонил(а) обмен: {cards_text(give)} ⇄ {cards_text(want)}."
            )
        return

    # action == "y"
    if user.id != to_id:
        await q.answer("Принять может только тот, кому предложили обмен", show_alert=True)
        return
    if time.time() - ts > TRADE_TTL:
        close("expired")
        await q.answer()
        await q.edit_message_text("⌛ Предложение обмена устарело.")
        return
    if (not give or not want
            or any(inv_count(from_id, c) < 1 for c in give)
            or any(inv_count(to_id, c) < 1 for c in want)):
        close("failed")
        await q.answer()
        await q.edit_message_text("⚠️ Обмен невозможен: у кого-то из игроков уже нет нужных карточек.")
        await tell_proposer("⚠️ Обмен не состоялся: у кого-то уже нет нужных карточек.")
        return
    try:
        for c in give:
            inv_add(from_id, c, -1)
            inv_add(to_id, c, 1)
        for c in want:
            inv_add(to_id, c, -1)
            inv_add(from_id, c, 1)
        db.execute("UPDATE trades SET status = 'done' WHERE id = ?", (tid,))
        db.commit()
    except Exception:
        db.rollback()
        raise
    await q.answer("Готово!")
    if dm:
        await q.edit_message_text(
            f"✅ <b>Обмен состоялся!</b>\n\nТы получил(а): {cards_text(give)}\nТы отдал(а): {cards_text(want)}",
            parse_mode="HTML",
        )
        await tell_proposer(
            f"✅ <b>{html.escape(to_name)} принял(а) обмен!</b>\n\n"
            f"Ты получил(а): {cards_text(want)}\nТы отдал(а): {cards_text(give)}"
        )
    else:
        await q.edit_message_text(
            f"✅ <b>Обмен состоялся!</b>\n\n"
            f"{html.escape(from_name)} получил(а): {cards_text(want)}\n"
            f"{html.escape(to_name)} получил(а): {cards_text(give)}",
            parse_mode="HTML",
        )


# ---------- выдача карточек админом ----------
async def give_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Админ: /give @username Карточка | 3  (или ответом на сообщение: /give Карточка | 3; без игрока: себе)."""
    msg = update.effective_message
    user = update.effective_user
    if user.id not in ADMIN_IDS:
        return
    args_text = (msg.text or "").partition(" ")[2].strip()
    first, _, rest = args_text.partition(" ")
    if first.startswith("@") or first.isdigit():
        target = resolve_user(first)
        if not target:
            await msg.reply_text("Не нашёл такого игрока (он должен был хоть раз написать боту).")
            return
        cards_part = rest
    elif msg.reply_to_message and msg.reply_to_message.from_user and not msg.reply_to_message.from_user.is_bot:
        ru = msg.reply_to_message.from_user
        remember_user(ru)
        target, cards_part = (ru.id, ru.full_name), args_text
    else:
        target, cards_part = (user.id, user.full_name), args_text

    name_part, sep, count_part = cards_part.partition("|")
    card = parse_card(name_part)
    count = int(count_part.strip()) if sep and count_part.strip().isdigit() else 1
    if not card or not 1 <= count <= 100:
        await msg.reply_text(
            "Формат: /give @username Название карточки | количество\n"
            "Или ответом на сообщение игрока: /give Название карточки | количество\n"
            "Без игрока карточка выдаётся тебе. Количество от 1 до 100 (по умолчанию 1)."
        )
        return
    inv_add(target[0], card, count)
    db.commit()
    await msg.reply_text(
        f"🎁 Выдано игроку {html.escape(target[1])}: {card_label(card)}"
        + (f" ×{count}" if count > 1 else ""),
        parse_mode="HTML",
    )
    if target[0] != user.id:
        try:
            await context.bot.send_message(
                target[0],
                f"🎁 Тебе выдали карточку: {card_label(card)}" + (f" ×{count}" if count > 1 else ""),
                parse_mode="HTML",
            )
        except Exception:
            pass


# ---------- ивенты удачи ----------
event_override_until = 0.0  # ручной запуск ивента админом


def fmt_minutes(mins: int) -> str:
    h, m = divmod(int(mins), 60)
    return " ".join(p for p in (f"{h} ч" if h else "", f"{m} мин" if m else "") if p) or "0 мин"


def fmt_secs(n: int) -> str:
    n = max(0, int(n))
    h, rem = divmod(n, 3600)
    m, s = divmod(rem, 60)
    if h:
        return f"{h} ч {m} мин"
    if m >= 5:
        return f"{m} мин"
    if m:
        return f"{m} мин {s} сек"
    return f"{s} сек"


def event_info(now=None):
    """(идёт_ли_ивент, секунд до конца ивента или до начала следующего)."""
    now = time.time() if now is None else now
    if now < event_override_until:
        return True, int(event_override_until - now)
    period, dur = EVENT_PERIOD_MIN * 60, EVENT_DURATION_MIN * 60
    pos = now % period
    if pos < dur:
        return True, int(dur - pos)
    return False, int(period - pos)


async def announce_event(bot, text: str):
    if not EVENT_ANNOUNCE:
        return
    ids = [r[0] for r in db.execute("SELECT chat_id FROM chats WHERE chat_id < 0").fetchall()]
    for cid in ids:
        try:
            await bot.send_message(cid, text)
        except RetryAfter as e:
            await asyncio.sleep(e.retry_after + 1)
        except (Forbidden, BadRequest):
            db.execute("DELETE FROM chats WHERE chat_id = ?", (cid,))
            db.commit()
        except Exception:
            pass
        await asyncio.sleep(0.06)


def event_text() -> str:
    return (
        f"🔥 <b>ИВЕНТ УДАЧИ!</b>\n"
        f"Шанс карточек {EVENT_BOOST_FROM} и более редких ×{EVENT_LUCK}. Пиши «карточка» и лови удачу!"
    )


async def event_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    global event_override_until
    msg = update.effective_message
    user = update.effective_user
    args = context.args
    if args and args[0].lower() == "start":
        if user.id not in ADMIN_IDS:
            return
        mins = int(args[1]) if len(args) > 1 and args[1].isdigit() else EVENT_DURATION_MIN
        mins = min(max(mins, 1), 24 * 60)
        event_override_until = time.time() + mins * 60
        await msg.reply_text(f"🔥 Ивент запущен на {fmt_minutes(mins)}.")
        asyncio.create_task(announce_event(context.bot, f"🔥 ИВЕНТ УДАЧИ! Следующие {fmt_minutes(mins)} шанс карточек {EVENT_BOOST_FROM} и более редких ×{EVENT_LUCK}. Пиши «карточка»!"))
        return
    active, secs = event_info()
    rule = (
        f"Ивент проходит каждые {fmt_minutes(EVENT_PERIOD_MIN)} и длится {fmt_minutes(EVENT_DURATION_MIN)}: "
        f"шанс карточек {EVENT_BOOST_FROM} и более редких ×{EVENT_LUCK}."
    )
    if active:
        await msg.reply_text(f"{event_text()}\nОсталось: {fmt_secs(secs)}\n\n{rule}", parse_mode="HTML")
    else:
        await msg.reply_text(f"Сейчас ивента нет. Следующий начнётся через {fmt_secs(secs)}.\n\n{rule}")


async def event_loop(app):
    """Объявляет начало ивентов в группах."""
    last_period = None
    while True:
        try:
            active, left = event_info()
            now = time.time()
            elapsed = EVENT_DURATION_MIN * 60 - left
            idx = int(now // (EVENT_PERIOD_MIN * 60))
            # объявляем только в первые две минуты ивента (после перезапуска бота не дублируем)
            if active and now >= event_override_until and elapsed < 120 and last_period != idx:
                last_period = idx
                await announce_event(app.bot, f"🔥 ИВЕНТ УДАЧИ! Следующие {fmt_minutes(EVENT_DURATION_MIN)} шанс карточек {EVENT_BOOST_FROM} и более редких ×{EVENT_LUCK}. Пиши «карточка»!")
        except asyncio.CancelledError:
            raise
        except Exception:
            logging.exception("event_loop")
        await asyncio.sleep(20)


# ---------- сохранность данных: резервная копия в Telegram ----------
background_tasks: list = []


def db_is_empty() -> bool:
    return (
        db.execute("SELECT COUNT(*) FROM scores").fetchone()[0] == 0
        and db.execute("SELECT COUNT(*) FROM collection").fetchone()[0] == 0
    )


def make_backup_file() -> str:
    tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
    tmp.close()
    db.commit()
    dst = sqlite3.connect(tmp.name)
    try:
        db.backup(dst)
    finally:
        dst.close()
    return tmp.name


def restore_from(path: str) -> bool:
    """Заменяет текущую базу содержимым файла. Возвращает False, если файл не похож на базу бота."""
    src = sqlite3.connect(path)
    try:
        tables = {r[0] for r in src.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
        if "scores" not in tables:
            return False
        db.commit()
        src.backup(db)
    finally:
        src.close()
    init_db()
    return True


async def notify_admins(bot, text: str):
    for admin in ADMIN_IDS:
        try:
            await bot.send_message(admin, text)
        except Exception:
            pass


async def init_backup(bot):
    """При старте: если база пустая, а в бэкап-чате есть копия, восстанавливаем её."""
    if not BACKUP_CHAT_ID or backup_state["ready"]:
        return
    try:
        chat = await bot.get_chat(BACKUP_CHAT_ID)
    except Exception as e:
        logging.warning("Бэкап-чат недоступен: %s", e)
        if not backup_state["warned"]:
            backup_state["warned"] = True
            await notify_admins(bot, f"⚠️ Не могу открыть чат для резервных копий (BACKUP_CHAT_ID): {e}")
        return
    pm = chat.pinned_message
    if pm:
        backup_state["last_msg"] = pm.message_id
    if pm and pm.document and db_is_empty():
        path = tempfile.NamedTemporaryFile(suffix=".db", delete=False).name
        try:
            f = await bot.get_file(pm.document.file_id)
            await f.download_to_drive(path)
            if not restore_from(path):
                raise RuntimeError("файл в бэкап-чате не похож на базу бота")
            logging.warning("База восстановлена из резервной копии")
            await notify_admins(bot, "♻️ База данных восстановлена из резервной копии.")
        except Exception as e:
            logging.warning("Не удалось восстановить базу: %s", e)
            if not backup_state["warned"]:
                backup_state["warned"] = True
                await notify_admins(
                    bot,
                    f"⚠️ Не удалось восстановить базу из резервной копии: {e}\n"
                    "Автоматические копии отключены, чтобы не затереть старую. Проверь бэкап-чат "
                    "или восстанови вручную командой /restore.",
                )
            backup_state["last_msg"] = None
            return
        finally:
            try:
                os.unlink(path)
            except OSError:
                pass
    backup_state["ready"] = True
    backup_state["dirty"] = True


async def do_backup(bot) -> bool:
    """Присылает копию базы в бэкап-чат (одно закреплённое сообщение, файл в нём обновляется)."""
    if not BACKUP_CHAT_ID or not backup_state["ready"] or db_is_empty():
        return False
    path = make_backup_file()
    caption = time.strftime("Резервная копия %d.%m.%Y %H:%M:%S UTC", time.gmtime())
    try:
        last = backup_state["last_msg"]
        if last:
            try:
                with open(path, "rb") as f:
                    await bot.edit_message_media(
                        chat_id=BACKUP_CHAT_ID, message_id=last,
                        media=InputMediaDocument(f, filename="data.db", caption=caption),
                    )
                backup_state["dirty"] = False
                return True
            except BadRequest as e:
                if "not modified" in str(e).lower():
                    backup_state["dirty"] = False
                    return True
                logging.warning("Не удалось обновить копию, отправляю новую: %s", e)
        with open(path, "rb") as f:
            m = await bot.send_document(BACKUP_CHAT_ID, document=f, filename="data.db", caption=caption)
        pinned = True
        try:
            await bot.pin_chat_message(BACKUP_CHAT_ID, m.message_id, disable_notification=True)
        except Exception as e:
            pinned = False
            logging.warning("Не удалось закрепить копию: %s", e)
            if not backup_state["warned"]:
                backup_state["warned"] = True
                await notify_admins(
                    bot,
                    "⚠️ Бот не смог закрепить резервную копию. Дай ему в бэкап-чате право закреплять сообщения: "
                    "иначе при перезапуске база не восстановится сама.",
                )
        old = backup_state["last_msg"]
        backup_state["last_msg"] = m.message_id
        backup_state["dirty"] = False
        if pinned and old and old != m.message_id:
            try:
                await bot.delete_message(BACKUP_CHAT_ID, old)
            except Exception:
                pass
        return True
    finally:
        try:
            os.unlink(path)
        except OSError:
            pass


async def backup_loop(app):
    await asyncio.sleep(30)
    while True:
        try:
            await init_backup(app.bot)
            if backup_state["ready"] and backup_state["dirty"]:
                await do_backup(app.bot)
        except asyncio.CancelledError:
            raise
        except Exception:
            logging.exception("backup_loop")
        await asyncio.sleep(BACKUP_INTERVAL)


async def on_startup(app):
    await init_backup(app.bot)
    background_tasks.append(asyncio.create_task(event_loop(app)))
    background_tasks.append(asyncio.create_task(backup_loop(app)))


async def on_stop(app):
    for t in background_tasks:
        t.cancel()
    try:
        await asyncio.wait_for(do_backup(app.bot), 20)  # последняя копия перед выключением
    except Exception as e:
        logging.warning("Финальная копия не отправлена: %s", e)


async def backup_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Админ: прислать файл базы данных."""
    if update.effective_user.id not in ADMIN_IDS or update.effective_chat.type != "private":
        return
    path = make_backup_file()
    try:
        with open(path, "rb") as f:
            await update.effective_message.reply_document(
                f, filename="data.db",
                caption="Резервная копия базы. Чтобы восстановить: ответь на этот файл командой /restore",
            )
    finally:
        os.unlink(path)


async def restore_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Админ: ответом на файл базы заменить все данные бота содержимым файла."""
    msg = update.effective_message
    if update.effective_user.id not in ADMIN_IDS:
        return
    doc = msg.reply_to_message.document if msg.reply_to_message else None
    if not doc:
        await msg.reply_text("Ответь командой /restore на сообщение с файлом базы (data.db). Все текущие данные будут заменены!")
        return
    path = tempfile.NamedTemporaryFile(suffix=".db", delete=False).name
    try:
        f = await doc.get_file()
        await f.download_to_drive(path)
        ok = restore_from(path)
    except Exception as e:
        await msg.reply_text(f"Не удалось восстановить: {e}")
        return
    finally:
        try:
            os.unlink(path)
        except OSError:
            pass
    if ok:
        backup_state["dirty"] = True
        await msg.reply_text("♻️ База восстановлена из файла.")
    else:
        await msg.reply_text("Этот файл не похож на базу бота.")


# ---------- оплата звёздами ----------
async def send_stars_invoice(update, context, title, description, payload, amount):
    """Счёт всегда отправляется в личку покупателя."""
    user = update.effective_user
    try:
        await context.bot.send_invoice(
            chat_id=user.id,
            title=title,
            description=description,
            payload=payload,
            currency="XTR",
            prices=[LabeledPrice(title, amount)],
        )
    except Forbidden:
        me_bot = await context.bot.get_me()
        await update.effective_message.reply_text(
            f"Чтобы оплатить, сначала напиши мне в личку и нажми Start: https://t.me/{me_bot.username}"
        )
        return
    if update.effective_chat.type != "private":
        await update.effective_message.reply_text("Счёт отправил тебе в личку 📩")


async def donate_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if context.args:
        try:
            amount = int(context.args[0])
        except ValueError:
            amount = 0
        if not 1 <= amount <= 10000:
            await update.effective_message.reply_text("Укажи сумму от 1 до 10000 звёзд, например: /donate 25")
            return
        await send_stars_invoice(
            update, context, "Поддержка бота", "Спасибо, что помогаешь боту жить!",
            f"donate:{amount}", amount,
        )
        return
    kb = InlineKeyboardMarkup(
        [[InlineKeyboardButton(f"{a} ⭐", callback_data=f"don:{a}") for a in DONATE_PRESETS]]
    )
    await update.effective_message.reply_text(
        "Поддержать бота звёздами. Выбери сумму или напиши /donate 25 (любое число):",
        reply_markup=kb,
    )


async def donate_button(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()
    amount = int(q.data.split(":")[1])
    await send_stars_invoice(
        update, context, "Поддержка бота", "Спасибо, что помогаешь боту жить!",
        f"donate:{amount}", amount,
    )


async def precheckout(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.pre_checkout_query.answer(ok=True)


async def on_paid(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg = update.effective_message
    user = update.effective_user
    sp = msg.successful_payment
    kind = "donate"

    db.execute(
        "INSERT INTO payments (user_id, name, kind, amount, charge_id, ts) VALUES (?, ?, ?, ?, ?, ?)",
        (user.id, user.full_name, kind, sp.total_amount, sp.telegram_payment_charge_id, int(time.time())),
    )
    db.commit()

    await msg.reply_text(f"💛 Спасибо за поддержку: {sp.total_amount} ⭐!")

    for admin in ADMIN_IDS:
        try:
            await context.bot.send_message(
                admin,
                f"💰 Оплата: {user.full_name} (id {user.id}) — {kind}, {sp.total_amount} ⭐\n"
                f"charge_id: {sp.telegram_payment_charge_id}",
            )
        except Exception:
            pass


async def paysupport(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.effective_message.reply_text(
        f"Вопросы по оплате и возврату звёзд: напиши {SUPPORT_CONTACT}. "
        f"Укажи, что и когда ты оплачивал."
    )


async def refund(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Админ: /refund <user_id> <charge_id> — вернуть звёзды."""
    if update.effective_user.id not in ADMIN_IDS:
        return
    if len(context.args) != 2 or not context.args[0].isdigit():
        await update.effective_message.reply_text("Формат: /refund <user_id> <charge_id>")
        return
    try:
        await context.bot.refund_star_payment(int(context.args[0]), context.args[1])
        await update.effective_message.reply_text("Возврат выполнен.")
    except Exception as e:
        await update.effective_message.reply_text(f"Не удалось вернуть: {e}")


# ---------- рассылка ----------
pending_broadcast: dict[int, dict] = {}  # admin_id -> что отправлять


async def track_chat(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Запоминает каждый чат, где бот что-то увидел, чтобы потом сделать рассылку."""
    user = update.effective_user
    if user and not user.is_bot:
        db.execute(
            "INSERT INTO users (user_id, username, name) VALUES (?, ?, ?) "
            "ON CONFLICT(user_id) DO UPDATE SET username = excluded.username, name = excluded.name",
            (user.id, (user.username or "").lower(), user.full_name),
        )
        db.commit()
    chat = update.effective_chat
    if not chat:
        return
    db.execute(
        "INSERT INTO chats (chat_id, kind, title, last_seen) VALUES (?, ?, ?, ?) "
        "ON CONFLICT(chat_id) DO UPDATE SET kind = excluded.kind, title = excluded.title, "
        "last_seen = excluded.last_seen",
        (chat.id, chat.type, chat.title or chat.full_name or "", int(time.time())),
    )
    db.commit()


def private_recipients() -> list[int]:
    """Только личные чаты с ботом (положительные id): те, кто писал боту, и все игроки из таблицы очков."""
    rows = db.execute(
        "SELECT chat_id FROM chats WHERE chat_id > 0 "
        "UNION SELECT user_id FROM scores WHERE user_id > 0"
    ).fetchall()
    return [r[0] for r in rows]


async def broadcast_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Админ: /broadcast текст  или ответом на сообщение: /broadcast"""
    msg = update.effective_message
    user = update.effective_user
    if user.id not in ADMIN_IDS or update.effective_chat.type != "private":
        return

    if msg.reply_to_message:
        job = {"mode": "copy", "from_chat": msg.chat_id, "message_id": msg.reply_to_message.message_id}
        preview = "(копия сообщения, на которое ты ответил)"
    else:
        text = (msg.text or "").partition(" ")[2].strip()
        if not text:
            await msg.reply_text(
                "Как пользоваться:\n"
                "/broadcast текст — разослать текст\n"
                "или ответь командой /broadcast на любое своё сообщение (фото, видео и т. д.), "
                "и бот скопирует его всем."
            )
            return
        job = {"mode": "text", "text": text}
        preview = text

    total = len(private_recipients())
    pending_broadcast[user.id] = job
    kb = InlineKeyboardMarkup(
        [[
            InlineKeyboardButton("✅ Отправить", callback_data="bc:yes"),
            InlineKeyboardButton("❌ Отмена", callback_data="bc:no"),
        ]]
    )
    await msg.reply_text(
        f"Разослать <b>{total}</b> игрокам в личные сообщения?\n"
        f"(тем, кто не запускал бота, сообщение не дойдёт)\n\n{html.escape(preview)}",
        parse_mode="HTML",
        reply_markup=kb,
    )


async def broadcast_button(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    user = q.from_user
    if user.id not in ADMIN_IDS:
        await q.answer("Только для админа", show_alert=True)
        return
    job = pending_broadcast.pop(user.id, None)
    if q.data == "bc:no" or not job:
        await q.answer()
        await q.edit_message_text("Рассылка отменена." if q.data == "bc:no" else "Нечего отправлять, начни заново: /broadcast")
        return
    await q.answer()
    await q.edit_message_text("Рассылка запущена, пришлю отчёт, когда закончу.")
    context.application.create_task(run_broadcast(context, user.id, job))


async def run_broadcast(context: ContextTypes.DEFAULT_TYPE, admin_id: int, job: dict):
    chat_ids = private_recipients()
    ok = failed = 0
    for cid in chat_ids:
        for attempt in range(2):
            try:
                if job["mode"] == "text":
                    await context.bot.send_message(cid, job["text"])
                else:
                    await context.bot.copy_message(cid, job["from_chat"], job["message_id"])
                ok += 1
                break
            except RetryAfter as e:
                await asyncio.sleep(e.retry_after + 1)
                if attempt == 1:
                    failed += 1
            except (Forbidden, BadRequest):
                # бота выгнали / заблокировали — больше не пишем в этот чат
                db.execute("DELETE FROM chats WHERE chat_id = ?", (cid,))
                db.commit()
                failed += 1
                break
            except Exception:
                failed += 1
                break
        await asyncio.sleep(0.06)  # не превышаем лимиты Telegram
    try:
        await context.bot.send_message(
            admin_id, f"Рассылка завершена.\nДоставлено: {ok}\nНе доставлено: {failed}"
        )
    except Exception:
        pass


# ---------- розыгрыши ----------
async def giveaway(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg = update.effective_message
    user = update.effective_user
    chat = update.effective_chat
    if user.id not in ADMIN_IDS:
        await msg.reply_text("Эта команда только для админа.")
        return

    text = (msg.text or "").partition(" ")[2]
    card_part, sep, prize = text.partition("|")
    card_key = card_part.strip().lower()
    prize = prize.strip()
    if not sep or not prize or card_key not in ALL_CARDS:
        await msg.reply_text(
            "Формат: /giveaway Название карточки | Приз\n"
            "Название должно совпадать с карточкой из списка."
        )
        return

    name = ALL_CARDS[card_key]
    giveaways[chat.id] = {"card": name, "prize": prize, "admin": user.id}
    await msg.reply_text(
        f"🎁 <b>РОЗЫГРЫШ!</b>\n\n"
        f"Выбей карточку <b>{html.escape(name)}</b> и забери приз: "
        f"<b>{html.escape(prize)}</b>\n\n"
        f"Побеждает первый, кому она выпадет. Пиши «карточка» и пробуй удачу!",
        parse_mode="HTML",
    )


async def stop_giveaway(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_user.id not in ADMIN_IDS:
        return
    if giveaways.pop(update.effective_chat.id, None):
        await update.effective_message.reply_text("Розыгрыш отменён.")
    else:
        await update.effective_message.reply_text("Активного розыгрыша нет.")


def main():
    builder = (
        Application.builder()
        .token(TOKEN)
        .connect_timeout(30)
        .read_timeout(30)
        .write_timeout(30)
        .pool_timeout(30)
        .get_updates_connect_timeout(30)
        .get_updates_read_timeout(30)
        .get_updates_pool_timeout(30)
        .post_init(on_startup)
    )
    if hasattr(builder, "post_stop"):
        builder = builder.post_stop(on_stop)
    app = builder.build()
    app.add_handler(TypeHandler(Update, track_chat), group=-1)
    app.add_handler(CommandHandler("broadcast", broadcast_cmd))
    app.add_handler(CallbackQueryHandler(broadcast_button, pattern=r"^bc:"))
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("help", help_cmd))
    app.add_handler(CommandHandler("card", give_card))
    app.add_handler(CommandHandler("top", top))
    app.add_handler(CommandHandler("me", me))
    app.add_handler(CommandHandler("points", points_info))
    app.add_handler(CommandHandler("inv", inv_cmd))
    app.add_handler(CommandHandler("trade", trade_cmd))
    app.add_handler(CallbackQueryHandler(trade_builder_button, pattern=r"^tb:"))
    app.add_handler(CallbackQueryHandler(trade_button, pattern=r"^tr:"))
    app.add_handler(CommandHandler("event", event_cmd))
    app.add_handler(CommandHandler("give", give_cmd))
    app.add_handler(CommandHandler("backup", backup_cmd))
    app.add_handler(CommandHandler("restore", restore_cmd))
    app.add_handler(CommandHandler("donate", donate_cmd))
    app.add_handler(CommandHandler("paysupport", paysupport))
    app.add_handler(CommandHandler("refund", refund))
    app.add_handler(CallbackQueryHandler(donate_button, pattern=r"^don:\d+$"))
    app.add_handler(PreCheckoutQueryHandler(precheckout))
    app.add_handler(MessageHandler(filters.SUCCESSFUL_PAYMENT, on_paid))
    app.add_handler(CommandHandler("giveaway", giveaway))
    app.add_handler(CommandHandler("stopgiveaway", stop_giveaway))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, on_text))
    # bootstrap_retries=-1: при проблемах с сетью при старте бот пробует снова, а не падает
    app.run_polling(bootstrap_retries=-1)


if __name__ == "__main__":
    main()
