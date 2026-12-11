import os
import re
import socket
import time
import traceback
import mimetypes
import threading
import hashlib
import secrets
from datetime import datetime, timedelta, timezone

import requests
from flask import Flask, request
import urllib3.util.connection as urllib3_cn

# Только IPv4: на бесплатном Render соединения по IPv6 иногда зависают
urllib3_cn.allowed_gai_family = lambda: socket.AF_INET
SESSION = requests.Session()

TOKEN = os.environ["BOT_TOKEN"]
LEGACY_OWNER = int(os.environ.get("OWNER_ID", "0") or 0)
SB = os.environ["SUPABASE_URL"].rstrip("/")
KEY = os.environ["SUPABASE_SERVICE_KEY"]
SECRET = os.environ.get("WEBHOOK_SECRET") or secrets.token_urlsafe(32)

API = f"https://api.telegram.org/bot{TOKEN}"
FILES = f"https://api.telegram.org/file/bot{TOKEN}"
H = {"apikey": KEY}
if KEY.startswith("eyJ"):  # старые ключи (JWT) нужно слать и в Authorization
    H["Authorization"] = f"Bearer {KEY}"
MENU = {"keyboard": [["💿 Добавить альбом", "👤 Профиль"], ["📋 Список"]], "resize_keyboard": True}
DONE_KB = {"keyboard": [["✅ Готово"]], "resize_keyboard": True}
PLAYER = os.environ.get("PLAYER_URL", "")
ALLOWED_ORIGINS = {x.strip().rstrip("/") for x in os.environ.get("ALLOWED_ORIGINS", PLAYER).split(",") if x.strip()}
ALB = {}  # chat -> состояние добавления альбома
WINDOW = 180  # секунд: за это время фото и песню можно прислать в любом порядке

app = Flask(__name__)
app.config["MAX_CONTENT_LENGTH"] = 100 * 1024 * 1024
seen, pending, last = set(), {}, {}
seen_lock = threading.Lock()
pair_attempts = {}
pair_attempts_lock = threading.Lock()


def now_iso():
    return datetime.now(timezone.utc).isoformat()


def dt_value(value):
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def db_get(path):
    return ok(requests.get(f"{SB}/rest/v1/{path}", headers=H, timeout=15)).json()


def db_post(table, payload, representation=False):
    headers = {**H}
    if representation:
        headers["Prefer"] = "return=representation"
    response = ok(requests.post(f"{SB}/rest/v1/{table}", headers=headers, json=payload, timeout=30))
    return response.json() if response.content else None


def db_patch(path, payload):
    return ok(requests.patch(f"{SB}/rest/v1/{path}", headers={**H, "Prefer": "return=representation"}, json=payload, timeout=30)).json()


def acct_for_telegram(telegram_id):
    rows = db_get(f"sona_accounts?telegram_id=eq.{telegram_id}&select=id,login,username,avatar_key")
    return rows[0] if rows else None


def normalize_username(value):
    return str(value or "").strip().lstrip("@").lower()


def valid_username(value):
    return bool(re.fullmatch(r"[\w-]{3,24}", value or "", flags=re.UNICODE))


def create_account(telegram_id, username):
    while True:
        login = f"{secrets.randbelow(900000) + 100000}"
        if not db_get(f"sona_accounts?login=eq.{login}&select=id"):
            break
    rows = db_post("sona_accounts", {"telegram_id": telegram_id, "login": login, "username": username}, True)
    return rows[0]


def issue_pair_code(account):
    code = f"{secrets.randbelow(900000) + 100000}"
    expiry = (datetime.now(timezone.utc) + timedelta(minutes=10)).isoformat()
    db_patch(f"sona_accounts?id=eq.{account['id']}", {
        "pair_code_hash": hashlib.sha256(code.encode()).hexdigest(),
        "pair_code_expires": expiry,
    })
    return code


