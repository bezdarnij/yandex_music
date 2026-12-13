"""
Telegram-бот (только для владельцев): добавляет сингл или альбом из Яндекс.Музыки в плейлист.
Работает через вебхук, рассчитан на бесплатный веб-сервис Render.

Переменные окружения (задаются в настройках Render, в код их не писать):
    BOT_TOKEN       токен бота от @BotFather
    YM_TOKEN        токен Яндекс.Музыки (общий для всех владельцев)
    YM_TOKEN_<id>   необязательно: личный токен для конкретного Telegram ID,
                    например YM_TOKEN_123456789; он главнее общего YM_TOKEN
    OWNER_IDS       Telegram ID через запятую, например 111111111,222222222;
                    бот отвечает только им
    WEBHOOK_SECRET  любая случайная строка из латинских букв, цифр, _ и -
    RENDER_EXTERNAL_URL  Render задаёт сам
"""
import asyncio
import logging
import os
import time

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import (
    Application,
    ApplicationHandlerStop,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    ConversationHandler,
    MessageHandler,
    TypeHandler,
    filters,
)
from yandex_music import Client

logging.basicConfig(level=logging.INFO)

BOT_TOKEN = os.environ["BOT_TOKEN"]
YM_TOKEN = os.environ.get("YM_TOKEN")
OWNER_IDS = {int(x) for x in os.environ["OWNER_IDS"].replace(" ", "").split(",") if x}


def ym_token(user_id: int) -> str:
    """Токен Яндекс.Музыки: личный YM_TOKEN_<id>, иначе общий YM_TOKEN."""
    token = os.environ.get(f"YM_TOKEN_{user_id}") or YM_TOKEN
    if not token:
        raise RuntimeError("Для твоего ID не задан токен Яндекс.Музыки")
    return token


WEBHOOK_SECRET = os.environ["WEBHOOK_SECRET"]
BASE_URL = os.environ.get("RENDER_EXTERNAL_URL") or os.environ["WEBHOOK_BASE_URL"]
PORT = int(os.environ.get("PORT", "10000"))

KIND, PLAYLIST, NEWNAME, TITLE = range(4)
MAX_PLAYLIST_BUTTONS = 40
KIND_PATTERN = "^kind:(track|album)$"

BACK_BUTTON = InlineKeyboardButton("⬅️ В главное меню", callback_data="menu")
BACK_KEYBOARD = InlineKeyboardMarkup([[BACK_BUTTON]])

KIND_KEYBOARD = InlineKeyboardMarkup(
    [[
        InlineKeyboardButton("Сингл", callback_data="kind:track"),
        InlineKeyboardButton("Альбом", callback_data="kind:album"),
    ]]
)


# ---------- Яндекс.Музыка (синхронно, вызывается через to_thread) ----------

def is_explicit(obj) -> bool:
    return getattr(obj, "content_warning", None) == "explicit"


def pick(items, query: str):
    """Точное совпадение названия + версия без цензуры. При равенстве берётся первый результат."""
    q = query.strip().lower()
    return max(
        items,
        key=lambda x: ((x.title or "").strip().lower() == q) * 2 + is_explicit(x),
    )


def list_playlists(token: str):
    client = Client(token).init()
    return [(p.kind, p.title) for p in client.users_playlists_list()]


def refresh(client: Client, playlist):
    res = client.users_playlists(playlist.kind)
    return res[0] if isinstance(res, list) else res


def add_tracks(client: Client, playlist, items):
    """items: список (track_id, album_id). Пропускает те, что уже в плейлисте."""
    existing = {str(t.id) for t in (playlist.fetch_tracks() or [])}
    added = skipped = 0
    for track_id, album_id in items:
        if str(track_id) in existing:
            skipped += 1
            continue
        playlist = refresh(client, playlist)
        playlist.insert_track(track_id, album_id, at=playlist.track_count)
        existing.add(str(track_id))
        added += 1
        time.sleep(0.3)  # чтобы не словить ограничение
    return added, skipped


def run_job(token: str, kind: str, playlist_kind, new_name, title: str) -> str:
    client = Client(token).init()

    if kind == "album":
        res = client.search(title, type_="album")
        if not res or not res.albums or not res.albums.results:
            return "Альбом не найден."
        album = pick(res.albums.results[:10], title)
        full = client.albums_with_tracks(album.id)
        items = [
            (t.id, album.id)
            for volume in (full.volumes or [])
            for t in volume
            if t.available
        ]
        artists = ", ".join(a.name for a in album.artists)
        label = f"Альбом: {artists} — {album.title}" + (" (explicit)" if is_explicit(album) else "")
    else:
        res = client.search(title, type_="track")
        if not res or not res.tracks or not res.tracks.results:
            return "Трек не найден."
        track = pick(res.tracks.results[:10], title)
        if not track.available or not track.albums:
            return "Трек найден, но недоступен."
        items = [(track.id, track.albums[0].id)]
        artists = ", ".join(a.name for a in track.artists)
        label = f"Трек: {artists} — {track.title}" + (" (explicit)" if is_explicit(track) else "")

    if not items:
        return "В найденном нет доступных треков."

    # плейлист создаём только после того, как нашли, что добавлять
    if new_name:
        playlist = client.users_playlists_create(new_name, visibility="private")
        created = True
    else:
        res = client.users_playlists(playlist_kind)
        playlist = res[0] if isinstance(res, list) else res
        created = False

    added, skipped = add_tracks(client, playlist, items)

    text = f"{label}\nПлейлист «{playlist.title}»" + (" создан.\n" if created else ".\n")
    text += f"Добавлено треков: {added}"
    if skipped:
        text += f", уже были: {skipped}"
    return text


