# bot.py
import os
import time
import re
import mimetypes
import logging
import telebot
import telebot.apihelper
from pathlib import Path
from typing import Optional
from threading import Thread, Semaphore

from yt_dlp import YoutubeDL
import telebot

# ---------- Config ----------
TOKEN = ""
if not TOKEN:
    raise RuntimeError("Set the TOKEN environment variable before running (export TOKEN=...)")

DOWNLOAD_DIR = Path(os.environ.get("DOWNLOAD_LOCATION", "./temp")).resolve()
DOWNLOAD_DIR.mkdir(parents=True, exist_ok=True)

MAX_BYTES = 200 * 1024 * 1024          # logical limit for accepting download (200 MB)
TELEGRAM_MAX_UPLOAD = 50 * 1024 * 1024 # conservative Telegram bot upload limit (50 MB)
MAX_CONCURRENT_DOWNLOADS = 2           # avoid many simultaneous downloads
YTDLP_OPTS_BASE = {
    "outtmpl": str(DOWNLOAD_DIR / "%(id)s.%(ext)s"),
    "merge_output_format": "mp4",
    "noplaylist": True,
    "quiet": True,
    "no_warnings": True,

}
YOUTUBE_RE = re.compile(r"(https?://)?(www\.)?(youtube\.com/watch\?v=|youtu\.be/)[\w\-]+")
# ----------------------------

# logging
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s: %(message)s")


telebot.apihelper.proxy = {
    "https": "",
    "http": ""
}
# telebot init
bot = telebot.TeleBot(TOKEN, threaded=False)

# semaphore to limit concurrent downloads
dl_sema = Semaphore(MAX_CONCURRENT_DOWNLOADS)

# if telebot proxy configured elsewhere, telebot.apihelper.proxy will be used by telebot.
# ensure yt-dlp uses same proxy if present:
telebot_proxy = getattr(telebot.apihelper, "proxy", None)
if telebot_proxy and isinstance(telebot_proxy, dict):
    # try to extract https proxy
    proxy_url = telebot_proxy.get("https") or telebot_proxy.get("http")
    if proxy_url:
        os.environ.setdefault("HTTPS_PROXY", proxy_url)
        os.environ.setdefault("HTTP_PROXY", proxy_url)
        logging.info("Proxy detected and propagated to environment for yt-dlp/requests.")


def choose_format(info: dict) -> Optional[dict]:
    formats = info.get("formats", []) or []
    prefer_exts = ["mp4"]
    candidates = []
    for f in formats:
        # skip audio-only
        if f.get("vcodec") == "none":
            continue
        fmt_ext = (f.get("ext") or "").lower()
        filesize = f.get("filesize") or f.get("filesize_approx") or None
        has_audio = (f.get("acodec") or "none") != "none"
        candidates.append((not has_audio, fmt_ext not in prefer_exts,
                           filesize if filesize is not None else float("inf"), f))
    candidates.sort(key=lambda x: (x[0], x[1], x[2]))

    for _, _, filesize, f in candidates:
        if filesize is not None and filesize <= MAX_BYTES:
            return f

    if candidates:
        return candidates[0][3]
    return None


def send_video_via_bot(chat_id: int, filepath: Path, caption: Optional[str] = None, attempts: int = 3, timeout: int = 600) -> bool:
    """Send a video file to Telegram with retries and extended timeout.

    Returns True on success, False on final failure (and notifies user).
    """
    last_exc = None
    for attempt in range(1, attempts + 1):
        try:
            with open(filepath, "rb") as fh:
                try:
                    bot.send_chat_action(chat_id, "upload_video")
                except Exception:
                    pass
                # send_video may raise on network errors; use extended timeout
                bot.send_video(chat_id, fh, caption=caption or "ویدئو آماده است", timeout=timeout)
            return True
        except Exception as e:
            last_exc = e
            logging.exception("send_video_via_bot failed (attempt %s)", attempt)
            # exponential-ish backoff (short)
            try:
                time.sleep(2 * attempt)
            except Exception:
                pass
    # final notify
    try:
        bot.send_message(chat_id, f"ارسال شکست خورد: {last_exc}")
    except Exception:
        pass
    return False


