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
import mimetypes
import os
import re
import time
import urllib.request
import requests
from io import BytesIO
from mutagen.id3 import ID3, TIT2, TPE1, APIC
from mutagen.mp3 import MP3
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
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)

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

KIND, PLAYLIST, NEWNAME, TITLE, CHOOSE, UPLOAD = range(6)
MAX_UPLOAD_BYTES = 20 * 1024 * 1024  # лимит Telegram на скачивание файлов ботом
UPLOAD_PROMPT = (
    "Плейлист: {name}\n"
    "Пришли mp3-файл (до 20 МБ). Можно присылать несколько файлов подряд."
)
MAX_PLAYLIST_BUTTONS = 40
MAX_RESULTS = 8
KIND_PATTERN = "^kind:(track|album|copy|uncensor|upload)$"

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
        [InlineKeyboardButton("🎵 Загрузить mp3", callback_data="kind:upload")],
    ]
)

# ---------- Локальная база замен треков (FckCensorData) ----------
# Теперь храним не просто маппинг ID, а полную информацию: URL, длительность
CENSOR_MAP = {}


def load_censor_map():
    """Загружает базу замен из GitHub с URL-адресами для скачивания."""
    global CENSOR_MAP
    try:
        url = "https://raw.githubusercontent.com/fcensor-data/FkCensorData/main/list_v2.json"
        with urllib.request.urlopen(url, timeout=15) as response:
            data = json.loads(response.read().decode("utf-8"))

        new_map = {}
        for source in data.get("sources", []):
            for storage in source.get("tracksStorages", []):
                url_template = storage.get("urlTemplate", "")

                # Обрабатываем явные записи в tracks
                for track_id, value in storage.get("tracks", {}).items():
                    if isinstance(value, dict):
                        raw_url = value.get("url", "")
                        if raw_url and not raw_url.startswith("http"):
                            raw_url = (
                                url_template.replace("%%", str(raw_url))
                                if url_template
                                else ""
                            )
                        duration_ms = value.get("durationMs")
                    else:
                        raw_url = value
                        if raw_url and not raw_url.startswith("http"):
                            raw_url = (
                                url_template.replace("%%", str(raw_url))
                                if url_template
                                else ""
                            )
                        duration_ms = None

                    if raw_url and raw_url.startswith("http"):
                        new_map[str(track_id)] = {
                            "url": raw_url
                            if raw_url.startswith("https")
                            else "https://" + raw_url,
                            "durationMs": duration_ms,
                        }

                # Обрабатываем trackIds (только ID, URL из шаблона)
                if url_template:
                    for item in storage.get("trackIds", []):
                        if isinstance(item, dict):
                            track_id = str(item.get("id", ""))
                            duration_ms = item.get("durationMs")
                        else:
                            track_id = str(item)
                            duration_ms = None

                        if track_id and track_id not in new_map:
                            url = url_template.replace("%%", track_id)
                            new_map[track_id] = {
                                "url": url
                                if url.startswith("https")
                                else "https://" + url,
                                "durationMs": duration_ms,
                            }

        CENSOR_MAP = new_map
        logging.info(f"✅ Загружено {len(CENSOR_MAP)} замен треков из базы FckCensorData.")
    except Exception as e:
        logging.error(f"⚠️ Не удалось загрузить базу замен треков: {e}")
        CENSOR_MAP = {}


# ---------- Кэш загруженных UGC ----------
# Чтобы не загружать один и тот же трек повторно
UGC_CACHE_FILE = "ugc_cache.json"


def load_ugc_cache() -> dict:
    """Загружает кэш уже загруженных UGC треков."""
    try:
        if os.path.exists(UGC_CACHE_FILE):
            with open(UGC_CACHE_FILE, "r", encoding="utf-8") as f:
                return json.load(f)
    except Exception as e:
        logging.error(f"Ошибка загрузки кэша UGC: {e}")
    return {}


def save_ugc_cache(cache: dict):
    """Сохраняет кэш загруженных UGC треков."""
    try:
        with open(UGC_CACHE_FILE, "w", encoding="utf-8") as f:
            json.dump(cache, f, ensure_ascii=False, indent=2)
    except Exception as e:
        logging.error(f"Ошибка сохранения кэша UGC: {e}")


