"""
Telegram-бот для Яндекс.Музыки с функцией "Плейлист без цензуры" по базе FckCensorData.
"""
import asyncio
import json
import logging
import mimetypes
import os
import re
import time
import urllib.request
import requests
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import (
    Application, ApplicationHandlerStop, CallbackQueryHandler, CommandHandler,
    ContextTypes, ConversationHandler, MessageHandler, TypeHandler, filters,
)
from yandex_music import Client

logging.basicConfig(level=logging.INFO)
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)

BOT_TOKEN = os.environ["BOT_TOKEN"]
YM_TOKEN = os.environ.get("YM_TOKEN")
OWNER_IDS = {int(x) for x in os.environ["OWNER_IDS"].replace(" ", "").split(",") if x}

def ym_token(user_id: int) -> str:
    token = os.environ.get(f"YM_TOKEN_{user_id}") or YM_TOKEN
    if not token:
        raise RuntimeError(f"Для твоего ID ({user_id}) не задан токен Яндекс.Музыки")
    return token

WEBHOOK_SECRET = os.environ["WEBHOOK_SECRET"]
BASE_URL = os.environ.get("RENDER_EXTERNAL_URL") or os.environ["WEBHOOK_BASE_URL"]
PORT = int(os.environ.get("PORT", "10000"))

KIND, PLAYLIST, NEWNAME, TITLE, CHOOSE, UPLOAD = range(6)
MAX_UPLOAD_BYTES = 20 * 1024 * 1024
UPLOAD_PROMPT = "Плейлист: {name}\nПришли mp3-файл (до 20 МБ)."
MAX_PLAYLIST_BUTTONS = 40
MAX_RESULTS = 8
KIND_PATTERN = "^kind:(track|album|copy|uncensor|upload)$"

BACK_BUTTON = InlineKeyboardButton("⬅️ В главное меню", callback_data="menu")
BACK_KEYBOARD = InlineKeyboardMarkup([[BACK_BUTTON]])
KIND_KEYBOARD = InlineKeyboardMarkup([
    [InlineKeyboardButton("Сингл", callback_data="kind:track"),
     InlineKeyboardButton("Альбом", callback_data="kind:album")],
    [InlineKeyboardButton("📋 Копировать плейлист", callback_data="kind:copy"),
     InlineKeyboardButton("🔓 Плейлист без цензуры", callback_data="kind:uncensor")],
    [InlineKeyboardButton("🎵 Загрузить mp3", callback_data="kind:upload")],
])

# ========== 1. ЗАГРУЗКА БАЗЫ ЗАМЕН (ИСПРАВЛЕНО: читает и tracks, и trackIds) ==========
CENSOR_MAP = {}

def load_censor_map():
    """Загружает базу замен. Формирует прямые URL для скачивания файлов с GitHub."""
    global CENSOR_MAP
    try:
        url = "https://raw.githubusercontent.com/Hazzz895/FckCensorData/main/list_v2.json"
        with urllib.request.urlopen(url, timeout=15) as response:
            data = json.loads(response.read().decode('utf-8'))
        
        new_map = {}
        for source in data.get("sources", []):
            for storage in source.get("tracksStorages", []):
                url_template = storage.get("urlTemplate", "")
                if not url_template:
                    continue
                
                # 1. Обрабатываем словарь tracks (явные замены)
                for censored_id, value in storage.get("tracks", {}).items():
                    uncensored_id_str = ""
                    if isinstance(value, int):
                        uncensored_id_str = str(value)
                    elif isinstance(value, str):
                        uncensored_id_str = value.strip()
                    elif isinstance(value, dict) and "url" in value:
                        raw_url = value["url"]
                        if raw_url and not raw_url.startswith("http"):
                            raw_url = "https://" + raw_url
                        if not raw_url.lower().endswith(('.lrc', '.txt')):
                            new_map[str(censored_id)] = raw_url
                        continue
                    else:
                        continue
                    
                    if not uncensored_id_str:
                        continue
                    
                    final_url = url_template.replace("%%", uncensored_id_str)
                    if not final_url.startswith("http"):
                        final_url = "https://" + final_url
                    
                    if final_url.lower().endswith(('.lrc', '.txt')):
                        continue
                    
                    new_map[str(censored_id)] = final_url
                
                # 2. ВАЖНО: Обрабатываем массив trackIds (здесь 99% всех замен!)
                for item in storage.get("trackIds", []):
                    if isinstance(item, dict):
                        censored_id = str(item.get("id", ""))
                    else:
                        censored_id = str(item)
                    
                    if censored_id and censored_id not in new_map:
                        final_url = url_template.replace("%%", censored_id)
                        if not final_url.startswith("http"):
                            final_url = "https://" + final_url
                        new_map[censored_id] = final_url
                        
        CENSOR_MAP = new_map
        logging.info(f"✅ Загружено {len(CENSOR_MAP)} замен треков из базы FckCensorData.")
    except Exception as e:
        logging.error(f"⚠️ Не удалось загрузить базу замен треков: {e}")
        CENSOR_MAP = {}