def send_account_ready(chat, uid, account, created=False):
    # Повторный /start владельца также подхватывает старые записи,
    # если они остались без account_id после предыдущего запуска.
    if LEGACY_OWNER and uid == LEGACY_OWNER:
        db_patch(f"songs?account_id=is.null", {"account_id": account["id"]})
        db_patch(f"albums?account_id=is.null", {"account_id": account["id"]})
    code = issue_pair_code(account)
    site_line = f"\n\nСайт: {PLAYER}" if PLAYER else ""
    status = "Аккаунт создан ✅" if created else "Аккаунт готов ✅"
    say(chat, f"{status}\n\nЛогин: {account['username']}\nКод: {code}\n\nВведи их на сайте. Код одноразовый и действует 10 минут. На новом устройстве снова нажми /start.{site_line}", MENU)


def signed_urls(paths, seconds=86400):
    paths = list(dict.fromkeys(path for path in paths if path))
    if not paths:
        return {}
    r = ok(requests.post(
        f"{SB}/storage/v1/object/sign/music",
        headers=H,
        json={"expiresIn": seconds, "paths": paths},
        timeout=15,
    ))
    results = r.json()
    urls = {}
    for fallback_path, item in zip(paths, results):
        path = item.get("path") or fallback_path
        signed = item.get("signedURL")
        if not signed:
            raise RuntimeError(f"Не удалось подписать объект Storage: {path}")
        if signed.startswith("http"):
            urls[path] = signed
        elif signed.startswith("/storage/v1/"):
            urls[path] = SB + signed
        else:
            urls[path] = f"{SB}/storage/v1{signed}"
    return urls


def session_account():
    auth = request.headers.get("Authorization", "")
    if not auth.startswith("Bearer "):
        return None
    token_hash = hashlib.sha256(auth[7:].encode()).hexdigest()
    rows = db_get(f"sona_sessions?token_hash=eq.{token_hash}&select=account_id,expires_at")
    return rows[0]["account_id"] if rows and dt_value(rows[0]["expires_at"]) > datetime.now(timezone.utc) else None


@app.after_request
def cors(response):
    origin = request.headers.get("Origin", "").rstrip("/")
    if origin and origin in ALLOWED_ORIGINS:
        response.headers["Access-Control-Allow-Origin"] = origin
        response.headers["Vary"] = "Origin"
        response.headers["Access-Control-Allow-Headers"] = "Authorization, Content-Type"
        response.headers["Access-Control-Allow-Methods"] = "GET, POST, PUT, DELETE, OPTIONS"
    return response


@app.route("/api/<path:path>", methods=["OPTIONS"])
def api_options(path):
    return "", 204


@app.post("/api/auth/pair")
def api_pair():
    ip = request.headers.get("X-Forwarded-For", request.remote_addr or "unknown").split(",")[0].strip()
    now = time.time()
    with pair_attempts_lock:
        pair_attempts[ip] = [t for t in pair_attempts.get(ip, []) if now - t < 900]
        if len(pair_attempts[ip]) >= 10:
            return {"error": "Слишком много попыток. Попробуй позже."}, 429
        pair_attempts[ip].append(now)
    body = request.get_json(silent=True) or {}
    username = normalize_username(body.get("login", body.get("username", "")))
    code = str(body.get("code", "")).strip()
    if not (valid_username(username) and code.isdigit() and len(code) == 6):
        return {"error": "Введи ник и шестизначный код из Telegram."}, 400
    try:
        rows = db_get(f"sona_accounts?username=eq.{username}&select=id,login,username,avatar_key,pair_code_hash,pair_code_expires")
        if not rows:
            return {"error": "Неверный логин или код."}, 401
        account = rows[0]
        digest = hashlib.sha256(code.encode()).hexdigest()
        if not account.get("pair_code_hash") or not secrets.compare_digest(account["pair_code_hash"], digest):
            return {"error": "Неверный логин или код."}, 401
        expiry = account.get("pair_code_expires") or ""
        if not expiry or dt_value(expiry) <= datetime.now(timezone.utc):
            return {"error": "Код истёк. Нажми /start в Telegram и введи новый."}, 401
        # Условное обновление делает код одноразовым даже при двух одновременных запросах.
        consumed = db_patch(
            f"sona_accounts?id=eq.{account['id']}&pair_code_hash=eq.{digest}",
            {"pair_code_hash": None, "pair_code_expires": None},
        )
        if not consumed:
            return {"error": "Код уже использован или истёк. Нажми /start в Telegram."}, 401
        token = secrets.token_urlsafe(32)
        expires = (datetime.now(timezone.utc) + timedelta(days=180)).isoformat()
        db_post("sona_sessions", {"account_id": account["id"], "token_hash": hashlib.sha256(token.encode()).hexdigest(), "expires_at": expires})
        return {
            "token": token,
            "expires_at": expires,
            "login": account["login"],
            "username": account["username"],
            "avatar_key": account.get("avatar_key") or "headphones",
        }
    except Exception:
        traceback.print_exc()
        return {"error": "Не удалось выполнить вход. Попробуй позже."}, 503


