"""
Telegram-бот для Яндекс.Музыки с функцией "Плейлист без цензуры" по базе FckCensorData.
"""
import asyncio
import json
import logging
import mimetypes
import faulthandler
import os
import re
import threading
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor
import requests
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import (
    Application, ApplicationHandlerStop, BaseUpdateProcessor, CallbackQueryHandler, CommandHandler,
    ContextTypes, ConversationHandler, MessageHandler, TypeHandler, filters,
)
from yandex_music import Client

logging.basicConfig(level=logging.INFO)
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)

BOT_TOKEN = os.environ["BOT_TOKEN"]
YM_TOKEN = os.environ.get("YM_TOKEN")
OWNER_IDS = {int(x) for x in os.environ["OWNER_IDS"].replace(" ", "").split(",") if x}
USER_TOKENS = {}  # токены гостей: только в памяти, пропадают при засыпании Render
CLIENTS = {}

def ym_token(user_id: int) -> str:
    """Владельцам токен берётся из окружения, остальным только тот, что они прислали сами."""
    if user_id in OWNER_IDS:
        token = os.environ.get(f"YM_TOKEN_{user_id}") or YM_TOKEN
    else:
        token = USER_TOKENS.get(user_id)
    if not token:
        if user_id in OWNER_IDS:
            raise RuntimeError(f"Для твоего ID ({user_id}) не задан токен: добавь YM_TOKEN или YM_TOKEN_{user_id} в окружение Render")
        raise RuntimeError("Токен Яндекс.Музыки не задан, отправь /start ТОКЕН")
    return token

def get_client(token: str) -> Client:
    """Один клиент на токен, чтобы не тратить запрос на init() каждый раз."""
    client = CLIENTS.get(token)
    if client is None:
        client = CLIENTS[token] = Client(token).init()
    return client

WEBHOOK_SECRET = os.environ["WEBHOOK_SECRET"]
BASE_URL = os.environ.get("RENDER_EXTERNAL_URL") or os.environ["WEBHOOK_BASE_URL"]
PORT = int(os.environ.get("PORT", "10000"))

KIND, PLAYLIST, NEWNAME, TITLE, CHOOSE, UPLOAD, ADD_ID, ADD_FILE, ADD_BATCH = range(9)
MAX_BATCH = 30
MAX_UPLOAD_BYTES = 20 * 1024 * 1024
UPLOAD_PROMPT = "Плейлист: {name}\nПришли mp3-файл (до 20 МБ)."
MAX_PLAYLIST_BUTTONS = 40
MAX_RESULTS = 8
LIKED_KIND = "3"  # служебный плейлист «Мне нравится»
KIND_PATTERN = "^kind:(track|album|copy|uncensor|upload|addrepo|reload)$"

BACK_BUTTON = InlineKeyboardButton("⬅️ В главное меню", callback_data="menu")
BACK_KEYBOARD = InlineKeyboardMarkup([[BACK_BUTTON]])
def menu_for(update):
    """Главное меню; админам с настроенным репозиторием добавляется кнопка пополнения базы."""
    user = update.effective_user
    if user and user.id in OWNER_IDS:
        extra = []
        if OWN_REPO_ON:
            extra.append([InlineKeyboardButton("🛠 Добавить замену в базу", callback_data="kind:addrepo")])
        extra.append([InlineKeyboardButton("🔄 Обновить базу замен", callback_data="kind:reload")])
        return InlineKeyboardMarkup(list(KIND_KEYBOARD.inline_keyboard) + extra)
    return KIND_KEYBOARD

KIND_KEYBOARD = InlineKeyboardMarkup([
    [InlineKeyboardButton("Сингл", callback_data="kind:track"),
     InlineKeyboardButton("Альбом", callback_data="kind:album")],
    [InlineKeyboardButton("📋 Копировать плейлист", callback_data="kind:copy"),
     InlineKeyboardButton("🔓 Плейлист без цензуры", callback_data="kind:uncensor")],
    [InlineKeyboardButton("🎵 Загрузить mp3", callback_data="kind:upload")],
])

# ========== 1. ЗАГРУЗКА БАЗЫ ЗАМЕН (ИСПРАВЛЕНО: читает и tracks, и trackIds) ==========
CENSOR_MAP = {}
CENSOR_READY = threading.Event()

# ========== СВОЙ РЕПОЗИТОРИЙ ЗАМЕН (для админов) ==========
GITHUB_TOKEN = os.environ.get("GITHUB_TOKEN")
GITHUB_REPO = os.environ.get("GITHUB_REPO")  # например: login/ym-uncensor-tracks
GITHUB_BRANCH = os.environ.get("GITHUB_BRANCH", "main")
OWN_REPO_ON = bool(GITHUB_TOKEN and GITHUB_REPO)
OWN_API = f"https://api.github.com/repos/{GITHUB_REPO}/contents/" if OWN_REPO_ON else "\0"
INDEX_LOCK = threading.Lock()

def gh_headers(raw: bool = False) -> dict:
    return {
        "Authorization": f"Bearer {GITHUB_TOKEN}",
        "X-GitHub-Api-Version": "2022-11-28",
        "Accept": "application/vnd.github.raw+json" if raw else "application/vnd.github+json",
    }

def own_url(path: str) -> str:
    return f"{OWN_API}{path}?ref={GITHUB_BRANCH}"

def gh_get(path: str):
    r = requests.get(own_url(path), headers=gh_headers(), timeout=30)
    if r.status_code == 404:
        return None
    r.raise_for_status()
    return r.json()

def gh_put(path: str, content: bytes, message: str, sha=None):
    import base64
    body = {"message": message, "content": base64.b64encode(content).decode(), "branch": GITHUB_BRANCH}
    if sha:
        body["sha"] = sha
    return requests.put(OWN_API + path, json=body, headers=gh_headers(), timeout=120)

def load_own_index():
    """Возвращает (индекс, sha файла). Если индекса ещё нет, пустой."""
    import base64
    j = gh_get("index.json")
    if j is None:
        return {"version": 1, "tracks": {}}, None
    if j.get("content"):
        raw = base64.b64decode(j["content"])
    else:  # большой файл
        raw = requests.get(own_url("index.json"), headers=gh_headers(raw=True), timeout=60).content
    text = raw.decode("utf-8-sig").strip()
    if not text:  # файл создан пустым (например, через сайт GitHub): считаем индекс пустым
        return {"version": 1, "tracks": {}}, j["sha"]
    try:
        data = json.loads(text)
        if not isinstance(data, dict):
            raise ValueError
    except ValueError:
        raise RuntimeError("index.json в репозитории повреждён: открой его на GitHub и оставь внутри {} или удали файл")
    if not isinstance(data.get("tracks"), dict):
        data["tracks"] = {}
    data.setdefault("version", 1)
    return data, j["sha"]

def sniff_audio(data: bytes):
    """(расширение, MIME) по сигнатуре файла или None, если это не аудио."""
    if data.startswith((b"ID3", b"\xff\xfb", b"\xff\xfa", b"\xff\xf3", b"\xff\xf2")):
        return ".mp3", "audio/mpeg"
    if data.startswith(b"fLaC"):
        return ".flac", "audio/flac"
    if data.startswith(b"OggS"):
        return ".ogg", "audio/ogg"
    if data[4:8] == b"ftyp":
        return ".m4a", "audio/mp4"
    return None

def add_track_to_repo(track_id: str, data: bytes, ext: str, title: str, artist: str) -> str:
    """Кладёт файл в tracks/ и дописывает index.json. Возвращает адрес для скачивания."""
    from datetime import date
    path = f"tracks/{track_id}{ext}"
    with INDEX_LOCK:
        loaded = load_own_index()  # если индекс повреждён, падаем до записи файла
        cur = gh_get(path)
        r = gh_put(path, data, f"Добавлен {track_id}: {artist} — {title}", cur["sha"] if cur else None)
        r.raise_for_status()
        for attempt in range(4):
            idx, sha = loaded if attempt == 0 else load_own_index()
            prev = idx["tracks"].get(track_id) or {}
            old = prev.get("file")
            today = date.today().isoformat()
            entry = {"file": path, "title": title, "artist": artist, "added": prev.get("added") or today}
            if prev:  # трек уже был: запись правим, дату первого добавления сохраняем
                entry["updated"] = today
            idx["tracks"][track_id] = entry
            body = json.dumps(idx, ensure_ascii=False, indent=1).encode("utf-8")
            r = gh_put("index.json", body, f"Индекс: {track_id}", sha)
            if r.ok:
                break
            if r.status_code not in (409, 422) or attempt == 3:  # кто-то правил индекс параллельно
                r.raise_for_status()
            time.sleep(2)
        if old and old != path:  # расширение сменилось: старый файл убираем
            try:
                prev = gh_get(old)
                if prev:
                    requests.delete(OWN_API + old, json={"message": f"Удалён старый файл {old}", "sha": prev["sha"],
                                                         "branch": GITHUB_BRANCH}, headers=gh_headers(), timeout=30)
            except Exception as e:
                logging.warning(f"Старый файл {old} не удалён: {e}")
    return own_url(path)

def load_censor_map():
    """Загружает базу замен. Формирует прямые URL для скачивания файлов с GitHub."""
    global CENSOR_MAP
    new_map = {}
    if OWN_REPO_ON:  # свой репозиторий читаем первым: его замены в приоритете
        try:
            idx, _ = load_own_index()
            for tid, meta in idx["tracks"].items():
                new_map[str(tid)] = own_url(meta["file"])
            r = requests.get(own_url("tracks"), headers=gh_headers(), timeout=30)
            extra = 0
            if r.ok:
                for f in r.json():
                    m = re.fullmatch(r"(\d+)\.\w+", f.get("name", ""))
                    if m and f.get("type") == "file" and m.group(1) not in new_map:
                        new_map[m.group(1)] = own_url(f"tracks/{f['name']}")
                        extra += 1
            logging.info(f"Из своего репозитория: {len(idx['tracks'])} замен по индексу, ещё {extra} файлов без записи в индексе")
        except Exception as e:
            logging.error(f"Свой репозиторий не прочитан: {e}")
    # первый список ссылается на репозитории FkCensorData_01 ... _23
    for url in (
        "https://raw.githubusercontent.com/fcensor-data/FkCensorData/main/list_v2.json",
        "https://raw.githubusercontent.com/Hazzz895/FckCensorData/main/list_v2.json",
    ):
      try:
        with urllib.request.urlopen(url, timeout=15) as response:
            data = json.loads(response.read().decode('utf-8'))
        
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
                            new_map.setdefault(str(censored_id), raw_url)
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
                    
                    new_map.setdefault(str(censored_id), final_url)
                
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
      except Exception as e:
        logging.error(f"⚠️ Не удалось загрузить список {url}: {e}")
    if new_map:
        CENSOR_MAP = new_map
    CENSOR_READY.set()
    logging.info(f"✅ Загружено {len(CENSOR_MAP)} замен треков.")

# ========== 2. ЗАГРУЗКА ФАЙЛА КАК UGC С УСТАНОВКОЙ МЕТАДАННЫХ ==========
def upload_raw_file(token: str, playlist_kind: str, filename: str, data: bytes, title: str, artist: str, mime: str = "audio/mpeg") -> str:
    """Загружает файл в Яндекс как UGC с правильным MIME-типом."""
    client = get_client(token)
    uid = str(client.me.account.uid)
    
    for attempt in range(5):
        try:
            r = requests.post(
                "https://api.music.yandex.ru/loader/upload-url",
                params={"uid": uid, "playlist-id": f"{uid}:{playlist_kind}", "path": filename},
                headers={"Authorization": f"OAuth {token}"},
                timeout=60,
            )
        except requests.RequestException as e:
            if attempt == 4:
                raise
            logging.warning(f"Связь оборвалась перед загрузкой {filename}: {e}")
            time.sleep(10 * (attempt + 1))
            continue
        if r.status_code != 429:
            break
        logging.warning(f"Яндекс просит подождать перед загрузкой {filename}")
        time.sleep(15 * (attempt + 1))
    r.raise_for_status()
    result = r.json()
    
    post_target = result.get("post-target")
    ugc_track_id = result.get("ugc-track-id")
    
    if not post_target or not ugc_track_id:
        raise RuntimeError("Яндекс не дал адрес для загрузки")
    
    # Отправляем файл с правильным MIME-типом
    try:
        r = requests.post(
            post_target,
            files={"file": (filename, data, mime)},
            headers={"Origin": "https://music.yandex.ru", "Referer": "https://music.yandex.ru/"},
            timeout=180,
        )
    except requests.RequestException as e:
        logging.warning(f"Связь оборвалась при отправке {filename}, проверю плейлист: {e}")
    else:
        if 400 <= r.status_code < 500:
            raise RuntimeError(f"Яндекс не принял файл (код {r.status_code}): {r.text[:200]}")
        if not r.ok:
            logging.warning(f"Код {r.status_code} при отправке {filename}, проверю плейлист")
    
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
    client = get_client(token)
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

