import os
import re
import socket
import time
import traceback
import mimetypes
import threading

import requests
from flask import Flask, request
import urllib3.util.connection as urllib3_cn

# Только IPv4: на бесплатном Render соединения по IPv6 иногда зависают
urllib3_cn.allowed_gai_family = lambda: socket.AF_INET
SESSION = requests.Session()

TOKEN = os.environ["BOT_TOKEN"]
OWNER = int(os.environ.get("OWNER_ID", "0") or 0)
SB = os.environ["SUPABASE_URL"].rstrip("/")
KEY = os.environ["SUPABASE_SERVICE_KEY"]
SECRET = os.environ.get("WEBHOOK_SECRET", "sona-secret-1")

API = f"https://api.telegram.org/bot{TOKEN}"
FILES = f"https://api.telegram.org/file/bot{TOKEN}"
H = {"apikey": KEY}
if KEY.startswith("eyJ"):  # старые ключи (JWT) нужно слать и в Authorization
    H["Authorization"] = f"Bearer {KEY}"
MENU = {"keyboard": [["💿 Добавить альбом", "👤 Профиль"], ["📋 Список"]], "resize_keyboard": True}
DONE_KB = {"keyboard": [["✅ Готово"]], "resize_keyboard": True}
PLAYER = os.environ.get("PLAYER_URL", "")
ALB = {}  # chat -> состояние добавления альбома
WINDOW = 180  # секунд: за это время фото и песню можно прислать в любом порядке

app = Flask(__name__)
seen, pending, last = set(), {}, {}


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


def save_cover(file_id):
    data, _ = download(file_id)
    path = f"c/{int(time.time() * 1000)}.jpg"
    put_obj(path, data, "image/jpeg")
    return path


def add_song(chat, msg, al=None):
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
    apath = f"a/{int(time.time() * 1000)}{ext}"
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
        json={"title": title, "artist": artist, "audio_path": apath, "cover_path": cover, "duration": a.get("duration"), "album_id": al["id"] if al else None, "track_no": msg.get("message_id") if al else None},
        timeout=30,
    )
    ok(r)
    sid = r.json()[0]["id"]
    last[chat] = (sid, cover, time.time())
    who = f"{artist} — " if artist else ""
    if al:
        al["count"] += 1
        say(chat, f"✅ {al['count']}. {title}")
    else:
        say(chat, f"✅ Добавлено: {who}{title}\nНомер: {sid}. Свою обложку можно прислать фото сейчас.")


def got_photo(chat, msg, al=None):
    if al:
        new = save_cover(msg["photo"][-1]["file_id"])
        ok(requests.patch(f"{SB}/rest/v1/albums?id=eq.{al['id']}", headers=H, json={"cover_path": new}, timeout=30))
        del_obj(al.get("cover"))
        al["cover"] = new
        say(chat, "🖼 Обложка альбома добавлена")
        return
    fid = msg["photo"][-1]["file_id"]
    l = last.get(chat)
    if l and time.time() - l[2] < WINDOW:
        new = save_cover(fid)
        ok(requests.patch(
            f"{SB}/rest/v1/songs?id=eq.{l[0]}", headers=H, json={"cover_path": new}, timeout=30
        ))
        del_obj(l[1])
        last.pop(chat, None)
        say(chat, "🖼 Обложка добавлена")
    else:
        pending[chat] = (fid, time.time())
        say(chat, "Обложку принял. Теперь пришли песню.")


def cmd_list(chat):
    rows = ok(requests.get(
        f"{SB}/rest/v1/songs?select=id,title,artist&order=id.desc&limit=30", headers=H, timeout=30
    )).json()
    say(chat, "\n".join(f"{r['id']}. {r['artist']} — {r['title']}" for r in rows) or "Пока пусто")


def cmd_del(chat, arg):
    if not arg.isdigit():
        say(chat, "Напиши: /del номер")
        return
    rows = ok(requests.get(
        f"{SB}/rest/v1/songs?id=eq.{arg}&select=audio_path,cover_path", headers=H, timeout=30
    )).json()
    if not rows:
        say(chat, "Нет такой песни")
        return
    del_obj(rows[0]["audio_path"])
    del_obj(rows[0]["cover_path"])
    requests.delete(f"{SB}/rest/v1/songs?id=eq.{arg}", headers=H, timeout=30)
    say(chat, "🗑 Удалено")


def new_album(chat, text):
    parts = re.split(r"\s+[—-]\s+", text, maxsplit=1)
    title, artist = parts[0].strip(), (parts[1].strip() if len(parts) > 1 else "")
    r = ok(requests.post(f"{SB}/rest/v1/albums", headers={**H, "Prefer": "return=representation"},
                         json={"title": title, "artist": artist}, timeout=30))
    ALB[chat] = {"id": r.json()[0]["id"], "title": title, "artist": artist, "count": 0, "cover": None}
    say(chat, f"💿 Альбом «{title}» создан.\nТеперь пересылай треки (можно сразу пачкой) и фото обложки.\nКогда закончишь, нажми «✅ Готово».", DONE_KB)