# ========== 2. ЗАГРУЗКА ФАЙЛА КАК UGC С УСТАНОВКОЙ МЕТАДАННЫХ ==========
def upload_raw_file(token: str, playlist_kind: str, filename: str, data: bytes, title: str, artist: str, mime: str = "audio/mpeg") -> str:
    """Загружает файл в Яндекс как UGC с правильным MIME-типом."""
    client = Client(token).init()
    uid = str(client.me.account.uid)
    
    r = requests.post(
        "https://api.music.yandex.ru/loader/upload-url",
        params={"uid": uid, "playlist-id": f"{uid}:{playlist_kind}", "path": filename},
        headers={"Authorization": f"OAuth {token}"},
        timeout=60,
    )
    r.raise_for_status()
    result = r.json()
    
    post_target = result.get("post-target")
    ugc_track_id = result.get("ugc-track-id")
    
    if not post_target or not ugc_track_id:
        raise RuntimeError("Яндекс не дал адрес для загрузки")
    
    # Отправляем файл с правильным MIME-типом
    r = requests.post(
        post_target,
        files={"file": (filename, data, mime)},
        headers={"Origin": "https://music.yandex.ru", "Referer": "https://music.yandex.ru/"},
        timeout=180,
    )
    if not r.ok:
        raise RuntimeError(f"Яндекс не принял файл (код {r.status_code}): {r.text[:200]}")
    
    # Ждём индексации файла
    time.sleep(1.5)
    
    try:
        resp = requests.post(
            f"https://api.music.yandex.ru/ugc/tracks/{ugc_track_id}/change",
            json={"title": title, "artist": artist},
            headers={"Authorization": f"OAuth {token}", "Content-Type": "application/json"},
            timeout=30,
        )
        if not resp.ok:
            logging.warning(f"Не удалось установить метаданные для {ugc_track_id}: {resp.text[:100]}")
    except Exception as e:
        logging.warning(f"Ошибка при установке метаданных UGC: {e}")
    
    return str(ugc_track_id)

# ========== 3. ВСПОМОГАТЕЛЬНЫЕ ФУНКЦИИ ==========
def short_info(short):
    track_id = getattr(short, "id", None)
    available = getattr(short, "available", None)
    album_id = getattr(short, "album_id", None)
    track = getattr(short, "track", None)
    if track is None and getattr(short, "albums", None):
        track = short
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
    client = Client(token).init()
    cands = []
    if kind == "album":
        res = client.search(query, type_="album")
        albums = res.albums.results if res and res.albums and res.albums.results else []
        for a in albums[:MAX_RESULTS]:
            label = f"{names(a.artists)} — {a.title}"
            if a.year: label += f" ({a.year})"
            cands.append({"id": a.id, "album_id": None, "label": label})
    else:
        res = client.search(query, type_="track")
        tracks = res.tracks.results if res and res.tracks and res.tracks.results else []
        for t in tracks[: MAX_RESULTS * 2]:
            if not t.available or not t.albums: continue
            label = f"{names(t.artists)} — {t.title}"
            album_title = t.albums[0].title
            if album_title and album_title != t.title: label += f" · {album_title}"
            cands.append({"id": t.id, "album_id": t.albums[0].id, "label": label})
            if len(cands) >= MAX_RESULTS: break
    return cands

def list_playlists(token: str):
    client = Client(token).init()
    return [(p.kind, p.title) for p in client.users_playlists_list()]

def get_or_create_playlist(client: Client, name: str):
    for p in client.users_playlists_list():
        if (p.title or "").strip().lower() == name.strip().lower():
            return p, False
    return client.users_playlists_create(name, visibility="private"), True

