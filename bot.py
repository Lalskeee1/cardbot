import asyncio
import hashlib
import hmac
import html
import inspect
import json
import logging
import os
import random
import re
import secrets
import sqlite3
import tempfile
import threading
import time
import urllib.parse
from collections import Counter
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from telegram import (
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    InputMediaDocument,
    LabeledPrice,
    MenuButtonWebApp,
    Update,
    WebAppInfo,
)
from telegram.error import BadRequest, Conflict, Forbidden, RetryAfter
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

def _load_dotenv(path):
    """Читает файл .env рядом с bot.py (строки вида КЛЮЧ=значение). Нужен для запуска на своём компьютере:
    на сервере файла .env нет, и бот берёт настройки из переменных окружения хостинга."""
    try:
        with open(path, encoding="utf-8-sig") as f:
            for line in f:
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                key, value = line.split("=", 1)
                key, value = key.strip(), value.strip().strip('"').strip("'")
                if key:
                    os.environ.setdefault(key, value)  # переменные окружения важнее файла
    except OSError:
        pass


_load_dotenv(Path(__file__).resolve().parent / ".env")

# ====== НАСТРОЙКИ ======
TOKEN = os.getenv("BOT_TOKEN")
if not TOKEN:
    raise RuntimeError(
        "Не задана переменная BOT_TOKEN. Задай её в настройках запуска или в файле .env рядом с bot.py"
    )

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


def _normalize_rarities(raw: dict) -> dict:
    """Каждая редкость должна быть записана как (шанс, "эмодзи"). Лишние элементы отбрасываем,
    а явную ошибку в записи показываем понятным сообщением вместо падения при выдаче карточки."""
    fixed = {}
    for name, v in raw.items():
        ok = isinstance(v, (tuple, list)) and len(v) >= 2 and isinstance(v[0], (int, float)) and isinstance(v[1], str)
        if not ok:
            raise RuntimeError(
                f'RARITIES["{name}"] должна быть записана как (шанс, "эмодзи"), например (3.5, "🔴"), '
                f"а сейчас там: {v!r}"
            )
        fixed[name] = (v[0], v[1])
    return fixed


RARITIES = _normalize_rarities(RARITIES)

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

def _https(url: str) -> str:
    """Telegram принимает только https-адреса: дописываем https://, если забыли, и меняем http:// на https://."""
    url = url.strip().rstrip("/")
    if url.lower().startswith("http://"):
        url = url[len("http://"):]
    if url and not url.lower().startswith("https://"):
        url = "https://" + url
    return url


# ---- Скорость выбивания, бонус за подписку и платные бусты ----
SPEED_COOLDOWN = 10           # пауза между попытками при бусте скорости (вместо COOLDOWN_SECONDS)
BONUS_CHANNEL = os.getenv("BONUS_CHANNEL", "").strip()           # канал для бонуса: @имя или -100… (бот должен быть админом канала)
BONUS_CHANNEL_URL = _https(os.getenv("BONUS_CHANNEL_URL", ""))   # ссылка на канал для кнопки «Подписаться»
BONUS_MINUTES = 10            # сколько минут действует ускорение за подписку (один раз на игрока)
BOOST_SHOP = {                # что можно купить за звёзды Telegram
    "speed": {"title": "Скорость ×2", "stars": 25, "minutes": 30},
    "luck": {"title": "Удача ×2", "stars": 25, "minutes": 30},
}
# ---- Апгрейдер (только игровые карточки: без звёзд, очков, конкурсов и розыгрышей) ----
UPGRADE_RTP = 0.98            # возврат игроку: в среднем 98% ценности ставки (шанс = RTP × ценность ставки / ценность цели)
UPGRADE_MIN_CHANCE = 0.01     # шанс апгрейда не ниже 1%
UPGRADE_MAX_CHANCE = 0.95     # и не выше 95%
UPGRADE_MAX_STAKE = 10        # сколько карточек можно поставить за раз
UPGRADE_DAILY_LIMIT = 50      # сколько апгрейдов можно сделать за сутки
UPGRADE_PAUSE = 2             # пауза между апгрейдами, сек
# ---- Подсказка под постами канала (в комментариях) ----
PROMO_TEXT = os.getenv("PROMO_TEXT", "").strip() or "🎴 Напиши «карточка» и получи карту!"
PROMO_CHANNEL = os.getenv("PROMO_CHANNEL", "").strip() or os.getenv("BONUS_CHANNEL", "").strip()  # @канал или -100…; пусто = любой привязанный канал
BIG_RARITIES = {"Secret", "ULTRA", "OG"}  # при выпадении в приложении показываем огромную надпись

# ---- Сохранность данных: резервные копии базы в Telegram ----
# BACKUP_CHAT_ID — ID приватного канала (или чата), где бот хранит копию базы. Подробнее в инструкции.
try:
    BACKUP_CHAT_ID = int(os.getenv("BACKUP_CHAT_ID", "").strip() or 0) or None
except ValueError:
    BACKUP_CHAT_ID = None
try:
    BACKUP_INTERVAL = max(60, int(os.getenv("BACKUP_INTERVAL", "600") or 600))  # как часто (сек) проверять, есть ли что сохранять
except ValueError:
    BACKUP_INTERVAL = 600
backup_state = {"ready": False, "last_msg": None, "dirty": True, "warned": False, "last_ok": None}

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

for _r in RARITIES:
    if _r not in POINTS:
        raise RuntimeError(f'Для редкости "{_r}" нет записи в POINTS (очки за карточку)')
    if not CARDS.get(_r):
        raise RuntimeError(f'Для редкости "{_r}" нет карточек в CARDS')
for _r in list(CARDS):
    if _r not in RARITIES:
        raise RuntimeError(f'Редкость "{_r}" есть в CARDS, но её нет в RARITIES')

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
    try:
        db.execute("PRAGMA journal_mode=WAL")
    except sqlite3.DatabaseError:
        pass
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
    db.execute(
        """CREATE TABLE IF NOT EXISTS boosts (
            user_id INTEGER, kind TEXT, until REAL,
            PRIMARY KEY (user_id, kind))"""
    )
    db.execute("CREATE TABLE IF NOT EXISTS bonus_claims (user_id INTEGER PRIMARY KEY, ts INTEGER)")
    db.execute(
        """CREATE TABLE IF NOT EXISTS upgrades (
            id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER, stake TEXT, target TEXT,
            chance REAL, won INTEGER, ts INTEGER)"""
    )
    db.execute(
        """CREATE TABLE IF NOT EXISTS contests (
            id INTEGER PRIMARY KEY AUTOINCREMENT, scope TEXT, chat_id INTEGER, prize TEXT,
            start_ts INTEGER, end_ts INTEGER, status TEXT, admin_id INTEGER)"""
    )
    db.execute(
        """CREATE TABLE IF NOT EXISTS contest_scores (
            contest_id INTEGER, user_id INTEGER, name TEXT, points INTEGER DEFAULT 0, updated_ts INTEGER,
            PRIMARY KEY (contest_id, user_id))"""
    )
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
    base = {r: v[0] for r, v in RARITIES.items()}
    threshold = RARITIES[EVENT_BOOST_FROM][0]
    boosted = {r for r, w in base.items() if w <= threshold}
    w_boost = sum(base[r] for r in boosted)
    w_rest = sum(base.values()) - w_boost
    denom = w_rest - (EVENT_LUCK - 1) * w_boost
    k = EVENT_LUCK * w_rest / denom if denom > 0 else EVENT_LUCK * 3
    return {r: (w * k if r in boosted else w) for r, w in base.items()}


def roll_card(user_id=None):
    luck = event_info()[0] or (user_id is not None and boost_active(user_id, "luck"))
    weights_by_rarity = event_weights() if luck else {r: v[0] for r, v in RARITIES.items()}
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


# ---------- бусты, бонус за подписку, конкурсы и выпадение ----------
def boost_until(user_id: int, kind: str, conn=None) -> float:
    row = (conn if conn is not None else db).execute(
        "SELECT until FROM boosts WHERE user_id = ? AND kind = ?", (user_id, kind)
    ).fetchone()
    return float(row[0]) if row else 0.0


