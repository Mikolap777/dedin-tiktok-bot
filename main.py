import json
import logging
import os
import subprocess
import tempfile
from pathlib import Path

import requests

USERNAME = os.getenv("TIKTOK_USERNAME", "teto_2008_31").lstrip("@")
BOT_TOKEN = os.environ["BOT_TOKEN"]
STATE_PATH = Path("state.json")
API = "https://www.tiktok.com/api/repost/item_list/"
PROFILE = f"https://www.tiktok.com/@{USERNAME}"
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
      "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36")
TG = f"https://api.telegram.org/bot{BOT_TOKEN}"
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")


def load_state():
    if STATE_PATH.exists():
        return json.loads(STATE_PATH.read_text(encoding="utf-8"))
    return {"seen": [], "chat_id": None, "update_id": 0, "initialized": False}


def save_state(state):
    STATE_PATH.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")


def tg(method, **kwargs):
    r = requests.post(f"{TG}/{method}", data=kwargs, timeout=60)
    r.raise_for_status()
    data = r.json()
    if not data.get("ok"):
        raise RuntimeError(f"Telegram API: {data}")
    return data["result"]


def discover_chat(state):
    updates = tg("getUpdates", offset=state.get("update_id", 0) + 1, timeout=0)
    for update in updates:
        state["update_id"] = max(state.get("update_id", 0), update["update_id"])
        msg = update.get("message") or update.get("edited_message")
        if not msg:
            continue
        text = (msg.get("text") or "").strip()
        if text.startswith("/start"):
            state["chat_id"] = msg["chat"]["id"]
            tg("sendMessage", chat_id=state["chat_id"],
               text=f"Готово! Буду отслеживать репосты @{USERNAME}. "
                    "Первый запуск запоминает текущие репосты; новые буду присылать видео.")
            logging.info("Telegram chat connected")
    return state


def get_reposts():
    s = requests.Session()
    s.headers.update({"User-Agent": UA, "Accept-Language": "en-US,en;q=0.9",
                      "Referer": "https://www.tiktok.com/"})
    page = s.get(PROFILE, timeout=30)
    page.raise_for_status()
    import re
    import html
    match = re.search(
        r'<script[^>]*id="__UNIVERSAL_DATA_FOR_REHYDRATION__"[^>]*>(.*?)</script>',
        page.text, re.S)
    sec_uid = None
    if match:
        try:
            data = json.loads(html.unescape(match.group(1)))
            sec_uid = data["__DEFAULT_SCOPE__"]["webapp.user-detail"]["userInfo"]["user"]["secUid"]
        except Exception:
            pass
    if not sec_uid:
        m = re.search(r'"secUid":"([^"]+)"', page.text)
        if m:
            sec_uid = m.group(1)
    if not sec_uid:
        raise RuntimeError("Не удалось прочитать публичный профиль TikTok. Возможно, TikTok изменил страницу или ограничил запросы.")

    r = s.get(API, params={"aid": "1988", "count": "30", "cursor": "0", "secUid": sec_uid}, timeout=30)
    r.raise_for_status()
    payload = r.json()
    if payload.get("statusCode", 0) != 0:
        raise RuntimeError(f"TikTok repost API error: {payload.get('statusCode')} {payload.get('status_msg')}")
    return payload.get("itemList") or []


def download_video(url, out):
    # yt-dlp selects the best available downloadable stream; watermark-free
    # availability depends on what TikTok serves for the individual video.
    cmd = ["python", "-m", "yt_dlp", "--no-warnings", "--no-playlist",
           "-f", "bv*+ba/b", "--merge-output-format", "mp4",
           "-o", str(out), url]
    subprocess.run(cmd, check=True, timeout=180)


def send_video(chat_id, item):
    video_id = str(item.get("id", ""))
    author = (item.get("author") or {}).get("uniqueId", "unknown")
    desc = (item.get("desc") or "").strip()
    url = f"https://www.tiktok.com/@{author}/video/{video_id}"
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / f"{video_id}.mp4"
        download_video(url, path)
        if not path.exists():
            raise RuntimeError("yt-dlp не создал видеофайл")
        if path.stat().st_size > 49 * 1024 * 1024:
            tg("sendMessage", chat_id=chat_id,
               text=f"Видео больше лимита Telegram для этого бота. Ссылка: {url}")
            return
        caption = f"Репост @{USERNAME}\nАвтор: @{author}\n{desc[:700]}\n{url}"
        with path.open("rb") as f:
            r = requests.post(f"{TG}/sendVideo",
                              data={"chat_id": chat_id, "caption": caption[:1000]},
                              files={"video": (path.name, f, "video/mp4")},
                              timeout=180)
        r.raise_for_status()
        result = r.json()
        if not result.get("ok"):
            raise RuntimeError(f"Telegram sendVideo: {result}")


def main():
    state = load_state()
    state = discover_chat(state)
    if not state.get("chat_id"):
        logging.info("Ожидаю /start в @Dedin_bot. После /start запусти workflow вручную.")
        save_state(state)
        return

    items = get_reposts()
    current = [str(x.get("id")) for x in items if x.get("id")]
    if not state.get("initialized"):
        state["seen"] = current
        state["initialized"] = True
        tg("sendMessage", chat_id=state["chat_id"],
           text=f"Мониторинг включён. Запомнил {len(current)} существующих репостов. "
                "Буду присылать только новые.")
        save_state(state)
        return

    seen = set(state.get("seen", []))
    new_items = [x for x in items if str(x.get("id")) not in seen]
    # Oldest first, so several new reposts arrive in chronological order.
    for item in reversed(new_items):
        try:
            send_video(state["chat_id"], item)
            seen.add(str(item["id"]))
        except Exception as e:
            logging.exception("Не удалось обработать видео %s", item.get("id"))
            author = (item.get("author") or {}).get("uniqueId", "")
            link = f"https://www.tiktok.com/@{author}/video/{item.get('id')}"
            tg("sendMessage", chat_id=state["chat_id"],
               text=f"Не смог отправить видео автоматически: {e}\nСсылка: {link}")
            # Do not mark failed videos as seen: next run can retry.
    state["seen"] = list(seen)[:500]
    save_state(state)
    logging.info("Проверено %d репостов; новых: %d", len(items), len(new_items))


if __name__ == "__main__":
    main()