def get_playlist(client: Client, kind):
    res = client.users_playlists(kind)
    return res[0] if isinstance(res, list) else res

def refresh(client: Client, playlist):
    res = client.users_playlists(playlist.kind)
    return res[0] if isinstance(res, list) else res

def set_playlist_tracks(client: Client, playlist, items, progress=None):
    """Полностью заменяет треки в плейлисте, сохраняя порядок (через change-relative)."""
    uid = str(client.me.account.uid)
    
    # 1. Очищаем плейлист от старых треков
    current_tracks = playlist.fetch_tracks() or []
    if current_tracks:
        diff_delete = [{
            "op": "delete",
            "from": 0,
            "to": len(current_tracks),
            "tracks": [
                {"id": str(t.id), "albumId": str(t.album_id)} if getattr(t, 'album_id', None) else {"id": str(t.id)}
                for t in current_tracks
            ]
        }]
        requests.post(
            f"https://api.music.yandex.ru/users/{uid}/playlists/{playlist.kind}/change-relative",
            data={"diff": json.dumps(diff_delete), "revision": playlist.revision},
            headers={"Authorization": f"OAuth {client.token}"},
            timeout=30,
        )
        playlist = refresh(client, playlist)

    if not items:
        return 0, 0

    # 2. Вставляем новые треки строго по порядку пачками по 200
    added = 0
    batch_size = 200
    for i in range(0, len(items), batch_size):
        batch = items[i:i + batch_size]
        tracks_payload = []
        for track_id, album_id in batch:
            track_obj = {"id": str(track_id)}
            if album_id:
                track_obj["albumId"] = str(album_id)
            tracks_payload.append(track_obj)
            
        diff_insert = [{"op": "insert", "at": i, "tracks": tracks_payload}]
        
        resp = requests.post(
            f"https://api.music.yandex.ru/users/{uid}/playlists/{playlist.kind}/change-relative",
            data={"diff": json.dumps(diff_insert), "revision": playlist.revision},
            headers={"Authorization": f"OAuth {client.token}"},
            timeout=30,
        )
        if resp.ok:
            added += len(batch)
            playlist = refresh(client, playlist)
        else:
            logging.error(f"Ошибка при вставке пачки треков: {resp.text[:100]}")
            
        if progress and i % 400 == 0:
            progress(f"Расставляю треки: {min(i + batch_size, len(items))} из {len(items)}")
            
    return added, 0

def upload_mp3(token: str, playlist_kind, name: str, data: bytes) -> str:
    client = Client(token).init()
    uid = str(client.me.account.uid)
    r = requests.post(
        "https://api.music.yandex.ru/loader/upload-url",
        params={"uid": uid, "playlist-id": f"{uid}:{playlist_kind}", "path": name},
        headers={"Authorization": f"OAuth {token}"},
        timeout=60,
    )
    r.raise_for_status()
    post_target = r.json()["post-target"]
    mime = mimetypes.guess_type(name)[0] or "audio/mpeg"
    r = requests.post(
        post_target,
        files={"file": (name, data, mime)},
        headers={"Origin": "https://music.yandex.ru", "Referer": "https://music.yandex.ru/"},
        timeout=180,
    )
    if not r.ok:
        raise RuntimeError(f"Яндекс не принял файл (код {r.status_code})")
    return "ok"