def boost_active(user_id: int, kind: str, conn=None) -> bool:
    return boost_until(user_id, kind, conn) > time.time()


def add_boost(user_id: int, kind: str, seconds: int) -> float:
    until = max(time.time(), boost_until(user_id, kind)) + seconds
    db.execute(
        "INSERT INTO boosts (user_id, kind, until) VALUES (?, ?, ?) "
        "ON CONFLICT(user_id, kind) DO UPDATE SET until = excluded.until",
        (user_id, kind, until),
    )
    db.commit()
    backup_state["dirty"] = True
    return until


def cooldown_for(user_id: int, conn=None) -> int:
    return SPEED_COOLDOWN if boost_active(user_id, "speed", conn) else COOLDOWN_SECONDS


def parse_duration(text: str) -> int:
    """'3d', '12h', '90m', '1d12h' (также д, ч, м) -> секунды."""
    units = {"d": 86400, "д": 86400, "h": 3600, "ч": 3600, "m": 60, "м": 60}
    return sum(int(n) * units[u] for n, u in re.findall(r"(\d+)\s*([dдhчmм])", text.lower()))


def contest_add(chat_id: int, user_id: int, name: str, pts: int, now: float):
    rows = db.execute(
        "SELECT id FROM contests WHERE status = 'active' AND start_ts <= ? AND end_ts > ? "
        "AND (scope = 'global' OR chat_id = ?)",
        (now, now, chat_id),
    ).fetchall()
    for (cid,) in rows:
        db.execute(
            "INSERT INTO contest_scores (contest_id, user_id, name, points, updated_ts) VALUES (?, ?, ?, ?, ?) "
            "ON CONFLICT(contest_id, user_id) DO UPDATE SET name = excluded.name, "
            "points = points + excluded.points, updated_ts = excluded.updated_ts",
            (cid, user_id, name, pts, int(now)),
        )
    if rows:
        db.commit()


def active_contests(chat_id: int, conn=None) -> list:
    """Активные конкурсы для чата: сначала конкурс самого чата, потом общий."""
    c = conn if conn is not None else db
    rows = c.execute(
        "SELECT id, scope, chat_id, prize, start_ts, end_ts FROM contests "
        "WHERE status = 'active' AND end_ts > ? AND (scope = 'global' OR chat_id = ?) "
        "ORDER BY scope = 'global', end_ts",
        (time.time(), chat_id),
    ).fetchall()
    return [{"id": r[0], "scope": r[1], "chat_id": r[2], "prize": r[3], "start": r[4], "end": r[5]} for r in rows]


def contest_top(contest_id: int, limit: int = 10, conn=None) -> list:
    c = conn if conn is not None else db
    return c.execute(
        "SELECT user_id, name, points FROM contest_scores WHERE contest_id = ? "
        "ORDER BY points DESC, updated_ts ASC LIMIT ?",
        (contest_id, limit),
    ).fetchall()


async def claim_bonus(bot, user_id: int) -> dict:
    """Ускорение на BONUS_MINUTES минут за подписку на канал (один раз на игрока)."""
    if not BONUS_CHANNEL:
        return {"ok": False, "error": "Бонус за подписку пока не настроен."}
    if db.execute("SELECT 1 FROM bonus_claims WHERE user_id = ?", (user_id,)).fetchone():
        return {"ok": False, "error": "Ты уже получал(а) этот бонус."}
    channel = int(BONUS_CHANNEL) if BONUS_CHANNEL.lstrip("-").isdigit() else BONUS_CHANNEL
    try:
        member = await bot.get_chat_member(channel, user_id)
    except Exception as e:
        logging.warning("Проверка подписки не удалась: %s", e)
        return {"ok": False, "error": "Не получилось проверить подписку. Попробуй позже."}
    status = str(getattr(member, "status", ""))
    subscribed = status in ("member", "administrator", "creator") or (
        status == "restricted" and getattr(member, "is_member", False)
    )
    if not subscribed:
        return {"ok": False, "not_subscribed": True,
                "error": "Подписка не найдена. Подпишись на канал и нажми «Проверить» ещё раз."}
    until = add_boost(user_id, "speed", BONUS_MINUTES * 60)
    db.execute("INSERT OR IGNORE INTO bonus_claims (user_id, ts) VALUES (?, ?)", (user_id, int(time.time())))
    db.commit()
    return {"ok": True, "minutes": BONUS_MINUTES, "seconds": int(until - time.time())}


def do_roll(chat_id: int, user_id: int, name: str) -> dict:
    """Одна попытка выбить карточку (общая для бота и приложения). Вызывать только из потока бота."""
    now = time.time()
    key = (chat_id, user_id)
    cd = cooldown_for(user_id)
    wait = cd - (now - last_try.get(key, 0))
    if wait > 0:
        return {"wait": wait, "cooldown": cd}
    last_try[key] = now
    luck_boost = boost_active(user_id, "luck")
    rarity, card = roll_card(user_id)
    pts = POINTS[rarity]
    save_roll(chat_id, user_id, name, card, pts)
    contest_add(chat_id, user_id, name, pts, now)
    gw = giveaways.get(chat_id)
    won = giveaways.pop(chat_id) if gw and gw["card"] == card else None
    return {
        "rarity": rarity, "card": card, "points": pts, "event": event_info()[0],
        "luck_boost": luck_boost, "speed_boost": cd < COOLDOWN_SECONDS, "cooldown": cd, "giveaway": won,
    }