@app.get("/api/me")
def api_me():
    account_id, error = require_account()
    if error:
        return error
    try:
        rows = db_get(f"sona_accounts?id=eq.{account_id}&select=username,avatar_key")
        if not rows:
            return {"error": "Аккаунт не найден."}, 404
        return rows[0]
    except Exception:
        traceback.print_exc()
        return {"error": "Не удалось загрузить профиль."}, 503


@app.put("/api/me")
def api_update_me():
    account_id, error = require_account()
    if error:
        return error
    body = request.get_json(silent=True) or {}
    username = normalize_username(body.get("username"))
    avatar_key = str(body.get("avatar_key") or "")
    if not valid_username(username):
        return {"error": "Ник: 3–24 символа, буквы, цифры, _ или -."}, 400
    if avatar_key not in {"headphones", "music", "vinyl", "note", "star", "moon"}:
        return {"error": "Выбери аватар из списка."}, 400
    try:
        rows = db_patch(f"sona_accounts?id=eq.{account_id}", {"username": username, "avatar_key": avatar_key})
        if not rows:
            return {"error": "Не удалось сохранить профиль."}, 503
        return {"username": username, "avatar_key": avatar_key}
    except RuntimeError as err:
        if "Supabase 409" in str(err):
            return {"error": "Такой ник уже занят. Придумай другой."}, 409
        traceback.print_exc()
        return {"error": "Не удалось сохранить профиль."}, 503
    except Exception:
        traceback.print_exc()
        return {"error": "Не удалось сохранить профиль."}, 503


@app.post("/api/auth/logout")
def api_logout():
    auth = request.headers.get("Authorization", "")
    if auth.startswith("Bearer "):
        token_hash = hashlib.sha256(auth[7:].encode()).hexdigest()
        requests.delete(f"{SB}/rest/v1/sona_sessions?token_hash=eq.{token_hash}", headers=H, timeout=30)
    return {"ok": True}


def require_account():
    try:
        account_id = session_account()
        return account_id, None if account_id else (({"error": "Сессия истекла. Получи новый код через /start в Telegram."}, 401))
    except Exception:
        traceback.print_exc()
        return None, ({"error": "Сервис временно недоступен."}, 503)


@app.get("/api/songs")
def api_songs():
    account_id, error = require_account()
    if error:
        return error
    try:
        albums = db_get(f"albums?account_id=eq.{account_id}&select=id,title,artist,cover_path&order=id.asc")
        songs = db_get(f"songs?account_id=eq.{account_id}&select=id,title,artist,audio_path,cover_path,duration,album_id,track_no&order=id.asc")
        account = db_get(f"sona_accounts?id=eq.{account_id}&select=username,avatar_key")
        indexed = {a["id"]: a for a in albums}
        cover_paths = [s.get("cover_path") or (indexed[s["album_id"]].get("cover_path") if s.get("album_id") in indexed else None) for s in songs]
        paths = [s.get("audio_path") for s in songs] + cover_paths + [a.get("cover_path") for a in albums]
        urls = signed_urls(paths)
        return {
            "songs": [{**s, "audio_url": urls.get(s["audio_path"], ""), "cover_url": urls.get(cover_paths[i], "")} for i, s in enumerate(songs)],
            "albums": [{**a, "cover_url": urls.get(a.get("cover_path"), "")} for a in albums],
            "profile": account[0] if account else {"username": "", "avatar_key": "headphones"},
        }
    except Exception:
        traceback.print_exc()
        return {"error": "Не удалось загрузить медиатеку."}, 503