# ========== 4. ОСНОВНАЯ ЛОГИКА: ПЛЕЙЛИСТ БЕЗ ЦЕНЗУРЫ ==========
def uncensor_job(token: str, src_kind, progress=None) -> str:
    """Последовательно обрабатывает каждый трек: если есть в базе — скачивает и загружает, если нет — добавляет оригинал."""
    client = Client(token).init()
    src = get_playlist(client, src_kind)
    shorts = src.fetch_tracks() or []
    
    if not shorts:
        return "В исходном плейлисте нет треков."
    
    new_name = f"{src.title} (без цензуры)"
    dst, created = get_or_create_playlist(client, new_name)
    
    if str(dst.kind) == str(src.kind):
        return "Исходный и целевой плейлист совпадают. Переименуйте исходный плейлист."
    
    # Очищаем плейлист, если он уже существовал
    current_tracks = dst.fetch_tracks() or []
    if current_tracks:
        uid = str(client.me.account.uid)
        diff_delete = [{
            "op": "delete",
            "from": 0,
            "to": len(current_tracks),
            "tracks": [
                {"id": str(t.id), "albumId": str(t.album_id)} if getattr(t, 'album_id', None) else {"id": str(t.id)}
                for t in current_tracks
            ]
        }]
        requests.post(
            f"https://api.music.yandex.ru/users/{uid}/playlists/{dst.kind}/change-relative",
            data={"diff": json.dumps(diff_delete), "revision": dst.revision},
            headers={"Authorization": f"OAuth {token}"},
            timeout=30,
        )
        dst = refresh(client, dst)
    
    added = 0
    replaced = 0
    unchanged = 0
    skipped = 0
    failed = 0
    uid = str(client.me.account.uid)
    
    # Последовательно обрабатываем каждый трек
    for i, short in enumerate(shorts, 1):
        track_id, album_id, available = short_info(short)
        
        if available is False:
            skipped += 1
            continue
        
        track_id_str = str(track_id)
        
        if progress:
            progress(f"Обрабатываю трек {i}/{len(shorts)}")
        
        if track_id_str in CENSOR_MAP:
            github_url = CENSOR_MAP[track_id_str]
            
            # Получаем метаданные оригинального трека
            track = getattr(short, "track", None)
            if track is None and hasattr(short, "fetch_track"):
                try:
                    track = short.fetch_track()
                except Exception:
                    track = None
            
            orig_title = (track.title if track else "Без названия") or "Без названия"
            orig_artist = ", ".join(a.name for a in (track.artists if track else []) if a.name) or "Неизвестный исполнитель"
            
            try:
                # Скачиваем файл
                r = requests.get(github_url, timeout=60)
                r.raise_for_status()
                raw_data = r.content
                
                # === СТРОГАЯ ПРОВЕРКА АУДИОФАЙЛА ===
                # 1. Проверка минимального размера (реальный трек не может весить меньше 100 КБ)
                if len(raw_data) < 100000:
                    raise ValueError(f"Файл слишком маленький ({len(raw_data)} байт)")
                
                # 2. Проверка магических байтов (сигнатура формата)
                is_mp3 = raw_data.startswith(b'ID3') or raw_data.startswith(b'\xff\xfb') or raw_data.startswith(b'\xff\xfa') or raw_data.startswith(b'\xff\xf3') or raw_data.startswith(b'\xff\xf2')
                is_flac = raw_data.startswith(b'fLaC')
                is_ogg = raw_data.startswith(b'OggS')
                is_m4a = len(raw_data) >= 8 and raw_data[4:8] in (b'ftyp', b'moov')
                
                if not (is_mp3 or is_flac or is_ogg or is_m4a):
                    raise ValueError("Файл не является аудио (нет сигнатуры MP3/FLAC/OGG/M4A)")
                
                # 3. Определяем правильный MIME-тип и расширение
                if is_mp3:
                    mime = "audio/mpeg"
                    ext = ".mp3"
                elif is_flac:
                    mime = "audio/flac"
                    ext = ".flac"
                elif is_ogg:
                    mime = "audio/ogg"
                    ext = ".ogg"
                elif is_m4a:
                    mime = "audio/mp4"
                    ext = ".m4a"
                
                # Загружаем в Яндекс с правильным MIME-типом
                fake_filename = f"{track_id_str}_unc{ext}"
                new_track_id = upload_raw_file(token, dst.kind, fake_filename, raw_data, orig_title, orig_artist, mime)
                
                # Ждём, пока Яндекс полностью обработает файл
                time.sleep(2)
                
                # Сразу добавляем в плейлист (в конец, сохраняя порядок)
                diff_insert = [{"op": "insert", "at": dst.track_count, "tracks": [{"id": new_track_id}]}]
                requests.post(
                    f"https://api.music.yandex.ru/users/{uid}/playlists/{dst.kind}/change-relative",
                    data={"diff": json.dumps(diff_insert), "revision": dst.revision},
                    headers={"Authorization": f"OAuth {token}"},
                    timeout=30,
                )
                dst = refresh(client, dst)
                
                replaced += 1
                added += 1
                
            except Exception as e:
                logging.error(f"❌ Ошибка загрузки {track_id_str} ({orig_title}): {e}")
                # Если загрузка не удалась, добавляем оригинальный трек
                if album_id:
                    diff_insert = [{"op": "insert", "at": dst.track_count, "tracks": [{"id": track_id_str, "albumId": str(album_id)}]}]
                    requests.post(
                        f"https://api.music.yandex.ru/users/{uid}/playlists/{dst.kind}/change-relative",
                        data={"diff": json.dumps(diff_insert), "revision": dst.revision},
                        headers={"Authorization": f"OAuth {token}"},
                        timeout=30,
                    )
                    dst = refresh(client, dst)
                    unchanged += 1
                    added += 1
                else:
                    failed += 1
        else:
            # Трека нет в базе — добавляем оригинальный сразу
            if album_id:
                diff_insert = [{"op": "insert", "at": dst.track_count, "tracks": [{"id": track_id_str, "albumId": str(album_id)}]}]
                requests.post(
                    f"https://api.music.yandex.ru/users/{uid}/playlists/{dst.kind}/change-relative",
                    data={"diff": json.dumps(diff_insert), "revision": dst.revision},
                    headers={"Authorization": f"OAuth {token}"},
                    timeout=30,
                )
                dst = refresh(client, dst)
                unchanged += 1
                added += 1
            else:
                skipped += 1
        
        time.sleep(0.3)  # Пауза между треками
    
    text = f"«{src.title}» → «{dst.title}»" + (" (создан)" if created else " (обновлён)") + "\n"
    text += f"Добавлено треков: {added}"
    text += f"\n✅ Загружено из GitHub и заменено: {replaced}"
    text += f"\n➖ Оставлено как есть (нет в базе): {unchanged}"
    if skipped: text += f"\n⚠️ Пропущено (недоступны): {skipped}"
    if failed: text += f"\n❌ Не удалось добавить: {failed}"
    
    return text

