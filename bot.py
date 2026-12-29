import asyncio
import csv
import json
import logging
import os
import re
import sys
import threading
import time
import traceback
from http.server import BaseHTTPRequestHandler, HTTPServer

import requests
from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import ApplicationBuilder, CommandHandler, CallbackQueryHandler, ContextTypes

TOKEN = os.environ.get("TOKEN") or os.environ.get("BOT_TOKEN")

logging.basicConfig(
    format="%(asctime)s | %(levelname)s | %(message)s",
    level=logging.INFO
)
logging.getLogger("httpx").setLevel(logging.WARNING)

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/124.0.0.0 Safari/537.36"
    ),
    "Accept-Language": "en-US,en;q=0.9,ru;q=0.8",
}

BAD_RE = re.compile(
    r"(short\s*film|shortfilm|short\s*movie|short\s*sketch|sketch|animated|"
    r"animation|cartoon|horror|trailer|movie|cinema|episode|series|gameplay|"
    r"music\s*video|lyrics|official\s*video|stand\s*up|"
    r"короткометраж|мульт|фильм|кино|скетч|сериал|трейлер|анимац|клип)",
    re.IGNORECASE,
)

BARBER_RE = re.compile(
    r"(barber|barbershop|fade|haircut|hair\s*cut|hair|beard|shave|razor|"
    r"clipper|taper|lineup|line\s*up|grooming|hairstyle|transformation|"
    r"стриж|барбер|парикмах|бород|бритв|машинк|кант|переход|причес|волос)",
    re.IGNORECASE,
)

DEFAULT_BARBER_QUERIES = [
    "barber fade",
    "barbershop haircut",
    "fade haircut",
    "barber transformation",
    "taper fade",
    "barber asmr",
    "barber beard trim",
    "мужская стрижка барбер",
    "барбершоп стрижка",
    "barber reels",
]

FADE_QUERIES = [
    "barber fade",
    "taper fade haircut",
    "skin fade",
    "drop fade",
    "fade haircut",
]

BEARD_QUERIES = [
    "barber beard trim",
    "beard shave barber",
    "beard transformation",
    "hot towel shave",
    "barber shave",
]

def parse_views(text):
    if not text:
        return 0
    s = str(text).lower().replace("\xa0", " ").strip()
    if any(w in s for w in ("no views", "нет просмотров", "0 views")):
        return 0
    m = re.search(r"([\d.,]+)\s*(млрд|млн|тыс|b|m|k|т)", s)
    if m:
        num = float(m.group(1).replace(",", "."))
        u = m.group(2)
        if u in ("млрд", "b"):
            num *= 1_000_000_000
        elif u in ("млн", "m"):
            num *= 1_000_000
        elif u in ("тыс", "k", "т"):
            num *= 1_000
        return int(num)
    digits = re.sub(r"\D", "", s)
    return int(digits) if digits else 0

def parse_duration(length_text):
    if not length_text:
        return 0
    t = str(length_text).upper().strip()
    if t == "SHORTS":
        return 60
    parts = [int(p) for p in t.split(":") if p.isdigit()]
    if len(parts) == 2:
        return parts[0] * 60 + parts[1]
    if len(parts) == 3:
        return parts[0] * 3600 + parts[1] * 60 + parts[2]
    return 0

def extract_continuation(obj):
    tokens = []
    def walk(o):
        if isinstance(o, dict):
            if "continuationItemRenderer" in o:
                tok = (
                    o["continuationItemRenderer"]
                    .get("continuationEndpoint", {})
                    .get("continuationCommand", {})
                    .get("token")
                )
                if tok:
                    tokens.append(tok)
            for v in o.values():
                walk(v)
        elif isinstance(o, list):
            for it in o:
                walk(it)
    walk(obj)
    return tokens[-1] if tokens else None