# ---------- Telegram-диалог ----------

async def only_owner(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Все апдейты не от разрешённых ID отбрасываются до любых обработчиков."""
    user = update.effective_user
    if not user or user.id not in OWNER_IDS:
        raise ApplicationHandlerStop


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    context.user_data.clear()
    await update.message.reply_text("Что добавляем?", reply_markup=KIND_KEYBOARD)
    return KIND


async def to_menu(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Кнопка «В главное меню»: работает из любого шага, в том числе после засыпания сервиса."""
    query = update.callback_query
    await query.answer()
    context.user_data.clear()
    await query.edit_message_text("Что добавляем?", reply_markup=KIND_KEYBOARD)
    return KIND


async def got_kind(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    context.user_data["kind"] = query.data.split(":", 1)[1]
    context.user_data.pop("new_name", None)
    context.user_data.pop("playlist_kind", None)

    try:
        playlists = await asyncio.to_thread(list_playlists, ym_token(update.effective_user.id))
    except Exception as e:
        logging.exception("playlists failed")
        await query.edit_message_text(
            f"Не получилось получить плейлисты: {e}", reply_markup=BACK_KEYBOARD
        )
        return KIND

    context.user_data["playlists"] = {str(k): t for k, t in playlists}
    rows = [
        [InlineKeyboardButton(title or "Без названия", callback_data=f"pl:{pk}")]
        for pk, title in playlists[:MAX_PLAYLIST_BUTTONS]
    ]
    rows.append([InlineKeyboardButton("➕ Создать новый плейлист", callback_data="pl:new")])
    rows.append([BACK_BUTTON])
    await query.edit_message_text("В какой плейлист добавить?", reply_markup=InlineKeyboardMarkup(rows))
    return PLAYLIST


def title_prompt(kind: str) -> str:
    what = "альбома" if kind == "album" else "трека"
    return f"Название {what}, как в Яндекс.Музыке:"


async def got_playlist(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    value = query.data.split(":", 1)[1]

    if value == "new":
        await query.edit_message_text("Напиши название нового плейлиста:", reply_markup=BACK_KEYBOARD)
        return NEWNAME

    context.user_data["playlist_kind"] = value
    name = context.user_data.get("playlists", {}).get(value, "плейлист")
    await query.edit_message_text(
        f"Плейлист: {name}\n{title_prompt(context.user_data['kind'])}",
        reply_markup=BACK_KEYBOARD,
    )
    return TITLE


async def got_newname(update: Update, context: ContextTypes.DEFAULT_TYPE):
    context.user_data["new_name"] = update.message.text.strip()
    await update.message.reply_text(
        title_prompt(context.user_data["kind"]), reply_markup=BACK_KEYBOARD
    )
    return TITLE


async def got_title(update: Update, context: ContextTypes.DEFAULT_TYPE):
    ud = context.user_data
    msg = await update.message.reply_text("Ищу и добавляю...")
    try:
        result = await asyncio.to_thread(
            run_job,
            ym_token(update.effective_user.id),
            ud["kind"],
            ud.get("playlist_kind"),
            ud.get("new_name"),
            update.message.text.strip(),
        )
    except Exception as e:
        logging.exception("job failed")
        result = f"Ошибка: {e}"
    await msg.edit_text(result)
    await update.effective_chat.send_message("Добавить ещё?", reply_markup=KIND_KEYBOARD)
    return KIND


async def cancel(update: Update, context: ContextTypes.DEFAULT_TYPE):
    context.user_data.clear()
    await update.message.reply_text("Отменено. /start чтобы начать заново.")
    return ConversationHandler.END


async def stale(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Сервис на бесплатном Render засыпает и забывает шаги диалога: просим начать заново."""
    if update.callback_query:
        await update.callback_query.answer()
    await update.effective_chat.send_message("Диалог сбросился. Нажми /start.")


def main():
    app = Application.builder().token(BOT_TOKEN).build()
    app.add_handler(TypeHandler(Update, only_owner), group=-1)

    conv = ConversationHandler(
        entry_points=[
            CommandHandler("start", start),
            # кнопки меню работают и после засыпания сервиса
            CallbackQueryHandler(got_kind, pattern=KIND_PATTERN),
            CallbackQueryHandler(to_menu, pattern="^menu$"),
        ],
        states={
            KIND: [CallbackQueryHandler(got_kind, pattern=KIND_PATTERN)],
            PLAYLIST: [CallbackQueryHandler(got_playlist, pattern="^pl:")],
            NEWNAME: [MessageHandler(filters.TEXT & ~filters.COMMAND, got_newname)],
            TITLE: [MessageHandler(filters.TEXT & ~filters.COMMAND, got_title)],
        },
        fallbacks=[
            CallbackQueryHandler(to_menu, pattern="^menu$"),  # «назад» из любого шага
            CommandHandler("cancel", cancel),
            CommandHandler("start", start),
        ],
    )
    app.add_handler(conv)
    app.add_handler(CallbackQueryHandler(stale))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, stale))

    app.run_webhook(
        listen="0.0.0.0",
        port=PORT,
        url_path=WEBHOOK_SECRET,
        webhook_url=f"{BASE_URL}/{WEBHOOK_SECRET}",
        secret_token=WEBHOOK_SECRET,
    )


if __name__ == "__main__":
    main()