def finish_album(chat):
    st = ALB.pop(chat, None)
    if st and st.get("id"):
        say(chat, f"✅ Альбом «{st['title']}» готов: {st['count']} треков.\nОн уже в плеере: Медиатека → Альбомы.", MENU)
    else:
        say(chat, "Ок 👌", MENU)


def cmd_profile(chat):
    songs = ok(requests.get(f"{SB}/rest/v1/songs?select=duration", headers=H, timeout=30)).json()
    albums = ok(requests.get(f"{SB}/rest/v1/albums?select=id,title,artist&order=id.desc&limit=10", headers=H, timeout=30)).json()
    total = sum(x.get("duration") or 0 for x in songs)
    lines = [f"👤 Профиль\nПесен: {len(songs)}\nАльбомов: {len(albums)}\nОбщее время: {total // 3600} ч {total % 3600 // 60} мин"]
    if albums:
        lines.append("\nПоследние альбомы (удалить: /delalbum номер):")
        lines += [f"{x['id']}. {x['title']} — {x['artist']}" for x in albums]
    if PLAYER:
        lines.append(f"\nПлеер: {PLAYER}")
    say(chat, "\n".join(lines), MENU)


def cmd_delalbum(chat, arg):
    if not arg.isdigit():
        say(chat, "Напиши: /delalbum номер")
        return
    songs = ok(requests.get(f"{SB}/rest/v1/songs?album_id=eq.{arg}&select=audio_path", headers=H, timeout=30)).json()
    al = ok(requests.get(f"{SB}/rest/v1/albums?id=eq.{arg}&select=cover_path", headers=H, timeout=30)).json()
    if not al:
        say(chat, "Нет такого альбома")
        return
    for x in songs:
        del_obj(x["audio_path"])
    del_obj(al[0]["cover_path"])
    requests.delete(f"{SB}/rest/v1/songs?album_id=eq.{arg}", headers=H, timeout=30)
    requests.delete(f"{SB}/rest/v1/albums?id=eq.{arg}", headers=H, timeout=30)
    say(chat, f"🗑 Альбом удалён вместе с треками ({len(songs)})")


def process(u):
    msg = u.get("message") or {}
    chat = msg.get("chat", {}).get("id")
    uid = msg.get("from", {}).get("id")
    if not chat:
        return
    text = (msg.get("text") or "").strip()
    print(f"[update] from={uid} owner={OWNER} text={text[:40]!r}", flush=True)
    if text.startswith("/start"):
        tail = "Ты владелец, присылай песни." if uid == OWNER else "Впиши этот ID в OWNER_ID на Render."
        say(chat, f"Твой Telegram ID: {uid}\n{tail}", MENU if uid == OWNER else None)
        return
    if uid != OWNER:
        say(chat, f"Это не твой бот. Твой ID {uid}, а в OWNER_ID на Render записано {OWNER}.")
        return
    if text.startswith("/ping"):
        say(chat, "pong ✅ бот жив и узнаёт тебя")
        return
    try:
        st = ALB.get(chat)
        al = st if st and st.get("id") else None
        doc = msg.get("document") or {}
        is_audio = msg.get("audio") or doc.get("mime_type", "").startswith("audio/")
        if text == "💿 Добавить альбом" or text.startswith("/album"):
            ALB[chat] = {"wait": True}
            say(chat, "Как называется альбом? Напиши так:\nНазвание — Исполнитель\nНапример: AMEN — Icegergert", DONE_KB)
        elif text == "✅ Готово" or text.startswith("/done"):
            finish_album(chat)
        elif text == "👤 Профиль":
            cmd_profile(chat)
        elif text == "📋 Список" or text.startswith("/list"):
            cmd_list(chat)
        elif text.startswith("/delalbum"):
            cmd_delalbum(chat, text[9:].strip())
        elif text.startswith("/del"):
            cmd_del(chat, text[4:].strip())
        elif text.startswith("/menu"):
            say(chat, "Меню 👇", MENU)
        elif st and st.get("wait") and text and not text.startswith("/"):
            new_album(chat, text)
        elif is_audio:
            add_song(chat, msg, al)
        elif msg.get("photo"):
            got_photo(chat, msg, al)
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
    if uid in seen:
        return "ok"
    seen.add(uid)
    if len(seen) > 500:
        seen.clear()
    print(f"[hook] получил update {uid}", flush=True)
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