def list_playlists(token: str, with_liked: bool = True):
    client = get_client(token)
    result = [(p.kind, p.title) for p in client.users_playlists_list()]
    if with_liked:
        result.insert(0, (LIKED_KIND, "❤️ Мне нравится"))
    return result

def add_to_liked(client: Client, items, newest_first=False):
    """Ставит лайки только новым трекам. Ничего не удаляет."""
    liked = client.users_likes_tracks()
    seen = {str(t.id) for t in (liked.tracks if liked else [])}
    new = []
    for track_id, album_id in items:
        if str(track_id) in seen:
            continue
        seen.add(str(track_id))
        new.append(f"{track_id}:{album_id}" if album_id else str(track_id))
    if newest_first:
        # свежий лайк встаёт наверх, поэтому ставим с последнего трека: сверху получится порядок альбома
        for t in reversed(new):
            for attempt in range(4):
                try:
                    if client.users_likes_tracks_add([t]):
                        break
                except Exception as e:
                    logging.warning(f"Лайк {t}: {e}")
                time.sleep(3 * (attempt + 1))
            else:
                raise RuntimeError("Яндекс не добавил треки в «Мне нравится»")
        return len(new), len(items) - len(new)
    for i in range(0, len(new), 200):
        if not client.users_likes_tracks_add(new[i:i + 200]):
            raise RuntimeError("Яндекс не добавил треки в «Мне нравится»")
    return len(new), len(items) - len(new)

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

def insert_tracks(client: Client, playlist, items, at=None):
    """Дописывает треки в конец плейлиста. При 429 и обрывах связи повторяет."""
    uid = str(client.me.account.uid)
    error = "нет ответа"
    for attempt in range(6):
        try:
            playlist = refresh(client, playlist)
            if attempt:  # прошлый запрос мог пройти, хотя ответ не дошёл
                have = {str(t.id) for t in (playlist.fetch_tracks() or [])}
                items = [(t, al) for t, al in items if str(t) not in have]
                if not items:
                    return playlist
            tracks = [{"id": str(t), "albumId": str(al)} if al else {"id": str(t)} for t, al in items]
            diff = [{"op": "insert", "at": playlist.track_count or 0 if at is None else at, "tracks": tracks}]
            resp = requests.post(
                f"https://api.music.yandex.ru/users/{uid}/playlists/{playlist.kind}/change-relative",
                data={"diff": json.dumps(diff), "revision": playlist.revision},
                headers={"Authorization": f"OAuth {client.token}"},
                timeout=30,
            )
            if resp.ok:
                return refresh(client, playlist)
            error = f"код {resp.status_code}: {resp.text[:100]}"
        except Exception as e:
            error = str(e)
        logging.warning(f"Добавление не прошло ({attempt + 1}/6): {error}")
        time.sleep(5 * (attempt + 1))
    raise RuntimeError(f"Не удалось добавить треки: {error}")

def set_playlist_tracks(client: Client, playlist, items, progress=None, at_start=False):
    """Добавляет только новые треки. Ничего не удаляет."""
    if str(playlist.kind) == LIKED_KIND:
        return add_to_liked(client, items, newest_first=at_start)

    playlist = refresh(client, playlist)
    seen = {str(t.id) for t in (playlist.fetch_tracks() or [])}
    new = []
    for track_id, album_id in items:
        if str(track_id) not in seen:
            seen.add(str(track_id))
            new.append((track_id, album_id))

    for i in range(0, len(new), 200):
        playlist = insert_tracks(client, playlist, new[i:i + 200], at=i if at_start else None)
        if progress:
            progress(f"Добавляю треки: {min(i + 200, len(new))} из {len(new)}")
    return len(new), len(items) - len(new)

def upload_mp3(token: str, playlist_kind, name: str, data: bytes) -> str:
    client = get_client(token)
    playlist = get_playlist(client, playlist_kind)
    before = {str(t.id) for t in (playlist.fetch_tracks() or [])}
    mime = mimetypes.guess_type(name)[0] or "audio/mpeg"
    new_id = upload_raw_file(token, playlist_kind, name, data, name, "", mime)
    _, status = wait_for_track(client, playlist, new_id, threading.Event(), before)
    if status == "missing":
        raise RuntimeError("Яндекс принял файл, но он не появился в плейлисте за 3 минуты")
    return status

def download_audio(url: str):
    """Скачивает замену и проверяет, что это действительно аудио. 3 попытки."""
    for attempt in range(3):
        try:
            deadline = time.monotonic() + 120
            chunks = []
            with requests.get(url, timeout=30, stream=True,
                              headers=gh_headers(raw=True) if url.startswith(OWN_API) else None) as r:
                r.raise_for_status()
                for chunk in r.iter_content(65536):
                    if time.monotonic() > deadline:
                        raise requests.Timeout("скачивание дольше 2 минут")
                    chunks.append(chunk)
            data = b"".join(chunks)
            break
        except requests.RequestException:
            if attempt == 2:
                raise
            time.sleep(2)
    if len(data) < 100000:
        raise ValueError(f"Файл слишком маленький ({len(data)} байт)")
    kind = sniff_audio(data)
    if not kind:
        raise ValueError("Это не аудиофайл")
    return data, kind[0], kind[1]

def rollback(client: Client, playlist, baseline, stop=None):
    """Убирает только то, чего не было до первого запуска. Соседние треки удаляет разом."""
    uid = str(client.me.account.uid)
    errors = 0
    while not (stop and stop.is_set()):
        playlist = refresh(client, playlist)
        tracks = playlist.fetch_tracks() or []
        extra = [i for i, t in enumerate(tracks) if str(t.id) not in baseline]
        if not extra:
            break
        end = start = extra[-1]  # с конца, чтобы номера не съезжали
        while start - 1 >= 0 and str(tracks[start - 1].id) not in baseline:
            start -= 1
        resp = requests.post(
            f"https://api.music.yandex.ru/users/{uid}/playlists/{playlist.kind}/change-relative",
            data={"diff": json.dumps([{"op": "delete", "from": start, "to": end + 1}]), "revision": playlist.revision},
            headers={"Authorization": f"OAuth {client.token}"},
            timeout=30,
        )
        if not resp.ok:
            errors += 1
            if errors >= 5:
                raise RuntimeError(f"Не удалось откатить плейлист (код {resp.status_code})")
            time.sleep(5 * errors)
    return playlist

def change_playlist(client: Client, playlist, op: dict):
    """Одна правка плейлиста с повторами при 429."""
    uid = str(client.me.account.uid)
    for attempt in range(5):
        playlist = refresh(client, playlist)
        resp = requests.post(
            f"https://api.music.yandex.ru/users/{uid}/playlists/{playlist.kind}/change-relative",
            data={"diff": json.dumps([op]), "revision": playlist.revision},
            headers={"Authorization": f"OAuth {client.token}"},
            timeout=30,
        )
        if resp.ok:
            return refresh(client, playlist)
        time.sleep(5 * (attempt + 1))
    raise RuntimeError(f"Не удалось изменить плейлист (код {resp.status_code})")

def put_in_place(client: Client, playlist, new_id: str, old_id: str):
    """Ставит замену на место оригинала. Сначала вставка, потом удаление, чтобы ничего не потерять."""
    playlist = refresh(client, playlist)
    tracks = playlist.fetch_tracks() or []
    ids = [str(t.id) for t in tracks]
    pos, end = ids.index(old_id), ids.index(new_id)
    entry = {"id": new_id}
    if getattr(tracks[end], "album_id", None):
        entry["albumId"] = str(tracks[end].album_id)
    playlist = change_playlist(client, playlist, {"op": "insert", "at": pos, "tracks": [entry]})
    # после вставки всё, что стояло с pos, сдвинулось на 1; удаляем с конца
    for i in sorted([end + (end >= pos), pos + 1], reverse=True):
        playlist = change_playlist(client, playlist, {"op": "delete", "from": i, "to": i + 1})
    return playlist

def move_to(client: Client, playlist, track_id: str, pos: int):
    """Переносит трек на позицию pos: сначала вставка копии, потом удаление старой записи."""
    playlist = refresh(client, playlist)
    tracks = playlist.fetch_tracks() or []
    ids = [str(t.id) for t in tracks]
    end = len(ids) - 1 - ids[::-1].index(track_id)  # последняя запись
    if end <= pos:
        return playlist
    entry = {"id": track_id}
    if getattr(tracks[end], "album_id", None):
        entry["albumId"] = str(tracks[end].album_id)
    playlist = change_playlist(client, playlist, {"op": "insert", "at": pos, "tracks": [entry]})
    return change_playlist(client, playlist, {"op": "delete", "from": end + 1, "to": end + 2})

def copy_order(shorts, copy_tracks, uploaded: dict) -> list:
    """ID треков копии в порядке исходного плейлиста. Замены ищутся по названию и артисту."""
    ids = [str(t.id) for t in copy_tracks]
    own = {}  # (название, артист) -> ID загруженных файлов в копии
    for sh in copy_tracks:
        if str(sh.id).isdigit():
            continue
        try:
            t = sh.track or sh.fetch_track()
            artist = getattr(t, "ugc_artist_name", None) or names(t.artists)
            own.setdefault(((t.title or "").lower(), artist.lower()), []).append(str(sh.id))
        except Exception as e:
            logging.warning(f"Порядок: трек {sh.id} не прочитан: {type(e).__name__}")
    want, used = [], set()
    for sh in shorts:
        sid = str(sh.id)
        options = [uploaded.get(sid)]
        if sid in CENSOR_MAP:
            try:
                t = sh.track or sh.fetch_track()
                options += own.get(((t.title or "").lower(), names(t.artists).lower()), [])
            except Exception as e:
                logging.warning(f"Порядок: оригинал {sid} не прочитан: {type(e).__name__}")
        options.append(sid)
        for tid in options:
            if tid in ids and tid not in used:
                want.append(tid)
                used.add(tid)
                break
    return want

def reorder(client: Client, playlist, want: list, stop):
    """Переставляет треки в порядке want. Ничего не теряет: сначала вставка копии, потом удаление старой записи.
    Треки, которых нет в исходном плейлисте, оказываются в конце."""
    playlist = refresh(client, playlist)
    items = [(str(t.id), getattr(t, "album_id", None)) for t in (playlist.fetch_tracks() or [])]
    for pos, tid in enumerate(want):
        if stop.is_set():
            break
        if items[pos][0] == tid:
            continue
        j = next(k for k in range(pos + 1, len(items)) if items[k][0] == tid)
        entry = {"id": tid}
        if items[j][1]:
            entry["albumId"] = str(items[j][1])
        playlist = change_playlist(client, playlist, {"op": "insert", "at": pos, "tracks": [entry]})
        playlist = change_playlist(client, playlist, {"op": "delete", "from": j + 1, "to": j + 2})
        items.insert(pos, items.pop(j))
    return playlist

def wait_for_track(client: Client, playlist, track_id: str, stop, before: set, report=None):
    """Ждёт, пока трек появится в плейлисте и станет доступен.

    Возвращает (плейлист, статус): "ready", "not_ready" (есть, но 3 минуты недоступен),
    "missing" (не появился за 3 минуты) или "stopped".
    """
    start = time.monotonic()
    appeared = None
    logged = start
    delay = 1.5
    while not stop.wait(delay):
        delay = 3
        if time.monotonic() - logged >= 30:
            logged = time.monotonic()
            waited = int(logged - start)
            state = "есть в плейлисте, но недоступен" if appeared else "ещё не появился"
            logging.info(f"Жду {track_id} уже {waited} с: {state}")
            if report:
                report(f"{waited} с, {state}")
        try:
            playlist = refresh(client, playlist)
            # ID в плейлисте может отличаться от ugc-track-id, поэтому годится любая новая запись
            new = [str(t.id) for t in (playlist.fetch_tracks() or []) if str(t.id) not in before]
            if new:
                found = track_id if track_id in new else new[-1]
                if found != track_id:
                    logging.info(f"ugc-track-id {track_id}, а в плейлисте {found}")
                appeared = appeared or time.monotonic()
                info = client.tracks([found])
                if info and info[0].available is not False:
                    logging.info(f"{track_id}: готов за {int(time.monotonic() - start)} с")
                    return playlist, "ready"
        except Exception as e:
            logging.warning(f"Проверка {track_id} не удалась, повторю: {e}")
        if appeared and time.monotonic() - appeared > 30:
            return playlist, "not_ready"
        if not appeared and time.monotonic() - start > 180:
            return playlist, "missing"
    return playlist, "stopped"