def walk_json(obj, results, seen):
    if isinstance(obj, dict):
        if "videoRenderer" in obj:
            v = obj["videoRenderer"]
            vid = v.get("videoId")
            if vid and vid not in seen:
                title = "".join(x.get("text", "") for x in v.get("title", {}).get("runs", []))
                if not title:
                    title = v.get("title", {}).get("simpleText", "")
                vc = v.get("viewCountText", {})
                views_txt = vc.get("simpleText", "") or "".join(
                    x.get("text", "") for x in vc.get("runs", [])
                )
                channel = ""
                owner = v.get("ownerText") or v.get("longBylineText") or {}
                if owner.get("runs"):
                    channel = owner["runs"][0].get("text", "")

                dur = parse_duration(v.get("lengthText", {}).get("simpleText", ""))
                is_short = False
                for ov in v.get("thumbnailOverlays", []):
                    st = ov.get("thumbnailOverlayTimeStatusRenderer", {})
                    st_txt = st.get("text", {}).get("simpleText", "")
                    if st_txt:
                        if st_txt.upper() == "SHORTS":
                            is_short = True
                            dur = 60
                        elif dur == 0:
                            dur = parse_duration(st_txt)

                seen.add(vid)
                results.append({
                    "id": vid,
                    "title": (title or "Без названия").strip(),
                    "views_txt": (views_txt or "н/д").strip(),
                    "views_num": parse_views(views_txt),
                    "channel": channel.strip(),
                    "duration": dur,
                    "is_shorts": is_short,
                })

        elif "shortsLockupViewModel" in obj:
            s = obj["shortsLockupViewModel"]
            vid = None
            try:
                vid = s["onTap"]["innertubeCommand"]["reelWatchEndpoint"]["videoId"]
            except Exception:
                ent = s.get("entityId", "")
                if ent.startswith("shorts-shelf-item-"):
                    vid = ent.replace("shorts-shelf-item-", "")
                elif ent:
                    vid = ent
            if vid and vid not in seen:
                ov = s.get("overlayMetadata", {})
                t1 = ov.get("primaryText", {}).get("content", "")
                t2 = ov.get("secondaryText", {}).get("content", "")
                v1, v2 = parse_views(t1), parse_views(t2)
                if v1 > 0 and v2 == 0:
                    views_txt, title = t1, t2
                elif v2 > 0 and v1 == 0:
                    views_txt, title = t2, t1
                else:
                    title = t1 or t2
                    views_txt = t2 if t1 else t1
                seen.add(vid)
                results.append({
                    "id": vid,
                    "title": (title or "Без названия").strip(),
                    "views_txt": (views_txt or "н/д").strip(),
                    "views_num": parse_views(views_txt),
                    "channel": "",
                    "duration": 60,
                    "is_shorts": True,
                })

        elif "reelItemRenderer" in obj:
            rr = obj["reelItemRenderer"]
            vid = rr.get("videoId")
            if vid and vid not in seen:
                title = rr.get("headline", {}).get("simpleText", "")
                views_txt = rr.get("viewCountText", {}).get("simpleText", "")
                seen.add(vid)
                results.append({
                    "id": vid,
                    "title": (title or "Без названия").strip(),
                    "views_txt": (views_txt or "н/д").strip(),
                    "views_num": parse_views(views_txt),
                    "channel": "",
                    "duration": 60,
                    "is_shorts": True,
                })

        for v in obj.values():
            walk_json(v, results, seen)
    elif isinstance(obj, list):
        for it in obj:
            walk_json(it, results, seen)

def fetch_query_pages(session, query, max_pages, seen, raw_results):
    url = "https://www.youtube.com/results"
    params = {
        "search_query": query,
        "sp": "CAMSAhAB",
        "hl": "en",
        "gl": "US",
    }
    try:
        r = session.get(url, params=params, timeout=20)
        html = r.text
    except Exception as e:
        logging.warning("GET error for %s: %s", query, e)
        return

    m_ver = re.search(r'"INNERTUBE_CLIENT_VERSION":"([^"]+)"', html)
    client_version = m_ver.group(1) if m_ver else "2.20240101.00.00"
    m_vis = re.search(r'"VISITOR_DATA":"([^"]+)"', html)
    visitor_data = m_vis.group(1) if m_vis else ""

    idx = html.find("ytInitialData")
    if idx == -1:
        return
    start = html.find("{", idx)
    try:
        data, _ = json.JSONDecoder().raw_decode(html[start:])
    except Exception as e:
        logging.warning("JSON decode error: %s", e)
        return

    walk_json(data, raw_results, seen)
    token = extract_continuation(data)
    pages = 1

    while token and pages < max_pages:
        payload = {
            "context": {
                "client": {
                    "clientName": "WEB",
                    "clientVersion": client_version,
                    "hl": "en",
                    "gl": "US",
                    "visitorData": visitor_data,
                }
            },
            "continuation": token,
        }
        post_headers = {
            **HEADERS,
            "Content-Type": "application/json",
            "X-YouTube-Client-Name": "1",
            "X-YouTube-Client-Version": client_version,
            "Origin": "https://www.youtube.com",
            "Referer": r.url,
        }
        try:
            resp = session.post(
                "https://www.youtube.com/youtubei/v1/search?prettyPrint=false",
                json=payload,
                headers=post_headers,
                timeout=20,
            )
            if resp.status_code != 200:
                break
            cont_data = resp.json()
        except Exception as e:
            logging.warning("Continuation error: %s", e)
            break
        walk_json(cont_data, raw_results, seen)
        token = extract_continuation(cont_data)
        pages += 1