# ---------- Скачивание и модификация ID3-тегов ----------
def download_track(url: str, timeout: int = 60) -> bytes:
    """Скачивает MP3-файл по URL."""
    r = requests.get(url, timeout=timeout)
    r.raise_for_status()
    return r.content


def download_cover(url: str, size: str = "800x800") -> bytes:
    """Скачивает и сжимает обложку до JPEG."""
    if not url:
        return None
    try:
        cover_url = url.replace("%%", size)
        if not cover_url.startswith("http"):
            cover_url = "https://" + cover_url
        r = requests.get(cover_url, timeout=30)
        r.raise_for_status()
        return r.content
    except Exception as e:
        logging.warning(f"Не удалось скачать обложку: {e}")
        return None


def tag_mp3(data: bytes, title: str, artist: str, cover_data: bytes = None) -> bytes:
    """Вшивает ID3-теги (название, исполнитель, обложка) в MP3."""
    try:
        audio = MP3(BytesIO(data))

        # Если тегов нет, создаём
        if audio.tags is None:
            audio.add_tags()

        tags = audio.tags

        # Удаляем старые теги названия и исполнителя
        if "TIT2" in tags:
            del tags["TIT2"]
        if "TPE1" in tags:
            del tags["TPE1"]
        if "APIC" in tags:
            del tags["APIC"]

        # Добавляем новые
        tags.add(TIT2(encoding=3, text=[title]))
        tags.add(TPE1(encoding=3, text=[artist]))

        # Добавляем обложку, если есть
        if cover_data:
            tags.add(
                APIC(
                    encoding=3,
                    mime="image/jpeg",
                    type=3,  # Cover (front)
                    desc="Cover",
                    data=cover_data,
                )
            )

        # Сохраняем в буфер
        output = BytesIO()
        audio.save(output)
        return output.getvalue()
    except Exception as e:
        logging.warning(f"Не удалось вшить ID3-теги: {e}")
        return data  # Возвращаем оригинал, если не получилось


# ---------- Загрузка UGC в Яндекс ----------
def upload_ugc(token: str, playlist_kind: str, name: str, data: bytes, title: str, artist: str) -> str:
    """Загружает файл как UGC и возвращает ID загруженного трека."""
    client = Client(token).init()
    uid = str(client.me.account.uid)

    # Получаем URL для загрузки
    r = requests.post(
        "https://api.music.yandex.ru/loader/upload-url",
        params={"uid": uid, "playlist-id": f"{uid}:{playlist_kind}", "path": name},
        headers={"Authorization": f"OAuth {token}"},
        timeout=60,
    )
    r.raise_for_status()
    result = r.json()

    if result.get("result") == "TOO_MANY_FILES":
        raise RuntimeError("Яндекс не даёт загрузить больше треков")

    post_target = result.get("post-target")
    ugc_track_id = result.get("ugc-track-id")

    if not post_target or not ugc_track_id:
        raise RuntimeError("Яндекс не дал адрес для загрузки")

    # Загружаем файл
    mime = mimetypes.guess_type(name)[0] or "audio/mpeg"
    r = requests.post(
        post_target,
        files={"file": (name, data, mime)},
        headers={"Origin": "https://music.yandex.ru", "Referer": "https://music.yandex.ru/"},
        timeout=180,
    )
    if not r.ok:
        raise RuntimeError(f"Яндекс не принял файл (код {r.status_code})")

    # Устанавливаем название и исполнитель через API (на случай если теги не прочитались)
    try:
        requests.post(
            f"https://api.music.yandex.ru/ugc/tracks/{ugc_track_id}/change",
            json={"title": title, "artist": artist},
            headers={
                "Authorization": f"OAuth {token}",
                "Content-Type": "application/json",
            },
            timeout=30,
        )
    except Exception as e:
        logging.warning(f"Не удалось установить метаданные UGC: {e}")

    return str(ugc_track_id)


