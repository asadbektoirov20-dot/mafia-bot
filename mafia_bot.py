"""
Mafia Telegram Bot — kengaytirilgan versiya
Python 3.10+
Ishga tushirish:
  1) pip install -r requirements.txt
  2) .env fayl yarating: BOT_TOKEN=... va ADMIN_IDS=123456789
  3) python bot.py

Eslatma: eski koddagi ochiq tokenni BotFather orqali bekor qiling.
"""
import asyncio
import logging
import os
import random
import sqlite3
from collections import Counter
from html import escape
from pathlib import Path

from aiogram import Bot, Dispatcher, F
from aiogram.client.default import DefaultBotProperties
from aiogram.filters import Command, CommandObject, CommandStart
from aiogram.types import (
    CallbackQuery, Message,
    InlineKeyboardButton as Btn,
    InlineKeyboardMarkup,
)
from dotenv import load_dotenv

load_dotenv()
TOKEN = os.getenv("BOT_TOKEN", "").strip()
ADMINS = {
    int(x.strip()) for x in os.getenv("ADMIN_IDS", "").split(",")
    if x.strip().isdigit()
}

MIN_PLAYERS, MAX_PLAYERS = 5, 20
NIGHT_SECONDS, TALK_SECONDS, VOTE_SECONDS = 45, 60, 40
DB_PATH = Path(__file__).with_name("mafia.db")

logging.basicConfig(level=logging.INFO)
log = logging.getLogger("mafia")

db = sqlite3.connect(DB_PATH)
db.execute("PRAGMA journal_mode=WAL")
db.executescript("""
CREATE TABLE IF NOT EXISTS users (
    id INTEGER PRIMARY KEY,
    name TEXT NOT NULL DEFAULT '',
    games INTEGER NOT NULL DEFAULT 0,
    wins INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS groups (id INTEGER PRIMARY KEY);
CREATE TABLE IF NOT EXISTS channels (
    id INTEGER PRIMARY KEY, title TEXT NOT NULL, link TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS settings (
    chat_id INTEGER PRIMARY KEY,
    night_seconds INTEGER NOT NULL DEFAULT 45,
    talk_seconds INTEGER NOT NULL DEFAULT 60,
    vote_seconds INTEGER NOT NULL DEFAULT 40,
    language TEXT NOT NULL DEFAULT 'uz'
);
""")

def sql(query, *args):
    with db:
        cur = db.execute(query, args)
        return cur.fetchall()

bot: Bot
dp = Dispatcher()
games = {}
waiting = {}

# 13 ta rol turi. O'yinchilar soniga qarab tarkib avtomatik tanlanadi.
ROLE_INFO = {
    "mafia": ("🔫 Mafia", "Tunda jamoasi bilan nishon tanlaydi."),
    "don": ("🎩 Don", "Mafiya yetakchisi. Tekshiruvda oddiy fuqaro ko'rinishi mumkin."),
    "doctor": ("💊 Doktor", "Har tun bir o'yinchini himoya qiladi."),
    "detective": ("🕵️ Detektiv", "Bir o'yinchining mafiyaga aloqadorligini tekshiradi."),
    "bodyguard": ("🛡 Qo'riqchi", "Bir o'yinchini himoya qiladi."),
    "silencer": ("🤐 Sukut saqlatuvchi", "Bir o'yinchining keyingi muhokamada yozishini cheklaydi."),
    "escort": ("🎭 Mehmon", "Bir o'yinchining tungi harakatini bekor qiladi."),
    "vigilante": ("⭐ Qasoskor", "O'yin davomida bir marta nishon tanlaydi."),
    "mayor": ("📢 Mer", "Ovoz berishda ovozi ikki baravar hisoblanadi."),
    "journalist": ("📰 Jurnalist", "Bir o'yinchining rolini tekshiradi."),
    "jester": ("🤡 Masxaraboz", "Agar kunduzgi ovoz bilan chiqarilsa, o'zi g'olib bo'ladi."),
    "veteran": ("🧭 Veteran", "Birinchi tungi hujumdan himoyalangan."),
    "civil": ("👤 Tinch aholi", "Muhokama va ovoz berishda qatnashadi."),
}
TOWN_ROLES = [
    "doctor", "detective", "bodyguard", "silencer", "escort",
    "vigilante", "mayor", "journalist", "jester", "veteran", "civil"
]