async def give_card(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg = update.effective_message
    user = update.effective_user
    chat = update.effective_chat

    res = do_roll(chat.id, user.id, user.full_name)
    if "wait" in res:
        await msg.reply_text(f"⏳ Подожди ещё {int(res['wait']) + 1} сек.")
        return
    rarity, name, pts = res["rarity"], res["card"], res["points"]
    emoji = RARITIES[rarity][1]

    caption = (
        f"{emoji} {html.escape(user.first_name)} получил карточку!\n\n"
        f"<b>{name}</b>\nРедкость: <b>{rarity}</b>\n"
        f"Очки: <b>+{pts}</b>"
    )
    if res["event"]:
        caption += f"\n🔥 Ивент: шанс редких ×{EVENT_LUCK}"
    if res["luck_boost"]:
        caption += f"\n🍀 Твоя удача ×{EVENT_LUCK}"
    if res["speed_boost"]:
        caption += f"\n⚡ Ускорение: пауза {SPEED_COOLDOWN} сек."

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

    # Победитель розыгрыша «выбей карточку первым»
    gw = res["giveaway"]
    if gw:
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


async def on_channel_forward(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Каждый пост канала дублируется в группу обсуждения: отвечаем на него, и это видно в комментариях."""
    msg = update.effective_message
    if not msg or not getattr(msg, "is_automatic_forward", False):
        return
    if PROMO_CHANNEL:
        sc = getattr(msg, "sender_chat", None)
        want = PROMO_CHANNEL.lstrip("@").lower()
        same = sc is not None and (
            (want.lstrip("-").isdigit() and sc.id == int(want)) or (sc.username or "").lower() == want
        )
        if not same:
            return
    try:
        await msg.reply_text(PROMO_TEXT)
    except Exception as e:
        logging.warning("Не удалось написать подсказку под постом канала: %s", e)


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
        f"/app — мини-приложение\n"
        f"/boost — бусты: скорость и удача за звёзды\n"
        f"/bonus — бонус за подписку на канал\n"
        f"/contest — конкурс по очкам\n"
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
        "🎮 <b>Мини-приложение</b>\n"
        "/app — открыть приложение: выбивай карточки с анимацией, меняйся, смотри коллекцию и рейтинг. Там же есть апгрейд: ставишь карточки и пробуешь получить более редкую (игровая механика, только карточки).\n\n"
        "⚡ <b>Бусты</b>\n"
        f"/boost — купить за звёзды ускорение (пауза {SPEED_COOLDOWN} сек. вместо {COOLDOWN_SECONDS}) или личную удачу ×{EVENT_LUCK}.\n"
        f"/bonus — ускорение на {BONUS_MINUTES} мин. бесплатно за подписку на наш канал (один раз).\n\n"
        "🏁 <b>Конкурс очков</b>\n"
        "/contest — кто за срок конкурса наберёт больше всего очков, тот получает приз. Показывает таблицу и время.\n\n"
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
            "<code>/contest 3d | Приз</code> — запустить конкурс очков (в группе для этого чата, в личке с ботом для всех чатов). "
            "/stopcontest — отменить.\n"
            "/backupnow — сразу сделать копию в бэкап-чат (/backupnow new — создать заново). "
            "/backup — прислать файл базы (в личке). /restore — ответом на файл базы восстановить данные.\n"
        )
    await update.effective_message.reply_text(text, parse_mode="HTML")


async def points_info(update: Update, context: ContextTypes.DEFAULT_TYPE):
    lines = ["💰 <b>Очки за карточки</b>\n"]
    for rarity, v in RARITIES.items():
        lines.append(f"{v[1]} {rarity}: <b>{POINTS[rarity]}</b>")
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


# ---------- конкурсы по очкам ----------
async def announce_groups(bot, text: str):
    ids = [r[0] for r in db.execute("SELECT chat_id FROM chats WHERE chat_id < 0").fetchall()]
    for cid in ids:
        try:
            await bot.send_message(cid, text, parse_mode="HTML")
        except RetryAfter as e:
            await asyncio.sleep(e.retry_after + 1)
        except (Forbidden, BadRequest):
            db.execute("DELETE FROM chats WHERE chat_id = ?", (cid,))
            db.commit()
        except Exception:
            pass
        await asyncio.sleep(0.06)


def contest_text(c: dict) -> str:
    left = fmt_secs(c["end"] - time.time())
    where = "во всех чатах" if c["scope"] == "global" else "в этом чате"
    lines = [
        f"🏁 <b>Конкурс очков</b> ({where})",
        f"Приз: <b>{html.escape(c['prize'])}</b>",
        f"Осталось: <b>{left}</b>",
        "Побеждает тот, кто наберёт больше всего очков за это время. Очки считаются только с начала конкурса.",
        "",
    ]
    top_rows = contest_top(c["id"], 10)
    if not top_rows:
        lines.append("Пока никто не набрал очков. Напиши «карточка»!")
    for i, (_, name, pts) in enumerate(top_rows):
        lines.append(f"{['🥇', '🥈', '🥉'][i] if i < 3 else str(i + 1) + '.'} {html.escape(name or 'Игрок')} — <b>{pts}</b> очк.")
    return "\n".join(lines)


async def contest_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """/contest — показать конкурс. Админ: /contest 3d | Приз — запустить (в группе: для этого чата; в личке с ботом: для всех чатов)."""
    msg, chat, user = update.effective_message, update.effective_chat, update.effective_user
    args_text = (msg.text or "").partition(" ")[2].strip()
    if not args_text:
        found = active_contests(chat.id)
        if not found:
            await msg.reply_text("Сейчас конкурса очков нет.")
            return
        for c in found:
            await msg.reply_text(contest_text(c), parse_mode="HTML")
        return
    if user.id not in ADMIN_IDS:
        return
    dur_part, sep, prize = args_text.partition("|")
    secs, prize = parse_duration(dur_part), prize.strip()
    if not sep or not prize or secs < 60:
        await msg.reply_text(
            "Формат: /contest срок | Приз\n"
            "Срок: 3d (дни), 12h (часы), 90m (минуты) или вместе: 1d12h.\n"
            "Пример: /contest 3d | Секретный брейнрот в Steal a Brainrot\n"
            "В группе конкурс идёт для этого чата, в личке с ботом для всех чатов сразу."
        )
        return
    scope = "global" if chat.type == "private" else "chat"
    target_chat = None if scope == "global" else chat.id
    if any(c["scope"] == scope for c in active_contests(chat.id)):
        await msg.reply_text("Такой конкурс уже идёт. Сначала останови его: /stopcontest")
        return
    now = int(time.time())
    db.execute(
        "INSERT INTO contests (scope, chat_id, prize, start_ts, end_ts, status, admin_id) VALUES (?, ?, ?, ?, ?, 'active', ?)",
        (scope, target_chat, prize, now, now + secs, user.id),
    )
    db.commit()
    backup_state["dirty"] = True
    c = active_contests(chat.id)
    c = next(x for x in c if x["scope"] == scope)
    announce = (
        f"🏁 <b>СТАРТ КОНКУРСА!</b>\nКто наберёт больше всего очков за {fmt_secs(secs)}, получает приз:\n"
        f"🎁 <b>{html.escape(prize)}</b>\nПиши «карточка» и поднимайся в таблице! Таблица: /contest"
    )
    await msg.reply_text(announce, parse_mode="HTML")
    if scope == "global":
        asyncio.create_task(announce_groups(context.bot, announce))


async def stopcontest_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat, user = update.effective_chat, update.effective_user
    if user.id not in ADMIN_IDS:
        return
    scope = "global" if chat.type == "private" else "chat"
    n = db.execute(
        "UPDATE contests SET status = 'cancelled' WHERE status = 'active' AND scope = ? AND (scope = 'global' OR chat_id = ?)",
        (scope, chat.id),
    ).rowcount
    db.commit()
    backup_state["dirty"] = True
    await update.effective_message.reply_text("Конкурс отменён." if n else "Активного конкурса нет.")


async def finish_contests(bot):
    now = time.time()
    rows = db.execute(
        "SELECT id, scope, chat_id, prize, admin_id FROM contests WHERE status = 'active' AND end_ts <= ?", (now,)
    ).fetchall()
    for cid, scope, chat_id, prize, admin_id in rows:
        top3 = contest_top(cid, 3)
        db.execute("UPDATE contests SET status = 'done' WHERE id = ?", (cid,))
        db.commit()
        backup_state["dirty"] = True
        if top3:
            medals = ["🥇", "🥈", "🥉"]
            lines = [f"{medals[i]} {html.escape(n or 'Игрок')} — {p} очк." for i, (_, n, p) in enumerate(top3)]
            text = (
                f"🏁 <b>Конкурс завершён!</b>\nПобедитель: <b>{html.escape(top3[0][1] or 'Игрок')}</b> "
                f"({top3[0][2]} очк.)\n🎁 Приз: <b>{html.escape(prize)}</b>\n\n" + "\n".join(lines)
            )
        else:
            text = f"🏁 Конкурс завершён, но никто не набрал очков. Приз «{html.escape(prize)}» остаётся.\n"
        if scope == "chat":
            try:
                await bot.send_message(chat_id, text, parse_mode="HTML")
            except Exception:
                pass
        else:
            await announce_groups(bot, text)
        if top3:
            uid, name, pts = top3[0]
            row = db.execute("SELECT username FROM users WHERE user_id = ?", (uid,)).fetchone()
            uname = f"@{row[0]}" if row and row[0] else "без username"
            try:
                await bot.send_message(
                    admin_id,
                    f"🏁 Конкурс завершён. Победитель: {name} ({uname}, id {uid}), {pts} очк.\nПриз: {prize}",
                )
            except Exception:
                pass


async def contest_loop(app):
    while True:
        try:
            await finish_contests(app.bot)
        except asyncio.CancelledError:
            raise
        except Exception:
            logging.exception("contest_loop")
        await asyncio.sleep(30)


# ---------- бонус за подписку и покупка бустов за звёзды ----------
def boost_desc(kind: str) -> str:
    if kind == "speed":
        return f"пауза между карточками {SPEED_COOLDOWN} сек. вместо {COOLDOWN_SECONDS}"
    return f"шанс карточек {EVENT_BOOST_FROM} и более редких ×{EVENT_LUCK}"


async def bonus_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg, user = update.effective_message, update.effective_user
    if not BONUS_CHANNEL:
        await msg.reply_text("Бонус за подписку пока не настроен.")
        return
    res = await claim_bonus(context.bot, user.id)
    if res["ok"]:
        await msg.reply_text(f"⚡ Спасибо за подписку! Ускорение на {res['minutes']} мин.: пауза {SPEED_COOLDOWN} сек.")
        return
    text = res["error"]
    if res.get("not_subscribed") and BONUS_CHANNEL_URL:
        kb = InlineKeyboardMarkup([[InlineKeyboardButton("📣 Открыть канал", url=BONUS_CHANNEL_URL)]])
        await msg.reply_text(text, reply_markup=kb)
    else:
        await msg.reply_text(text)


async def boost_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    now = time.time()
    lines = ["⚡ <b>Бусты</b>\n"]
    for kind, info in BOOST_SHOP.items():
        left = boost_until(user.id, kind) - now
        state = f"активен ещё {fmt_secs(left)}" if left > 0 else "не активен"
        lines.append(f"• <b>{info['title']}</b> — {boost_desc(kind)}. {info['minutes']} мин. за {info['stars']} ⭐ ({state})")
    if BONUS_CHANNEL:
        lines.append(f"\n🎁 Подпишись на канал и получи ускорение на {BONUS_MINUTES} мин. бесплатно: /bonus")
    kb = InlineKeyboardMarkup(
        [[InlineKeyboardButton(f"{i['title']} — {i['stars']} ⭐", callback_data=f"bst:{k}")] for k, i in BOOST_SHOP.items()]
    )
    await update.effective_message.reply_text("\n".join(lines), parse_mode="HTML", reply_markup=kb)


async def boost_button(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()
    kind = q.data.split(":")[1]
    info = BOOST_SHOP.get(kind)
    if not info:
        return
    await send_stars_invoice(
        update, context, info["title"], f"{boost_desc(kind)}, {info['minutes']} мин.",
        f"boost:{kind}", info["stars"],
    )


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
                backup_state["last_ok"] = time.time()
                return True
            except BadRequest as e:
                if "not modified" in str(e).lower():
                    backup_state["dirty"] = False
                    backup_state["last_ok"] = time.time()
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
        backup_state["last_ok"] = time.time()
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
                if await do_backup(app.bot):
                    backup_state["send_warned"] = False
        except asyncio.CancelledError:
            raise
        except Exception as e:
            logging.exception("backup_loop")
            if not backup_state.get("send_warned"):
                backup_state["send_warned"] = True
                await notify_admins(
                    app.bot,
                    f"⚠️ Не удалось сохранить резервную копию: {e}\n"
                    "Проверь, что именно этот бот добавлен администратором в бэкап-канал с правами "
                    "публиковать, редактировать, закреплять и удалять сообщения. Проверить можно командой /backupnow.",
                )
        await asyncio.sleep(BACKUP_INTERVAL)


async def on_startup(app):
    runtime["bot"], runtime["loop"] = app.bot, asyncio.get_running_loop()
    start_webapp()
    if WEBAPP_URL:
        try:  # кнопка «Играть» в личке с ботом
            await app.bot.set_chat_menu_button(
                menu_button=MenuButtonWebApp(text="Играть", web_app=WebAppInfo(url=WEBAPP_URL))
            )
        except Exception as e:
            logging.warning("Не удалось поставить кнопку меню: %s", e)
    await init_backup(app.bot)
    background_tasks.append(asyncio.create_task(event_loop(app)))
    background_tasks.append(asyncio.create_task(backup_loop(app)))
    background_tasks.append(asyncio.create_task(contest_loop(app)))


async def on_stop(app):
    for t in background_tasks:
        t.cancel()
    if webapp_server:
        try:
            await asyncio.wait_for(asyncio.to_thread(webapp_server.shutdown), 5)
        except Exception:
            pass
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


async def backupnow_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Админ: сразу сделать резервную копию в бэкап-чат. /backupnow new — создать копию заново (новое закреплённое сообщение)."""
    msg = update.effective_message
    if update.effective_user.id not in ADMIN_IDS:
        return
    if not BACKUP_CHAT_ID:
        await msg.reply_text("Переменная BACKUP_CHAT_ID не задана, копии отправлять некуда.")
        return
    await init_backup(context.bot)
    if not backup_state["ready"]:
        await msg.reply_text(
            "Резервные копии сейчас выключены: бот не смог открыть бэкап-чат или восстановить из него базу. "
            "Смотри сообщения об ошибках выше и логи."
        )
        return
    if db_is_empty():
        await msg.reply_text("База пока пустая, копия не отправляется, чтобы не затереть старую.")
        return
    if context.args and context.args[0].lower() == "new":
        backup_state["last_msg"] = None  # отправим новое сообщение и закрепим его
    try:
        ok = await do_backup(context.bot)
    except Exception as e:
        await msg.reply_text(f"Не удалось отправить копию: {e}")
        return
    if ok:
        when = time.strftime("%d.%m.%Y %H:%M:%S UTC", time.gmtime(backup_state["last_ok"] or time.time()))
        await msg.reply_text(f"✅ Копия отправлена в бэкап-чат ({when}). Автокопии идут каждые {BACKUP_INTERVAL // 60} мин., если есть изменения.")
    else:
        await msg.reply_text("Копия не отправлена.")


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
    payload = sp.invoice_payload or ""
    boost_kind = payload.split(":", 1)[1] if payload.startswith("boost:") else None
    shop_item = BOOST_SHOP.get(boost_kind) if boost_kind else None
    kind = f"boost_{boost_kind}" if shop_item else "donate"

    db.execute(
        "INSERT INTO payments (user_id, name, kind, amount, charge_id, ts) VALUES (?, ?, ?, ?, ?, ?)",
        (user.id, user.full_name, kind, sp.total_amount, sp.telegram_payment_charge_id, int(time.time())),
    )
    db.commit()
    backup_state["dirty"] = True

    if shop_item and sp.total_amount >= shop_item["stars"]:
        add_boost(user.id, boost_kind, shop_item["minutes"] * 60)
        await msg.reply_text(f"✅ {shop_item['title']} активирован на {shop_item['minutes']} мин.: {boost_desc(boost_kind)}.")
    else:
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


# ---------- мини-приложение (веб-сервер внутри бота) ----------
WEBAPP_URL = _https(os.getenv("WEBAPP_URL", ""))   # публичный HTTPS-адрес приложения
WEBAPP_DIRECT_LINK = _https(os.getenv("WEBAPP_DIRECT_LINK", ""))  # https://t.me/<бот>/<имя_приложения>, чтобы открывать из групп
WEBAPP_PORT = (os.getenv("PORT") or os.getenv("WEBAPP_PORT") or "").strip()
WEBAPP_DEV_USER_ID = os.getenv("WEBAPP_DEV_USER_ID", "").strip()  # ТОЛЬКО для проверки на своём компьютере
WEBAPP_DIR = Path(__file__).resolve().parent / "webapp"
IMAGE_TYPES = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".webp": "image/webp"}
webapp_server = None


def verify_init_data(init_data: str, token: str, max_age: int = 86400):
    """Проверяет подпись данных, которые Telegram передаёт мини-приложению. Возвращает данные игрока или None."""
    if not init_data:
        return None
    try:
        data = dict(urllib.parse.parse_qsl(init_data, keep_blank_values=True, strict_parsing=True))
    except ValueError:
        return None
    their_hash = data.pop("hash", None)
    if not their_hash:
        return None
    check = "\n".join(f"{k}={v}" for k, v in sorted(data.items()))
    secret = hmac.new(b"WebAppData", token.encode(), hashlib.sha256).digest()
    mine = hmac.new(secret, check.encode(), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(mine, their_hash):
        return None
    try:
        if time.time() - int(data.get("auth_date", "0")) > max_age:
            return None
        user = json.loads(data.get("user", ""))
    except ValueError:
        return None
    return user if isinstance(user, dict) and "id" in user else None


runtime = {"bot": None, "loop": None}  # сюда on_startup кладёт бота и цикл событий для запросов из приложения


def web_chats(conn, user_id: int, chat_id=None) -> list:
    chats = [{"id": user_id, "title": "Личный зачёт", "private": True}]
    for cid, title in conn.execute(
        "SELECT s.chat_id, COALESCE(c.title, '') FROM scores s LEFT JOIN chats c ON c.chat_id = s.chat_id "
        "WHERE s.user_id = ? AND s.chat_id < 0 ORDER BY s.points DESC",
        (user_id,),
    ).fetchall():
        chats.append({"id": cid, "title": title or f"Чат {cid}"})
    if chat_id is not None and chat_id < 0 and all(c["id"] != chat_id for c in chats):
        row = conn.execute("SELECT title FROM chats WHERE chat_id = ?", (chat_id,)).fetchone()
        if row:
            chats.append({"id": chat_id, "title": row[0] or f"Чат {chat_id}"})
    return chats


def web_contest(conn, roll_chat: int, user_id: int):
    found = active_contests(roll_chat, conn)
    if not found:
        return None
    c = found[0]
    top5 = contest_top(c["id"], 5, conn)
    mine = conn.execute(
        "SELECT points FROM contest_scores WHERE contest_id = ? AND user_id = ?", (c["id"], user_id)
    ).fetchone()
    my_points = mine[0] if mine else 0
    rank = None
    if mine:
        rank = conn.execute(
            "SELECT COUNT(*) + 1 FROM contest_scores WHERE contest_id = ? AND points > ?", (c["id"], my_points)
        ).fetchone()[0]
    return {
        "scope": c["scope"], "prize": c["prize"], "seconds": max(0, int(c["end"] - time.time())),
        "top": [{"rank": i + 1, "name": n or "Игрок", "points": p, "me": u == user_id} for i, (u, n, p) in enumerate(top5)],
        "me": {"points": my_points, "rank": rank},
    }


def card_values() -> dict:
    """Ценность карточки = 1 / шанс выпасть именно ей (во сколько попыток в среднем её можно выбить)."""
    total = sum(v[0] for v in RARITIES.values())
    return {c: total / RARITIES[r][0] * len(CARDS[r]) for r, names in CARDS.items() for c in names}


def web_me(conn, user_id: int, chat_id=None) -> dict:
    total_w = sum(v[0] for v in RARITIES.values())
    have = dict(conn.execute("SELECT card, cnt FROM collection WHERE user_id = ?", (user_id,)).fetchall())
    values = card_values()
    cards = []
    for rarity in sorted(RARITIES, key=lambda r: RARITIES[r][0]):  # сначала самые редкие
        for name in CARDS[rarity]:
            img = find_image(name)
            cards.append({
                "name": name, "rarity": rarity, "emoji": RARITIES[rarity][1],
                "count": have.get(name, 0), "image": img.name if img else None,
                "tradable": rarity in TRADABLE, "value": round(values[name], 4),
            })
    pts, rolled = conn.execute(
        "SELECT COALESCE(SUM(points), 0), COALESCE(SUM(cards), 0) FROM scores WHERE user_id = ?", (user_id,)
    ).fetchone()
    chat = None
    if chat_id is not None:
        row = conn.execute(
            "SELECT points, cards FROM scores WHERE chat_id = ? AND user_id = ?", (chat_id, user_id)
        ).fetchone()
        if row:
            rank = conn.execute(
                "SELECT COUNT(*) + 1 FROM scores WHERE chat_id = ? AND points > ?", (chat_id, row[0])
            ).fetchone()[0]
            chat = {"id": chat_id, "points": row[0], "cards": row[1], "rank": rank}
    chats = web_chats(conn, user_id, chat_id)
    roll_chat = chat_id if chat_id is not None and any(c["id"] == chat_id for c in chats) else user_id
    cd = cooldown_for(user_id, conn)
    wait = max(0.0, cd - (time.time() - last_try.get((roll_chat, user_id), 0)))
    active, secs = event_info()
    now = time.time()
    return {
        "user_id": user_id,
        "event": {
            "active": active, "seconds": secs, "luck": EVENT_LUCK, "boost_from": EVENT_BOOST_FROM,
            "period_min": EVENT_PERIOD_MIN, "duration_min": EVENT_DURATION_MIN,
        },
        "stats": {
            "points": pts, "rolled": rolled, "unique": sum(1 for n in have.values() if n > 0),
            "catalog": TOTAL_CARDS, "chat": chat,
        },
        "roll": {"chat": roll_chat, "wait": wait, "cooldown": cd, "normal_cooldown": COOLDOWN_SECONDS,
                 "cooldown_boost": SPEED_COOLDOWN},
        "chats": chats,
        "boosts": {k: max(0, int(boost_until(user_id, k, conn) - now)) for k in BOOST_SHOP},
        "bonus": {
            "configured": bool(BONUS_CHANNEL), "url": BONUS_CHANNEL_URL, "minutes": BONUS_MINUTES,
            "claimed": bool(conn.execute("SELECT 1 FROM bonus_claims WHERE user_id = ?", (user_id,)).fetchone()),
        },
        "shop": [
            {"kind": k, "title": i["title"], "stars": i["stars"], "minutes": i["minutes"], "desc": boost_desc(k)}
            for k, i in BOOST_SHOP.items()
        ],
        "contest": web_contest(conn, roll_chat, user_id),
        "upgrade": {
            "rtp": UPGRADE_RTP, "min_chance": UPGRADE_MIN_CHANCE, "max_chance": UPGRADE_MAX_CHANCE,
            "max_stake": UPGRADE_MAX_STAKE, "limit": UPGRADE_DAILY_LIMIT,
            "used": conn.execute(
                "SELECT COUNT(*) FROM upgrades WHERE user_id = ? AND ts > ?", (user_id, int(now) - 86400)
            ).fetchone()[0],
        },
        "rarities": [
            {"name": r, "emoji": v[1], "points": POINTS[r], "chance": round(v[0] / total_w * 100, 2),
             "tradable": r in TRADABLE, "big": r in BIG_RARITIES}
            for r, v in RARITIES.items()
        ],
        "cards": cards,
    }


def web_top(conn, user_id: int, chat_id=None, limit: int = 20) -> dict:
    scope = "global"
    if chat_id is not None and conn.execute(
        "SELECT 1 FROM scores WHERE chat_id = ? AND user_id = ?", (chat_id, user_id)
    ).fetchone():
        scope = "chat"  # смотреть рейтинг чата можно только тем, кто в нём играл
    if scope == "chat":
        rows = conn.execute(
            "SELECT user_id, name, points, cards FROM scores WHERE chat_id = ? "
            "ORDER BY points DESC, cards DESC LIMIT ?", (chat_id, limit),
        ).fetchall()
        mine = conn.execute(
            "SELECT points FROM scores WHERE chat_id = ? AND user_id = ?", (chat_id, user_id)
        ).fetchone()
        my_rank = conn.execute(
            "SELECT COUNT(*) + 1 FROM scores WHERE chat_id = ? AND points > ?", (chat_id, mine[0])
        ).fetchone()[0]
    else:
        rows = conn.execute(
            "SELECT user_id, MAX(name), SUM(points) AS p, SUM(cards) AS c FROM scores "
            "GROUP BY user_id ORDER BY p DESC, c DESC LIMIT ?", (limit,),
        ).fetchall()
        mine = conn.execute(
            "SELECT COALESCE(SUM(points), 0) FROM scores WHERE user_id = ?", (user_id,)
        ).fetchone()
        my_rank = conn.execute(
            "SELECT COUNT(*) + 1 FROM (SELECT SUM(points) AS p FROM scores GROUP BY user_id) WHERE p > ?",
            (mine[0],),
        ).fetchone()[0]
    return {
        "scope": scope, "chat_id": chat_id if scope == "chat" else None,
        "rows": [
            {"rank": i + 1, "name": r[1] or "Игрок", "points": r[2], "cards": r[3], "me": r[0] == user_id}
            for i, r in enumerate(rows)
        ],
        "me": {"rank": my_rank, "points": mine[0]},
    }


def tradable_cards_of(conn, user_id: int) -> list:
    rows = conn.execute("SELECT card, cnt FROM collection WHERE user_id = ? AND cnt > 0", (user_id,)).fetchall()
    out = []
    for card, cnt in rows:
        rarity = CARD_RARITY.get(card)
        if rarity in TRADABLE:
            img = find_image(card)
            out.append({"name": card, "rarity": rarity, "emoji": RARITIES[rarity][1], "count": cnt,
                        "image": img.name if img else None})
    return sorted(out, key=lambda c: (RARITIES[c["rarity"]][0], c["name"]))


def web_players(conn, user_id: int, q: str = "") -> list:
    q = (q or "").strip()
    if not q:  # игроки из тех же чатов
        rows = conn.execute(
            "SELECT s2.user_id, MAX(s2.name), SUM(s2.points) AS p FROM scores s1 JOIN scores s2 ON s1.chat_id = s2.chat_id "
            "WHERE s1.user_id = ? AND s2.user_id != ? AND s1.chat_id < 0 GROUP BY s2.user_id ORDER BY p DESC LIMIT 30",
            (user_id, user_id),
        ).fetchall()
        cands = []
        for uid, name, _ in rows:
            u = conn.execute("SELECT username FROM users WHERE user_id = ?", (uid,)).fetchone()
            cands.append((uid, name or "Игрок", u[0] if u and u[0] else ""))
    else:
        needle = q.lstrip("@").casefold()
        cands = [
            (uid, name or "Игрок", un or "")
            for uid, name, un in conn.execute(
                "SELECT user_id, name, username FROM users WHERE user_id != ? LIMIT 3000", (user_id,)
            ).fetchall()
            if needle == str(uid) or needle in (name or "").casefold() or needle in (un or "").casefold()
        ][:30]
    return [
        {"id": uid, "name": name, "username": un, "tradable": len(tradable_cards_of(conn, uid))}
        for uid, name, un in cands
    ]


def web_incoming(conn, user_id: int) -> list:
    rows = conn.execute(
        "SELECT id, from_name, give, want, ts FROM trades WHERE to_id = ? AND status = 'open' AND ts > ? ORDER BY ts DESC",
        (user_id, int(time.time()) - TRADE_TTL),
    ).fetchall()
    return [
        {"id": r[0], "from": r[1], "get": load_cards(r[2]), "give": load_cards(r[3]),
         "seconds": max(0, int(r[4] + TRADE_TTL - time.time()))}
        for r in rows
    ]


def remember_web_user(user: dict):
    db.execute(
        "INSERT INTO users (user_id, username, name) VALUES (?, ?, ?) "
        "ON CONFLICT(user_id) DO UPDATE SET username = excluded.username, name = excluded.name",
        (user["id"], (user.get("username") or "").lower(), user["name"]),
    )
    db.commit()


async def can_use_chat(bot, chat_id: int, user_id: int) -> bool:
    if db.execute("SELECT 1 FROM scores WHERE chat_id = ? AND user_id = ?", (chat_id, user_id)).fetchone():
        return True
    try:
        member = await bot.get_chat_member(chat_id, user_id)
    except Exception:
        return False
    status = str(getattr(member, "status", ""))
    return status in ("member", "administrator", "creator") or (
        status == "restricted" and getattr(member, "is_member", False)
    )


async def api_roll(bot, user: dict, data: dict) -> dict:
    uid, name = user["id"], user["name"]
    remember_web_user(user)
    chat_id = uid
    raw = data.get("chat")
    if raw is not None and str(raw).lstrip("-").isdigit() and int(raw) < 0:
        if await can_use_chat(bot, int(raw), uid):
            chat_id = int(raw)
    res = do_roll(chat_id, uid, name)
    if "wait" in res:
        return {"ok": False, "error": "cooldown", "wait": res["wait"], "cooldown": res["cooldown"]}
    rarity, card = res["rarity"], res["card"]
    img = find_image(card)
    gw = res["giveaway"]
    if gw:
        try:
            await bot.send_message(
                chat_id,
                f"🏆 <a href=\"tg://user?id={uid}\">{html.escape(name)}</a> выбил(а) <b>{html.escape(card)}</b> "
                f"и выигрывает: <b>{html.escape(gw['prize'])}</b>!\nАдмин свяжется для выдачи приза.",
                parse_mode="HTML",
            )
            await bot.send_message(gw["admin"], f"Победитель розыгрыша (из приложения): {name} (id {uid}). Приз: {gw['prize']}")
        except Exception:
            pass
    return {
        "ok": True, "card": card, "rarity": rarity, "emoji": RARITIES[rarity][1], "points": res["points"],
        "image": img.name if img else None, "big": rarity in BIG_RARITIES, "chat": chat_id,
        "event": res["event"], "luck_boost": res["luck_boost"], "speed_boost": res["speed_boost"],
        "cooldown": res["cooldown"], "won_giveaway": bool(gw),
        "count": inv_count(uid, card),
    }


async def api_bonus(bot, user: dict, data: dict) -> dict:
    remember_web_user(user)
    return await claim_bonus(bot, user["id"])


async def api_boost_invoice(bot, user: dict, data: dict) -> dict:
    kind = str(data.get("kind", ""))
    info = BOOST_SHOP.get(kind)
    if not info:
        return {"ok": False, "error": "Неизвестный товар"}
    try:
        link = await bot.create_invoice_link(
            title=info["title"], description=f"{boost_desc(kind)}, {info['minutes']} мин.",
            payload=f"boost:{kind}", currency="XTR", prices=[LabeledPrice(info["title"], info["stars"])],
        )
    except Exception as e:
        logging.warning("Не удалось создать счёт: %s", e)
        return {"ok": False, "error": "Не удалось создать счёт. Попробуй позже."}
    return {"ok": True, "link": link}


def trade_error(from_id: int, to_id: int, give: list, want: list):
    """Проверка предложения обмена. Возвращает текст ошибки или None."""
    if to_id == from_id:
        return "Нельзя обмениваться с самим собой."
    if not give or not want:
        return "Выбери карточки с обеих сторон."
    if set(give) & set(want):
        return "Нельзя менять карточку на такую же."
    if len(give) > MAX_TRADE_CARDS or len(want) > MAX_TRADE_CARDS:
        return f"Можно выбрать не больше {MAX_TRADE_CARDS} карточек с каждой стороны."
    for c in give + want:
        if CARD_RARITY.get(c) not in TRADABLE:
            return f"«{c}» менять нельзя."
    mine, theirs = owned_tradable(from_id), owned_tradable(to_id)
    if any(c not in mine for c in give):
        return "У тебя уже нет какой-то из выбранных карточек."
    if any(c not in theirs for c in want):
        return "У игрока уже нет какой-то из выбранных карточек."
    return None


async def api_trade_offer(bot, user: dict, data: dict) -> dict:
    uid = user["id"]
    remember_web_user(user)
    try:
        to_id = int(data.get("to"))
    except (TypeError, ValueError):
        return {"ok": False, "error": "Не выбран игрок."}
    row = db.execute("SELECT name FROM users WHERE user_id = ?", (to_id,)).fetchone()
    if not row:
        return {"ok": False, "error": "Не нашёл такого игрока."}
    to_name = row[0] or "Игрок"
    give = [c for c in data.get("give", []) if isinstance(c, str) and c in CARD_RARITY]
    want = [c for c in data.get("want", []) if isinstance(c, str) and c in CARD_RARITY]
    err = trade_error(uid, to_id, list(dict.fromkeys(give)), list(dict.fromkeys(want)))
    if err:
        return {"ok": False, "error": err}
    give, want = sorted_cards(set(give)), sorted_cards(set(want))
    wait = TRADE_COOLDOWN - (time.time() - last_trade_offer.get(uid, 0))
    if wait > 0:
        return {"ok": False, "error": f"Подожди {int(wait) + 1} сек. перед следующим предложением."}

    db.execute("UPDATE trades SET status = 'cancelled' WHERE from_id = ? AND status = 'open'", (uid,))
    cur = db.execute(
        "INSERT INTO trades (chat_id, from_id, from_name, to_id, to_name, give, want, status, ts, dm) "
        "VALUES (0, ?, ?, ?, ?, ?, ?, 'open', ?, 1)",
        (uid, user["name"], to_id, to_name, json.dumps(give, ensure_ascii=False),
         json.dumps(want, ensure_ascii=False), int(time.time())),
    )
    trade_id = cur.lastrowid
    db.commit()
    kb = InlineKeyboardMarkup(
        [[
            InlineKeyboardButton("✅ Принять", callback_data=f"tr:y:{trade_id}"),
            InlineKeyboardButton("❌ Отклонить", callback_data=f"tr:n:{trade_id}"),
        ]]
    )
    try:
        await bot.send_message(
            to_id,
            f"🔄 <b>Предложение обмена</b> от {html.escape(user['name'])}\n\n"
            f"Ты получишь: {cards_text(give)}\nТы отдашь: {cards_text(want)}\n\n"
            f"Предложение действует {TRADE_TTL // 60} мин. Его можно принять и в приложении (вкладка «Обмен»).",
            parse_mode="HTML", reply_markup=kb,
        )
    except (Forbidden, BadRequest):
        db.execute("UPDATE trades SET status = 'cancelled' WHERE id = ?", (trade_id,))
        db.commit()
        return {"ok": False, "error": f"Не могу написать игроку {to_name}: ему нужно один раз открыть бота и нажать Start."}
    last_trade_offer[uid] = time.time()
    return {"ok": True, "to": to_name}


async def api_trade_respond(bot, user: dict, data: dict) -> dict:
    uid = user["id"]
    try:
        tid = int(data.get("id"))
    except (TypeError, ValueError):
        return {"ok": False, "error": "Предложение не найдено."}
    action = data.get("action")
    row = db.execute(
        "SELECT from_id, from_name, to_id, to_name, give, want, status, ts FROM trades WHERE id = ?", (tid,)
    ).fetchone()
    if not row:
        return {"ok": False, "error": "Предложение не найдено."}
    from_id, from_name, to_id, to_name, give_raw, want_raw, status, ts = row
    give, want = load_cards(give_raw), load_cards(want_raw)
    if status != "open":
        return {"ok": False, "error": "Это предложение уже закрыто."}

    def close(new_status):
        db.execute("UPDATE trades SET status = ? WHERE id = ?", (new_status, tid))
        db.commit()

    async def tell_proposer(text):
        try:
            await bot.send_message(from_id, text, parse_mode="HTML")
        except Exception:
            pass

    if action == "decline":
        if uid not in (from_id, to_id):
            return {"ok": False, "error": "Это не твой обмен."}
        close("cancelled")
        if uid == to_id:
            await tell_proposer(f"❌ {html.escape(to_name)} отклонил(а) обмен: {cards_text(give)} ⇄ {cards_text(want)}.")
        return {"ok": True, "status": "declined"}
    if action != "accept":
        return {"ok": False, "error": "Неизвестное действие."}
    if uid != to_id:
        return {"ok": False, "error": "Принять может только тот, кому предложили обмен."}
    if time.time() - ts > TRADE_TTL:
        close("expired")
        return {"ok": False, "error": "Предложение устарело."}
    if (not give or not want or any(inv_count(from_id, c) < 1 for c in give)
            or any(inv_count(to_id, c) < 1 for c in want)):
        close("failed")
        await tell_proposer("⚠️ Обмен не состоялся: у кого-то уже нет нужных карточек.")
        return {"ok": False, "error": "У кого-то из игроков уже нет нужных карточек."}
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
    await tell_proposer(
        f"✅ <b>{html.escape(to_name)} принял(а) обмен!</b>\n\n"
        f"Ты получил(а): {cards_text(want)}\nТы отдал(а): {cards_text(give)}"
    )
    return {"ok": True, "status": "done"}


last_upgrade: dict[int, float] = {}


async def api_upgrade(bot, user: dict, data: dict) -> dict:
    """Апгрейд: ставка карточками -> шанс получить более ценную. Очки, конкурсы и розыгрыши не затрагиваются."""
    uid = user["id"]
    remember_web_user(user)
    stake = [c for c in data.get("stake", []) if isinstance(c, str) and c in CARD_RARITY]
    target = data.get("target")
    if not stake or not isinstance(target, str) or target not in CARD_RARITY:
        return {"ok": False, "error": "Выбери карточки для ставки и цель."}
    if len(stake) > UPGRADE_MAX_STAKE:
        return {"ok": False, "error": f"В ставке не больше {UPGRADE_MAX_STAKE} карточек."}
    now = time.time()
    if now - last_upgrade.get(uid, 0) < UPGRADE_PAUSE:
        return {"ok": False, "error": "Не так быстро, подожди пару секунд."}
    used = db.execute("SELECT COUNT(*) FROM upgrades WHERE user_id = ? AND ts > ?", (uid, int(now) - 86400)).fetchone()[0]
    if used >= UPGRADE_DAILY_LIMIT:
        return {"ok": False, "error": f"Дневной лимит апгрейдов ({UPGRADE_DAILY_LIMIT}) исчерпан. Приходи завтра."}
    need = Counter(stake)
    for card, n in need.items():
        if inv_count(uid, card) < n:
            return {"ok": False, "error": f"У тебя нет столько копий «{card}»."}
    values = card_values()
    stake_value = sum(values[c] for c in stake)
    chance = UPGRADE_RTP * stake_value / values[target]
    if not (UPGRADE_MIN_CHANCE - 1e-9 <= chance <= UPGRADE_MAX_CHANCE + 1e-9):
        return {"ok": False, "error": f"Шанс должен быть от {UPGRADE_MIN_CHANCE * 100:.0f}% до {UPGRADE_MAX_CHANCE * 100:.0f}%, сейчас {chance * 100:.2f}%."}
    won = secrets.SystemRandom().random() < chance
    try:
        for card, n in need.items():
            inv_add(uid, card, -n)
        if won:
            inv_add(uid, target, 1)
        db.execute(
            "INSERT INTO upgrades (user_id, stake, target, chance, won, ts) VALUES (?, ?, ?, ?, ?, ?)",
            (uid, json.dumps(sorted(stake), ensure_ascii=False), target, chance, int(won), int(now)),
        )
        db.commit()
    except Exception:
        db.rollback()
        raise
    last_upgrade[uid] = now
    return {
        "ok": True, "won": won, "chance": chance, "target": target, "count": inv_count(uid, target),
        "used": used + 1, "limit": UPGRADE_DAILY_LIMIT,
    }


API_POST = {
    "/api/upgrade": api_upgrade,
    "/api/roll": api_roll, "/api/bonus": api_bonus, "/api/boost_invoice": api_boost_invoice,
    "/api/trade/offer": api_trade_offer, "/api/trade/respond": api_trade_respond,
}


class WebHandler(BaseHTTPRequestHandler):
    server_version = "CardBotWeb"

    def log_message(self, *args):  # не засоряем логи
        pass

    def _send(self, code: int, body: bytes, ctype: str, cache: str = "no-store"):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", cache)
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self.wfile.write(body)

    def _json(self, code: int, obj):
        self._send(code, json.dumps(obj, ensure_ascii=False).encode("utf-8"), "application/json; charset=utf-8")

    def _auth(self):
        """Возвращает {'id', 'name', 'username'} игрока или None."""
        user = verify_init_data(self.headers.get("X-Init-Data", ""), TOKEN)
        if user:
            name = " ".join(p for p in (user.get("first_name"), user.get("last_name")) if p) or "Игрок"
            return {"id": int(user["id"]), "name": name, "username": user.get("username") or ""}
        # режим проверки на своём компьютере: только если приложение не опубликовано (нет WEBAPP_URL)
        if WEBAPP_DEV_USER_ID.isdigit() and not WEBAPP_URL and self.client_address[0] in ("127.0.0.1", "::1"):
            return {"id": int(WEBAPP_DEV_USER_ID), "name": "Тест", "username": ""}
        return None

    def _chat_param(self, qs):
        raw = (qs.get("chat") or [""])[0]
        return int(raw) if raw.lstrip("-").isdigit() else None

    def do_GET(self):
        try:
            parsed = urllib.parse.urlparse(self.path)
            path = urllib.parse.unquote(parsed.path)
            qs = urllib.parse.parse_qs(parsed.query)
            if path in ("/", "/index.html"):
                page = WEBAPP_DIR / "index.html"
                if not page.is_file():
                    self._send(404, "webapp/index.html не найден".encode(), "text/plain; charset=utf-8")
                    return
                self._send(200, page.read_bytes(), "text/html; charset=utf-8")
            elif path == "/health":
                self._send(200, b"ok", "text/plain")
            elif path.startswith("/images/"):
                name = os.path.basename(path[len("/images/"):])
                p = IMAGES_DIR / name
                ctype = IMAGE_TYPES.get(p.suffix.lower())
                if not name or not ctype or not p.is_file():
                    self._send(404, b"not found", "text/plain")
                    return
                self._send(200, p.read_bytes(), ctype, cache="public, max-age=86400")
            elif path in ("/api/me", "/api/top", "/api/players", "/api/player_cards", "/api/trade/incoming"):
                user = self._auth()
                if user is None:
                    self._json(401, {"error": "unauthorized"})
                    return
                uid = user["id"]
                conn = sqlite3.connect(DB_PATH, timeout=5)
                try:
                    conn.execute("PRAGMA query_only = ON")
                    if path == "/api/me":
                        data = web_me(conn, uid, self._chat_param(qs))
                    elif path == "/api/top":
                        data = web_top(conn, uid, self._chat_param(qs))
                    elif path == "/api/players":
                        data = {"players": web_players(conn, uid, (qs.get("q") or [""])[0][:50])}
                    elif path == "/api/player_cards":
                        raw = (qs.get("id") or [""])[0]
                        data = {"cards": tradable_cards_of(conn, int(raw))} if raw.isdigit() else {"cards": []}
                    else:
                        data = {"offers": web_incoming(conn, uid)}
                finally:
                    conn.close()
                self._json(200, data)
            else:
                self._send(404, b"not found", "text/plain")
        except Exception:
            logging.exception("webapp")
            try:
                self._json(500, {"error": "server error"})
            except Exception:
                pass

    def do_POST(self):
        try:
            path = urllib.parse.unquote(urllib.parse.urlparse(self.path).path)
            handler = API_POST.get(path)
            if handler is None:
                self._send(404, b"not found", "text/plain")
                return
            length = int(self.headers.get("Content-Length") or 0)
            if length > 20000:
                self._json(413, {"error": "too large"})
                return
            data = json.loads(self.rfile.read(length) or b"{}") if length else {}
            if not isinstance(data, dict):
                self._json(400, {"error": "bad request"})
                return
            user = self._auth()
            if user is None:
                self._json(401, {"error": "unauthorized"})
                return
            bot, loop = runtime["bot"], runtime["loop"]
            if bot is None or loop is None:
                self._json(503, {"error": "bot is starting"})
                return
            # все изменения данных выполняются в потоке бота, чтобы не было гонок с базой
            result = asyncio.run_coroutine_threadsafe(handler(bot, user, data), loop).result(timeout=25)
            self._json(200, result)
        except Exception:
            logging.exception("webapp POST")
            try:
                self._json(500, {"error": "server error"})
            except Exception:
                pass


def start_webapp():
    """Запускает веб-сервер мини-приложения, если задан порт (переменная PORT или WEBAPP_PORT)."""
    global webapp_server
    if not WEBAPP_PORT.isdigit() or DB_PATH == ":memory:":
        return
    try:
        webapp_server = ThreadingHTTPServer(("0.0.0.0", int(WEBAPP_PORT)), WebHandler)
    except OSError as e:
        logging.warning("Не удалось запустить веб-сервер на порту %s: %s", WEBAPP_PORT, e)
        return
    threading.Thread(target=webapp_server.serve_forever, daemon=True).start()
    logging.warning("Мини-приложение: веб-сервер слушает порт %s", WEBAPP_PORT)


async def app_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg, chat = update.effective_message, update.effective_chat
    if not WEBAPP_URL:
        await msg.reply_text("Мини-приложение пока не подключено.")
        return
    if chat.type == "private":
        kb = InlineKeyboardMarkup([[InlineKeyboardButton("🎮 Открыть приложение", web_app=WebAppInfo(url=WEBAPP_URL))]])
        await msg.reply_text("Твоя коллекция, рейтинг и ивенты в одном окне 👇", reply_markup=kb)
    elif WEBAPP_DIRECT_LINK:
        kb = InlineKeyboardMarkup(
            [[InlineKeyboardButton("🎮 Открыть приложение", url=f"{WEBAPP_DIRECT_LINK}?startapp=top_{chat.id}")]]
        )
        await msg.reply_text("Открой приложение 👇", reply_markup=kb)
    else:
        await msg.reply_text("Открой приложение в личке с ботом: напиши ему /app")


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


last_error_notice = 0.0
polling_error_state = {"last": 0.0}


def on_polling_error(exc):
    """Ошибки опроса Telegram. Conflict значит, что этот же токен запущен ещё где-то."""
    logging.warning("Ошибка опроса Telegram: %s", exc)
    if not isinstance(exc, Conflict) or time.time() - polling_error_state["last"] < 1800:
        return
    bot, loop = runtime["bot"], runtime["loop"]
    if bot is None or loop is None:
        return
    polling_error_state["last"] = time.time()
    text = (
        "⚠️ Telegram сообщает, что этот бот запущен ещё в одном месте с тем же токеном (ошибка Conflict). "
        "Пока так, бот может молчать. Останови лишние копии: старые боты в панели Bothost, "
        "запуск на компьютере (PyCharm, ngrok), второй сервер."
    )
    loop.call_soon_threadsafe(lambda: asyncio.ensure_future(notify_admins(bot, text)))


async def on_error(update, context: ContextTypes.DEFAULT_TYPE):
    """Пишет ошибку в лог и не чаще раза в 10 минут сообщает админам."""
    global last_error_notice
    logging.error("Ошибка в обработчике", exc_info=context.error)
    if time.time() - last_error_notice > 600:
        last_error_notice = time.time()
        await notify_admins(context.bot, f"⚠️ Ошибка в боте: {type(context.error).__name__}: {context.error}")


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
    app.add_error_handler(on_error)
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
    app.add_handler(CommandHandler("app", app_cmd))
    app.add_handler(CommandHandler("contest", contest_cmd))
    app.add_handler(CommandHandler("stopcontest", stopcontest_cmd))
    app.add_handler(CommandHandler("bonus", bonus_cmd))
    app.add_handler(CommandHandler("boost", boost_cmd))
    app.add_handler(CallbackQueryHandler(boost_button, pattern=r"^bst:"))
    app.add_handler(CommandHandler("give", give_cmd))
    app.add_handler(CommandHandler("backup", backup_cmd))
    app.add_handler(CommandHandler("restore", restore_cmd))
    app.add_handler(CommandHandler("backupnow", backupnow_cmd))
    app.add_handler(CommandHandler("donate", donate_cmd))
    app.add_handler(CommandHandler("paysupport", paysupport))
    app.add_handler(CommandHandler("refund", refund))
    app.add_handler(CallbackQueryHandler(donate_button, pattern=r"^don:\d+$"))
    app.add_handler(PreCheckoutQueryHandler(precheckout))
    app.add_handler(MessageHandler(filters.SUCCESSFUL_PAYMENT, on_paid))
    app.add_handler(CommandHandler("giveaway", giveaway))
    app.add_handler(CommandHandler("stopgiveaway", stop_giveaway))
    app.add_handler(MessageHandler(filters.IS_AUTOMATIC_FORWARD & filters.UpdateType.MESSAGE, on_channel_forward), group=1)
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, on_text))
    # bootstrap_retries=-1: при проблемах с сетью при старте бот пробует снова, а не падает
    kwargs = {"bootstrap_retries": -1}
    if "error_callback" in inspect.signature(app.run_polling).parameters:
        kwargs["error_callback"] = on_polling_error
    app.run_polling(**kwargs)


if __name__ == "__main__":
    main()