# ---------- Проверка живых UGC ----------
def check_alive_ugc(token: str, ugc_ids: list) -> dict:
    """Проверяет, какие UGC треки ещё живы в Яндекс Музыке."""
    if not ugc_ids:
        return {}

    client = Client(token).init()
    alive = {}

    for i in range(0, len(ugc_ids), 100):
        chunk = ugc_ids[i : i + 100]
        try:
            tracks = client.tracks(chunk)
            for t in tracks:
                if t and not getattr(t, "error", None) and t.id:
                    alive[str(t.id)] = {
                        "title": t.title or "",
                        "artist": ", ".join(a.name for a in (t.artists or []) if a.name),
                    }
        except Exception as e:
            logging.warning(f"Ошибка проверки UGC: {e}")

    return alive


# ---------- Яндекс.Музыка (синхронно, вызывается через to_thread) ----------
def is_explicit(obj) -> bool:
    return getattr(obj, "content_warning", None) == "explicit"


def short_info(short):
    """Возвращает (id трека, id альбома, доступность) для элемента плейлиста."""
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
    """Ищет в Яндекс.Музыке и возвращает список вариантов для выбора."""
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


def create_playlist(token: str, name: str):
    """Находит плейлист с таким названием или создаёт новый. Возвращает (kind, title)."""
    client = Client(token).init()
    playlist, _ = get_or_create_playlist(client, name)
    return playlist.kind, playlist.title