@app.post("/api/songs")
def api_add_song():
    account_id, error = require_account()
    if error:
        return error
    audio = request.files.get("audio")
    cover = request.files.get("cover")
    if not audio or not audio.filename:
        return {"error": "Выбери аудиофайл."}, 400
    apath = cpath = None
    created = False
    try:
        ext = os.path.splitext(audio.filename)[1].lower()
        if ext not in {".mp3", ".m4a", ".wav", ".flac", ".aac", ".ogg", ".opus"}:
            return {"error": "Этот формат аудио не поддерживается."}, 400
        apath = f"a/{account_id}/{secrets.token_hex(16)}{ext}"
        put_obj(apath, audio.read(), audio.mimetype or mimetypes.guess_type(audio.filename)[0] or "audio/mpeg")
        cpath = None
        if cover and cover.filename:
            cext = os.path.splitext(cover.filename)[1].lower()
            if cext not in {".jpg", ".jpeg", ".png", ".webp"}:
                del_obj(apath)
                return {"error": "Для обложки выбери JPG, PNG или WebP."}, 400
            cpath = f"c/{account_id}/{secrets.token_hex(16)}{cext}"
            put_obj(cpath, cover.read(), cover.mimetype or "image/jpeg")
        payload = {"account_id": account_id, "title": (request.form.get("title") or "").strip() or os.path.splitext(audio.filename)[0], "artist": (request.form.get("artist") or "").strip(), "audio_path": apath, "cover_path": cpath, "duration": None, "album_id": None, "track_no": None}
        rows = db_post("songs", payload, True)
        song = rows[0]
        created = True
        song["audio_url"] = signed_url(apath)
        song["cover_url"] = signed_url(cpath)
        return song, 201
    except Exception:
        if not created:
            del_obj(apath)
            del_obj(cpath)
        traceback.print_exc()
        return {"error": "Не удалось сохранить песню."}, 503


@app.delete("/api/songs/<int:song_id>")
def api_delete_song(song_id):
    account_id, error = require_account()
    if error:
        return error
    try:
        rows = db_get(f"songs?id=eq.{song_id}&account_id=eq.{account_id}&select=audio_path,cover_path")
        if not rows:
            return {"error": "Песня не найдена."}, 404
        ok(requests.delete(f"{SB}/rest/v1/songs?id=eq.{song_id}&account_id=eq.{account_id}", headers=H, timeout=30))
        del_obj(rows[0].get("audio_path"))
        del_obj(rows[0].get("cover_path"))
        return {"ok": True}
    except Exception:
        traceback.print_exc()
        return {"error": "Не удалось удалить песню."}, 503


def tg(method, **params):
    t0 = time.time()
    last = None
    for attempt in (1, 2):
        try:
            r = SESSION.post(f"{API}/{method}", json=params, timeout=(5, 25))
            print(f"[tg] {method} -> {r.status_code} за {time.time() - t0:.1f}с", flush=True)
            return r.json()
        except Exception as e:
            last = e
            print(f"[tg] {method} попытка {attempt} не удалась через {time.time() - t0:.1f}с: {e!r}", flush=True)
    raise last


def say(chat, text, kb=None):
    params = {"chat_id": chat, "text": str(text)[:4000]}
    if kb:
        params["reply_markup"] = kb
    r = tg("sendMessage", **params)
    if not r.get("ok"):
        print("sendMessage failed:", r, flush=True)


def download(file_id):
    r = tg("getFile", file_id=file_id)
    if not r.get("ok"):
        raise RuntimeError("Telegram не отдал файл. Возможно, он больше 20 МБ.")
    path = r["result"]["file_path"]
    return requests.get(f"{FILES}/{path}", timeout=180).content, path


def ok(r):
    if r.status_code >= 400:
        raise RuntimeError(f"Supabase {r.status_code}: {r.text[:300]}")
    return r


def put_obj(path, data, ctype):
    r = requests.post(
        f"{SB}/storage/v1/object/music/{path}",
        data=data,
        headers={**H, "Content-Type": ctype, "x-upsert": "true"},
        timeout=180,
    )
    ok(r)


