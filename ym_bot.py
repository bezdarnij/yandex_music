"""
Telegram-бот (только для владельцев): добавляет сингл или альбом из Яндекс.Музыки в плейлист,
копирует плейлисты и создаёт версии плейлистов без цензуры по базе FckCensorData.
При добавлении сингла или альбома можно выбрать конкретный вариант из результатов поиска.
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
import json
import logging
import os
import time
import urllib.request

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
        raise RuntimeError(f"Для твоего ID ({user_id}) не задан токен Яндекс.Музыки")
    return token


WEBHOOK_SECRET = os.environ["WEBHOOK_SECRET"]
BASE_URL = os.environ.get("RENDER_EXTERNAL_URL") or os.environ["WEBHOOK_BASE_URL"]
PORT = int(os.environ.get("PORT", "10000"))

KIND, PLAYLIST, NEWNAME, TITLE, CHOOSE = range(5)
MAX_PLAYLIST_BUTTONS = 40
MAX_RESULTS = 8
KIND_PATTERN = "^kind:(track|album|copy|uncensor)$"

BACK_BUTTON = InlineKeyboardButton("⬅️ В главное меню", callback_data="menu")
BACK_KEYBOARD = InlineKeyboardMarkup([[BACK_BUTTON]])

KIND_KEYBOARD = InlineKeyboardMarkup(
    [
        [
            InlineKeyboardButton("Сингл", callback_data="kind:track"),
            InlineKeyboardButton("Альбом", callback_data="kind:album"),
        ],
        [
            InlineKeyboardButton("📋 Копировать плейлист", callback_data="kind:copy"),
            InlineKeyboardButton("🔓 Плейлист без цензуры", callback_data="kind:uncensor"),
        ],
    ]
)


# ---------- Локальная база замен треков (FckCensorData) ----------
CENSOR_MAP = {}

def load_censor_map():
    """Загружает маппинг цензурных треков в нецензурные из открытой базы GitHub."""
    global CENSOR_MAP
    try:
        url = "https://raw.githubusercontent.com/Hazzz895/FckCensorData/main/list_v2.json"
        with urllib.request.urlopen(url, timeout=15) as response:
            data = json.loads(response.read().decode('utf-8'))
        
        new_map = {}
        skipped_types = {}
        for source in data.get("sources", []):
            for storage in source.get("tracksStorages", []):
                tracks = storage.get("tracks", {})
                for censored_id, uncensored_id in tracks.items():
                    # Принимаем и int, и строку с числом (исправляем главную причину пустой базы)
                    if isinstance(uncensored_id, int):
                        new_map[str(censored_id)] = uncensored_id
                    elif isinstance(uncensored_id, str) and uncensored_id.isdigit():
                        new_map[str(censored_id)] = int(uncensored_id)
                    else:
                        t = type(uncensored_id).__name__
                        skipped_types[t] = skipped_types.get(t, 0) + 1
        
        CENSOR_MAP = new_map
        logging.info(f"✅ Загружено {len(CENSOR_MAP)} замен треков из базы FckCensorData.")
        if skipped_types:
            logging.info(f"⚠️ Пропущено записей другого формата: {skipped_types}")
        
        # Показываем пару примеров для отладки в логах Render
        sample = list(CENSOR_MAP.items())[:3]
        logging.info(f"📋 Примеры из базы: {sample}")
        
    except Exception as e:
        logging.error(f"⚠️ Не удалось загрузить базу замен треков: {e}")
        CENSOR_MAP = {}

# ---------- Яндекс.Музыка (синхронно, вызывается через to_thread) ----------

def is_explicit(obj) -> bool:
    return getattr(obj, "content_warning", None) == "explicit"


def short_info(short):
    """Возвращает (id трека, id альбома, доступность) для элемента плейлиста.
    Работает и с TrackShort (у него нет available), и с полным Track.
    available: True / False / None, если Яндекс не сообщил."""
    track_id = getattr(short, "id", None)
    available = getattr(short, "available", None)
    album_id = getattr(short, "album_id", None)
    track = getattr(short, "track", None)

    if track is None and getattr(short, "albums", None):
        track = short  # это уже полный Track
    if track is None and (available is None or not album_id) and hasattr(short, "fetch_track"):
        try:
            track = short.fetch_track()
        except Exception:
            track = None

    if track is not None:
        if available is None:
            available = getattr(track, "available", None)
        if not album_id and getattr(track, "albums", None):
            album_id = track.albums[0].id
    return track_id, album_id, available


def names(artists) -> str:
    return ", ".join(a.name for a in (artists or []) if a.name) or "Неизвестный исполнитель"


def search_candidates(token: str, kind: str, query: str):
    """Ищет в Яндекс.Музыке и возвращает список вариантов для выбора, в порядке выдачи Яндекса."""
    client = Client(token).init()
    cands = []

    if kind == "album":
        res = client.search(query, type_="album")
        albums = res.albums.results if res and res.albums and res.albums.results else []
        for a in albums[:MAX_RESULTS]:
            label = f"{names(a.artists)} — {a.title}"
            if a.year:
                label += f" ({a.year})"
            if is_explicit(a):
                label += " 🅴"
            cands.append({"id": a.id, "album_id": None, "label": label})
    else:
        res = client.search(query, type_="track")
        tracks = res.tracks.results if res and res.tracks and res.tracks.results else []
        for t in tracks[: MAX_RESULTS * 2]:
            if not t.available or not t.albums:
                continue
            label = f"{names(t.artists)} — {t.title}"
            if is_explicit(t):
                label += " 🅴"
            album_title = t.albums[0].title
            if album_title and album_title != t.title:
                label += f" · {album_title}"
            cands.append({"id": t.id, "album_id": t.albums[0].id, "label": label})
            if len(cands) >= MAX_RESULTS:
                break

    return cands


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
            progress(f"Добавляю в плейлист: {added}/{len(items)}")
        time.sleep(0.3)  # чтобы не словить ограничение
    return added, skipped


def run_job(token: str, kind: str, cand: dict, playlist_kind, new_name) -> str:
    """Добавляет выбранный вариант (трек или альбом целиком) в плейлист."""
    client = Client(token).init()

    if kind == "album":
        full = client.albums_with_tracks(cand["id"])
        if not full:
            return "Альбом не найден."
        items = [
            (t.id, full.id)
            for volume in (full.volumes or [])
            for t in volume
            if t.available
        ]
        label = f"Альбом: {cand['label']}"
    else:
        items = [(cand["id"], cand["album_id"])]
        label = f"Трек: {cand['label']}"

    if not items:
        return "В выбранном нет доступных треков."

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
    """Копирует все треки из исходного плейлиста в целевой."""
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
        track_id, album_id, available = short_info(short)
        if available is False or not album_id:
            unavailable += 1
            continue
        items.append((track_id, album_id))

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


def uncensor_job(token: str, src_kind, progress=None) -> str:
    """Создаёт копию плейлиста с заменой треков по базе FckCensorData."""
    client = Client(token).init()
    src = get_playlist(client, src_kind)
    shorts = src.fetch_tracks() or []
    if not shorts:
        return "В исходном плейлисте нет треков."

    logging.info(f"🔍 uncensor_job: в плейлисте {len(shorts)} треков, в базе {len(CENSOR_MAP)} замен")

    items = []
    replaced = already = unchanged = skipped = not_found = 0

    for i, short in enumerate(shorts, 1):
        track_id, album_id, available = short_info(short)
        if available is False:
            skipped += 1
            continue

        track_id_str = str(track_id)
        chosen_id = track_id
        chosen_album_id = album_id

        if track_id_str in CENSOR_MAP:
            uncensored_id = CENSOR_MAP[track_id_str]
            try:
                # API принимает и int, и str, но надёжнее привести к int
                found_tracks = client.tracks([int(uncensored_id)])
                if found_tracks and len(found_tracks) > 0:
                    alt = found_tracks[0]
                    # alt.available может быть None — считаем это "доступен", главное, чтобы не было False
                    alt_available = getattr(alt, "available", None)
                    alt_albums = getattr(alt, "albums", None) or []
                    
                    if alt_available is not False and alt_albums:
                        chosen_id = alt.id
                        chosen_album_id = alt_albums[0].id
                        replaced += 1
                        logging.info(f"✅ [{i}] {track_id} → {alt.id} ({getattr(alt, 'title', '?')})")
                    else:
                        not_found += 1
                        logging.info(f"⚠️ [{i}] трек {uncensored_id} недоступен или без альбома (available={alt_available})")
                else:
                    not_found += 1
                    logging.info(f"⚠️ [{i}] трек {uncensored_id} не найден в API")
            except Exception as e:
                not_found += 1
                logging.warning(f"⚠️ [{i}] ошибка при запросе {uncensored_id}: {e}")
            
            time.sleep(0.2)  # Небольшая задержка, чтобы не превысить лимиты API
        else:
            unchanged += 1

        if chosen_album_id:
            items.append((chosen_id, chosen_album_id))
        else:
            skipped += 1

        if progress and i % 20 == 0:
            progress(f"Обрабатываю треки: {i}/{len(shorts)} (заменено: {replaced})")

    logging.info(f"📊 Итог: заменено={replaced}, без замены={unchanged}, не найдено={not_found}, пропущено={skipped}, к добавлению={len(items)}")

    if not items:
        return "Не нашлось доступных треков для добавления."

    new_name = f"{src.title} (без цензуры)"
    dst, created = get_or_create_playlist(client, new_name)
    
    # Защита от копирования в себя же
    if str(dst.kind) == str(src.kind):
        return "Исходный и целевой плейлист совпадают. Переименуйте исходный плейлист."

    added, dup = add_tracks(client, dst, items, progress)

    text = f"«{src.title}» → «{dst.title}»" + (" (создан)" if created else " (обновлён)") + "\n"
    text += f"Добавлено треков: {added}"
    if dup:
        text += f", уже были: {dup}"
    text += f"\n✅ Заменено на версию без цензуры: {replaced}"
    text += f"\n➖ Оставлено как есть (нет в базе): {unchanged}"
    if not_found:
        text += f"\n⚠️ Было в базе, но не найдено/недоступно в Я.Музыке: {not_found}"
    if skipped:
        text += f"\n⚠️ Пропущено (недоступны/ошибка): {skipped}"
    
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

    if kind == "uncensor":
        rows = playlist_rows(ud["playlists"], "uncensor_src")
        rows.append([BACK_BUTTON])
        await query.edit_message_text(
            "Выберите плейлист, чтобы создать его копию без цензуры:", 
            reply_markup=InlineKeyboardMarkup(rows)
        )
    elif kind == "copy":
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


async def do_uncensor(update: Update, context: ContextTypes.DEFAULT_TYPE, msg, src_kind):
    ud = context.user_data
    loop = asyncio.get_running_loop()

    def progress(text: str):
        asyncio.run_coroutine_threadsafe(safe_edit(msg, text), loop)

    try:
        result = await asyncio.to_thread(
            uncensor_job,
            ym_token(update.effective_user.id),
            src_kind,
            progress,
        )
    except Exception as e:
        logging.exception("uncensor failed")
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

    # Обработка выбора исходного плейлиста для режима "без цензуры"
    if query.data.startswith("uncensor_src:"):
        if "playlists" not in ud:
            await query.edit_message_text("Диалог сбросился.", reply_markup=BACK_KEYBOARD)
            return KIND
        src_name = ud["playlists"].get(value, "плейлист")
        await query.edit_message_text(
            f"Плейлист: {src_name}\nСоздаю копию без цензуры, это займёт пару минут..."
        )
        return await do_uncensor(update, context, query.message, value)

    # Обработка обычного копирования
    if ud.get("kind") == "copy":
        if "src_kind" not in ud:
            await query.edit_message_text("Диалог сбросился.", reply_markup=BACK_KEYBOARD)
            return KIND
        await query.edit_message_text("Копирую, это может занять несколько минут...")
        return await do_copy(update, context, query.message, value, None)

    # Обработка добавления трека/альбома
    ud["playlist_kind"] = value
    name = ud.get("playlists", {}).get(value, "плейлист")
    await query.edit_message_text(
        f"Плейлист: {name}\n{title_prompt(ud['kind'])}",
        reply_markup=BACK_KEYBOARD,
    )
    return TITLE


def title_prompt(kind: str) -> str:
    what = "альбома" if kind == "album" else "трека"
    return (
        f"Название {what}, как в Яндекс.Музыке. "
        "Можно вместе с исполнителем, так найдётся точнее:"
    )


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
    """Ищет по введённому названию и показывает варианты кнопками. Работает и как повторный поиск."""
    ud = context.user_data
    if "kind" not in ud:
        await update.message.reply_text("Диалог сбросился.", reply_markup=BACK_KEYBOARD)
        return KIND

    msg = await update.message.reply_text("Ищу...")
    try:
        cands = await asyncio.to_thread(
            search_candidates, ym_token(update.effective_user.id), ud["kind"], update.message.text.strip()
        )
    except Exception as e:
        logging.exception("search failed")
        await msg.edit_text(f"Ошибка поиска: {e}", reply_markup=BACK_KEYBOARD)
        return TITLE

    if not cands:
        await msg.edit_text(
            "Ничего не нашлось. Напиши название ещё раз, можно вместе с исполнителем.",
            reply_markup=BACK_KEYBOARD,
        )
        return TITLE

    ud["cands"] = cands
    rows = [
        [InlineKeyboardButton(c["label"][:60], callback_data=f"c:{i}")]
        for i, c in enumerate(cands)
    ]
    rows.append([BACK_BUTTON])
    await msg.edit_text(
        "Выбери нужный вариант. Если его нет, напиши название ещё раз, можно вместе с исполнителем:",
        reply_markup=InlineKeyboardMarkup(rows),
    )
    return CHOOSE


async def got_choice(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    ud = context.user_data
    cands = ud.get("cands")
    idx = int(query.data.split(":", 1)[1])
    if not cands or idx >= len(cands) or "kind" not in ud:
        await query.edit_message_text("Диалог сбросился.", reply_markup=BACK_KEYBOARD)
        return KIND

    await query.edit_message_text("Добавляю...")
    try:
        result = await asyncio.to_thread(
            run_job,
            ym_token(update.effective_user.id),
            ud["kind"],
            cands[idx],
            ud.get("playlist_kind"),
            ud.get("new_name"),
        )
    except Exception as e:
        logging.exception("job failed")
        result = f"Ошибка: {e}"
    await safe_edit(query.message, result)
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
    # Загружаем базу замен при старте приложения
    load_censor_map()
    
    app = Application.builder().token(BOT_TOKEN).build()
    app.add_handler(TypeHandler(Update, only_owner), group=-1)

    conv = ConversationHandler(
        entry_points=[
            CommandHandler("start", start),
            CallbackQueryHandler(got_kind, pattern=KIND_PATTERN),
            CallbackQueryHandler(to_menu, pattern="^menu$"),
        ],
        states={
            KIND: [CallbackQueryHandler(got_kind, pattern=KIND_PATTERN)],
            PLAYLIST: [
                CallbackQueryHandler(got_source, pattern="^src:"),
                CallbackQueryHandler(got_playlist, pattern="^(pl:|uncensor_src:)"),
            ],
            NEWNAME: [MessageHandler(filters.TEXT & ~filters.COMMAND, got_newname)],
            TITLE: [MessageHandler(filters.TEXT & ~filters.COMMAND, got_title)],
            CHOOSE: [
                CallbackQueryHandler(got_choice, pattern=r"^c:\d+$"),
                MessageHandler(filters.TEXT & ~filters.COMMAND, got_title),
            ],
        },
        fallbacks=[
            CallbackQueryHandler(to_menu, pattern="^menu$"),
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