def upload_mp3(token: str, playlist_kind, name: str, data: bytes) -> str:
    """Загружает файл как собственный трек пользователя (для режима загрузки от пользователя)."""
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
    """Создаёт копию плейлиста с загрузкой замен из базы как UGC (как в inject.js)."""
    client = Client(token).init()
    src = get_playlist(client, src_kind)
    shorts = src.fetch_tracks() or []

    if not shorts:
        return "В исходном плейлисте нет треков."

    # Загружаем кэш UGC
    ugc_cache = load_ugc_cache()

    # Собираем информацию о треках
    items = []  # финальный список для добавления в плейлист: [(id, album_id), ...]
    ugc_items = []  # треки, которые нужно загрузить как UGC
    unchanged = 0
    skipped = 0

    for i, short in enumerate(shorts, 1):
        track_id, album_id, available = short_info(short)

        if available is False:
            skipped += 1
            continue

        track_id_str = str(track_id)

        # Проверяем, есть ли замена в базе
        if track_id_str in CENSOR_MAP:
            replacement = CENSOR_MAP[track_id_str]
            url = replacement["url"]

            # Получаем метаданные трека
            track = getattr(short, "track", None)
            if track is None and hasattr(short, "fetch_track"):
                try:
                    track = short.fetch_track()
                except Exception:
                    track = None

            title = (track.title if track else "Без названия") or "Без названия"
            artist = (
                ", ".join(a.name for a in (track.artists if track else []) if a.name)
                or "Неизвестный исполнитель"
            )
            cover_uri = ""
            if track and track.albums and track.albums[0]:
                cover_uri = track.albums[0].cover_uri or ""

            ugc_items.append(
                {
                    "src_id": track_id_str,
                    "url": url,
                    "title": title,
                    "artist": artist,
                    "cover_uri": cover_uri,
                }
            )
        else:
            # Обычный трек — добавляем как есть
            if album_id:
                items.append({"id": track_id_str, "album_id": str(album_id), "ugc": False})
            else:
                skipped += 1
            unchanged += 1

        if progress and i % 20 == 0:
            progress(f"Обрабатываю треки: {i}/{len(shorts)}")

    if not items and not ugc_items:
        return "Не нашлось доступных треков для добавления."

    # Создаём или находим плейлист
    new_name = f"{src.title} (без цензуры)"
    dst, created = get_or_create_playlist(client, new_name)

    if str(dst.kind) == str(src.kind):
        return "Исходный и целевой плейлист совпадают. Переименуйте исходный плейлист."

    # Обрабатываем UGC треки
    uploaded = 0
    reused = 0
    failed = 0

    if ugc_items:
        # Проверяем, какие UGC уже загружены и живы
        known_ugc_ids = [
            ugc_cache[item["src_id"]]["ugc_id"]
            for item in ugc_items
            if item["src_id"] in ugc_cache
        ]
        alive = check_alive_ugc(token, known_ugc_ids)

        for i, item in enumerate(ugc_items, 1):
            src_id = item["src_id"]

            # Проверяем кэш
            if src_id in ugc_cache and ugc_cache[src_id]["url"] == item["url"]:
                ugc_id = ugc_cache[src_id]["ugc_id"]

                # Проверяем, жив ли трек
                if ugc_id in alive:
                    # Трек жив, используем его
                    items.append({"id": ugc_id, "album_id": None, "ugc": True})
                    reused += 1

                    # Проверяем, нужно ли обновить метаданные
                    now = alive[ugc_id]
                    if now["title"] != item["title"] or now["artist"] != item["artist"]:
                        try:
                            requests.post(
                                f"https://api.music.yandex.ru/ugc/tracks/{ugc_id}/change",
                                json={"title": item["title"], "artist": item["artist"]},
                                headers={
                                    "Authorization": f"OAuth {token}",
                                    "Content-Type": "application/json",
                                },
                                timeout=30,
                            )
                        except Exception:
                            pass
                    continue

            # Нужно загрузить заново
            try:
                if progress:
                    progress(f"Загружаю треки без цензуры: {i}/{len(ugc_items)}")

                # Скачиваем MP3
                mp3_data = download_track(item["url"])

                # Скачиваем обложку
                cover_data = download_cover(item["cover_uri"])

                # Вшиваем ID3-теги
                mp3_data = tag_mp3(mp3_data, item["title"], item["artist"], cover_data)

                # Формируем имя файла (без запрещённых символов)
                safe_name = re.sub(r'[/:*?"<>|]', " ", f"{item['artist']} - {item['title']}")
                file_name = safe_name[:120] + ".mp3"

                # Загружаем как UGC
                ugc_id = upload_ugc(
                    token, dst.kind, file_name, mp3_data, item["title"], item["artist"]
                )

                # Сохраняем в кэш
                ugc_cache[src_id] = {"ugc_id": ugc_id, "url": item["url"]}

                items.append({"id": ugc_id, "album_id": None, "ugc": True})
                uploaded += 1

                # Сохраняем кэш после каждой загрузки
                save_ugc_cache(ugc_cache)

            except Exception as e:
                logging.error(f"Ошибка загрузки UGC: {e}")
                failed += 1
                continue

            time.sleep(0.5)  # Задержка между загрузками

        ugc_success = len(ugc_items) - failed
    else:
        ugc_success = 0

    # Добавляем треки в плейлист (только те, у которых есть album_id или UGC)
    track_items = [
        (item["id"], item["album_id"])
        for item in items
        if item.get("album_id") or item.get("ugc")
    ]
    added, dup = add_tracks(client, dst, track_items, progress)

    # Формируем отчёт
    text = f"«{src.title}» → «{dst.title}»" + (" (создан)" if created else " (обновлён)") + "\n"
    text += f"Добавлено треков: {added}"
    if dup:
        text += f", уже были: {dup}"
    text += f"\n✅ Заменено на версию без цензуры: {ugc_success}"
    if uploaded:
        text += f" (загружено сейчас: {uploaded})"
    if reused:
        text += f" (использовано из кэша: {reused})"
    if failed:
        text += f"\n⚠️ Не удалось загрузить: {failed}"
    if skipped:
        text += f"\n⚠️ Пропущено (недоступны/нет альбома): {skipped}"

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
        for pk, title in list(playlists.items())[: MAX_PLAYLIST_BUTTONS + 1]
        if pk != exclude
    ][:MAX_PLAYLIST_BUTTONS]


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    context.user_data.clear()
    await update.message.reply_text("Что делаем?", reply_markup=KIND_KEYBOARD)
    return KIND


