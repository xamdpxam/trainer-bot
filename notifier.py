import hashlib
import html
import json
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urljoin

import requests
from bs4 import BeautifulSoup

BOT_TOKEN = os.environ["BOT_TOKEN"]
CHAT_ID = os.environ["CHAT_ID"]

STATE = Path("seen.json")
HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"
    ),
    "Accept-Language": "ru,en;q=0.8",
}

# ---------- FLiNG ----------
FLING_API = "https://flingtrainer.com/wp-json/wp/v2/posts"
NEW_WINDOW = timedelta(days=7)  # опубликован не раньше 7 дней назад -> "новый"

# ---------- VGTimes ----------
VG_URL = "https://vgtimes.ru/files/moderation/"


# ---------- общее ----------
def send(text):
    requests.post(
        f"https://api.telegram.org/bot{BOT_TOKEN}/sendMessage",
        json={
            "chat_id": CHAT_ID,
            "text": text,
            "parse_mode": "HTML",
            "disable_web_page_preview": False,
        },
        timeout=30,
    ).raise_for_status()


def esc(s):
    return html.escape(html.unescape(s))


def parse_dt(ts):
    return datetime.fromisoformat(ts).replace(tzinfo=timezone.utc)


def report_problem(state, name, message):
    """Одно предупреждение в Telegram на серию сбоев, чтобы не спамить."""
    print(f"[{name}] ПРОБЛЕМА: {message}")
    errors = state.setdefault("errors", {})
    if not errors.get(name):
        send(f"⚠️ {name}: {message}")
        errors[name] = True


def clear_problem(state, name):
    errors = state.setdefault("errors", {})
    if errors.get(name):
        send(f"✅ {name}: снова работает")
    errors[name] = False


# ---------- FLiNG ----------
def check_fling(state):
    r = requests.get(
        FLING_API,
        params={
            "per_page": 30,
            "orderby": "modified",
            "order": "desc",
            "_fields": "id,link,title,date_gmt,modified_gmt",
        },
        headers=HEADERS,
        timeout=30,
    )
    r.raise_for_status()
    posts = r.json()

    first_run = "fling" not in state
    seen = state.setdefault("fling", {})  # {id: modified_gmt}
    now = datetime.now(timezone.utc)

    if not first_run:
        events = []
        for p in posts:
            old = seen.get(str(p["id"]))
            if old is None:
                is_new = now - parse_dt(p["date_gmt"]) < NEW_WINDOW
                events.append(("new" if is_new else "upd", p))
            elif old != p["modified_gmt"]:
                events.append(("upd", p))

        for kind, p in sorted(events, key=lambda e: e[1]["modified_gmt"]):
            title = esc(p["title"]["rendered"])
            label = "🆕 Новый трейнер" if kind == "new" else "🔄 Обновлён трейнер"
            send(f"{label}: <b>{title}</b>\n{p['link']}")

    for p in posts:
        seen[str(p["id"])] = p["modified_gmt"]
    print(f"[fling] записей получено: {len(posts)}")


# ---------- VGTimes ----------
def _field(card, css, label):
    """Текст из блока вида <div class="size"><span>Размер:</span> 24 kB</div>."""
    el = card.select_one(css)
    if el is None:
        return ""
    return el.get_text(" ", strip=True).replace(label, "", 1).strip()


def parse_vgtimes(page_html):
    """Возвращает (files, text_hash).
    files: {url: {title, category, uploader, size, date}}.
    Бросает ValueError, если пришла не страница модерации."""
    soup = BeautifulSoup(page_html, "html.parser")
    if soup.select_one("#dle-content") is None or soup.select_one(".module_files.moderation") is None:
        raise ValueError("пришла не страница модерации (возможно, блокировка или редирект)")

    files = {}
    for card in soup.select("#dle-content .files_list .one_file_full"):
        link = card.select_one("a.file_title[href]")
        if link is None:
            continue
        url = urljoin(VG_URL, link["href"]).split("#")[0]
        category = " / ".join(a.get_text(strip=True) for a in card.select(".category a"))
        uploader_el = card.select_one(".uploader .name")
        files[url] = {
            "title": link.get_text(" ", strip=True),
            "category": category,
            "uploader": uploader_el.get_text(strip=True) if uploader_el else "",
            "size": _field(card, ".size", "Размер:"),
            "date": _field(card, ".date", "Дата:"),
        }

    # запасной признак: в списке есть текст, а карточки мы не распознали
    # (статистику модераторов не берём: она меняется сама по себе)
    box = soup.select_one("#dle-content .files_list")
    text = box.get_text(" ", strip=True) if box else ""
    text_hash = hashlib.sha1(text.encode("utf-8")).hexdigest() if text else ""
    return files, text_hash


def format_vg_message(url, info):
    lines = ["📥 Новый файл на модерации VGTimes", f"<b>{esc(info['title'])}</b>"]
    if info["category"]:
        lines.append(esc(info["category"]))
    meta = " · ".join(x for x in (
        f"Добавил: {info['uploader']}" if info["uploader"] else "",
        info["size"],
        info["date"],
    ) if x)
    if meta:
        lines.append(esc(meta))
    lines.append(url)
    return "\n".join(lines)


def check_vgtimes(state):
    r = requests.get(VG_URL, headers=HEADERS, timeout=30)
    r.raise_for_status()
    files, text_hash = parse_vgtimes(r.text)

    first_run = "vgtimes" not in state
    old = state.get("vgtimes", {"files": {}, "hash": ""})

    if not first_run:
        for url, info in files.items():
            if url not in old["files"]:
                send(format_vg_message(url, info))

        # страница изменилась, но карточки не распознаны: хотя бы сообщим
        if not files and text_hash and text_hash != old["hash"]:
            send(f"📥 На странице модерации VGTimes что-то появилось:\n{VG_URL}")

    state["vgtimes"] = {"files": files, "hash": text_hash}
    print(f"[vgtimes] страница получена, файлов в очереди: {len(files)}")


# ---------- запуск ----------
def load_state():
    if not STATE.exists():
        return {}
    state = json.loads(STATE.read_text())
    # старый формат (только FLiNG): {"id": "modified"} -> {"fling": {...}}
    if state and "fling" not in state and "vgtimes" not in state and "errors" not in state:
        state = {"fling": state}
    return state


def main():
    state = load_state()

    for name, func in (("FLiNG", check_fling), ("VGTimes", check_vgtimes)):
        try:
            func(state)
            clear_problem(state, name)
        except Exception as e:  # один сайт не должен ломать другой
            report_problem(state, name, f"{type(e).__name__}: {e}")

    STATE.write_text(json.dumps(state, ensure_ascii=False))


if __name__ == "__main__":
    main()