def is_good_video(v, query_terms):
    combined = f"{v['title']} {v['channel']}"
    if BAD_RE.search(combined):
        return False
    if not v["is_shorts"]:
        if v["duration"] <= 0 or v["duration"] > 90:
            return False
    if BARBER_RE.search(combined):
        return True
    for term in query_terms:
        if len(term) >= 3 and term.lower() in combined.lower():
            return True
    return v["is_shorts"]

def fetch_top_videos(queries, limit=100, query_terms=None):
    session = requests.Session()
    session.headers.update(HEADERS)
    session.cookies.set("CONSENT", "YES+cb.20210328-17-p0.en+FX+917")

    if query_terms is None:
        query_terms = ["barber", "fade", "haircut", "beard", "стриж", "барбер"]

    seen = set()
    raw = []
    target_raw = max(limit * 3, 300)

    for q in queries:
        if len(raw) >= target_raw:
            break
        fetch_query_pages(session, q, max_pages=3, seen=seen, raw_results=raw)

    good = []
    for v in raw:
        if v["views_num"] <= 0:
            continue
        if not is_good_video(v, query_terms):
            continue
        good.append(v)

    good.sort(key=lambda x: x["views_num"], reverse=True)
    return good[:limit]

def esc(s):
    return str(s).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")

def format_top_text(videos, title, max_items=15):
    if not videos:
        return "😕 Ничего не нашлось по теме. Попробуй другой запрос."
    lines = [f"<b>{esc(title)}</b>\n"]
    for i, v in enumerate(videos[:max_items], 1):
        t = esc(v["title"] or "Без названия")
        if len(t) > 55:
            t = t[:52] + "..."
        ch = f" • {esc(v['channel'][:22])}" if v["channel"] else ""
        lines.append(
            f"{i}. <a href='https://youtu.be/{v['id']}'>{t}</a> | 👁 {esc(v['views_txt'])}{ch}"
        )
    if len(videos) > max_items:
        lines.append(f"\n…и ещё {len(videos) - max_items} роликов в файлах ниже 👇")
    return "\n".join(lines)

def make_csv(videos, filename):
    with open(filename, "w", newline="", encoding="utf-8-sig") as f:
        w = csv.writer(f)
        w.writerow(["Место", "Просмотры", "Просмотры (число)", "Название", "Канал", "Ссылка"])
        for i, v in enumerate(videos, 1):
            w.writerow([
                i,
                v["views_txt"],
                v["views_num"],
                v["title"],
                v["channel"],
                f"https://youtu.be/{v['id']}",
            ])
    return filename

def make_txt(videos, filename, title):
    with open(filename, "w", encoding="utf-8") as f:
        f.write(f"{title}\n" + "=" * 40 + "\n\n")
        for i, v in enumerate(videos, 1):
            f.write(f"{i}. {v['title']}\n")
            f.write(f"   Просмотры: {v['views_txt']}\n")
            if v["channel"]:
                f.write(f"   Канал: {v['channel']}\n")
            f.write(f"   Ссылка: https://youtu.be/{v['id']}\n\n")
    return filename

async def send_top_result(message, queries, limit, label, filename_prefix):
    status = await message.reply_text(f"⏳ Собираю топ-{limit}: {label} (15–35 сек)...")
    try:
        vids = await asyncio.to_thread(fetch_top_videos, queries, limit)
        if not vids:
            await status.edit_text("😕 Не удалось собрать ролики. Попробуй ещё раз чуть позже.")
            return

        title = f"🔥 Топ-{len(vids)}: {label}"
        await status.edit_text(
            format_top_text(vids, title, max_items=15),
            parse_mode="HTML",
            disable_web_page_preview=True,
        )

        csv_file = make_csv(vids, f"{filename_prefix}.csv")
        txt_file = make_txt(vids, f"{filename_prefix}.txt", title)

        with open(csv_file, "rb") as f1:
            await message.reply_document(
                document=f1,
                filename=csv_file,
                caption=f"📊 CSV: все {len(vids)} роликов",
            )
        with open(txt_file, "rb") as f2:
            await message.reply_document(
                document=f2,
                filename=txt_file,
                caption=f"📄 TXT: все {len(vids)} ссылок",
            )
    except Exception as e:
        logging.error(traceback.format_exc())
        await status.edit_text(f"❌ Ошибка сбора: {e}")