def markup(rows):
    return InlineKeyboardMarkup(inline_keyboard=rows)

def role_text(role):
    return ROLE_INFO[role][0]

def user_link(game, uid):
    label = escape(game.players.get(uid, str(uid)))
    return f'<a href="tg://user?id={uid}">{label}</a>'

async def safe_send(chat_id, text, reply_markup=None):
    try:
        return await bot.send_message(chat_id, text, reply_markup=reply_markup)
    except Exception as exc:
        log.warning("Xabar yuborilmadi (%s): %s", chat_id, exc)
        return None

def get_settings(chat_id):
    rows = sql("SELECT night_seconds,talk_seconds,vote_seconds,language FROM settings WHERE chat_id=?", chat_id)
    if rows:
        return rows[0]
    sql("INSERT OR IGNORE INTO settings(chat_id) VALUES(?)", chat_id)
    return (NIGHT_SECONDS, TALK_SECONDS, VOTE_SECONDS, "uz")

class Game:
    def __init__(self, chat_id, owner):
        self.chat_id = chat_id
        self.owner = owner
        self.players = {}
        self.roles = {}
        self.alive = set()
        self.phase = "lobby"
        self.round = 0
        self.task = None
        self.actions = {}
        self.votes = {}
        self.done = asyncio.Event()
        self.silenced = set()
        self.used_abilities = set()
        self.protected_veterans = set()
        self.last_heal = {}

async def missing_channels(uid):
    missing = []
    for cid, title, link in sql("SELECT id,title,link FROM channels"):
        try:
            member = await bot.get_chat_member(cid, uid)
            if member.status in ("left", "kicked"):
                missing.append((title, link))
        except Exception as exc:
            log.warning("Obuna tekshiruvida xato %s: %s", cid, exc)
    return missing

def subscription_keyboard(missing, payload):
    rows = [[Btn(text=f"📢 {title}", url=link)] for title, link in missing]
    rows.append([Btn(text="✅ Tekshirish", callback_data=f"sub:{payload}")])
    return markup(rows)

async def register_user(uid, name):
    sql("""INSERT INTO users(id,name) VALUES(?,?)
           ON CONFLICT(id) DO UPDATE SET name=excluded.name""", uid, name)

async def join_game(uid, full_name, payload):
    await register_user(uid, full_name)
    missing = await missing_channels(uid)
    if missing:
        return await safe_send(
            uid, "Botdan foydalanish uchun quyidagi kanallarga obuna bo'ling:",
            subscription_keyboard(missing, payload)
        )
    if not payload.startswith("j"):
        me = await bot.get_me()
        return await safe_send(
            uid,
            "🎭 <b>Mafia o'yini</b>\nBotni guruhga qo'shing va guruhda /game buyrug'ini yuboring.",
            markup([[Btn(text="➕ Guruhga qo'shish",
                         url=f"https://t.me/{me.username}?startgroup=true")]])
        )
    try:
        chat_id = int(payload[1:])
    except ValueError:
        return await safe_send(uid, "Taklif havolasi noto'g'ri.")
    game = games.get(chat_id)
    if not game or game.phase != "lobby":
        return await safe_send(uid, "Ro'yxatdan o'tish yopilgan.")
    if any(uid in g.players for g in games.values()):
        return await safe_send(uid, "Siz boshqa o'yinda qatnashyapsiz.")
    if len(game.players) >= MAX_PLAYERS:
        return await safe_send(uid, "Joy qolmadi.")
    if uid in game.players:
        return await safe_send(uid, "Siz allaqachon ro'yxatdan o'tgansiz.")
    game.players[uid] = full_name
    await safe_send(uid, "✅ O'yinga qo'shildingiz. Omad!")
    await safe_send(chat_id, f"➕ {user_link(game, uid)} qo'shildi. Jami: <b>{len(game.players)}</b>")

