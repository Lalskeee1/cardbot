import asyncio
import html
import logging
import os
import random
import sqlite3
import time
from pathlib import Path

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, LabeledPrice, Update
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
TOP_SIZE = 6  # сколько игроков показывать в /top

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
TRADE_MIN_RARITY = "Legendary"  # менять можно карточки этой редкости и более редких
TRADE_TTL = 1800                # сколько секунд действует предложение обмена
TRADE_COOLDOWN = 30             # пауза между предложениями у одного игрока
TRADABLE = {r for r, (w, _) in RARITIES.items() if w <= RARITIES[TRADE_MIN_RARITY][0]}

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


# ---------- выпадение карточек ----------
def roll_card():
    names = list(RARITIES)
    weights = [RARITIES[r][0] for r in names]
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
        f"/trade — обмен карточками с игроком (от {TRADE_MIN_RARITY} и редче)\n"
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
        f"Менять можно только карточки от {TRADE_MIN_RARITY} и более редкие.\n"
        "В этом чате: ответь на сообщение игрока командой\n"
        "<code>/trade Моя карточка | Нужная карточка</code>\n"
        "С игроком из другого чата:\n"
        "<code>/trade @username Моя карточка | Нужная карточка</code>\n"
        "Вместо @username можно указать ID игрока (виден у него в /me). "
        "Предложение придёт ему в личку бота, ему нужно один раз нажать Start.\n"
        f"Обмен 1 на 1, предложение действует {TRADE_TTL // 60} мин, названия пишутся точно, как в /inv.\n\n"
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
        )
    await update.effective_message.reply_text(text, parse_mode="HTML")


async def points_info(update: Update, context: ContextTypes.DEFAULT_TYPE):
    lines = ["💰 <b>Очки за карточки</b>\n"]
    for rarity, (_, emoji) in RARITIES.items():
        lines.append(f"{emoji} {rarity}: <b>{POINTS[rarity]}</b>")
    await update.effective_message.reply_text("\n".join(lines), parse_mode="HTML")


# ---------- коллекция и обмен ----------
last_trade_offer: dict[int, float] = {}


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


def parse_card(text: str):
    return ALL_CARDS.get(" ".join(text.split()).lower())


def card_label(card: str) -> str:
    return f"{RARITIES[CARD_RARITY[card]][1]} <b>{html.escape(card)}</b>"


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
    lines.append(f"\n🔄 — можно обменивать (от {TRADE_MIN_RARITY} и редче)")
    await update.effective_message.reply_text("\n".join(lines), parse_mode="HTML")


def trade_usage() -> str:
    return (
        f"🔄 Обмен карточками (только {TRADE_MIN_RARITY} и более редкие)\n\n"
        "В этом чате: ответь на сообщение игрока командой\n"
        "/trade Моя карточка | Нужная карточка\n\n"
        "С игроком из другого чата:\n"
        "/trade @username Моя карточка | Нужная карточка\n"
        "(вместо @username можно указать ID игрока из его /me)\n"
        "Предложение придёт ему в личку бота; ему нужно один раз запустить бота.\n\n"
        "Пример: /trade @bob Los Bros | Meowl"
    )


