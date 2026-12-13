"""
Telegram-бот (только для владельцев): добавляет сингл или альбом из Яндекс.Музыки в плейлист
и копирует один плейлист в другой (при повторном копировании добавляются только новые треки).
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
KIND_PATTERN = "^kind:(track|album|copy)$"

BACK_BUTTON = InlineKeyboardButton("⬅️ В главное меню", callback_data="menu")
BACK_KEYBOARD = InlineKeyboardMarkup([[BACK_BUTTON]])

KIND_KEYBOARD = InlineKeyboardMarkup(
    [
        [
            InlineKeyboardButton("Сингл", callback_data="kind:track"),
            InlineKeyboardButton("Альбом", callback_data="kind:album"),
        ],
        [InlineKeyboardButton("📋 Копировать плейлист", callback_data="kind:copy")],
    ]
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


def get_playlist(client: Client, kind):
    res = client.users_playlists(kind)
    return res[0] if isinstance(res, list) else res


def get_or_create_playlist(client: Client, name: str):
    for p in client.users_playlists_list():
        if (p.title or "").strip().lower() == name.strip().lower():
            return p, False
    return client.users_playlists_create(name, visibility="private"), True


def add_tracks(client: Client, playlist, items, progress=None):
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
        if progress and added % 20 == 0:
            progress(f"Копирую: добавлено {added}")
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
        playlist = get_playlist(client, playlist_kind)
        created = False

    added, skipped = add_tracks(client, playlist, items)

    text = f"{label}\nПлейлист «{playlist.title}»" + (" создан.\n" if created else ".\n")
    text += f"Добавлено треков: {added}"
    if skipped:
        text += f", уже были: {skipped}"
    return text


def copy_job(token: str, src_kind, dst_kind, new_name, progress=None) -> str:
    """Копирует все треки из исходного плейлиста в целевой.
    Уже имеющиеся в целевом пропускаются, поэтому повторный запуск докидывает только новые."""
    client = Client(token).init()

    if not new_name and str(src_kind) == str(dst_kind):
        return "Исходный и целевой плейлист совпадают."

    src = get_playlist(client, src_kind)
    shorts = src.fetch_tracks() or []
    if not shorts:
        return "В исходном плейлисте нет треков."

    items = []
    unavailable = 0
    for short in shorts:
        if short.available is False:
            unavailable += 1
            continue
        album_id = short.album_id
        if not album_id:
            track = short.track or short.fetch_track()
            album_id = track.albums[0].id if track and track.albums else None
        if not album_id:
            unavailable += 1
            continue
        items.append((short.id, album_id))

    if not items:
        return "Не нашлось доступных треков."

    if new_name:
        dst, created = get_or_create_playlist(client, new_name)
        if str(dst.kind) == str(src.kind):
            return "Исходный и целевой плейлист совпадают."
    else:
        dst = get_playlist(client, dst_kind)
        created = False

    added, dup = add_tracks(client, dst, items, progress)

    text = f"«{src.title}» → «{dst.title}»" + (" (плейлист создан)" if created else "") + "\n"
    if added:
        text += f"Добавлено треков: {added}"
    else:
        text += "Новых треков нет, плейлисты уже совпадают."
    if dup:
        text += f"\nУже были: {dup}"
    if unavailable:
        text += f"\nПропущено (недоступны): {unavailable}"
    return text


# ---------- Telegram-диалог ----------

async def only_owner(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Все апдейты не от разрешённых ID отбрасываются до любых обработчиков."""
    user = update.effective_user
    if not user or user.id not in OWNER_IDS:
        raise ApplicationHandlerStop


async def safe_edit(msg, text: str):
    try:
        await msg.edit_text(text)
    except Exception:
        pass


def playlist_rows(playlists: dict, prefix: str, exclude=None):
    return [
        [InlineKeyboardButton(title or "Без названия", callback_data=f"{prefix}:{pk}")]
        for pk, title in list(playlists.items())[:MAX_PLAYLIST_BUTTONS + 1]
        if pk != exclude
    ][:MAX_PLAYLIST_BUTTONS]


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    context.user_data.clear()
    await update.message.reply_text("Что делаем?", reply_markup=KIND_KEYBOARD)
    return KIND