def set_meta(token: str, track_id: str, title: str, artist: str) -> bool:
    """Ставит название и артиста уже обработанному файлу. 5 попыток."""
    for attempt in range(5):
        try:
            r = requests.post(
                f"https://api.music.yandex.ru/ugc/tracks/{track_id}/change",
                json={"title": title, "artist": artist},
                headers={"Authorization": f"OAuth {token}"},
                timeout=30,
            )
            if r.ok:
                return True
            logging.warning(f"Метаданные {track_id}: код {r.status_code}, {r.text[:200]}")
        except requests.RequestException as e:
            logging.warning(f"Метаданные {track_id}: {e}")
        time.sleep(10 * (attempt + 1))
    return False

def track_name(short) -> str:
    """«Артист — Название» для сообщений пользователю."""
    for attempt in range(3):
        try:
            t = short.track or short.fetch_track()
            return f"{names(t.artists)} — {t.title}"
        except Exception:
            time.sleep(3)
    return "трек без названия"

MP3_BITRATES = {
    1: [0, 32, 40, 48, 56, 64, 80, 96, 112, 128, 160, 192, 224, 256, 320],      # MPEG-1 Layer III
    2: [0, 8, 16, 24, 32, 40, 48, 56, 64, 80, 96, 112, 128, 144, 160],          # MPEG-2 и 2.5 Layer III
}
MP3_RATES = {3: [44100, 48000, 32000], 2: [22050, 24000, 16000], 0: [11025, 12000, 8000]}

def mp3_frame_len(h: bytes):
    """Длина кадра MP3 Layer III по заголовку или None, если это не заголовок."""
    if len(h) < 4 or h[0] != 0xFF or (h[1] & 0xE0) != 0xE0:
        return None
    version, layer = (h[1] >> 3) & 3, (h[1] >> 1) & 3
    br_i, sr_i, pad = (h[2] >> 4) & 15, (h[2] >> 2) & 3, (h[2] >> 1) & 1
    if version == 1 or layer != 1 or br_i in (0, 15) or sr_i == 3:
        return None
    bitrate = MP3_BITRATES[1 if version == 3 else 2][br_i] * 1000
    rate = MP3_RATES[version][sr_i]
    return (144 if version == 3 else 72) * bitrate // rate + pad

def mp3_crc16(chunk: bytes) -> int:
    crc = 0xFFFF
    for byte in chunk:
        for i in range(7, -1, -1):
            top = (crc >> 15) & 1
            crc = (crc << 1) & 0xFFFF
            if top ^ ((byte >> i) & 1):
                crc ^= 0x8005
    return crc

def mp3_crc_span(frame_head: bytes) -> int:
    """Длина побочной информации кадра, которая входит в контрольную сумму."""
    mono = (frame_head[3] >> 6) == 3
    mpeg1 = ((frame_head[1] >> 3) & 3) == 3
    return (17 if mono else 32) if mpeg1 else (9 if mono else 17)

def strip_inner_id3(data: bytes) -> bytes:
    """Вырезает лишний ID3-тег, застрявший сразу после служебного кадра (из-за него файл не менялся)."""
    start = 0
    if data[:3] == b"ID3":
        start = 10 + ((data[6] & 127) << 21 | (data[7] & 127) << 14 | (data[8] & 127) << 7 | (data[9] & 127))
        start += 10 if data[5] & 0x10 else 0
    pos = data.find(b"\xff", start, start + 20000)
    while pos >= 0 and not mp3_frame_len(data[pos:pos + 4]):
        pos = data.find(b"\xff", pos + 1, start + 20000)
    if pos < 0:
        return data
    pos += mp3_frame_len(data[pos:pos + 4])
    if data[pos:pos + 3] != b"ID3":
        return data
    size = 10 + ((data[pos + 6] & 127) << 21 | (data[pos + 7] & 127) << 14 | (data[pos + 8] & 127) << 7 | (data[pos + 9] & 127))
    size += 10 if data[pos + 5] & 0x10 else 0
    return data[:pos] + data[pos + size:]

def mp3_first_frames(data: bytes):
    """Позиции первых кадров MP3 после тегов: список (позиция, длина, служебный ли кадр Xing/Info)."""
    pos = 0
    if data[:3] == b"ID3":
        size = (data[6] & 127) << 21 | (data[7] & 127) << 14 | (data[8] & 127) << 7 | (data[9] & 127)
        pos = 10 + size + (10 if data[5] & 0x10 else 0)
    while pos < len(data) - 4 and not mp3_frame_len(data[pos:pos + 4]):
        pos += 1
        if pos > 20000:
            return []
    frames = []
    for _ in range(5):  # служебных кадров бывает два подряд
        n = mp3_frame_len(data[pos:pos + 4])
        if not n or not mp3_frame_len(data[pos + n:pos + n + 4]):  # следующий кадр обязан быть на месте
            return []
        info = b"Xing" in data[pos:pos + 60] or b"Info" in data[pos:pos + 60]
        frames.append((pos, n, info))
        pos += n
        if not info:
            break
    return frames

def flip_private_bit(out: bytearray, pos: int):
    """Меняет private bit кадра (на звук не влияет) и пересчитывает контрольную сумму, если она есть."""
    if out[pos + 1] & 1:  # контрольной суммы нет
        out[pos + 2] ^= 0x01
        return
    span = mp3_crc_span(out[pos:pos + 4])
    body = lambda: bytes(out[pos + 2:pos + 4]) + bytes(out[pos + 6:pos + 6 + span])
    if mp3_crc16(body()) != (out[pos + 4] << 8 | out[pos + 5]):  # сумму не воспроизвели: кадр не трогаем
        return
    out[pos + 2] ^= 0x01
    crc = mp3_crc16(body())
    out[pos + 4], out[pos + 5] = crc >> 8, crc & 255

def make_unique(data: bytes, ext: str) -> bytes:
    """Яндекс узнаёт уже загружавшийся звук и подставляет старую запись с прежней обложкой.
    Меняем служебные биты в заголовках первых кадров, звук остаётся тем же.
    При любой неуверенности возвращаем файл как был."""
    if ext != ".mp3":
        return data
    try:
        frames = mp3_first_frames(data)
        if not frames or frames[-1][2]:
            return data
        pos, n, _ = frames[-1]
        out = bytearray(data)
        # каждый раз меняем случайный набор кадров: файл не совпадёт ни с одной прошлой загрузкой
        mask = int.from_bytes(os.urandom(8), "big") | 1  # первый звуковой кадр меняется всегда
        for i in range(64):
            n = mp3_frame_len(out[pos:pos + 4])
            if not n or pos + n > len(out):
                break
            if mask >> i & 1:
                flip_private_bit(out, pos)
            pos += n
        return bytes(out)
    except Exception as e:
        logging.warning(f"Не удалось изменить файл: {e}")
        return data

def to_jpeg(cover: bytes) -> bytes:
    """Приводит обложку к обычному RGB JPEG. Если не вышло, возвращает как было."""
    try:
        import io
        from PIL import Image
        img = Image.open(io.BytesIO(cover))
        logging.info(f"Исходная обложка: {img.format}, {img.mode}, {len(cover) // 1024} КБ")
        out = io.BytesIO()
        img.convert("RGB").save(out, "JPEG", quality=92)
        return out.getvalue()
    except Exception as e:
        logging.warning(f"Обложку не удалось перевести в JPEG: {e}")
        return cover

def add_cover(data: bytes, ext: str, track, title: str, artist: str) -> bytes:
    """Вшивает обложку оригинала и теги в файл. При ошибке возвращает файл как был."""
    try:
        import io
        from mutagen.flac import FLAC, Picture
        from mutagen.id3 import APIC, ID3, ID3NoHeaderError, TIT2, TPE1
        from mutagen.mp4 import MP4, MP4Cover

        try:
            cover = track.download_cover_bytes("400x400")
        except Exception:  # у самого трека нет обложки: берём обложку альбома
            cover = track.albums[0].download_cover_bytes("400x400")
        cover = to_jpeg(cover)
        png = cover.startswith(b"\x89PNG")
        mime = "image/png" if png else "image/jpeg"
        buf = io.BytesIO(data)

        if ext == ".mp3":
            try:
                tags = ID3(buf)
            except ID3NoHeaderError:
                tags = ID3()
            tags.delall("APIC")
            tags.add(APIC(encoding=0, mime=mime, type=3, desc="", data=cover))  # самая совместимая запись обложки
            tags.add(TIT2(encoding=3, text=title))
            tags.add(TPE1(encoding=3, text=artist))
            buf.seek(0)
            tags.save(buf, v2_version=3)
        elif ext == ".m4a":
            audio = MP4(buf)
            if audio.tags is None:
                audio.add_tags()
            fmt = MP4Cover.FORMAT_PNG if png else MP4Cover.FORMAT_JPEG
            audio["covr"] = [MP4Cover(cover, imageformat=fmt)]
            audio["\xa9nam"] = title
            audio["\xa9ART"] = artist
            buf.seek(0)
            audio.save(buf)
        elif ext == ".flac":
            audio = FLAC(buf)
            pic = Picture()
            pic.type, pic.mime, pic.data = 3, mime, cover
            audio.clear_pictures()
            audio.add_picture(pic)
            audio["title"], audio["artist"] = title, artist
            buf.seek(0)
            audio.save(buf)
        else:
            return data
        logging.info(f"Обложка вшита: «{title}», {len(cover) // 1024} КБ, {ext}")
        return buf.getvalue()
    except Exception as e:
        logging.warning(f"Обложку для «{title}» добавить не удалось: {e}")
        return data

# обложка лежит в корне репозитория треков (GITHUB_REPO)
TEMPLATE_NAME = "cover_template.jpg"  # должен лежать в корне репозитория

def github_template(method: str, **kwargs):
    import requests
    headers = {"Accept": kwargs.pop("accept", "application/vnd.github+json")}
    if GITHUB_TOKEN:
        headers["Authorization"] = f"Bearer {GITHUB_TOKEN}"
    if method == "GET":
        kwargs["params"] = {"ref": GITHUB_BRANCH}
    url = f"https://api.github.com/repos/{GITHUB_REPO}/contents/{TEMPLATE_NAME}"
    return requests.request(method, url, headers=headers, timeout=30, **kwargs)

def load_template() -> bytes:
    """Свежий шаблон с GitHub; если GitHub не ответил, копия из деплоя."""
    try:
        r = github_template("GET", accept="application/vnd.github.raw+json")
        r.raise_for_status()
        return r.content
    except Exception as e:
        logging.warning(f"Шаблон обложки с GitHub не получен: {type(e).__name__}")
        with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), TEMPLATE_NAME), "rb") as f:
            return f.read()

def save_template(image: bytes):
    import base64
    old = github_template("GET")
    if old.status_code != 404:
        old.raise_for_status()
    body = {"message": "Новая обложка плейлистов [skip render]", "branch": GITHUB_BRANCH,
            "content": base64.b64encode(image).decode()}
    if old.status_code == 200:
        body["sha"] = old.json()["sha"]
    github_template("PUT", json=body).raise_for_status()