def del_obj(path):
    if path:
        requests.delete(f"{SB}/storage/v1/object/music/{path}", headers=H, timeout=30)


def signed_url(path, seconds=86400):
    if not path:
        return ""
    r = requests.post(f"{SB}/storage/v1/object/sign/music/{path}", headers=H, json={"expiresIn": seconds}, timeout=30)
    ok(r)
    signed = r.json().get("signedURL", "")
    if signed.startswith("http"):
        return signed
    return SB + signed if signed.startswith("/storage/v1/") else f"{SB}/storage/v1{signed}"


def save_cover(file_id):
    data, _ = download(file_id)
    path = f"c/{secrets.token_hex(16)}.jpg"
    put_obj(path, data, "image/jpeg")
    return path


def add_song(chat, msg, account_id, al=None):
    a = msg.get("audio") or msg.get("document")
    title, artist = a.get("title"), a.get("performer") or (al["artist"] if al else "")
    if not title:
        name = os.path.splitext(a.get("file_name") or "")[0]
        if " - " in name:
            artist, title = [x.strip() for x in name.split(" - ", 1)]
        else:
            title = name or "Без названия"
    if not al:
        say(chat, f"Загружаю: {title}…")
    data, tpath = download(a["file_id"])
    ext = os.path.splitext(tpath)[1] or ".mp3"
    apath = f"a/{secrets.token_hex(16)}{ext}"
    put_obj(apath, data, mimetypes.guess_type("x" + ext)[0] or "audio/mpeg")

    cover = None
    p = pending.pop(chat, None)
    try:
        if al:
            pass
        elif p and time.time() - p[1] < WINDOW:
            cover = save_cover(p[0])
        elif a.get("thumbnail"):
            cover = save_cover(a["thumbnail"]["file_id"])
    except Exception:
        cover = None

    r = requests.post(
        f"{SB}/rest/v1/songs",
        headers={**H, "Prefer": "return=representation"},
        json={"account_id": account_id, "title": title, "artist": artist, "audio_path": apath, "cover_path": cover, "duration": a.get("duration"), "album_id": al["id"] if al else None, "track_no": msg.get("message_id") if al else None},
        timeout=30,
    )
    ok(r)
    sid = r.json()[0]["id"]
    last[chat] = (sid, cover, time.time(), account_id)
    who = f"{artist} — " if artist else ""
    if al:
        al["count"] += 1
        say(chat, f"✅ {al['count']}. {title}")
    else:
        say(chat, f"✅ Добавлено: {who}{title}\nНомер: {sid}. Свою обложку можно прислать фото сейчас.")


def got_photo(chat, msg, account_id, al=None):
    if al:
        new = save_cover(msg["photo"][-1]["file_id"])
        ok(requests.patch(f"{SB}/rest/v1/albums?id=eq.{al['id']}&account_id=eq.{account_id}", headers=H, json={"cover_path": new}, timeout=30))
        del_obj(al.get("cover"))
        al["cover"] = new
        say(chat, "🖼 Обложка альбома добавлена")
        return
    fid = msg["photo"][-1]["file_id"]
    l = last.get(chat)
    if l and l[3] == account_id and time.time() - l[2] < WINDOW:
        new = save_cover(fid)
        ok(requests.patch(
            f"{SB}/rest/v1/songs?id=eq.{l[0]}&account_id=eq.{account_id}", headers=H, json={"cover_path": new}, timeout=30
        ))
        del_obj(l[1])
        last.pop(chat, None)
        say(chat, "🖼 Обложка добавлена")
    else:
        pending[chat] = (fid, time.time())
        say(chat, "Обложку принял. Теперь пришли песню.")


def cmd_list(chat, account_id):
    rows = ok(requests.get(
        f"{SB}/rest/v1/songs?account_id=eq.{account_id}&select=id,title,artist&order=id.desc&limit=30", headers=H, timeout=30
    )).json()
    say(chat, "\n".join(f"{r['id']}. {r['artist']} — {r['title']}" for r in rows) or "Пока пусто")