@dp.message(CommandStart(), F.chat.type == "private")
async def start_private(message: Message, command: CommandObject):
    await join_game(message.from_user.id, message.from_user.full_name, command.args or "")

@dp.callback_query(F.data.startswith("sub:"))
async def verify_subscription(call: CallbackQuery):
    if await missing_channels(call.from_user.id):
        return await call.answer("Hali barcha kanallarga obuna bo'lmadingiz.", show_alert=True)
    await call.answer("Obuna tasdiqlandi!")
    try:
        await call.message.delete()
    except Exception:
        pass
    await join_game(call.from_user.id, call.from_user.full_name, call.data[4:])

GROUP = F.chat.type.in_({"group", "supergroup"})

async def can_manage(message: Message, game: Game):
    if message.from_user.id == game.owner:
        return True
    try:
        member = await bot.get_chat_member(message.chat.id, message.from_user.id)
        return member.status in ("creator", "administrator")
    except Exception:
        return False

@dp.message(Command("game"), GROUP)
async def create_game(message: Message):
    if message.chat.id in games:
        return await message.answer("Bu guruhda o'yin allaqachon ochilgan.")
    sql("INSERT OR IGNORE INTO groups(id) VALUES(?)", message.chat.id)
    game = Game(message.chat.id, message.from_user.id)
    games[message.chat.id] = game
    me = await bot.get_me()
    await message.answer(
        f"🎭 <b>MAFIA — yangi o'yin!</b>\n"
        f"👥 O'yinchilar: 0/{MAX_PLAYERS}\n"
        f"Kamida {MIN_PLAYERS} kishi kerak.\n\n"
        "Qo'shilish uchun tugmani bosing. Boshlash: /begin",
        reply_markup=markup([[Btn(text="🙋 O'yinga qo'shilish",
                                  url=f"https://t.me/{me.username}?start=j{message.chat.id}")]])
    )

@dp.message(Command("begin"), GROUP)
async def begin_game(message: Message):
    game = games.get(message.chat.id)
    if not game or game.phase != "lobby":
        return await message.answer("Hozir boshlash mumkin emas.")
    if not await can_manage(message, game):
        return await message.answer("O'yinni faqat tashkilotchi yoki guruh admini boshlashi mumkin.")
    if len(game.players) < MIN_PLAYERS:
        return await message.answer(f"Kamida {MIN_PLAYERS} o'yinchi kerak.")
    game.phase = "starting"
    game.task = asyncio.create_task(play_game(game))

@dp.message(Command("stop"), GROUP)
async def stop_game(message: Message):
    game = games.get(message.chat.id)
    if not game or not await can_manage(message, game):
        return
    if game.task:
        game.task.cancel()
    games.pop(message.chat.id, None)
    await message.answer("🛑 O'yin bekor qilindi.")

@dp.message(Command("leave"), F.chat.type == "private")
async def leave_game(message: Message):
    uid = message.from_user.id
    for chat_id, game in list(games.items()):
        if game.phase == "lobby" and uid in game.players:
            del game.players[uid]
            await message.answer("Siz kutish xonasidan chiqdingiz.")
            await safe_send(chat_id, f"➖ {escape(message.from_user.full_name)} o'yindan chiqdi.")
            return
    await message.answer("Siz hozir kutish xonasida emassiz.")