def _download_and_send(chat_id: int, user_name: str, link: str):
    acquired = dl_sema.acquire(blocking=False)
    if not acquired:
        bot.send_message(chat_id, "درحال حاضر چند دانلود در صف است؛ لطفاً کمی منتظر بمانید و دوباره تلاش کنید.")
        return

    try:
        bot.send_message(chat_id, "در حال بررسی لینک و آماده شدن برای دانلود...")
        try:
            with YoutubeDL({**YTDLP_OPTS_BASE, "skip_download": True}) as ydl:
                info = ydl.extract_info(link, download=False)
        except Exception as e:
            logging.exception("yt-dlp extract_info failed")
            bot.send_message(chat_id, f"خطا در دریافت اطلاعات ویدیو: {e}")
            return

        if not info:
            bot.send_message(chat_id, "متادیتای ویدیو دریافت نشد.")
            return

        title = info.get("title", "video")
        video_id = info.get("id") or "video"

        fmt = choose_format(info)
        if not fmt:
            bot.send_message(chat_id, "نشد فرمت مناسبی برای دانلود پیدا کنم.")
            return

        fs_meta = fmt.get("filesize") or fmt.get("filesize_approx") or info.get("filesize") or info.get("filesize_approx")
        if fs_meta and fs_meta > MAX_BYTES:
            bot.send_message(chat_id, f"اندازهٔ تقریبی ویدیو {fs_meta//1024//1024} MB است؛ بزرگتر از حد ({MAX_BYTES//1024//1024} MB).")
            return

        ydl_opts = {**YTDLP_OPTS_BASE}
        ydl_opts["socket_timeout"] = 60

        is_video = (fmt.get("vcodec") or "none") != "none"
        is_audio = (fmt.get("acodec") or "none") != "none"
        fmt_id = fmt.get("format_id")

        if is_video and is_audio and fmt_id:
            ydl_opts["format"] = fmt_id
        else:
            ydl_opts["format"] = "bestvideo[ext=mp4]+bestaudio[ext=m4a]/best[ext=mp4]"

        # propagate proxy only if real
        if telebot_proxy and isinstance(telebot_proxy, dict):
            proxy_url = telebot_proxy.get("https") or telebot_proxy.get("http")
            if proxy_url:
                ydl_opts["proxy"] = None

        try:
            bot.send_message(chat_id, "در حال دانلود ویدیو از یوتیوب... (ممکن است طول بکشد)")
            with YoutubeDL(ydl_opts) as ydl:
                ydl.download([link])
        except Exception as e:
            logging.exception("yt-dlp download failed")
            bot.send_message(chat_id, f"خطا در دانلود: {e}")
            return

        # find downloaded file
        downloaded = None
        for p in DOWNLOAD_DIR.iterdir():
            if p.name.startswith(video_id):
                downloaded = p
                break

        if not downloaded:
            bot.send_message(chat_id, "دانلود انجام شد اما فایل پیدا نشد.")
            return

        actual_size = downloaded.stat().st_size
        if actual_size > MAX_BYTES:
            bot.send_message(chat_id, f"اندازهٔ فایل دانلودشده {actual_size//1024//1024} MB است؛ بزرگتر از حد {MAX_BYTES//1024//1024} MB. فایل حذف شد.")
            try:
                downloaded.unlink()
            except Exception:
                pass
            return

        if actual_size > TELEGRAM_MAX_UPLOAD:
            bot.send_message(chat_id, f"اندازهٔ فایل {actual_size//1024//1024} MB است که از حد قابل ارسال مستقیم توسط بات ({TELEGRAM_MAX_UPLOAD//1024//1024} MB) بزرگتر است. لطفاً از روش دیگری استفاده کنید.")
            try:
                downloaded.unlink()
            except Exception:
                pass
            return

        bot.send_message(chat_id, "در حال ارسال فایل به تلگرام...")
        ok = send_video_via_bot(chat_id, downloaded, caption="ویدئو آماده است")
        if ok:
            bot.send_message(chat_id, "✅ فایل ارسال شد. فایل محلی پاک خواهد شد.")
        try:
            downloaded.unlink()
        except Exception:
            pass

    finally:
        dl_sema.release()



# ---------------- Handlers ----------------
@bot.message_handler(commands=["start"])
def handle_start(message):
    chat_id = message.chat.id
    first_name = getattr(message.from_user, "first_name", None) or getattr(message.from_user, "username", None) or "دوست"
    welcome = f"سلام {first_name} خوش اومدی به بات یوتیوب دانلودر. لطفا لینک ویدئو رو بفرست تا برات آپلودش کنم. حجم ویدئو باید زیر {MAX_BYTES//1024//1024} MB باشد."
    bot.send_message(chat_id, welcome)


@bot.message_handler(func=lambda m: True, content_types=['text'])
def handle_message(message):
    chat_id = message.chat.id
    text = (message.text or "").strip()
    if not text:
        bot.send_message(chat_id, "پیام خالی دریافت شد.")
        return
    if YOUTUBE_RE.search(text):
        # respond quickly and run download in background
        bot.send_message(chat_id, "در صف دانلود قرار گرفت")
        Thread(target=_download_and_send, args=(chat_id, message.from_user.first_name or "دوست", text), daemon=True).start()
    else:
        bot.send_message(chat_id, "لطفاً یک لینک یوتیوب معتبر بفرست (یا /start).")


# ---------------- Main ----------------
if __name__ == "__main__":
    # quick connectivity and token test
    try:
        me = bot.get_me()
        logging.info("Bot connected as: %s (id=%s)", me.username if hasattr(me, "username") else me, getattr(me, "id", "unknown"))
    except Exception as e:
        logging.exception("Initial bot.get_me() failed — check token/network/proxy.")
        print("Initial connection failed:", e)
        # still continue; polling has its own retry loop below

    print("Bot polling started.")
    while True:
        try:
            bot.polling(none_stop=True, timeout=100)
        except KeyboardInterrupt:
            print("Stopping bot...")
            break
        except Exception as e:
            logging.exception("Network or polling error")
            print("Network or polling error:", e)
            time.sleep(5)