def cmd_del(chat, arg, account_id):
    if not arg.isdigit():
        say(chat, "Напиши: /del номер")
        return
    rows = ok(requests.get(
        f"{SB}/rest/v1/songs?id=eq.{arg}&account_id=eq.{account_id}&select=audio_path,cover_path", headers=H, timeout=30
    )).json()
    if not rows:
        say(chat, "Нет такой песни")
        return
    del_obj(rows[0]["audio_path"])
    del_obj(rows[0]["cover_path"])
    requests.delete(f"{SB}/rest/v1/songs?id=eq.{arg}&account_id=eq.{account_id}", headers=H, timeout=30)
    say(chat, "🗑 Удалено")


def new_album(chat, text, account_id):
    parts = re.split(r"\s+[—-]\s+", text, maxsplit=1)
    title, artist = parts[0].strip(), (parts[1].strip() if len(parts) > 1 else "")
    r = ok(requests.post(f"{SB}/rest/v1/albums", headers={**H, "Prefer": "return=representation"},
                         json={"account_id": account_id, "title": title, "artist": artist}, timeout=30))
    ALB[chat] = {"id": r.json()[0]["id"], "account_id": account_id, "title": title, "artist": artist, "count": 0, "cover": None}
    say(chat, f"💿 Альбом «{title}» создан.\nТеперь пересылай треки (можно сразу пачкой) и фото обложки.\nКогда закончишь, нажми «✅ Готово».", DONE_KB)


def finish_album(chat):
    st = ALB.pop(chat, None)
    if st and st.get("id"):
        say(chat, f"✅ Альбом «{st['title']}» готов: {st['count']} треков.\nОн уже в плеере: Медиатека → Альбомы.", MENU)
    else:
        say(chat, "Ок 👌", MENU)


def cmd_profile(chat, account_id):
    songs = db_get(f"songs?account_id=eq.{account_id}&select=duration")
    albums = db_get(f"albums?account_id=eq.{account_id}&select=id,title,artist&order=id.desc&limit=10")
    total = sum(x.get("duration") or 0 for x in songs)
    lines = [f"👤 Профиль\nПесен: {len(songs)}\nАльбомов: {len(albums)}\nОбщее время: {total // 3600} ч {total % 3600 // 60} мин"]
    if albums:
        lines.append("\nПоследние альбомы (удалить: /delalbum номер):")
        lines += [f"{x['id']}. {x['title']} — {x['artist']}" for x in albums]
    if PLAYER:
        lines.append(f"\nПлеер: {PLAYER}")
    say(chat, "\n".join(lines), MENU)


def cmd_delalbum(chat, arg, account_id):
    if not arg.isdigit():
        say(chat, "Напиши: /delalbum номер")
        return
    songs = db_get(f"songs?album_id=eq.{arg}&account_id=eq.{account_id}&select=audio_path,cover_path")
    al = db_get(f"albums?id=eq.{arg}&account_id=eq.{account_id}&select=cover_path")
    if not al:
        say(chat, "Нет такого альбома")
        return
    for x in songs:
        del_obj(x["audio_path"])
        del_obj(x.get("cover_path"))
    del_obj(al[0]["cover_path"])
    requests.delete(f"{SB}/rest/v1/songs?album_id=eq.{arg}&account_id=eq.{account_id}", headers=H, timeout=30)
    requests.delete(f"{SB}/rest/v1/albums?id=eq.{arg}&account_id=eq.{account_id}", headers=H, timeout=30)
    say(chat, f"🗑 Альбом удалён вместе с треками ({len(songs)})")