async def trade_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg = update.effective_message
    chat = update.effective_chat
    user = update.effective_user

    wait = TRADE_COOLDOWN - (time.time() - last_trade_offer.get(user.id, 0))
    if wait > 0:
        await msg.reply_text(f"⏳ Следующее предложение можно отправить через {int(wait) + 1} сек.")
        return

    args_text = (msg.text or "").partition(" ")[2].strip()
    first, _, rest = args_text.partition(" ")
    dm = False
    if first.startswith("@") or first.isdigit():
        target = resolve_user(first)
        if not target:
            await msg.reply_text(
                "Не нашёл такого игрока. Он должен хотя бы раз написать боту "
                "или быть в чате, где работает бот. Можно указать его ID из /me."
            )
            return
        dm, cards_text = True, rest
    else:
        reply = msg.reply_to_message
        if not reply or not reply.from_user or reply.from_user.is_bot:
            await msg.reply_text(trade_usage())
            return
        target = (reply.from_user.id, reply.from_user.full_name)
        cards_text = args_text
    to_id, to_name = target

    if to_id == user.id:
        await msg.reply_text("Нельзя обмениваться с самим собой.")
        return
    give_part, sep, want_part = cards_text.partition("|")
    give, want = parse_card(give_part), parse_card(want_part)
    if not sep or not give or not want:
        await msg.reply_text(trade_usage() + "\n\nНазвания должны быть точными (список: /inv).")
        return
    if give == want:
        await msg.reply_text("Менять карточку на такую же нет смысла.")
        return
    for card in (give, want):
        if CARD_RARITY[card] not in TRADABLE:
            await msg.reply_text(
                f"«{card}» ({CARD_RARITY[card]}) обменивать нельзя: "
                f"доступны карточки от {TRADE_MIN_RARITY} и более редкие."
            )
            return
    if inv_count(user.id, give) < 1:
        await msg.reply_text(f"У тебя нет карточки «{give}».")
        return
    if inv_count(to_id, want) < 1:
        await msg.reply_text(f"У {to_name} нет карточки «{want}».")
        return

    # старые открытые предложения этого игрока закрываем
    db.execute("UPDATE trades SET status = 'cancelled' WHERE from_id = ? AND status = 'open'", (user.id,))
    cur = db.execute(
        "INSERT INTO trades (chat_id, from_id, from_name, to_id, to_name, give, want, status, ts, dm) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, 'open', ?, ?)",
        (chat.id, user.id, user.full_name, to_id, to_name, give, want, int(time.time()), int(dm)),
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
    if not dm:
        await msg.reply_text(
            f"🔄 <b>Обмен</b>\n\n"
            f"{html.escape(user.full_name)} отдаёт: {card_label(give)}\n"
            f"{html.escape(to_name)} отдаёт: {card_label(want)}\n\n"
            f"{html.escape(to_name)}, принимаешь? Предложение действует {ttl_min} мин.",
            parse_mode="HTML",
            reply_markup=kb,
        )
        last_trade_offer[user.id] = time.time()
        return

    try:
        await context.bot.send_message(
            to_id,
            f"🔄 <b>Предложение обмена</b> от {html.escape(user.full_name)}\n\n"
            f"Ты получишь: {card_label(give)}\n"
            f"Ты отдашь: {card_label(want)}\n\n"
            f"Предложение действует {ttl_min} мин.",
            parse_mode="HTML",
            reply_markup=kb,
        )
    except (Forbidden, BadRequest):
        db.execute("UPDATE trades SET status = 'cancelled' WHERE id = ?", (trade_id,))
        db.commit()
        me_bot = await context.bot.get_me()
        await msg.reply_text(
            f"Не могу написать игроку {to_name}: ему нужно один раз открыть бота и нажать Start: "
            f"https://t.me/{me_bot.username}"
        )
        return
    last_trade_offer[user.id] = time.time()
    await msg.reply_text(f"📨 Предложение отправлено игроку {to_name}. Я сообщу, когда он ответит.")


async def trade_button(update: Update, context: ContextTypes.DEFAULT_TYPE):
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
    from_id, from_name, to_id, to_name, give, want, status, ts, dm = row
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
            await tell_proposer(f"❌ {html.escape(to_name)} отклонил(а) твой обмен: {card_label(give)} ⇄ {card_label(want)}.")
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
    if inv_count(from_id, give) < 1 or inv_count(to_id, want) < 1:
        close("failed")
        await q.answer()
        await q.edit_message_text("⚠️ Обмен невозможен: у кого-то из игроков уже нет нужной карточки.")
        await tell_proposer("⚠️ Обмен не состоялся: у кого-то уже нет нужной карточки.")
        return
    try:
        inv_add(from_id, give, -1)
        inv_add(to_id, want, -1)
        inv_add(from_id, want, 1)
        inv_add(to_id, give, 1)
        db.execute("UPDATE trades SET status = 'done' WHERE id = ?", (tid,))
        db.commit()
    except Exception:
        db.rollback()
        raise
    await q.answer("Готово!")
    if dm:
        await q.edit_message_text(
            f"✅ <b>Обмен состоялся!</b>\n\nТы получил(а): {card_label(give)}\nТы отдал(а): {card_label(want)}",
            parse_mode="HTML",
        )
        await tell_proposer(
            f"✅ <b>{html.escape(to_name)} принял(а) обмен!</b>\n\n"
            f"Ты получил(а): {card_label(want)}\nТы отдал(а): {card_label(give)}"
        )
    else:
        await q.edit_message_text(
            f"✅ <b>Обмен состоялся!</b>\n\n"
            f"{html.escape(from_name)} получил(а): {card_label(want)}\n"
            f"{html.escape(to_name)} получил(а): {card_label(give)}",
            parse_mode="HTML",
        )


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
    app = (
        Application.builder()
        .token(TOKEN)
        .connect_timeout(30)
        .read_timeout(30)
        .write_timeout(30)
        .pool_timeout(30)
        .get_updates_connect_timeout(30)
        .get_updates_read_timeout(30)
        .get_updates_pool_timeout(30)
        .build()
    )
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
    app.add_handler(CallbackQueryHandler(trade_button, pattern=r"^tr:"))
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