async def to_menu(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Кнопка «В главное меню»."""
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
            reply_markup=InlineKeyboardMarkup(rows),
        )
    elif kind == "copy":
        rows = playlist_rows(ud["playlists"], "src")
        rows.append([BACK_BUTTON])
        await query.edit_message_text("Откуда копировать?", reply_markup=InlineKeyboardMarkup(rows))
    else:
        rows = playlist_rows(ud["playlists"], "pl")
        rows.append([InlineKeyboardButton("➕ Создать новый плейлист", callback_data="pl:new")])
        rows.append([BACK_BUTTON])
        await query.edit_message_text(
            "В какой плейлист загрузить?" if kind == "upload" else "В какой плейлист добавить?",
            reply_markup=InlineKeyboardMarkup(rows),
        )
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

    # Обработка загрузки mp3: плейлист выбран, ждём файлы
    if ud.get("kind") == "upload":
        ud["playlist_kind"] = value
        name = ud.get("playlists", {}).get(value, "плейлист")
        ud["playlist_name"] = name
        await query.edit_message_text(UPLOAD_PROMPT.format(name=name), reply_markup=BACK_KEYBOARD)
        return UPLOAD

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
    if ud.get("kind") == "upload":
        try:
            pk, title = await asyncio.to_thread(
                create_playlist, ym_token(update.effective_user.id), ud["new_name"]
            )
        except Exception as e:
            logging.exception("create playlist failed")
            await update.message.reply_text(
                f"Не получилось создать плейлист: {e}", reply_markup=BACK_KEYBOARD
            )
            return NEWNAME
        ud["playlist_kind"] = str(pk)
        ud["playlist_name"] = title
        await update.message.reply_text(UPLOAD_PROMPT.format(name=title), reply_markup=BACK_KEYBOARD)
        return UPLOAD
    await update.message.reply_text(title_prompt(ud["kind"]), reply_markup=BACK_KEYBOARD)
    return TITLE


async def got_title(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Ищет по введённому названию и показывает варианты кнопками."""
    ud = context.user_data
    if "kind" not in ud:
        await update.message.reply_text("Диалог сбросился.", reply_markup=BACK_KEYBOARD)
        return KIND
    msg = await update.message.reply_text("Ищу...")
    try:
        cands = await asyncio.to_thread(
            search_candidates,
            ym_token(update.effective_user.id),
            ud["kind"],
            update.message.text.strip(),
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


def upload_name(msg) -> str:
    media = msg.audio or msg.document
    name = (getattr(media, "file_name", None) or " ").strip()
    if not name and msg.audio:
        name = f"{msg.audio.performer or ''} - {msg.audio.title or ''}".strip(" -")
    name = name or "track"
    if not re.search(r"\.(mp3|m4a|flac|ogg|wav|aac)$", name, re.I):
        name += ".mp3"
    return name


async def got_file(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Принимает mp3 от пользователя и загружает его в выбранный плейлист."""
    ud = context.user_data
    msg = update.message
    if ud.get("kind") != "upload" or "playlist_kind" not in ud:
        await msg.reply_text("Диалог сбросился.", reply_markup=BACK_KEYBOARD)
        return KIND
    media = msg.audio or msg.document
    name = upload_name(msg)
    if (media.file_size or 0) > MAX_UPLOAD_BYTES:
        await msg.reply_text(
            f"«{name}» больше 20 МБ, Telegram не даёт боту скачать такие файлы.",
            reply_markup=BACK_KEYBOARD,
        )
        return UPLOAD
    status = await msg.reply_text(f"Загружаю «{name}»...")
    try:
        tg_file = await media.get_file()
        data = bytes(await tg_file.download_as_bytearray())
        await asyncio.to_thread(
            upload_mp3, ym_token(update.effective_user.id), ud["playlist_kind"], name, data
        )
        text = (
            f"✅ Загружено: {name}\n"
            f"Плейлист «{ud.get('playlist_name', 'плейлист')}». "
            "Трек появится в нём через несколько секунд.\n\n"
            "Можешь прислать следующий файл."
        )
    except Exception as e:
        logging.exception("upload failed")
        text = f"Ошибка загрузки «{name}»: {e}"
    await status.edit_text(text, reply_markup=BACK_KEYBOARD)
    return UPLOAD


async def upload_hint(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        "Пришли mp3-файл или нажми «В главное меню».", reply_markup=BACK_KEYBOARD
    )
    return UPLOAD


async def cancel(update: Update, context: ContextTypes.DEFAULT_TYPE):
    context.user_data.clear()
    await update.message.reply_text("Отменено. /start чтобы начать заново.")
    return ConversationHandler.END


async def stale(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Сервис на бесплатном Render засыпает и забывает шаги диалога."""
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
            UPLOAD: [
                MessageHandler(filters.AUDIO | filters.Document.AUDIO, got_file),
                MessageHandler(filters.TEXT & ~filters.COMMAND, upload_hint),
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