def copy_job(token: str, src_kind, dst_kind, new_name, progress=None) -> str:
    client = Client(token).init()
    if not new_name and str(src_kind) == str(dst_kind):
        return "Исходный и целевой плейлист совпадают."
    src = get_playlist(client, src_kind)
    shorts = src.fetch_tracks() or []
    if not shorts: return "В исходном плейлисте нет треков."
    
    items = []
    unavailable = 0
    for short in shorts:
        track_id, album_id, available = short_info(short)
        if available is False or not album_id:
            unavailable += 1
            continue
        items.append((track_id, album_id))
        
    if not items: return "Не нашлось доступных треков."
    
    if new_name:
        dst, created = get_or_create_playlist(client, new_name)
        if str(dst.kind) == str(src.kind): return "Исходный и целевой плейлист совпадают."
    else:
        dst = get_playlist(client, dst_kind)
        created = False
        
    added, dup = set_playlist_tracks(client, dst, items, progress)
    text = f"«{src.title}» → «{dst.title}»" + (" (плейлист создан)" if created else "") + "\n"
    if added: text += f"Добавлено треков: {added}"
    else: text += "Новых треков нет, плейлисты уже совпадают."
    if dup: text += f"\nУже были: {dup}"
    if unavailable: text += f"\nПропущено (недоступны): {unavailable}"
    return text

def run_job(token: str, kind: str, cand: dict, playlist_kind, new_name) -> str:
    client = Client(token).init()
    if kind == "album":
        full = client.albums_with_tracks(cand["id"])
        if not full: return "Альбом не найден."
        items = [(t.id, full.id) for volume in (full.volumes or []) for t in volume if t.available]
        label = f"Альбом: {cand['label']}"
    else:
        items = [(cand["id"], cand["album_id"])]
        label = f"Трек: {cand['label']}"
    if not items: return "В выбранном нет доступных треков."
    
    if new_name:
        playlist = client.users_playlists_create(new_name, visibility="private")
        created = True
    else:
        playlist = get_playlist(client, playlist_kind)
        created = False
        
    added, skipped = set_playlist_tracks(client, playlist, items)
    text = f"{label}\nПлейлист «{playlist.title}»" + (" создан.\n" if created else ".\n")
    text += f"Добавлено треков: {added}"
    if skipped: text += f", уже были: {skipped}"
    return text