async def to_menu(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Кнопка «В главное меню»: работает из любого шага, в том числе после засыпания сервиса."""
    query = update.callback_query
    await query.answer()
    context.user_data.clear()
    await query.edit_message_text("Что делаем?", reply_markup=KIND_KEYBOARD)
    return KIND


async def got_kind(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    kind = query.data.split(":", 1)[1]
    ud = context.user_data
    ud.clear()
    ud["kind"] = kind

    try:
        playlists = await asyncio.to_thread(list_playlists, ym_token(update.effective_user.id))
    except Exception as e:
        logging.exception("playlists failed")
        await query.edit_message_text(
            f"Не получилось получить плейлисты: {e}", reply_markup=BACK_KEYBOARD
        )
        return KIND

    ud["playlists"] = {str(k): t for k, t in playlists}

    if kind == "copy":
        rows = playlist_rows(ud["playlists"], "src")
        rows.append([BACK_BUTTON])
        await query.edit_message_text("Откуда копировать?", reply_markup=InlineKeyboardMarkup(rows))
    else:
        rows = playlist_rows(ud["playlists"], "pl")
        rows.append([InlineKeyboardButton("➕ Создать новый плейлист", callback_data="pl:new")])
        rows.append([BACK_BUTTON])
        await query.edit_message_text("В какой плейлист добавить?", reply_markup=InlineKeyboardMarkup(rows))
    return PLAYLIST


async def got_source(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Шаг копирования: выбран исходный плейлист, теперь выбираем целевой."""
    query = update.callback_query
    await query.answer()
    ud = context.user_data
    src = query.data.split(":", 1)[1]
    playlists = ud.get("playlists")
    if not playlists or ud.get("kind") != "copy":
        await query.edit_message_text("Диалог сбросился.", reply_markup=BACK_KEYBOARD)
        return KIND

    ud["src_kind"] = src
    rows = playlist_rows(playlists, "pl", exclude=src)
    rows.append([InlineKeyboardButton("➕ Создать новый плейлист", callback_data="pl:new")])
    rows.append([BACK_BUTTON])
    await query.edit_message_text(
        f"Откуда: {playlists.get(src, 'плейлист')}\nКуда копировать?",
        reply_markup=InlineKeyboardMarkup(rows),
    )
    return PLAYLIST


def title_prompt(kind: str) -> str:
    what = "альбома" if kind == "album" else "трека"
    return f"Название {what}, как в Яндекс.Музыке:"


async def do_copy(update: Update, context: ContextTypes.DEFAULT_TYPE, msg, dst_kind, new_name):
    ud = context.user_data
    loop = asyncio.get_running_loop()

    def progress(text: str):
        asyncio.run_coroutine_threadsafe(safe_edit(msg, text), loop)

    try:
        result = await asyncio.to_thread(
            copy_job,
            ym_token(update.effective_user.id),
            ud["src_kind"],
            dst_kind,
            new_name,
            progress,
        )
    except Exception as e:
        logging.exception("copy failed")
        result = f"Ошибка: {e}"
    await safe_edit(msg, result)
    await update.effective_chat.send_message("Что дальше?", reply_markup=KIND_KEYBOARD)
    return KIND


async def got_playlist(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    ud = context.user_data
    value = query.data.split(":", 1)[1]

    if value == "new":
        await query.edit_message_text("Напиши название нового плейлиста:", reply_markup=BACK_KEYBOARD)
        return NEWNAME

    if ud.get("kind") == "copy":
        if "src_kind" not in ud:
            await query.edit_message_text("Диалог сбросился.", reply_markup=BACK_KEYBOARD)
            return KIND
        await query.edit_message_text("Копирую, это может занять несколько минут...")
        return await do_copy(update, context, query.message, value, None)

    ud["playlist_kind"] = value
    name = ud.get("playlists", {}).get(value, "плейлист")
    await query.edit_message_text(
        f"Плейлист: {name}\n{title_prompt(ud['kind'])}",
        reply_markup=BACK_KEYBOARD,
    )
    return TITLE


async def got_newname(update: Update, context: ContextTypes.DEFAULT_TYPE):
    ud = context.user_data
    ud["new_name"] = update.message.text.strip()

    if ud.get("kind") == "copy":
        if "src_kind" not in ud:
            await update.message.reply_text("Диалог сбросился.", reply_markup=BACK_KEYBOARD)
            return KIND
        msg = await update.message.reply_text("Копирую, это может занять несколько минут...")
        return await do_copy(update, context, msg, None, ud["new_name"])

    await update.message.reply_text(title_prompt(ud["kind"]), reply_markup=BACK_KEYBOARD)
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
    await update.effective_chat.send_message("Что дальше?", reply_markup=KIND_KEYBOARD)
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
            PLAYLIST: [
                CallbackQueryHandler(got_source, pattern="^src:"),
                CallbackQueryHandler(got_playlist, pattern="^pl:"),
            ],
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