def build_roles(player_count):
    # Kichik guruhda rollar soddaroq, katta guruhda maxsus rollar qo'shiladi.
    mafia_count = max(1, player_count // 4)
    roles = ["mafia"] * mafia_count
    if mafia_count >= 2:
        roles[0] = "don"
    special_count = min(len(TOWN_ROLES) - 1, max(2, player_count // 2))
    roles += TOWN_ROLES[:special_count]
    while len(roles) < player_count:
        roles.append("civil")
    roles = roles[:player_count]
    random.shuffle(roles)
    return roles

def target_keyboard(game, prefix, player_ids):
    rows = []
    for uid in player_ids:
        rows.append([Btn(
            text=game.players[uid],
            callback_data=f"{prefix}:{game.chat_id}:{game.round}:{uid}"
        )])
    return markup(rows)

def unique_top(values):
    if not values:
        return None
    counts = Counter(values)
    highest = max(counts.values())
    winners = [uid for uid, count in counts.items() if count == highest]
    return winners[0] if len(winners) == 1 else None

async def wait_for_actions(game, seconds):
    try:
        await asyncio.wait_for(game.done.wait(), timeout=seconds)
    except asyncio.TimeoutError:
        pass

async def check_winner(game):
    mafia = sum(game.roles[uid] in ("mafia", "don") for uid in game.alive)
    town = len(game.alive) - mafia
    if mafia and mafia < town:
        return False
    if mafia:
        title = "🎩 Mafia jamoasi g'alaba qozondi!"
        winners = {uid for uid in game.players if game.roles[uid] in ("mafia", "don")}
    else:
        title = "🎉 Tinch aholi g'alaba qozondi!"
        winners = {uid for uid in game.players if game.roles[uid] not in ("mafia", "don", "jester")}
    role_list = "\n".join(
        f"• {user_link(game, uid)} — {role_text(role)}"
        for uid, role in game.roles.items()
    )
    await safe_send(game.chat_id, f"<b>{title}</b>\n\n<b>Rollar:</b>\n{role_list}")
    for uid in game.players:
        sql("UPDATE users SET games=games+1, wins=wins+? WHERE id=?",
            1 if uid in winners else 0, uid)
    return True

async def send_roles(game):
    mafia_ids = [uid for uid in game.players if game.roles[uid] in ("mafia", "don")]
    mafia_names = ", ".join(escape(game.players[uid]) for uid in mafia_ids)
    for uid, role in game.roles.items():
        extra = f"\nMafiya jamoasi: {mafia_names}" if role in ("mafia", "don") else ""
        await safe_send(
            uid,
            f"🎭 <b>Sizning rolingiz: {role_text(role)}</b>\n"
            f"{ROLE_INFO[role][1]}{extra}\n\n"
            f"Botdagi shaxsiy xabarlarga e'tibor bering."
        )

async def play_game(game: Game):
    try:
        ids = list(game.players)
        assigned = build_roles(len(ids))
        game.roles = dict(zip(ids, assigned))
        game.alive = set(ids)
        await send_roles(game)
        await safe_send(game.chat_id, "🎮 O'yin boshlandi! Rollaringiz shaxsiy xabarda yuborildi.")

        while len(game.alive) > 1:
            game.round += 1
            night_s, talk_s, vote_s, _ = get_settings(game.chat_id)
            game.phase = "night"
            game.actions = {}
            game.done.clear()
            await safe_send(game.chat_id, f"🌙 <b>{game.round}-tun.</b> Maxsus rollar botning shaxsiy chatida tanlov qiladi.")

            for uid in list(game.alive):
                role = game.roles[uid]
                if role in ("civil", "mayor", "jester", "veteran"):
                    continue
                if role in ("mafia", "don"):
                    choices = [x for x in game.alive if game.roles[x] not in ("mafia", "don")]
                    prefix = "n"
                elif role in ("doctor", "bodyguard"):
                    choices = list(game.alive)
                    prefix = "n"
                elif role in ("detective", "journalist", "silencer", "escort"):
                    choices = [x for x in game.alive if x != uid]
                    prefix = "n"
                elif role == "vigilante":
                    if "vigilante" in game.used_abilities:
                        continue
                    choices = [x for x in game.alive if x != uid]
                    prefix = "n"
                else:
                    continue
                await safe_send(uid, f"{role_text(role)}\nKimni tanlaysiz?",
                                target_keyboard(game, prefix, choices))

            await wait_for_actions(game, night_s)

            # Tungi harakatlarni yechish
            blocked = {
                target for actor, target in game.actions.items()
                if game.roles.get(actor) == "escort"
            }
            kills = [
                target for actor, target in game.actions.items()
                if game.roles.get(actor) in ("mafia", "don", "vigilante")
                and actor not in blocked
            ]
            healers = [
                target for actor, target in game.actions.items()
                if game.roles.get(actor) in ("doctor", "bodyguard")
                and actor not in blocked
            ]
            protected = set(healers)
            eliminated = None
            if kills:
                target = unique_top(kills)
                if target is not None and target not in protected:
                    if game.roles.get(target) == "veteran" and target not in game.protected_veterans:
                        game.protected_veterans.add(target)
                    else:
                        eliminated = target
                        game.alive.discard(target)
            for actor, target in game.actions.items():
                if game.roles.get(actor) == "vigilante":
                    game.used_abilities.add("vigilante")
                if game.roles.get(actor) == "silencer" and actor not in blocked:
                    game.silenced.add(target)

            for actor, target in game.actions.items():
                if game.roles.get(actor) == "detective":
                    answer = "Mafia jamoasidan." if game.roles.get(target) in ("mafia", "don") else "Mafia jamoasidan emas."
                    await safe_send(actor, f"🔎 Tekshiruv natijasi: {escape(game.players[target])} — {answer}")
                elif game.roles.get(actor) == "journalist":
                    await safe_send(actor, f"📰 Tekshiruv: {escape(game.players[target])} — {role_text(game.roles[target])}")

            if eliminated is not None:
                await safe_send(game.chat_id,
                    f"☀️ Tong otdi. {user_link(game, eliminated)} o'yindan chiqdi. "
                    f"Uning roli: {role_text(game.roles[eliminated])}.")
            else:
                await safe_send(game.chat_id, "☀️ Tong otdi. Bu tunda hech kim o'yindan chiqmadi.")

            if await check_winner(game):
                return

            game.phase = "talk"
            alive_names = "\n".join(f"• {user_link(game, uid)}" for uid in game.alive)
            await safe_send(
                game.chat_id,
                f"<b>💬 Muhokama — {talk_s} soniya</b>\n"
                f"Tirik o'yinchilar:\n{alive_names}\n"
                "Shubhalaringizni muhokama qiling."
            )
            await asyncio.sleep(talk_s)

            game.phase = "vote"
            game.votes = {}
            game.done.clear()
            await safe_send(game.chat_id, f"🗳 <b>Ovoz berish boshlandi!</b> ({vote_s} soniya)",
                            target_keyboard(game, "v", list(game.alive)))
            await wait_for_actions(game, vote_s)

            weighted_votes = []
            for voter, target in game.votes.items():
                weighted_votes.extend([target] * (2 if game.roles.get(voter) == "mayor" else 1))
            out = unique_top(weighted_votes)
            if out is not None:
                game.alive.discard(out)
                await safe_send(game.chat_id,
                    f"⚖️ {user_link(game, out)} ovoz berish orqali chiqarildi. "
                    f"Roli: {role_text(game.roles[out])}.")
                if game.roles[out] == "jester":
                    await safe_send(game.chat_id, "🤡 Masxaraboz ovoz bilan chiqarildi va o'zi g'olib bo'ldi!")
                    sql("UPDATE users SET games=games+1,wins=wins+1 WHERE id=?", out)
                    for uid in game.players:
                        if uid != out:
                            sql("UPDATE users SET games=games+1 WHERE id=?", uid)
                    return
            else:
                await safe_send(game.chat_id, "⚖️ Ovozlar teng yoki ovoz berilmadi. Hech kim chiqarilmadi.")

            game.silenced.clear()
            if await check_winner(game):
                return

    except asyncio.CancelledError:
        raise
    except Exception:
        log.exception("O'yin jarayonida xatolik")
        await safe_send(game.chat_id, "⚠️ O'yinda xatolik yuz berdi. O'yin to'xtatildi.")
    finally:
        games.pop(game.chat_id, None)

@dp.callback_query(F.data.regexp(r"^[nv]:"))
async def game_action(call: CallbackQuery):
    try:
        kind, chat_id, round_no, target_id = call.data.split(":")
        chat_id, round_no, target_id = int(chat_id), int(round_no), int(target_id)
    except (ValueError, AttributeError):
        return await call.answer("Noto'g'ri tugma.", show_alert=True)

    game = games.get(chat_id)
    uid = call.from_user.id
    expected_phase = "night" if kind == "n" else "vote"
    if (not game or game.phase != expected_phase or game.round != round_no
            or uid not in game.alive or target_id not in game.alive):
        return await call.answer("Bu tanlov hozir mavjud emas.", show_alert=True)

    if kind == "v":
        if target_id == uid:
            return await call.answer("O'zingizga ovoz bera olmaysiz.")
        game.votes[uid] = target_id
        await call.answer("Ovozingiz qabul qilindi.")
        await safe_send(chat_id, f"🗳 {user_link(game, uid)} ovoz berdi.")
        if len(game.votes) >= len(game.alive):
            game.done.set()
        return

    role = game.roles.get(uid)
    if role in ("civil", "mayor", "jester", "veteran"):
        return await call.answer("Sizda tungi harakat yo'q.", show_alert=True)
    if uid in game.actions:
        return await call.answer("Siz tanlov qilib bo'lgansiz.")
    if role in ("mafia", "don") and game.roles.get(target_id) in ("mafia", "don"):
        return await call.answer("Mafiya o'z jamoasini tanlay olmaydi.")
    if role == "vigilante" and "vigilante" in game.used_abilities:
        return await call.answer("Maxsus imkoniyatingiz ishlatilgan.")
    game.actions[uid] = target_id
    await call.answer("Tanlov qabul qilindi.")
    try:
        await call.message.edit_text(f"✅ Tanlovingiz qabul qilindi: {escape(game.players[target_id])}")
    except Exception:
        pass
    required = [
        x for x in game.alive
        if game.roles[x] not in ("civil", "mayor", "jester", "veteran")
        and not (game.roles[x] == "vigilante" and "vigilante" in game.used_abilities)
    ]
    if all(x in game.actions or (game.roles[x] == "vigilante" and "vigilante" in game.used_abilities)
           for x in required):
        game.done.set()

@dp.message(Command("profile"), F.chat.type == "private")
async def profile(message: Message):
    uid = message.from_user.id
    await register_user(uid, message.from_user.full_name)
    row = sql("SELECT games,wins FROM users WHERE id=?", uid)[0]
    games_count, wins = row
    rate = round(wins * 100 / games_count) if games_count else 0
    await message.answer(
        f"👤 <b>Profil</b>\n"
        f"Ism: {escape(message.from_user.full_name)}\n"
        f"🎮 O'yinlar: {games_count}\n"
        f"🏆 G'alabalar: {wins}\n"
        f"📈 G'alaba foizi: {rate}%"
    )

@dp.message(Command("stats"), F.chat.type == "private")
async def personal_stats(message: Message):
    rows = sql("SELECT COUNT(*),COALESCE(SUM(games),0),COALESCE(SUM(wins),0) FROM users")
    users, total_games, total_wins = rows[0]
    await message.answer(
        f"📊 <b>Bot statistikasi</b>\n"
        f"👤 Foydalanuvchilar: {users}\n"
        f"🎮 Jami o'yinlar (foydalanuvchi ishtiroklari): {total_games}\n"
        f"🏆 Jami g'alabalar: {total_wins}"
    )

@dp.message(Command("language"), F.chat.type == "private")
async def language_menu(message: Message):
    await message.answer(
        "🌐 Hozircha bot interfeysi o'zbek tilida.\n"
        "Keyingi versiyada rus va ingliz tillarini ham ulash mumkin."
    )

@dp.message(Command("settings"), GROUP)
async def settings_menu(message: Message):
    game = games.get(message.chat.id)
    if game and not await can_manage(message, game):
        return await message.answer("Sozlamalarni faqat tashkilotchi yoki admin o'zgartirishi mumkin.")
    night_s, talk_s, vote_s, _ = get_settings(message.chat.id)
    await message.answer(
        f"⚙️ <b>O'yin sozlamalari</b>\n"
        f"🌙 Tun: {night_s} soniya\n"
        f"💬 Muhokama: {talk_s} soniya\n"
        f"🗳 Ovoz: {vote_s} soniya\n\n"
        f"Admin quyidagi buyruqlardan foydalanishi mumkin:\n"
        f"/setnight 45\n/settalk 60\n/setvote 40"
    )

async def update_setting(message: Message, column: str, minimum: int, maximum: int):
    try:
        value = int((message.text or "").split(maxsplit=1)[1])
    except (ValueError, IndexError):
        return await message.answer("Masalan: /setnight 45")
    if not minimum <= value <= maximum:
        return await message.answer(f"Qiymat {minimum}–{maximum} oralig'ida bo'lishi kerak.")
    get_settings(message.chat.id)
    sql(f"UPDATE settings SET {column}=? WHERE chat_id=?", value, message.chat.id)
    await message.answer("✅ Sozlama saqlandi.")

@dp.message(Command("setnight"), GROUP)
async def set_night(message: Message):
    game = games.get(message.chat.id)
    if game and not await can_manage(message, game):
        return
    await update_setting(message, "night_seconds", 10, 180)

@dp.message(Command("settalk"), GROUP)
async def set_talk(message: Message):
    game = games.get(message.chat.id)
    if game and not await can_manage(message, game):
        return
    await update_setting(message, "talk_seconds", 10, 300)

@dp.message(Command("setvote"), GROUP)
async def set_vote(message: Message):
    game = games.get(message.chat.id)
    if game and not await can_manage(message, game):
        return
    await update_setting(message, "vote_seconds", 10, 180)

# Admin panel
ADMIN_PANEL = markup([
    [Btn(text="➕ Majburiy kanal qo'shish", callback_data="admin:add")],
    [Btn(text="📋 Kanallar ro'yxati", callback_data="admin:list")],
    [Btn(text="📊 Statistika", callback_data="admin:stats")],
    [Btn(text="✉️ Xabar tarqatish", callback_data="admin:broadcast")],
])

@dp.message(Command("admin"), F.chat.type == "private", F.from_user.id.in_(ADMINS))
async def admin_panel(message: Message):
    waiting.pop(message.from_user.id, None)
    await message.answer("⚙️ <b>Admin panel</b>", reply_markup=ADMIN_PANEL)

@dp.callback_query(F.data.startswith("admin:"), F.from_user.id.in_(ADMINS))
async def admin_actions(call: CallbackQuery):
    await call.answer()
    action = call.data.split(":", 1)[1]
    uid = call.from_user.id
    if action == "add":
        waiting[uid] = "add"
        return await call.message.answer(
            "Botni kanalga administrator qiling, keyin kanal @username'ini yuboring "
            "yoki kanaldan post forward qiling."
        )
    if action == "broadcast":
        waiting[uid] = "broadcast"
        return await call.message.answer("Yuboriladigan xabarni jo'nating. Bekor qilish: /admin")
    if action == "list":
        rows = sql("SELECT id,title FROM channels")
        if not rows:
            return await call.message.answer("Hozircha kanal qo'shilmagan.")
        buttons = [[Btn(text=f"❌ {title}", callback_data=f"admin:delete:{cid}")]
                   for cid, title in rows]
        return await call.message.answer("O'chirish uchun kanalni tanlang:", reply_markup=markup(buttons))
    if action == "stats":
        users = sql("SELECT COUNT(*) FROM users")[0][0]
        groups = sql("SELECT COUNT(*) FROM groups")[0][0]
        channels = sql("SELECT COUNT(*) FROM channels")[0][0]
        return await call.message.answer(
            f"📊 Foydalanuvchilar: {users}\n👥 Guruhlar: {groups}\n"
            f"📢 Kanallar: {channels}\n🎮 Faol o'yinlar: {len(games)}"
        )

@dp.callback_query(F.data.startswith("admin:delete:"), F.from_user.id.in_(ADMINS))
async def delete_channel(call: CallbackQuery):
    try:
        cid = int(call.data.rsplit(":", 1)[1])
    except ValueError:
        return await call.answer("Kanal ID noto'g'ri.", show_alert=True)
    sql("DELETE FROM channels WHERE id=?", cid)
    await call.answer("Kanal o'chirildi.")
    await call.message.edit_text("✅ Kanal o'chirildi.", reply_markup=ADMIN_PANEL)

@dp.message(F.chat.type == "private", F.from_user.id.in_(ADMINS))
async def admin_input(message: Message):
    uid = message.from_user.id
    action = waiting.get(uid)
    if not action:
        return
    if action == "add":
        forwarded_chat = getattr(message.forward_origin, "chat", None)
        reference = forwarded_chat.id if forwarded_chat else (message.text or "").strip()
        try:
            channel = await bot.get_chat(reference)
            me = await bot.get_me()
            member = await bot.get_chat_member(channel.id, me.id)
            if member.status != "administrator":
                return await message.answer("Bot bu kanalda administrator emas.")
            if channel.username:
                link = f"https://t.me/{channel.username}"
            else:
                invite = await bot.create_chat_invite_link(channel.id)
                link = invite.invite_link
            sql("INSERT OR REPLACE INTO channels(id,title,link) VALUES(?,?,?)",
                channel.id, channel.title or "Kanal", link)
            waiting.pop(uid, None)
            await message.answer("✅ Kanal qo'shildi.", reply_markup=ADMIN_PANEL)
        except Exception as exc:
            await message.answer(f"Kanal qo'shilmadi: {escape(str(exc))}")
    elif action == "broadcast":
        waiting.pop(uid, None)
        destinations = [x[0] for x in sql("SELECT id FROM users")]
        destinations += [x[0] for x in sql("SELECT id FROM groups")]
        sent = 0
        for chat_id in set(destinations):
            try:
                await message.copy_to(chat_id)
                sent += 1
            except Exception:
                pass
            await asyncio.sleep(0.04)
        await message.answer(f"✅ Xabar {sent} ta chatga yuborildi.", reply_markup=ADMIN_PANEL)

@dp.message(GROUP)
async def group_moderation(message: Message):
    game = games.get(message.chat.id)
    if not game or game.phase == "lobby" or not message.from_user:
        return
    uid = message.from_user.id
    # Tunda guruhdagi chatni toza saqlash; o'lgan o'yinchilar ham yozolmaydi.
    if game.phase == "night" or (uid in game.players and uid not in game.alive):
        try:
            await message.delete()
        except Exception:
            pass
    elif game.phase == "talk" and uid in game.silenced:
        try:
            await message.delete()
        except Exception:
            pass

async def main():
    global bot
    if not TOKEN:
        raise SystemExit("BOT_TOKEN topilmadi. .env faylga BOT_TOKEN kiriting.")
    if not ADMINS:
        log.warning("ADMIN_IDS kiritilmagan. Admin panel ishlamaydi.")
    bot = Bot(TOKEN, default=DefaultBotProperties(parse_mode="HTML"))
    try:
        await dp.start_polling(bot)
    finally:
        await bot.session.close()
        db.close()

if __name__ == "__main__":
    asyncio.run(main())
    