async def set_template(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Картинка с подписью /uncover от админа становится новым шаблоном."""
    msg = update.message
    if update.effective_user.id not in OWNER_IDS:
        await msg.reply_text("Эту обложку может менять только админ.")
        return
    if not OWN_REPO_ON:
        await msg.reply_text("Не заданы GITHUB_TOKEN и GITHUB_REPO в окружении Render.")
        return
    try:
        import io
        from PIL import Image, ImageOps
        file_id = msg.photo[-1].file_id if msg.photo else msg.document.file_id
        raw = bytes(await (await context.bot.get_file(file_id)).download_as_bytearray())
        out = io.BytesIO()
        ImageOps.fit(Image.open(io.BytesIO(raw)).convert("RGB"), (1024, 1024)).save(out, "JPEG", quality=95)
        await asyncio.to_thread(save_template, out.getvalue())
        preview = await asyncio.to_thread(draw_cover, "Пример")
    except Exception as e:
        logging.warning(f"Шаблон обложки не сохранён: {type(e).__name__}: {e}")
        await msg.reply_text("Не получилось сохранить обложку, подробности в логах Render.")
        return
    await msg.reply_photo(preview, caption="✅ Сохранил на GitHub. Так будут выглядеть новые обложки.")

def draw_cover(title: str) -> bytes:
    """Шаблон cover_template.jpg, где вместо слова «НАЗВАНИЕ» стоит название плейлиста."""
    import io, textwrap
    from PIL import Image, ImageDraw, ImageFont
    here = os.path.dirname(os.path.abspath(__file__))
    img = Image.open(io.BytesIO(load_template())).convert("RGB").resize((1024, 1024))
    draw = ImageDraw.Draw(img)
    for y in range(325, 540):  # стираем «НАЗВАНИЕ» цветом фона из той же строки
        draw.line((60, y, 964, y), fill=img.getpixel((30, y)))
    title = title.upper().strip()
    if len(title) > 14 and " " in title:
        title = "\n".join(textwrap.wrap(title, max(14, len(title) // 2 + 3), max_lines=2, placeholder="…"))
    font = ImageFont.truetype(os.path.join(here, "font.ttf"), 220)
    box = [int(v) for v in draw.multiline_textbbox((0, 0), title, font=font, align="center", spacing=20)]
    layer = Image.new("L", (box[2] - box[0] + 4, box[3] - box[1] + 4), 0)
    ImageDraw.Draw(layer).multiline_text((2 - box[0], 2 - box[1]), title, font=font, fill=255, align="center", spacing=20)
    width, height = layer.width * 0.85, layer.height  # чуть уже, как в шаблоне
    scale = min(1, 860 / width, 200 / height)
    layer = layer.resize((max(1, round(width * scale)), max(1, round(height * scale))))
    img.paste((255, 255, 255), (512 - layer.width // 2, 432 - layer.height // 2), layer)
    out = io.BytesIO()
    img.save(out, "JPEG", quality=95)
    return out.getvalue()

def uncensor_job(token: str, src_kind, state: dict, stop, progress=None) -> str:
    """Дописывает в копию только новые треки; заменённые берёт из FckCensorData."""
    if not CENSOR_READY.wait(120) or not CENSOR_MAP:
        load_censor_map()  # одна повторная попытка
        if not CENSOR_MAP:
            return "База замен сейчас недоступна (GitHub не ответил). Попробуй через пару минут."
    client = get_client(token)
    src = get_playlist(client, src_kind)
    shorts = src.fetch_tracks() or []
    if not shorts:
        return "В исходном плейлисте нет треков."

    dst, created = get_or_create_playlist(client, f"{src.title} (без цензуры)")
    if str(dst.kind) == str(src.kind):
        return "Исходный и целевой плейлист совпадают. Переименуйте исходный плейлист."
    try:
        client.users_playlists_cover_upload(dst.kind, draw_cover(src.title), "cover.jpg")
    except Exception as e:
        logging.warning(f"Обложку плейлиста поставить не удалось: {type(e).__name__}: {e}")
    dst = refresh(client, dst)

    state["incomplete"] = True
    only_failed = state.get("mode") == "failed"
    if not only_failed:
        state["failed"] = set()  # что не удалось заменить
    if only_failed:
        pass  # ничего не откатываем
    elif "baseline" in state:  # сборка заново
        if progress:
            progress("Откатываю прошлую попытку...")
        dst = rollback(client, dst, state["baseline"], stop)
        if stop.is_set():
            return "⏹ Остановлено во время отката. «Попробовать снова» продолжит его."
    else:
        state["baseline"] = {str(t.id) for t in (dst.fetch_tracks() or [])}

    # что уже есть в копии: обычные треки по ID, загруженные файлы по названию и артисту
    have_ids, have_uploads = set(), set()
    for short in dst.fetch_tracks() or []:
        have_ids.add(str(short.id))
        if not str(short.id).isdigit():
            try:
                t = short.track or short.fetch_track()
            except Exception as e:
                logging.warning(f"Трек {short.id} в копии не прочитан: {type(e).__name__}")
                t = None
            if t:
                artist = getattr(t, "ugc_artist_name", None) or names(t.artists)
                have_uploads.add(((t.title or "").lower(), artist.lower()))
                have_uploads.add((t.title or "").lower())

    original = replaced = already = skipped = 0
    problems = []
    no_cover = []  # треки, в которые не удалось вшить обложку

    late = set()  # загрузки, не появившиеся вовремя
    uploaded = {}  # id оригинала -> id замены в плейлисте
    skipped_shorts = []
    pending = []  # оригиналы, ждущие добавления: (track_id, album_id, short)

    head = 0  # сколько новых треков уже стоит в начале; следующие идут за ними

    def flush():
        nonlocal dst, original, head
        if not pending:
            return
        try:
            dst = insert_tracks(client, dst, [(t, al) for t, al, _ in pending], at=head)
            original += len(pending)
            head += len(pending)
        except Exception as e:
            logging.error(f"Пачка не добавилась: {e}")
            problems.extend(f"{track_name(sh)}: не добавился" for _, _, sh in pending)
        pending.clear()

    present = set(have_ids)  # что лежит в копии сейчас
    if only_failed:
        have_ids -= state["failed"]

    queue = [str(sh.id) for sh in shorts if str(sh.id) in CENSOR_MAP]
    if only_failed:
        queue = [t for t in queue if t in state["failed"]]
    pool = ThreadPoolExecutor(max_workers=2)
    downloads = {}

    def fetch(tid):
        for nxt in queue[queue.index(tid):][:3]:
            if nxt not in downloads:
                downloads[nxt] = pool.submit(download_audio, CENSOR_MAP[nxt])
        return downloads.pop(tid).result()

    for i, short in enumerate(shorts, 1):
        if only_failed and str(short.id) not in state["failed"]:
            continue
        if stop.is_set():
            break
        track_id, album_id, available = short_info(short)
        track_id = str(track_id)
        # если один трек занял больше 10 минут, в лог попадёт место зависания
        if "watchdog" in state:
            state["watchdog"].cancel()
        state["watchdog"] = threading.Timer(600, faulthandler.dump_traceback)
        state["watchdog"].daemon = True
        state["watchdog"].start()
        logging.info(f"Позиция {i}/{len(shorts)}: {track_id}")
        if progress and (i % 3 == 1 or track_id in CENSOR_MAP):
            progress(f"Обрабатываю трек {i}/{len(shorts)}")

        if track_id in have_ids and track_id not in CENSOR_MAP:
            already += 1
            continue

        # замену ищем раньше проверки доступности: она нужна и для недоступных треков
        if track_id in CENSOR_MAP:
            title = track_name(short)
            try:
                track = short.track or short.fetch_track()
                title = track.title or title
                artist = names(track.artists)
                if (title.lower(), artist.lower()) in have_uploads or f"{track_id}_unc" in " ".join(
                        x for x in have_uploads if isinstance(x, str)):
                    already += 1
                    continue
                logging.info(f"Трек {i}/{len(shorts)}: скачиваю {track_id}")
                data, ext, mime = fetch(track_id)
                if ext == ".mp3":
                    data = strip_inner_id3(data)  # иначе на части файлов биты не меняются
                data = make_unique(data, ext)  # новый отпечаток, звук тот же
                covered = add_cover(data, ext, track, title, artist)
                if covered is data:  # add_cover вернул файл как был: обложки нет
                    no_cover.append(title)
                data = covered
                if stop.is_set():
                    break
                flush()  # всё, что стоит раньше по порядку
                status = "missing"
                for attempt in (1, 2):
                    # загрузчик сам добавляет файл в плейлист, второй раз не вставляем
                    dst = refresh(client, dst)
                    before = {str(t.id) for t in (dst.fetch_tracks() or [])} | late
                    logging.info(f"Отправляю {track_id} (попытка {attempt}): {ext}, {len(data) / 1e6:.1f} МБ")
                    new_id = upload_raw_file(token, dst.kind, f"{track_id}_unc{ext}", data, title, artist, mime)
                    if progress:
                        progress(f"Трек {i}/{len(shorts)}: жду, пока Яндекс обработает «{title}»")
                    dst, status = wait_for_track(
                        client, dst, new_id, stop, before,
                        report=(lambda t: progress(f"Трек {i}/{len(shorts)}: жду {t}")) if progress else None)
                    if status != "missing":
                        break
                    late.add(new_id)  # если появится позже, уберём в конце
            except Exception as e:
                logging.error(f"Замена {track_id} не удалась: {e}")
                state["failed"].add(track_id)
                problems.append(f"{title}: замена не загрузилась, взят оригинал")
            else:
                if status == "stopped":
                    break
                if status != "missing":
                    if status == "not_ready":
                        problems.append(f"{title}: загружен, но пока недоступен")
                    replaced += 1
                    found = [str(t.id) for t in (dst.fetch_tracks() or []) if str(t.id) not in before]
                    if found and not set_meta(token, new_id if new_id in found else found[-1], title, artist):
                        problems.append(f"{title}: не удалось поставить название")
                    state["failed"].discard(track_id)
                    if found:
                        uploaded[track_id] = new_id if new_id in found else found[-1]
                    if track_id in present and found:  # встаём на место оригинала
                        try:
                            dst = put_in_place(client, dst, new_id if new_id in found else found[-1], track_id)
                        except Exception as e:
                            logging.error(f"Не переставил {track_id}: {e}")
                            problems.append(f"{title}: не удалось поставить на место оригинала")
                    elif found:  # новый трек: его место в начале, после предыдущих новых
                        try:
                            dst = move_to(client, dst, uploaded[track_id], head)
                            head += 1
                        except Exception as e:
                            logging.error(f"Не поставил {track_id} в начало: {e}")
                            problems.append(f"{title}: остался в конце плейлиста")
                    continue
                state["failed"].add(track_id)
                problems.append(f"{title}: Яндекс не обработал замену, взят оригинал")

        if track_id in present:
            continue  # оригинал уже на месте
        own = not track_id.isdigit()  # свой загруженный файл: альбома у него нет
        if available is False or (not album_id and not own):
            skipped += 1
            skipped_shorts.append(short)
            continue
        if own:
            flush()  # отдельно, чтобы отказ не затронул пачку
        pending.append((track_id, album_id, short))
        have_ids.add(track_id)
        if own or len(pending) >= 100:
            flush()

    flush()
    logging.info("Проход по трекам закончен, проверяю итог")
    pool.shutdown(wait=False, cancel_futures=True)

    # опоздавшие замены убираем, чтобы не было дублей с оригиналом
    if late:
        try:
            dst = refresh(client, dst)
            keep = {str(t.id) for t in (dst.fetch_tracks() or [])} - late
            dst = rollback(client, dst, keep)
        except Exception as e:
            logging.error(f"Не удалось убрать опоздавшие замены: {e}")

    # проверка в конце: все загруженные замены на месте, иначе их можно повторить
    if uploaded:
        try:
            dst = refresh(client, dst)
            now = {str(t.id) for t in (dst.fetch_tracks() or [])}
            for src_id, rid in uploaded.items():
                if rid not in now:
                    state["failed"].add(src_id)
                    replaced -= 1
                    problems.append(f"{track_name(next(sh for sh in shorts if str(sh.id) == src_id))}: замена пропала из плейлиста")
        except Exception as e:
            logging.error(f"Итоговая проверка не удалась: {e}")
            problems.append("Не удалось проверить итог, открой плейлист и посмотри")

    if not stop.is_set():
        try:
            if progress:
                progress("Расставляю треки по порядку...")
            dst = refresh(client, dst)
            dst = reorder(client, dst, copy_order(shorts, dst.fetch_tracks() or [], uploaded), stop)
        except Exception as e:
            logging.error(f"Порядок не восстановлен: {type(e).__name__}: {e}")
            problems.append("Не удалось восстановить порядок треков, запусти сборку ещё раз")

    state["incomplete"] = bool(stop.is_set() or problems or skipped)
    text = "⏹ Остановлено.\n" if stop.is_set() else ""
    text += f"«{src.title}» → «{dst.title}»" + (" (создан)" if created else "") + "\n"
    text += f"✅ Заменено: {replaced}\n➖ Добавлено оригиналов: {original}"
    if already: text += f"\nУже были: {already}"
    if skipped:
        text += f"\n⚠️ Недоступны и без замены: {skipped}"
        text += "".join(f"\n• {track_name(sh)}" for sh in skipped_shorts[:25])
    if no_cover:
        text += f"\n🖼 Без обложки Яндекса: {len(no_cover)} (" + ", ".join(no_cover[:5]) + ("…" if len(no_cover) > 5 else "") + ")"
    if problems: text += "\n❗ Проблемы:\n" + "\n".join(problems[:30]) + (f"\n…и ещё {len(problems) - 30}" if len(problems) > 30 else "")
    return text

def copy_job(token: str, src_kind, dst_kind, new_name, progress=None) -> str:
    client = get_client(token)
    if not new_name and str(src_kind) == str(dst_kind):
        return "Исходный и целевой плейлист совпадают."
    src = get_playlist(client, src_kind)
    shorts = src.fetch_tracks() or []
    if not shorts: return "В исходном плейлисте нет треков."
    
    items = []
    unavailable = 0
    for short in shorts:
        track_id, album_id, available = short_info(short)
        if available is False or (not album_id and str(track_id).isdigit()):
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
    client = get_client(token)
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
        
    added, skipped = set_playlist_tracks(client, playlist, items, at_start=True)  # альбомы и синглы кладём в начало
    text = f"{label}\nПлейлист «{playlist.title}»" + (" создан.\n" if created else ".\n")
    text += f"Добавлено треков: {added}"
    if skipped: text += f", уже были: {skipped}"
    return text

# ========== 5. TELEGRAM ДИАЛОГ ==========
TOKEN_URL = "https://oauth.yandex.ru/authorize?response_type=token&client_id=23cabbbdc6cd418abb4b39c32c41195d"
TOKEN_RE = re.compile(r"[A-Za-z0-9_\-]{30,200}")
TOKEN_TOOL_URL = "https://github.com/MarshalX/yandex-music-token"
TOKEN_HELP = (
    "🔑 Чтобы пользоваться ботом, пришли токен своей Яндекс.Музыки.\n\n"
    "Как его получить:\n"
    "1. Нажми «Получить токен» ниже, войди в Яндекс и разреши доступ.\n"
    "2. Тебя перекинет на music.yandex.ru, а в адресе будет ...#access_token=ТОКЕН&token_type=...\n"
    "3. Скопируй всё между «access_token=» и «&». Удобнее с компьютера: в телефоне адрес может быстро "
    "исчезнуть. Тогда открой ссылку в браузере на ПК или воспользуйся расширением по второй кнопке.\n"
    "4. Отправь мне: /start ТВОЙ_ТОКЕН (можно и просто токен, без команды).\n\n"
    "🔒 Токен даёт доступ к твоей Музыке, поэтому: я сразу удаляю твоё сообщение с ним, держу токен только "
    "в памяти и не пишу на диск. Когда бесплатный сервер засыпает или перезапускается, токен забывается, "
    "и его нужно прислать снова. /logout удаляет его сразу. Присылай токен, только если доверяешь владельцу бота."
)
TOKEN_KEYBOARD = InlineKeyboardMarkup([
    [InlineKeyboardButton("🔑 Получить токен", url=TOKEN_URL)],
    [InlineKeyboardButton("🧩 Расширение для токена", url=TOKEN_TOOL_URL)],
])

def forget_user(user_id: int):
    job = JOBS.pop(user_id, None)
    if job:
        job["stop"].set()
    token = USER_TOKENS.pop(user_id, None)
    CLIENTS.pop(token, None)

async def gate(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Пускает дальше владельцев и тех, кто уже прислал токен."""
    user, chat = update.effective_user, update.effective_chat
    if not user or not chat or chat.type != "private":
        raise ApplicationHandlerStop
    if user.id in OWNER_IDS:
        return

    msg = update.message
    text = (msg.text or "").strip() if msg else ""
    if text == "/logout":
        forget_user(user.id)
        context.user_data.clear()
        await chat.send_message("Токен удалён. Чтобы вернуться, отправь /start ТОКЕН.")
        raise ApplicationHandlerStop

    parts = text.split()
    token = None
    if len(parts) == 2 and parts[0] == "/start":
        token = parts[1]
    elif len(parts) == 1 and TOKEN_RE.fullmatch(text) and (user.id not in USER_TOKENS or text.startswith("y0_")):
        token = text

    if token:
        try:
            await msg.delete()  # чтобы токен не лежал в чате
        except Exception:
            pass
        try:
            client = await asyncio.to_thread(lambda: Client(token).init())
            if not client.me.account.uid:
                raise ValueError("нет аккаунта")
        except Exception as e:
            logging.warning(f"Токен пользователя не прошёл проверку: {type(e).__name__}")
            await chat.send_message("Не получилось войти с этим токеном.\n\n" + TOKEN_HELP, reply_markup=TOKEN_KEYBOARD)
            raise ApplicationHandlerStop
        forget_user(user.id)
        USER_TOKENS[user.id], CLIENTS[token] = token, client
        context.user_data.clear()
        await chat.send_message("✅ Вход выполнен. Что делаем?", reply_markup=menu_for(update))
        raise ApplicationHandlerStop

    if user.id not in USER_TOKENS:
        if update.callback_query:
            await update.callback_query.answer()
        await chat.send_message(TOKEN_HELP, reply_markup=TOKEN_KEYBOARD)
        raise ApplicationHandlerStop

class PerUserProcessor(BaseUpdateProcessor):
    """Разные пользователи обслуживаются параллельно, один и тот же по очереди."""
    def __init__(self):
        super().__init__(64)
        self.locks = {}

    async def do_process_update(self, update, coroutine):
        user = getattr(update, "effective_user", None)
        async with self.locks.setdefault(user.id if user else 0, asyncio.Lock()):
            await coroutine

    async def initialize(self): pass
    async def shutdown(self): pass

async def ensure_webhook(app: Application):
    """Если вебхук пропал или указывает не туда, ставим его заново."""
    expected = f"{BASE_URL}/{WEBHOOK_SECRET}"
    slow = dict(read_timeout=30, write_timeout=30, connect_timeout=30, pool_timeout=30)  # по умолчанию всего 5 секунд
    for attempt in range(3):
        try:
            info = await app.bot.get_webhook_info(**slow)
            if info.url != expected or (info.allowed_updates and "callback_query" not in info.allowed_updates):
                logging.warning("Вебхук пропал или настроен не так, ставлю заново")
                await app.bot.set_webhook(url=expected, secret_token=WEBHOOK_SECRET, allowed_updates=Update.ALL_TYPES, **slow)
                logging.info("Вебхук восстановлен")
            return
        except Exception as e:
            logging.warning(f"Проверка вебхука не удалась ({attempt + 1}/3): {e}")
            await asyncio.sleep(10)

async def keep_alive(app: Application):
    """Бесплатный Render усыпляет сервис через 15 минут без входящих запросов: пингуем свой публичный адрес."""
    await asyncio.sleep(60)
    while True:
        try:
            r = await asyncio.to_thread(requests.get, f"{BASE_URL}/health", timeout=30)
            logging.info(f"Пинг /health: {r.status_code}")
        except requests.RequestException as e:
            logging.warning(f"Пинг не прошёл: {e}")
        await ensure_webhook(app)
        await asyncio.sleep(300)

def add_health_route():
    """GET / и /health отвечают 200: для внешнего монитора (UptimeRobot) и самопинга."""
    try:
        import tornado.web
        from telegram.ext._utils import webhookhandler

        class Health(tornado.web.RequestHandler):
            def get(self):
                self.write("ok")
            head = get

        original_init = webhookhandler.WebhookAppClass.__init__

        def patched(self, *a, **k):
            original_init(self, *a, **k)
            self.add_handlers(r".*", [(r"/health/?", Health), (r"/?", Health)])

        webhookhandler.WebhookAppClass.__init__ = patched
    except Exception as e:
        logging.warning(f"Маршрут /health не добавлен: {e}")

async def post_init(app: Application):
    asyncio.get_running_loop().set_default_executor(ThreadPoolExecutor(max_workers=32))
    app.bot_data["keep_alive"] = asyncio.create_task(keep_alive(app))  # ссылка, чтобы задачу не убрал сборщик мусора

async def on_error(update, context: ContextTypes.DEFAULT_TYPE):
    logging.error("Ошибка обработчика", exc_info=context.error)
    if isinstance(update, Update) and update.effective_chat:
        await update.effective_chat.send_message("Что-то пошло не так. Нажми /start и попробуй ещё раз.")

BUILD_SLOTS = asyncio.Semaphore(3)  # больше сборок разом не помещается в память Render

async def safe_edit(msg, text: str, markup=None):
    try: await msg.edit_text(text, reply_markup=markup)
    except Exception: pass

def playlist_rows(playlists: dict, prefix: str, exclude=None):
    return [
        [InlineKeyboardButton(title or "Без названия", callback_data=f"{prefix}:{pk}")]
        for pk, title in list(playlists.items())[:MAX_PLAYLIST_BUTTONS + 1]
        if pk != exclude
    ][:MAX_PLAYLIST_BUTTONS]

async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    context.user_data.clear()
    await update.message.reply_text("Что делаем?", reply_markup=menu_for(update))
    return KIND

async def to_menu(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    context.user_data.clear()
    await query.edit_message_text("Что делаем?", reply_markup=menu_for(update))
    return KIND

async def got_kind(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    if JOBS.get(update.effective_user.id, {}).get("running"):
        await query.answer("Идёт сборка: дождись конца или нажми «Остановить».", show_alert=True)
        return None
    await query.answer()
    kind = query.data.split(":", 1)[1]
    ud = context.user_data
    ud.clear()
    ud["kind"] = kind
    if kind == "reload":  # перечитать базу вручную, например после правок в репозитории на GitHub
        if update.effective_user.id not in OWNER_IDS:
            await query.edit_message_text("Это только для админов.", reply_markup=BACK_KEYBOARD)
            return KIND
        await query.edit_message_text("Обновляю базу замен, это займёт несколько секунд...")
        await asyncio.to_thread(load_censor_map)
        own = sum(1 for u in CENSOR_MAP.values() if u.startswith(OWN_API))
        await query.edit_message_text(f"✅ База обновлена: всего замен {len(CENSOR_MAP)}, из твоего репозитория {own}.",
                                      reply_markup=menu_for(update))
        return KIND
    if kind == "addrepo":
        if not OWN_REPO_ON or update.effective_user.id not in OWNER_IDS:
            await query.edit_message_text("Это только для админов, и в окружении нужны GITHUB_TOKEN и GITHUB_REPO.", reply_markup=BACK_KEYBOARD)
            return KIND
        await query.edit_message_text(ADD_PROMPT, reply_markup=BACK_KEYBOARD)
        return ADD_ID
    try:
        # в «Мне нравится» mp3 не загружаем
        playlists = await asyncio.to_thread(list_playlists, ym_token(update.effective_user.id), kind != "upload")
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
    await update.effective_chat.send_message("Что дальше?", reply_markup=menu_for(update))
    return KIND

JOBS = {}  # user_id -> состояние последней сборки

STOP_KEYBOARD = InlineKeyboardMarkup([[InlineKeyboardButton("⏹ Остановить", callback_data="unc:stop")]])
def retry_keyboard(state: dict):
    rows = []
    if state.get("failed"):
        rows.append([InlineKeyboardButton(f"🔁 Повторить неудачные ({len(state['failed'])})", callback_data="unc:failed")])
    rows.append([InlineKeyboardButton("♻️ Откатить и собрать заново", callback_data="unc:retry")])
    rows.append([BACK_BUTTON])
    return InlineKeyboardMarkup(rows)

async def keep_awake():
    """Бесплатный Render засыпает без входящих запросов, поэтому во время сборки пингуем себя."""
    while True:
        await asyncio.sleep(300)
        try:
            await asyncio.to_thread(requests.get, BASE_URL, timeout=30)
        except requests.RequestException as e:
            logging.warning(f"Пинг не прошёл: {e}")

async def run_uncensor(update: Update, msg, job: dict):
    loop = asyncio.get_running_loop()

    async def edit(text, markup):
        try:
            await msg.edit_text(text[:4000], reply_markup=markup)
        except Exception:
            pass

    def progress(text: str):
        if job["stop"].is_set():
            return
        try:
            asyncio.run_coroutine_threadsafe(edit(text, STOP_KEYBOARD), loop).result(10)
        except Exception:
            pass

    pinger = asyncio.create_task(keep_awake())
    try:
        if BUILD_SLOTS.locked():
            await edit("Жду очереди: сейчас собирают другие пользователи.", STOP_KEYBOARD)
        async with BUILD_SLOTS:
            if job["stop"].is_set():
                result = "⏹ Остановлено."
                await edit(result, None)
                return
            result = await asyncio.to_thread(
                uncensor_job, ym_token(update.effective_user.id), job["src"], job["state"], job["stop"], progress)
        retry = job["state"].get("incomplete", False)
    except Exception as e:
        logging.exception("uncensor failed")
        result, retry = f"Ошибка: {e}", True
    finally:
        pinger.cancel()
        if "watchdog" in job["state"]:  # и после ошибки тоже
            job["state"].pop("watchdog").cancel()
        job["running"] = False
    await edit(result, retry_keyboard(job["state"]) if retry else None)
    if not retry:
        await update.effective_chat.send_message("Что дальше?", reply_markup=menu_for(update))

async def start_uncensor(update: Update, context: ContextTypes.DEFAULT_TYPE, msg, src_kind, state):
    user_id = update.effective_user.id
    if JOBS.get(user_id, {}).get("running"):
        await update.effective_chat.send_message("Сборка уже идёт. Останови её или дождись конца.")
        return
    job = JOBS[user_id] = {"src": src_kind, "state": state, "stop": threading.Event(), "running": True}
    await safe_edit(msg, "Собираю плейлист без цензуры...", STOP_KEYBOARD)
    # в фоне, иначе бот не увидит нажатие «Остановить»
    context.application.create_task(run_uncensor(update, msg, job), update=update)

async def uncensor_button(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    job = JOBS.get(update.effective_user.id)
    if not job:
        await query.answer("Бот перезапускался, начни заново: /start", show_alert=True)
        return
    if query.data == "unc:stop":
        job["stop"].set()
        await query.answer("Останавливаю...")
        return
    await query.answer()
    if not job["running"]:
        job["state"]["mode"] = "failed" if query.data == "unc:failed" else "full"
    await start_uncensor(update, context, query.message, job["src"], job["state"])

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
        await start_uncensor(update, context, query.message, value, {})
        return KIND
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

def create_playlist(token: str, name: str):
    playlist, _ = get_or_create_playlist(get_client(token), name)
    return playlist.kind, playlist.title

async def got_newname(update: Update, context: ContextTypes.DEFAULT_TYPE):
    ud = context.user_data
    name = update.message.text.strip()
    kind = ud.get("kind")
    if not kind or (kind == "copy" and "src_kind" not in ud):
        await update.message.reply_text("Диалог сбросился.", reply_markup=BACK_KEYBOARD)
        return KIND
    if not name:
        await update.message.reply_text("Название пустое, напиши ещё раз.", reply_markup=BACK_KEYBOARD)
        return NEWNAME
    if kind == "copy":
        msg = await update.message.reply_text("Копирую, это может занять несколько минут...")
        return await do_copy(update, context, msg, None, name)
    if kind == "upload":
        try:
            pl_kind, title = await asyncio.to_thread(create_playlist, ym_token(update.effective_user.id), name)
        except Exception as e:
            logging.exception("create playlist failed")
            await update.message.reply_text(f"Не получилось создать плейлист: {e}", reply_markup=BACK_KEYBOARD)
            return NEWNAME
        ud["playlist_kind"], ud["playlist_name"] = str(pl_kind), title
        await update.message.reply_text(UPLOAD_PROMPT.format(name=title), reply_markup=BACK_KEYBOARD)
        return UPLOAD
    # сингл и альбом: плейлист создаст run_job после выбора трека
    ud["new_name"] = name
    await update.message.reply_text(f"Новый плейлист: {name}\nНазвание трека или альбома:", reply_markup=BACK_KEYBOARD)
    return TITLE

async def choose_button_hint(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text("Выбери плейлист кнопкой выше или вернись в меню.", reply_markup=BACK_KEYBOARD)
    return PLAYLIST

async def send_file_hint(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text("Жду аудиофайл (до 20 МБ).", reply_markup=BACK_KEYBOARD)
    return UPLOAD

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
    cands = ud.pop("cands", None)  # второе нажатие не добавит трек дважды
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
    await update.effective_chat.send_message("Что дальше?", reply_markup=menu_for(update))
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
        data = await tg_download(context.bot, media.file_id)
        await asyncio.to_thread(upload_mp3, ym_token(update.effective_user.id), ud["playlist_kind"], name, data)
        text = f"✅ Загружено: {name}\nМожешь прислать следующий файл."
    except Exception as e:
        logging.exception("upload failed")
        text = f"Ошибка загрузки «{name}»: {e}"
    await status.edit_text(text, reply_markup=BACK_KEYBOARD)
    return UPLOAD

ADD_PROMPT = ("Какой трек заменяем (оригинал с цензурой)? Напиши название, лучше с артистом, "
              "и я найду его. Можно прислать ссылку на трек или его ID.\n\n"
              "📦 Или пришли сразу несколько аудиофайлов (до 30): я сам определю по тегам и названию, "
              "что это за трек, а тебе останется подтверждать.")

def parse_track_id(text: str):
    m = re.search(r"track/(\d+)", text) or re.fullmatch(r"\s*(\d+)(?::\d+)?\s*", text)
    return m.group(1) if m else None

async def tg_download(bot, file_id: str) -> bytes:
    """Скачивает файл из Telegram: с Render ответы иногда идут дольше 5 секунд, поэтому большие тайм-ауты и повторы."""
    slow = dict(read_timeout=60, write_timeout=60, connect_timeout=30, pool_timeout=30)
    last = None
    for attempt in range(4):
        try:
            tg_file = await bot.get_file(file_id, **slow)
            return bytes(await tg_file.download_as_bytearray(**slow))
        except Exception as e:
            last = e
            logging.warning(f"Скачивание из Telegram не удалось ({attempt + 1}/4): {type(e).__name__}")
            await asyncio.sleep(3 * (attempt + 1))
    raise RuntimeError(f"Telegram не отдал файл ({type(last).__name__})")

def with_yandex_cover(token: str, track_id: str, data: bytes, ext: str, title: str, artist: str) -> bytes:
    """Вшивает в файл обложку трека из Яндекс.Музыки, чтобы в репозитории лежал файл с правильной обложкой."""
    try:
        res = get_client(token).tracks([track_id])
        if res:
            return add_cover(data, ext, res[0], title, artist)
    except Exception as e:
        logging.warning(f"Обложку {track_id} не получили: {e}")
    return data

def lookup_track(token: str, track_id: str):
    res = get_client(token).tracks([track_id])
    if not res:
        return None
    return res[0].title or "Без названия", names(res[0].artists)

def is_admin(update) -> bool:
    return OWN_REPO_ON and update.effective_user.id in OWNER_IDS

def source_of(track_id: str):
    """Где уже лежит замена: «твой репозиторий» или имя чужого репозитория; None, если замены нет."""
    url = CENSOR_MAP.get(str(track_id))
    if not url:
        return None
    if url.startswith(OWN_API):
        return "в твоём репозитории"
    m = re.search(r"githubusercontent\.com/([^/]+/[^/]+)/", url)
    return f"в базе ({m.group(1)})" if m else "в базе"

def exists_note(track_id: str) -> str:
    src = source_of(track_id)
    if not src:
        return ""
    if src == "в твоём репозитории":
        return "\n\n⚠️ Замена для него уже есть в твоём репозитории. Добавить файл, чтобы заменить её?"
    return f"\n\n⚠️ Замена для него уже есть {src}. Добавить свой файл, чтобы он был в приоритете?"

def search_any_tracks(token: str, query: str):
    """Поиск без фильтра по доступности: заменяют как раз заблокированные и цензурные треки."""
    res = get_client(token).search(query, type_="track")
    tracks = res.tracks.results if res and res.tracks and res.tracks.results else []
    found = []
    for t in tracks[:MAX_RESULTS]:
        label = f"{names(t.artists)} — {t.title}"
        if t.albums and t.albums[0].title and t.albums[0].title != t.title:
            label += f" · {t.albums[0].title}"
        if t.available is False:
            label = "🚫 " + label
        if source_of(str(t.id)):
            label += " 📦"
        found.append({"id": str(t.id), "title": t.title or "Без названия", "artist": names(t.artists), "label": label})
    return found

async def ask_for_file(send, ud, track_id: str, title: str, artist: str):
    ud.update(kind="addrepo", add_id=track_id, add_title=title, add_artist=artist)
    await send(f"{artist} — {title} (ID {track_id}){exists_note(track_id)}\n\n"
               "Пришли аудиофайл (mp3, m4a, flac или ogg, до 20 МБ). Если добавлять не нужно, вернись в меню.",
               reply_markup=BACK_KEYBOARD)

async def got_add_id(update: Update, context: ContextTypes.DEFAULT_TYPE):
    ud = context.user_data
    msg = update.message
    if not is_admin(update):
        await msg.reply_text("Это только для админов.", reply_markup=BACK_KEYBOARD)
        return KIND
    text = (msg.text or "").strip()
    token = ym_token(update.effective_user.id)
    track_id = parse_track_id(text)
    if track_id:  # ссылка или ID
        try:
            info = await asyncio.to_thread(lookup_track, token, track_id)
        except Exception as e:
            logging.exception("lookup failed")
            await msg.reply_text(f"Не получилось найти трек: {e}", reply_markup=BACK_KEYBOARD)
            return ADD_ID
        if not info:
            await msg.reply_text("Трека с таким ID нет в Яндекс.Музыке.", reply_markup=BACK_KEYBOARD)
            return ADD_ID
        await ask_for_file(msg.reply_text, ud, track_id, info[0], info[1])
        return ADD_FILE
    # обычный текст: ищем по названию
    try:
        found = await asyncio.to_thread(search_any_tracks, token, text)
    except Exception as e:
        logging.exception("search failed")
        await msg.reply_text(f"Поиск не удался: {e}", reply_markup=BACK_KEYBOARD)
        return ADD_ID
    if not found:
        await msg.reply_text("Ничего не нашёл. Попробуй написать иначе или пришли ссылку на трек.", reply_markup=BACK_KEYBOARD)
        return ADD_ID
    ud["add_cands"] = found
    rows = [[InlineKeyboardButton(c["label"][:60], callback_data=f"addc:{i}")] for i, c in enumerate(found)]
    rows.append([BACK_BUTTON])
    await msg.reply_text("Выбери трек (🚫 недоступен, 📦 замена уже есть в базе):", reply_markup=InlineKeyboardMarkup(rows))
    return ADD_ID

async def got_add_choice(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    ud = context.user_data
    cands = ud.get("add_cands")
    idx = int(query.data.split(":", 1)[1])
    if not is_admin(update) or not cands or idx >= len(cands):
        await query.edit_message_text("Список устарел. Напиши название трека ещё раз.", reply_markup=BACK_KEYBOARD)
        return ADD_ID
    c = cands[idx]
    await ask_for_file(query.edit_message_text, ud, c["id"], c["title"], c["artist"])
    return ADD_FILE

async def got_add_file(update: Update, context: ContextTypes.DEFAULT_TYPE):
    ud = context.user_data
    msg = update.message
    if not is_admin(update) or "add_id" not in ud:
        await msg.reply_text("Диалог сбросился. Начни с главного меню.", reply_markup=BACK_KEYBOARD)
        return KIND
    media = msg.audio or msg.document
    if (media.file_size or 0) > MAX_UPLOAD_BYTES:
        await msg.reply_text("Файл больше 20 МБ: Telegram не даёт боту его скачать.", reply_markup=BACK_KEYBOARD)
        return ADD_FILE
    status = await msg.reply_text("Проверяю и загружаю в репозиторий...")
    try:
        data = await tg_download(context.bot, media.file_id)
        kind = sniff_audio(data)
        if len(data) < 100000 or not kind:
            await status.edit_text("Это не похоже на аудиофайл (mp3, m4a, flac, ogg). Пришли другой.", reply_markup=BACK_KEYBOARD)
            return ADD_FILE
        track_id, title, artist = ud["add_id"], ud["add_title"], ud["add_artist"]
        data = await asyncio.to_thread(with_yandex_cover, ym_token(update.effective_user.id), track_id, data, kind[0], title, artist)
        url = await asyncio.to_thread(add_track_to_repo, track_id, data, kind[0], title, artist)
        CENSOR_MAP[track_id] = url  # работает сразу, без перезапуска
    except Exception as e:
        logging.exception("add to repo failed")
        await status.edit_text(f"Не получилось записать в репозиторий: {e}\nМожно прислать файл ещё раз.", reply_markup=BACK_KEYBOARD)
        return ADD_FILE
    for key in ("add_id", "add_title", "add_artist"):
        ud.pop(key, None)
    await status.edit_text(f"✅ В базе: {artist} — {title}\nНапиши название следующего трека. "
                           "Потом запусти «без цензуры»: оригиналы в копии заменятся.", reply_markup=BACK_KEYBOARD)
    return ADD_ID

# ---------- пачка файлов: бот угадывает трек, админ подтверждает ----------
def norm_text(x: str) -> str:
    x = re.sub(r"[\[(].*?[\])]", " ", (x or "").lower().replace("ё", "е"))
    return re.sub(r"[^\w]+", " ", x).strip()

def file_hints(data: bytes, name: str, tg_title=None, tg_artist=None):
    """Название и артист: из тегов файла, затем из данных Telegram, затем из имени файла."""
    import io
    title = artist = None
    try:
        import mutagen
        f = mutagen.File(io.BytesIO(data), easy=True)
        if f is not None and f.tags:
            title = (f.tags.get("title") or [None])[0]
            artist = (f.tags.get("artist") or [None])[0]
    except Exception:
        pass
    title, artist = title or tg_title, artist or tg_artist
    if not title:
        stem = re.sub(r"\.\w{2,4}$", "", name).replace("_", " ")
        stem = re.sub(r"^\s*\d{1,3}[\s.\-)]+", "", stem)
        if " - " in stem:
            a, t = stem.split(" - ", 1)
            artist, title = artist or a.strip(), t.strip()
        else:
            title = stem.strip()
    return (title or "").strip(), (artist or "").strip()

def match_score(c, title: str, artist: str) -> float:
    from difflib import SequenceMatcher
    t = SequenceMatcher(None, norm_text(title), norm_text(c["title"])).ratio()
    if not artist:
        return t
    a = SequenceMatcher(None, norm_text(artist), norm_text(c["artist"])).ratio()
    if norm_text(artist) and norm_text(artist) in norm_text(c["artist"]):
        a = max(a, 0.9)
    return 0.65 * t + 0.35 * a

def rank_candidates(cands, title: str, artist: str):
    return sorted(cands, key=lambda c: match_score(c, title, artist), reverse=True)

def batch_search(token: str, title: str, artist: str):
    query = f"{artist} {title}".strip()
    found = search_any_tracks(token, query)
    if not found and artist:
        found = search_any_tracks(token, title)
    return rank_candidates(found, title, artist)

def review_text(cur: dict, left: int) -> str:
    c = cur["cands"][cur["i"]] if cur["cands"] else None
    head = f"Файл {cur['n']}/{cur['total']}: {cur['name']}\nПо файлу: {cur['artist'] or '?'} — {cur['title'] or '?'}"
    if not c:
        return head + "\n\nНичего не нашёл. Нажми «Свой запрос» или пропусти."
    note = exists_note(c["id"])
    return (head + f"\n\nНашёл ({cur['i'] + 1}/{len(cur['cands'])}):\n{c['label']}\nID {c['id']}"
            + (note or "\n\nЭто он?") + (f"\n\nВ очереди ещё: {left}" if left else ""))

def review_keyboard(cur: dict):
    rows = []
    if cur["cands"]:
        exists = bool(source_of(cur["cands"][cur["i"]]["id"]))
        rows.append([InlineKeyboardButton("✅ Да, заменить" if exists else "✅ Подтвердить", callback_data="bt:ok")])
        if len(cur["cands"]) > 1:
            rows.append([InlineKeyboardButton("➡️ Другой вариант", callback_data="bt:next")])
    rows.append([InlineKeyboardButton("🔍 Свой запрос", callback_data="bt:query"),
                 InlineKeyboardButton("⏭ Пропустить", callback_data="bt:skip")])
    rows.append([InlineKeyboardButton("⏹ Закончить", callback_data="bt:stop")])
    return InlineKeyboardMarkup(rows)

async def batch_add_file(update: Update, context: ContextTypes.DEFAULT_TYPE):
    ud = context.user_data
    msg = update.message
    if not is_admin(update):
        await msg.reply_text("Это только для админов.", reply_markup=BACK_KEYBOARD)
        return KIND
    media = msg.audio or msg.document
    queue = ud.setdefault("queue", [])
    ud["kind"] = "addrepo"
    if (media.file_size or 0) > MAX_UPLOAD_BYTES:
        await msg.reply_text(f"«{getattr(media, 'file_name', None) or 'файл'}» больше 20 МБ, пропускаю.")
        return ADD_BATCH
    if len(queue) >= MAX_BATCH:
        await msg.reply_text(f"Максимум {MAX_BATCH} файлов за раз.")
        return ADD_BATCH
    queue.append({"file_id": media.file_id, "name": getattr(media, "file_name", None) or "track.mp3",
                  "tg_title": getattr(media, "title", None), "tg_artist": getattr(media, "performer", None)})
    ud["total"] = ud.get("total", 0) + 1
    if not ud.get("reviewing"):  # пока копим файлы, держим одно сообщение со счётчиком
        kb = InlineKeyboardMarkup([[InlineKeyboardButton(f"📋 Разобрать списком ({len(queue)})", callback_data="bt:list")],
                                   [InlineKeyboardButton("👆 По одному", callback_data="bt:go")], [BACK_BUTTON]])
        text = (f"Принято файлов: {len(queue)}. Когда отправишь все, нажми «Разобрать списком»: "
                "я покажу весь результат одним сообщением, а ты поправишь только неверное.")
        if "count_msg" in ud:
            try:
                await context.bot.edit_message_text(text, chat_id=msg.chat_id, message_id=ud["count_msg"], reply_markup=kb)
                return ADD_BATCH
            except Exception:
                pass
        ud["count_msg"] = (await msg.reply_text(text, reply_markup=kb)).message_id
    return ADD_BATCH

async def review_next(update: Update, context: ContextTypes.DEFAULT_TYPE):
    ud = context.user_data
    chat = update.effective_chat
    token = ym_token(update.effective_user.id)
    while ud.get("queue"):
        item = ud["queue"].pop(0)
        ud["done_n"] = ud.get("done_n", 0) + 1
        try:
            data = await tg_download(context.bot, item["file_id"])
            kind = sniff_audio(data)
            if len(data) < 100000 or not kind:
                raise ValueError("не аудиофайл")
            title, artist = file_hints(data, item["name"], item["tg_title"], item["tg_artist"])
            cands = await asyncio.to_thread(batch_search, token, title, artist)
        except Exception as e:
            logging.warning(f"Файл пачки не обработан: {e}")
            ud["skipped"] = ud.get("skipped", 0) + 1
            await chat.send_message(f"«{item['name']}»: пропускаю ({e}). Можно прислать этот файл ещё раз.")
            continue
        ud["cur"] = {"data": data, "ext": kind[0], "name": item["name"], "title": title, "artist": artist,
                     "cands": cands, "i": 0, "n": ud["done_n"], "total": ud["total"]}
        ud["reviewing"] = True
        await chat.send_message(review_text(ud["cur"], len(ud["queue"])), reply_markup=review_keyboard(ud["cur"]))
        return
    await finish_batch(update, context)

async def finish_batch(update: Update, context: ContextTypes.DEFAULT_TYPE):
    ud = context.user_data
    added, skipped = ud.get("added", 0), ud.get("skipped", 0)
    for k in ("queue", "cur", "reviewing", "count_msg", "total", "done_n", "added", "skipped", "items", "await_q"):
        ud.pop(k, None)
    await update.effective_chat.send_message(
        f"Готово: добавлено {added}, пропущено {skipped}.\nТеперь запусти «без цензуры»: оригиналы заменятся.",
        reply_markup=menu_for(update))

async def batch_button(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    ud = context.user_data
    if not is_admin(update):
        await query.answer("Только для админов.", show_alert=True)
        return KIND
    action = query.data.split(":", 1)[1]
    await query.answer()
    if action == "list":
        if not ud.get("queue"):
            await query.edit_message_text("Очередь пуста. Пришли файлы.", reply_markup=BACK_KEYBOARD)
            return ADD_BATCH
        ud["reviewing"] = True
        await query.edit_message_text(f"Анализирую {len(ud['queue'])} файл(ов)...")
        await bulk_analyze(update, context, query.message)
        return ADD_BATCH
    if action == "go":
        if not ud.get("queue"):
            await query.edit_message_text("Очередь пуста. Пришли файлы.", reply_markup=BACK_KEYBOARD)
            return ADD_BATCH
        await query.edit_message_text(f"Разбираю {len(ud['queue'])} файл(ов)...")
        await review_next(update, context)
        return ADD_BATCH if ud.get("reviewing") else ADD_ID
    cur = ud.get("cur")
    if not cur and action != "stop":
        await query.edit_message_text("Этот вопрос уже неактуален.", reply_markup=BACK_KEYBOARD)
        return ADD_BATCH
    if action == "next":
        cur["i"] = (cur["i"] + 1) % len(cur["cands"])
        await query.edit_message_text(review_text(cur, len(ud["queue"])), reply_markup=review_keyboard(cur))
    elif action == "query":
        ud["await_query"] = True
        await query.edit_message_text(review_text(cur, len(ud["queue"])) + "\n\nНапиши название трека, как искать:")
    elif action == "skip":
        ud["skipped"] = ud.get("skipped", 0) + 1
        ud.pop("cur", None)
        await query.edit_message_text(f"⏭ Пропущено: {cur['name']}")
        await review_next(update, context)
    elif action == "ok":
        c = cur["cands"][cur["i"]]
        await query.edit_message_text(f"Записываю: {c['label']}...")
        try:
            data = await asyncio.to_thread(with_yandex_cover, ym_token(update.effective_user.id), c["id"],
                                           cur["data"], cur["ext"], c["title"], c["artist"])
            url = await asyncio.to_thread(add_track_to_repo, c["id"], data, cur["ext"], c["title"], c["artist"])
            CENSOR_MAP[c["id"]] = url
        except Exception as e:
            logging.exception("batch add failed")
            await query.edit_message_text(f"Не получилось записать: {e}\nМожно нажать «Подтвердить» ещё раз.",
                                          reply_markup=review_keyboard(cur))
            return ADD_BATCH
        ud["added"] = ud.get("added", 0) + 1
        ud.pop("cur", None)
        await query.edit_message_text(f"✅ {c['label']}")
        await review_next(update, context)
    elif action == "stop":
        await finish_batch(update, context)
    return ADD_BATCH if ud.get("reviewing") else ADD_ID  # после конца пачки снова ждём название

async def batch_text(update: Update, context: ContextTypes.DEFAULT_TYPE):
    ud = context.user_data
    cur = ud.get("cur")
    if not is_admin(update):
        return KIND
    if ud.get("await_q") is not None and ud.get("items"):
        return await bulk_text_query(update, context)
    if not cur:
        await update.message.reply_text("Сначала нажми «Разобрать» или пришли ещё файлы.")
        return ADD_BATCH
    ud.pop("await_query", None)
    query_text = update.message.text.strip()
    try:
        found = await asyncio.to_thread(search_any_tracks, ym_token(update.effective_user.id), query_text)
    except Exception as e:
        await update.message.reply_text(f"Поиск не удался: {e}")
        return ADD_BATCH
    cur["cands"], cur["i"] = rank_candidates(found, query_text, ""), 0
    await update.message.reply_text(review_text(cur, len(ud["queue"])), reply_markup=review_keyboard(cur))
    return ADD_BATCH

# ---------- списочный разбор: одно сообщение на всю пачку ----------
CONFIDENT = 0.8

def bulk_cand(it):
    return it["cands"][it["i"]] if it["cands"] else None

def bulk_status(it) -> str:
    c = bulk_cand(it)
    if not c:
        return "none"
    if source_of(c["id"]):
        return "exists"
    return "ok" if it.get("manual") or match_score(c, it["title"], it["artist"]) >= CONFIDENT else "weak"

def bulk_line(n: int, it: dict) -> str:
    st = bulk_status(it)
    if it.get("done"):
        return f"{n} ✅ добавлено: {bulk_cand(it)['label'][:60]}"
    if st == "none":
        return f"{n} ❌ {it.get('error') or 'не нашёл'}: {it['name'][:40]}"
    mark = "☑️" if it["inc"] else "⬜"
    note = {"ok": "", "weak": "  ❓ не уверен", "exists": f"  ⚠️ уже есть {source_of(bulk_cand(it)['id'])}"}[st]
    return f"{n} {mark} {bulk_cand(it)['label'][:60]}{note}"

def bulk_text(items) -> str:
    lines = "\n".join(bulk_line(i + 1, it) for i, it in enumerate(items))
    head = f"Разобрал {len(items)} файл(ов). Нажми номер, чтобы поправить.\n\n"
    legend = ("\n\n☑️ добавлю, ⬜ пропущу\n❓ не уверен в совпадении\n⚠️ замена уже есть в базе: по умолчанию пропущу, "
              "нажми номер и включи, чтобы заменить\n❌ не нашёл")
    return (head + lines + legend)[:4000]

def bulk_keyboard(items):
    btns = []
    for i, it in enumerate(items):
        if it.get("done"):
            label = f"{i + 1}✅"
        elif not it["cands"]:
            label = f"{i + 1}❌"
        else:
            label = f"{i + 1}{'☑️' if it['inc'] else '⬜'}"
        btns.append(InlineKeyboardButton(label, callback_data=f"bk:open:{i}"))
    rows = [btns[k:k + 5] for k in range(0, len(btns), 5)]
    selectable = [it for it in items if it["cands"] and not it.get("done")]
    if selectable:
        all_on = all(it["inc"] for it in selectable)
        rows.append([InlineKeyboardButton("⬜ Снять все" if all_on else "☑️ Выбрать все", callback_data="bk:sel")])
    k = sum(1 for it in items if it["inc"] and it["cands"] and not it.get("done"))
    if k:
        rows.append([InlineKeyboardButton(f"✅ Добавить выбранные ({k})", callback_data="bk:all")])
    rows.append([InlineKeyboardButton("⏹ Закрыть", callback_data="bk:close")])
    return InlineKeyboardMarkup(rows)

def bulk_detail_text(n: int, it: dict) -> str:
    head = f"Файл {n}: {it['name']}\nПо файлу: {it['artist'] or '?'} — {it['title'] or '?'}"
    c = bulk_cand(it)
    if not c:
        return head + "\n\nНичего не нашёл. Нажми «Свой запрос»."
    state = "будет добавлено" if it["inc"] else "не будет добавлено"
    return (head + f"\n\nВариант {it['i'] + 1}/{len(it['cands'])}:\n{c['label']}\nID {c['id']}"
            + exists_note(c["id"]).replace("Добавить файл, чтобы заменить её?", "").replace(
                "Добавить свой файл, чтобы он был в приоритете?", "") + f"\n\nСейчас: {state}.")

def bulk_detail_keyboard(i: int, it: dict):
    rows = []
    if it["cands"]:
        rows.append([InlineKeyboardButton("⬜ Не добавлять" if it["inc"] else "☑️ Добавить", callback_data=f"bk:tog:{i}")])
        if len(it["cands"]) > 1:
            rows.append([InlineKeyboardButton("➡️ Другой вариант", callback_data=f"bk:next:{i}")])
    rows.append([InlineKeyboardButton("🔍 Свой запрос", callback_data=f"bk:q:{i}")])
    rows.append([InlineKeyboardButton("⬅️ К списку", callback_data="bk:back")])
    return InlineKeyboardMarkup(rows)

async def bulk_analyze(update: Update, context: ContextTypes.DEFAULT_TYPE, msg):
    ud = context.user_data
    token = ym_token(update.effective_user.id)
    queue, ud["queue"] = ud["queue"], []
    sem = asyncio.Semaphore(3)
    finished = 0

    async def one(q):
        nonlocal finished
        item = {"file_id": q["file_id"], "name": q["name"], "title": "", "artist": "", "cands": [], "i": 0,
                "inc": False}
        async with sem:
            try:
                data = await tg_download(context.bot, q["file_id"])
                kind = sniff_audio(data)
                if len(data) < 100000 or not kind:
                    raise ValueError("не аудиофайл")
                item["ext"] = kind[0]
                item["title"], item["artist"] = file_hints(data, q["name"], q["tg_title"], q["tg_artist"])
                item["cands"] = await asyncio.to_thread(batch_search, token, item["title"], item["artist"])
            except Exception as e:
                logging.warning(f"Файл пачки не разобран: {e}")
                item["error"] = str(e)[:60]
        item["inc"] = bulk_status(item) == "ok"
        finished += 1
        try:
            await msg.edit_text(f"Анализирую файлы: {finished}/{len(queue)}...")
        except Exception:
            pass
        return item

    ud["items"] = list(await asyncio.gather(*[one(q) for q in queue]))
    ud.pop("await_q", None)
    await msg.edit_text(bulk_text(ud["items"]), reply_markup=bulk_keyboard(ud["items"]))

async def bulk_text_query(update: Update, context: ContextTypes.DEFAULT_TYPE):
    ud = context.user_data
    i = ud.pop("await_q")
    it = ud["items"][i]
    try:
        found = await asyncio.to_thread(search_any_tracks, ym_token(update.effective_user.id), update.message.text.strip())
    except Exception as e:
        await update.message.reply_text(f"Поиск не удался: {e}")
        return ADD_BATCH
    it["cands"], it["i"] = rank_candidates(found, update.message.text, ""), 0
    it["manual"] = True
    it["inc"] = bool(it["cands"]) and bulk_status(it) != "exists"
    await update.message.reply_text(bulk_detail_text(i + 1, it), reply_markup=bulk_detail_keyboard(i, it))
    return ADD_BATCH

async def bulk_commit(update: Update, context: ContextTypes.DEFAULT_TYPE, msg):
    ud = context.user_data
    items = ud["items"]
    token = ym_token(update.effective_user.id)
    todo = [it for it in items if it["inc"] and it["cands"] and not it.get("done")]
    added, failed = 0, []
    for n, it in enumerate(todo, 1):
        c = bulk_cand(it)
        try:
            await msg.edit_text(f"Добавляю {n}/{len(todo)}: {c['label'][:80]}")
        except Exception:
            pass
        try:
            data = await tg_download(context.bot, it["file_id"])
            kind = sniff_audio(data)
            if not kind:
                raise ValueError("не аудиофайл")
            data = await asyncio.to_thread(with_yandex_cover, token, c["id"], data, kind[0], c["title"], c["artist"])
            url = await asyncio.to_thread(add_track_to_repo, c["id"], data, kind[0], c["title"], c["artist"])
            CENSOR_MAP[c["id"]] = url
            it["done"], it["inc"] = True, False
            added += 1
        except Exception as e:
            logging.warning(f"Не добавлено {c['id']}: {e}")
            failed.append(f"{c['label'][:50]}: {str(e)[:60]}")
    text = f"Добавлено: {added}."
    if failed:
        text += "\n\n❗ Не получилось (можно нажать «Добавить выбранные» ещё раз):\n" + "\n".join(failed[:10])
    elif added:
        text += "\nТеперь запусти «без цензуры»: оригиналы заменятся."
    await update.effective_chat.send_message(text)
    await msg.edit_text(bulk_text(items), reply_markup=bulk_keyboard(items))

async def bulk_button(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    ud = context.user_data
    if not is_admin(update):
        await query.answer("Только для админов.", show_alert=True)
        return KIND
    await query.answer()
    parts = query.data.split(":")
    action = parts[1]
    items = ud.get("items")
    if not items:
        await query.edit_message_text("Список устарел. Пришли файлы заново.", reply_markup=BACK_KEYBOARD)
        return ADD_ID
    idx = int(parts[2]) if len(parts) > 2 else None
    if idx is not None and idx >= len(items):
        return ADD_BATCH  # кнопка от прошлой пачки
    msg = query.message
    if action == "open":
        await msg.edit_text(bulk_detail_text(idx + 1, items[idx]), reply_markup=bulk_detail_keyboard(idx, items[idx]))
    elif action == "tog":
        items[idx]["inc"] = not items[idx]["inc"]
        await msg.edit_text(bulk_detail_text(idx + 1, items[idx]), reply_markup=bulk_detail_keyboard(idx, items[idx]))
    elif action == "next":
        it = items[idx]
        it["i"] = (it["i"] + 1) % len(it["cands"])
        it["manual"] = True
        it["inc"] = bulk_status(it) != "exists"
        await msg.edit_text(bulk_detail_text(idx + 1, it), reply_markup=bulk_detail_keyboard(idx, it))
    elif action == "q":
        ud["await_q"] = idx
        await msg.edit_text(f"Файл {idx + 1}: {items[idx]['name']}\n\nНапиши название трека, как его искать:")
    elif action == "sel":
        selectable = [it for it in items if it["cands"] and not it.get("done")]
        turn_on = not all(it["inc"] for it in selectable)
        for it in selectable:
            it["inc"] = turn_on
        await msg.edit_text(bulk_text(items), reply_markup=bulk_keyboard(items))
    elif action == "back":
        ud.pop("await_q", None)
        await msg.edit_text(bulk_text(items), reply_markup=bulk_keyboard(items))
    elif action == "all":
        await bulk_commit(update, context, msg)
    elif action == "close":
        added = sum(1 for it in items if it.get("done"))
        left = len(ud.get("queue") or [])
        for k in ("items", "await_q", "reviewing", "count_msg", "total", "done_n", "added", "skipped"):
            ud.pop(k, None)
        await msg.edit_text(f"Готово, добавлено файлов: {added}.")
        await update.effective_chat.send_message(
            "Что дальше?" + (f"\nВ очереди осталось файлов: {left}. Пришли ещё один, чтобы продолжить." if left else ""),
            reply_markup=menu_for(update))
        return ADD_ID
    return ADD_BATCH

async def add_file_hint(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text("Жду аудиофайл (до 20 МБ) или название другого трека.", reply_markup=BACK_KEYBOARD)
    return ADD_FILE

async def cancel(update: Update, context: ContextTypes.DEFAULT_TYPE):
    job = JOBS.get(update.effective_user.id)
    if job:
        job["stop"].set()
    context.user_data.clear()
    await update.message.reply_text("Отменено. /start чтобы начать заново.")
    return ConversationHandler.END

async def stale(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.callback_query:
        await update.callback_query.answer("Эта кнопка устарела")
    await update.effective_chat.send_message("Выбери действие:", reply_markup=menu_for(update))

def main():
    threading.Thread(target=load_censor_map, daemon=True).start()  # не задерживаем запуск бота
    add_health_route()
    app = (Application.builder().token(BOT_TOKEN)
           .read_timeout(30).write_timeout(30).connect_timeout(30).pool_timeout(30)  # по умолчанию 5 секунд
           .concurrent_updates(PerUserProcessor()).post_init(post_init).build())
    app.add_handler(TypeHandler(Update, gate), group=-1)
    app.add_error_handler(on_error)
    conv = ConversationHandler(
        entry_points=[CommandHandler("start", start), CallbackQueryHandler(got_kind, pattern=KIND_PATTERN), CallbackQueryHandler(to_menu, pattern="^menu$")],
        states={
            KIND: [CallbackQueryHandler(got_kind, pattern=KIND_PATTERN)],
            PLAYLIST: [CallbackQueryHandler(got_source, pattern="^src:"), CallbackQueryHandler(got_playlist, pattern="^(pl:|uncensor_src:)"), MessageHandler(filters.TEXT & ~filters.COMMAND, choose_button_hint)],
            NEWNAME: [MessageHandler(filters.TEXT & ~filters.COMMAND, got_newname)],
            TITLE: [MessageHandler(filters.TEXT & ~filters.COMMAND, got_title)],
            CHOOSE: [CallbackQueryHandler(got_choice, pattern=r"^c:\d+$"), MessageHandler(filters.TEXT & ~filters.COMMAND, got_title)],
            ADD_ID: [CallbackQueryHandler(got_add_choice, pattern=r"^addc:\d+$"),
                     MessageHandler(filters.AUDIO | filters.Document.AUDIO, batch_add_file),
                     MessageHandler(filters.TEXT & ~filters.COMMAND, got_add_id)],
            ADD_BATCH: [CallbackQueryHandler(batch_button, pattern=r"^bt:(go|list|ok|next|skip|query|stop)$"),
                        CallbackQueryHandler(bulk_button, pattern=r"^bk:"),
                        MessageHandler(filters.AUDIO | filters.Document.AUDIO, batch_add_file),
                        MessageHandler(filters.TEXT & ~filters.COMMAND, batch_text)],
            ADD_FILE: [CallbackQueryHandler(got_add_choice, pattern=r"^addc:\d+$"),
                       MessageHandler(filters.AUDIO | filters.Document.AUDIO, got_add_file),
                       MessageHandler(filters.TEXT & ~filters.COMMAND, got_add_id),
                       MessageHandler(~filters.COMMAND, add_file_hint)],
            UPLOAD: [MessageHandler(filters.AUDIO | filters.Document.AUDIO, got_file), MessageHandler(~filters.COMMAND, send_file_hint)],
        },
        fallbacks=[CallbackQueryHandler(to_menu, pattern="^menu$"), CommandHandler("cancel", cancel), CommandHandler("start", start)],
        allow_reentry=True,  # кнопки меню работают из любого шага
    )
    app.add_handler(CallbackQueryHandler(uncensor_button, pattern="^unc:(stop|retry|failed)$"))
    app.add_handler(MessageHandler((filters.PHOTO | filters.Document.IMAGE) & filters.CaptionRegex(r"^/uncover"), set_template))
    app.add_handler(conv)
    app.add_handler(CallbackQueryHandler(stale))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, stale))
    app.run_webhook(listen="0.0.0.0", port=PORT, url_path=WEBHOOK_SECRET, webhook_url=f"{BASE_URL}/{WEBHOOK_SECRET}", secret_token=WEBHOOK_SECRET, bootstrap_retries=5, allowed_updates=Update.ALL_TYPES)

# ВАЖНО: исправлена опечатка (было "if name == 'main':")
if __name__ == "__main__":
    main()