async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    kb = [
        [InlineKeyboardButton("🔥 Топ-100 барберинг", callback_data="top100_barber")],
        [InlineKeyboardButton("✂️ Топ-100 Fade / Haircut", callback_data="top100_fade")],
        [InlineKeyboardButton("🧔 Топ-100 Beard / Shave", callback_data="top100_beard")],
    ]
    await update.message.reply_text(
        "Привет! Я собираю <b>Топ-100</b> самых просматриваемых Shorts/Reels по барберингу и стрижкам.\n\n"
        "Нажми кнопку или напиши <code>/top fade 100</code>",
        reply_markup=InlineKeyboardMarkup(kb),
        parse_mode="HTML",
    )

async def cmd_top(update: Update, context: ContextTypes.DEFAULT_TYPE):
    args = context.args
    limit = 100
    custom_query = None

    if args:
        if args[-1].isdigit():
            limit = min(max(int(args[-1]), 1), 100)
            args = args[:-1]
        if args:
            custom_query = " ".join(args).strip()

    if custom_query:
        q_low = custom_query.lower()
        queries = [custom_query]
        if "fade" in q_low or "стриж" in q_low or "haircut" in q_low:
            queries.append(custom_query + " barber")
        terms = [w for w in re.split(r"\s+", custom_query) if len(w) >= 3]
        status = await update.message.reply_text(f"⏳ Собираю топ-{limit}: {custom_query}...")
        vids = await asyncio.to_thread(fetch_top_videos, queries, limit, terms)
        if not vids:
            await status.edit_text("😕 Ничего не нашлось.")
            return
        title = f"🔥 Топ-{len(vids)}: {custom_query}"
        await status.edit_text(
            format_top_text(vids, title),
            parse_mode="HTML",
            disable_web_page_preview=True,
        )
        csv_file = make_csv(vids, "top_custom.csv")
        with open(csv_file, "rb") as f1:
            await update.message.reply_document(document=f1, filename=csv_file)
    else:
        await send_top_result(
            update.message,
            DEFAULT_BARBER_QUERIES,
            limit,
            "барберинг",
            "top100_barber_reels",
        )

async def button_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()

    if q.data == "top100_barber":
        await send_top_result(q.message, DEFAULT_BARBER_QUERIES, 100, "барберинг", "top100_barber_reels")
    elif q.data == "top100_fade":
        await send_top_result(q.message, FADE_QUERIES, 100, "Fade / Haircut", "top100_fade_reels")
    elif q.data == "top100_beard":
        await send_top_result(q.message, BEARD_QUERIES, 100, "Beard / Shave", "top100_beard_reels")

class HealthHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.send_header("Content-Type", "text/plain")
        self.end_headers()
        self.wfile.write(b"Bot is running")
    def log_message(self, format, *args):
        pass

def start_health_server():
    port = int(os.environ.get("PORT", 8080))
    server = HTTPServer(("0.0.0.0", port), HealthHandler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    logging.info("Health server on port %s", port)

def keep_alive_loop():
    url = os.environ.get("RENDER_EXTERNAL_URL") or os.environ.get("SELF_URL")
    if not url:
        return
    while True:
        time.sleep(600)
        try:
            requests.get(url, timeout=15)
        except Exception:
            pass

def main():
    if not TOKEN or ":" not in TOKEN:
        print("❌ ОШИБКА: переменная TOKEN не задана в настройках сервера!")
        sys.exit(1)

    start_health_server()
    if os.environ.get("RENDER_EXTERNAL_URL"):
        threading.Thread(target=keep_alive_loop, daemon=True).start()

    print("🚀 Бот запущен на сервере 24/7! Открой Telegram и напиши /start")
    app = ApplicationBuilder().token(TOKEN).build()
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("top", cmd_top))
    app.add_handler(CallbackQueryHandler(button_handler))
    app.run_polling(drop_pending_updates=True, allowed_updates=["message", "callback_query"])

if __name__ == "__main__":
    main()