# ========== 5. TELEGRAM ДИАЛОГ ==========
async def only_owner(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    if not user or user.id not in OWNER_IDS:
        raise ApplicationHandlerStop

async def safe_edit(msg, text: str):
    try: await msg.edit_text(text)
    except Exception: pass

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
        await query.edit_message_text(f"Не получилось получить плейлисты: {e}", reply_markup=BACK_KEYBOARD)
        return KIND
    ud["playlists"] = {str(k): t for k, t in playlists}
    
    if kind == "uncensor":
        rows = playlist_rows(ud["playlists"], "uncensor_src")
        rows.append([BACK_BUTTON])
        await query.edit_message_text("Выберите плейлист для создания копии без цензуры:", reply_markup=InlineKeyboardMarkup(rows))
    elif kind == "copy":
        rows = playlist_rows(ud["playlists"], "src")
        rows.append([BACK_BUTTON])
        await query.edit_message_text("Откуда копировать?", reply_markup=InlineKeyboardMarkup(rows))
    else:
        rows = playlist_rows(ud["playlists"], "pl")
        rows.append([InlineKeyboardButton("➕ Создать новый плейлист", callback_data="pl:new")])
        rows.append([BACK_BUTTON])
        await query.edit_message_text("В какой плейлист загрузить?" if kind == "upload" else "В какой плейлист добавить?", reply_markup=InlineKeyboardMarkup(rows))
    return PLAYLIST

async def got_source(update: Update, context: ContextTypes.DEFAULT_TYPE):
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
    await query.edit_message_text(f"Откуда: {playlists.get(src, 'плейлист')}\nКуда копировать?", reply_markup=InlineKeyboardMarkup(rows))
    return PLAYLIST

async def do_copy(update: Update, context: ContextTypes.DEFAULT_TYPE, msg, dst_kind, new_name):
    ud = context.user_data
    loop = asyncio.get_running_loop()
    def progress(text: str): asyncio.run_coroutine_threadsafe(safe_edit(msg, text), loop)
    try:
        result = await asyncio.to_thread(copy_job, ym_token(update.effective_user.id), ud["src_kind"], dst_kind, new_name, progress)
    except Exception as e:
        logging.exception("copy failed")
        result = f"Ошибка: {e}"
    await safe_edit(msg, result)
    await update.effective_chat.send_message("Что дальше?", reply_markup=KIND_KEYBOARD)
    return KIND

async def do_uncensor(update: Update, context: ContextTypes.DEFAULT_TYPE, msg, src_kind):
    ud = context.user_data
    loop = asyncio.get_running_loop()
    def progress(text: str): asyncio.run_coroutine_threadsafe(safe_edit(msg, text), loop)
    try:
        result = await asyncio.to_thread(uncensor_job, ym_token(update.effective_user.id), src_kind, progress)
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
    if query.data.startswith("uncensor_src:"):
        if "playlists" not in ud:
            await query.edit_message_text("Диалог сбросился.", reply_markup=BACK_KEYBOARD)
            return KIND
        src_name = ud["playlists"].get(value, "плейлист")
        await query.edit_message_text(f"Плейлист: {src_name}\nСоздаю копию без цензуры, это займёт пару минут...")
        return await do_uncensor(update, context, query.message, value)
    if ud.get("kind") == "copy":
        if "src_kind" not in ud:
            await query.edit_message_text("Диалог сбросился.", reply_markup=BACK_KEYBOARD)
            return KIND
        await query.edit_message_text("Копирую, это может занять несколько минут...")
        return await do_copy(update, context, query.message, value, None)
    if ud.get("kind") == "upload":
        ud["playlist_kind"] = value
        name = ud.get("playlists", {}).get(value, "плейлист")
        ud["playlist_name"] = name
        await query.edit_message_text(UPLOAD_PROMPT.format(name=name), reply_markup=BACK_KEYBOARD)
        return UPLOAD
    ud["playlist_kind"] = value
    name = ud.get("playlists", {}).get(value, "плейлист")
    await query.edit_message_text(f"Плейлист: {name}\nНазвание трека или альбома:", reply_markup=BACK_KEYBOARD)
    return TITLE

async def got_title(update: Update, context: ContextTypes.DEFAULT_TYPE):
    ud = context.user_data
    if "kind" not in ud:
        await update.message.reply_text("Диалог сбросился.", reply_markup=BACK_KEYBOARD)
        return KIND
    msg = await update.message.reply_text("Ищу...")
    try:
        cands = await asyncio.to_thread(search_candidates, ym_token(update.effective_user.id), ud["kind"], update.message.text.strip())
    except Exception as e:
        logging.exception("search failed")
        await msg.edit_text(f"Ошибка поиска: {e}", reply_markup=BACK_KEYBOARD)
        return TITLE
    if not cands:
        await msg.edit_text("Ничего не нашлось. Напиши название ещё раз.", reply_markup=BACK_KEYBOARD)
        return TITLE
    ud["cands"] = cands
    rows = [[InlineKeyboardButton(c["label"][:60], callback_data=f"c:{i}")] for i, c in enumerate(cands)]
    rows.append([BACK_BUTTON])
    await msg.edit_text("Выбери нужный вариант:", reply_markup=InlineKeyboardMarkup(rows))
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
        result = await asyncio.to_thread(run_job, ym_token(update.effective_user.id), ud["kind"], cands[idx], ud.get("playlist_kind"), ud.get("new_name", ""))
    except Exception as e:
        logging.exception("job failed")
        result = f"Ошибка: {e}"
    await safe_edit(query.message, result)
    await update.effective_chat.send_message("Что дальше?", reply_markup=KIND_KEYBOARD)
    return KIND

async def got_file(update: Update, context: ContextTypes.DEFAULT_TYPE):
    ud = context.user_data
    msg = update.message
    if ud.get("kind") != "upload" or "playlist_kind" not in ud:
        await msg.reply_text("Диалог сбросился.", reply_markup=BACK_KEYBOARD)
        return KIND
    media = msg.audio or msg.document
    name = (getattr(media, "file_name", None) or " ").strip() or "track.mp3"
    if not re.search(r"\.(mp3|m4a|flac|ogg|wav|aac)$", name, re.I):
        name += ".mp3"
        
    if (media.file_size or 0) > MAX_UPLOAD_BYTES:
        await msg.reply_text(f"«{name}» больше 20 МБ.", reply_markup=BACK_KEYBOARD)
        return UPLOAD
        
    status = await msg.reply_text(f"Загружаю «{name}»...")
    try:
        tg_file = await media.get_file()
        data = bytes(await tg_file.download_as_bytearray())
        await asyncio.to_thread(upload_mp3, ym_token(update.effective_user.id), ud["playlist_kind"], name, data)
        text = f"✅ Загружено: {name}\nМожешь прислать следующий файл."
    except Exception as e:
        logging.exception("upload failed")
        text = f"Ошибка загрузки «{name}»: {e}"
    await status.edit_text(text, reply_markup=BACK_KEYBOARD)
    return UPLOAD

async def cancel(update: Update, context: ContextTypes.DEFAULT_TYPE):
    context.user_data.clear()
    await update.message.reply_text("Отменено. /start чтобы начать заново.")
    return ConversationHandler.END

async def stale(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.callback_query: await update.callback_query.answer()
    await update.effective_chat.send_message("Диалог сбросился. Нажми /start.")

def main():
    load_censor_map()
    app = Application.builder().token(BOT_TOKEN).build()
    app.add_handler(TypeHandler(Update, only_owner), group=-1)
    conv = ConversationHandler(
        entry_points=[CommandHandler("start", start), CallbackQueryHandler(got_kind, pattern=KIND_PATTERN), CallbackQueryHandler(to_menu, pattern="^menu$")],
        states={
            KIND: [CallbackQueryHandler(got_kind, pattern=KIND_PATTERN)],
            PLAYLIST: [CallbackQueryHandler(got_source, pattern="^src:"), CallbackQueryHandler(got_playlist, pattern="^(pl:|uncensor_src:)")],
            TITLE: [MessageHandler(filters.TEXT & ~filters.COMMAND, got_title)],
            CHOOSE: [CallbackQueryHandler(got_choice, pattern=r"^c:\d+$"), MessageHandler(filters.TEXT & ~filters.COMMAND, got_title)],
            UPLOAD: [MessageHandler(filters.AUDIO | filters.Document.AUDIO, got_file)],
        },
        fallbacks=[CallbackQueryHandler(to_menu, pattern="^menu$"), CommandHandler("cancel", cancel), CommandHandler("start", start)],
    )
    app.add_handler(conv)
    app.add_handler(CallbackQueryHandler(stale))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, stale))
    app.run_webhook(listen="0.0.0.0", port=PORT, url_path=WEBHOOK_SECRET, webhook_url=f"{BASE_URL}/{WEBHOOK_SECRET}", secret_token=WEBHOOK_SECRET)

# ВАЖНО: исправлена опечатка (было "if name == 'main':")
if __name__ == "__main__":
    main()