def process(u):
    msg = u.get("message") or {}
    chat_info = msg.get("chat", {})
    chat = chat_info.get("id")
    uid = msg.get("from", {}).get("id")
    if not chat:
        return
    if chat_info.get("type") != "private":
        say(chat, "Для личной медиатеки открой бота в личных сообщениях.")
        return
    text = (msg.get("text") or "").strip()
    print(f"[update] message received; command={text.startswith('/')}", flush=True)
    if text.startswith("/start"):
        try:
            account = acct_for_telegram(uid)
            if not account:
                say(chat, "Привет! Это бот SONA 🎧\n\nЯ помогу добавлять песни и обложки, собирать альбомы и управлять личной медиатекой на сайте.\n\nЧтобы создать аккаунт, отправь свой ник: от 3 до 24 букв, цифр, _ или -. Ники должны быть уникальными.")
                return
            send_account_ready(chat, uid, account)
        except Exception:
            traceback.print_exc()
            say(chat, "Не удалось подготовить вход. Попробуй ещё раз позже.")
        return
    try:
        account = acct_for_telegram(uid)
    except Exception:
        traceback.print_exc()
        say(chat, "Сервис временно недоступен. Попробуй позже.")
        return
    if not account:
        if text.startswith("/"):
            say(chat, "Сначала нажми /start, чтобы начать регистрацию.")
            return
        username = normalize_username(text)
        if not valid_username(username):
            say(chat, "Ник должен быть длиной 3–24 символа и содержать только буквы, цифры, _ или -. Попробуй ещё раз.")
            return
        try:
            account = create_account(uid, username)
            send_account_ready(chat, uid, account, created=True)
        except RuntimeError as err:
            if "Supabase 409" in str(err):
                say(chat, "Такой ник уже существует. Придумай другой и отправь его сюда.")
            else:
                traceback.print_exc()
                say(chat, "Не удалось создать аккаунт из-за временной ошибки. Попробуй ещё раз.")
        except Exception:
            traceback.print_exc()
            say(chat, "Не удалось создать аккаунт из-за временной ошибки. Попробуй ещё раз.")
        return
    account_id = account["id"]
    if text.startswith("/ping"):
        say(chat, "pong ✅ бот жив и узнаёт тебя")
        return
    try:
        st = ALB.get(chat)
        if st and st.get("account_id") != account_id:
            ALB.pop(chat, None)
            st = None
        al = st if st and st.get("id") else None
        doc = msg.get("document") or {}
        is_audio = msg.get("audio") or doc.get("mime_type", "").startswith("audio/")
        if text == "💿 Добавить альбом" or text.startswith("/album"):
            ALB[chat] = {"wait": True, "account_id": account_id}
            say(chat, "Как называется альбом? Напиши так:\nНазвание — Исполнитель\nНапример: AMEN — Icegergert", DONE_KB)
        elif text == "✅ Готово" or text.startswith("/done"):
            finish_album(chat)
        elif text == "👤 Профиль":
            cmd_profile(chat, account_id)
        elif text == "📋 Список" or text.startswith("/list"):
            cmd_list(chat, account_id)
        elif text.startswith("/delalbum"):
            cmd_delalbum(chat, text[9:].strip(), account_id)
        elif text.startswith("/del"):
            cmd_del(chat, text[4:].strip(), account_id)
        elif text.startswith("/menu"):
            say(chat, "Меню 👇", MENU)
        elif st and st.get("wait") and text and not text.startswith("/"):
            new_album(chat, text, account_id)
        elif is_audio:
            add_song(chat, msg, account_id, al)
        elif msg.get("photo"):
            got_photo(chat, msg, account_id, al)
        else:
            say(chat, "Выбери действие в меню 👇 или пришли аудиофайл.", MENU)
    except Exception as e:
        traceback.print_exc()
        say(chat, f"Ошибка: {e}")


def safe_process(u):
    try:
        process(u)
    except Exception:
        traceback.print_exc()


@app.post("/hook")
def hook():
    if request.headers.get("X-Telegram-Bot-Api-Secret-Token") != SECRET:
        return "no", 403
    u = request.get_json(force=True)
    uid = u.get("update_id")
    with seen_lock:
        if uid in seen:
            return "ok"
        seen.add(uid)
        if len(seen) > 500:
            seen.clear()
            seen.add(uid)
    print(f"[hook] update={uid} received", flush=True)
    # Отвечаем прямо внутри запроса: на бесплатном Render фоновые потоки
    # после ответа серверу могут «замирать», и бот молчит.
    safe_process(u)
    print(f"[hook] update {uid} обработан", flush=True)
    return "ok"


@app.get("/")
def home():
    return "ok"


def setup():
    url = os.environ.get("RENDER_EXTERNAL_URL")
    if url:
        tg("setWebhook", url=url + "/hook", secret_token=SECRET, allowed_updates=["message"])


threading.Thread(target=setup, daemon=True).start()
