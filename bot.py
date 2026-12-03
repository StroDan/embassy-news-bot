"""
Telegram-бот, що пересилає нові публікації Посольства України в США.

Джерела:
  * за замовчуванням — сайт https://usa.mfa.gov.ua (JSON API стрічки новин + сторінка новини);
  * якщо задано змінну середовища RSS_URL — будь-яка RSS/Atom-стрічка (наприклад, для Facebook).

Змінні середовища:
  TELEGRAM_BOT_TOKEN — токен бота від @BotFather;
  TELEGRAM_CHAT_ID   — ID чату, куди надсилати;
  RSS_URL            — (необов'язково) посилання на RSS-стрічку.

Запуск:
  python bot.py            — звичайний режим (надсилає в Telegram, оновлює sent_posts.json);
  python bot.py --dry-run  — тестовий режим: лише показує знайдені пости, нічого не надсилає й не зберігає.
"""

from __future__ import annotations

import argparse
import hashlib
import html
import json
import os
import re
import sys
import time
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path
from urllib.parse import urljoin

import requests
from bs4 import BeautifulSoup

# ---------------------------------------------------------------- налаштування

SITE_BASE = "https://usa.mfa.gov.ua"
SITE_API = SITE_BASE + "/api/timeline"
SITE_NEWS_PAGE = SITE_BASE + "/timeline?type=posts"

STATE_FILE = Path(__file__).with_name("sent_posts.json")
MAX_IDS_PER_SOURCE = 200        # скільки останніх ID пам'ятати
MAX_POSTS_PER_RUN = 5           # не більше стількох постів за один запуск (решта — наступного разу)
KEEPALIVE_DAYS = 30             # раз на стільки днів оновлювати файл, щоб GitHub не вимкнув розклад

TEXT_LIMIT = 4096               # ліміт Telegram на текст повідомлення
CAPTION_LIMIT = 1024            # ліміт Telegram на підпис до фото
MAX_PHOTO_BYTES = 10 * 1024 * 1024

HTTP_TIMEOUT = 30
BROWSER_HEADERS = {
    # Сайт за Cloudflare блокує запити без "браузерних" заголовків.
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/131.0 Safari/537.36"
    ),
    "Accept-Language": "uk-UA,uk;q=0.9,en;q=0.8",
}


# ---------------------------------------------------------------- помилки

class TemporaryError(Exception):
    """Тимчасова проблема (сайт/Telegram недоступні). Спробуємо наступного запуску."""


class TelegramError(Exception):
    """Telegram відмовив у запиті (неправильний токен, chat ID, формат тощо)."""

    def __init__(self, status: int, description: str):
        super().__init__(f"Telegram {status}: {description}")
        self.status = status
        self.description = description


# ---------------------------------------------------------------- модель поста

@dataclass
class Post:
    id: str
    title: str
    url: str
    text: str = ""
    image: str | None = None
    date: str = ""
    needs_details: bool = False   # для сайту: текст і фото ще треба взяти зі сторінки новини


def log(msg: str) -> None:
    print(msg, flush=True)


def warn(msg: str) -> None:
    # Рядок "::warning::" GitHub Actions показує як жовте попередження.
    prefix = "::warning::" if os.getenv("GITHUB_ACTIONS") else "УВАГА: "
    print(prefix + msg, flush=True)


# ---------------------------------------------------------------- HTML -> текст

def html_to_text(fragment) -> str:
    """Перетворює HTML (рядок або тег BeautifulSoup) на охайний простий текст з абзацами."""
    soup = BeautifulSoup(fragment, "html.parser") if isinstance(fragment, str) else fragment
    for tag in soup.find_all(["script", "style", "noscript"]):
        tag.decompose()
    for br in soup.find_all("br"):
        br.replace_with("\n")
    for tag in soup.find_all(["p", "div", "li", "h1", "h2", "h3", "h4", "h5", "h6", "blockquote", "tr"]):
        tag.insert_after("\n\n")
    text = soup.get_text()
    lines = [re.sub(r"[ \t ]+", " ", line).strip() for line in text.splitlines()]
    text = "\n".join(lines)
    return re.sub(r"\n{3,}", "\n\n", text).strip()


# ---------------------------------------------------------------- джерело: сайт

def make_session() -> requests.Session:
    s = requests.Session()
    s.headers.update(BROWSER_HEADERS)
    return s


def http_get(session: requests.Session, url: str, **kwargs) -> requests.Response:
    """GET-запит; мережеві збої, 429 і 5xx вважаються тимчасовими."""
    try:
        r = session.get(url, timeout=HTTP_TIMEOUT, **kwargs)
    except requests.RequestException as e:
        raise TemporaryError(f"не вдалося з'єднатися з {url}: {type(e).__name__}") from e
    if r.status_code in (403, 429) or r.status_code >= 500:
        raise TemporaryError(f"{url} відповів кодом {r.status_code}")
    return r


def fetch_site_posts(session: requests.Session) -> list[Post]:
    """Список останніх новин з API, яким користується сама сторінка новин сайту."""
    r = http_get(
        session,
        SITE_API,
        params={"type": "posts", "page": 1},
        headers={"Accept": "application/json, text/plain, */*", "Referer": SITE_NEWS_PAGE},
    )
    r.raise_for_status()
    try:
        data = r.json()["data"]
    except (ValueError, KeyError) as e:
        raise TemporaryError("сайт повернув несподівану відповідь замість списку новин") from e

    # data — словник {"10.11.2026": [пости за цей день], ...}
    groups = data.values() if isinstance(data, dict) else [data]
    posts = []
    for items in groups:
        for it in items:
            url = (it.get("url") or "").strip()
            if not url:
                continue
            image = it.get("image")
            posts.append(Post(
                id=url,
                title=(it.get("title") or "").strip(),
                url=url,
                text=html_to_text(it.get("excerpt") or ""),
                image=urljoin(SITE_BASE, image) if image else None,
                date=it.get("date_from") or "",
                needs_details=True,
            ))
    posts.sort(key=lambda p: p.date, reverse=True)   # найновіші першими
    return posts


def fill_site_details(session: requests.Session, post: Post) -> None:
    """Дочитує повний текст і велике фото зі сторінки новини."""
    r = http_get(session, post.url)
    if r.status_code == 404:
        warn(f"сторінка новини зникла (404), надсилаю лише заголовок: {post.url}")
        return
    r.raise_for_status()
    soup = BeautifulSoup(r.text, "html.parser")

    og_image = soup.find("meta", property="og:image")
    if og_image and og_image.get("content"):
        post.image = urljoin(post.url, og_image["content"])

    body = soup.select_one(".editor-content")
    if body:
        text = html_to_text(body)
        if text:
            post.text = text
    post.needs_details = False


# ---------------------------------------------------------------- джерело: RSS

def _local(tag: str) -> str:
    """'{namespace}name' -> 'name'"""
    return tag.rsplit("}", 1)[-1].lower()


def _child(el: ET.Element, *names: str) -> ET.Element | None:
    for name in names:
        for c in el:
            if _local(c.tag) == name:
                return c
    return None


def _child_text(el: ET.Element, *names: str) -> str:
    c = _child(el, *names)
    return (c.text or "").strip() if c is not None else ""


def fetch_rss_posts(session: requests.Session, rss_url: str) -> list[Post]:
    r = http_get(session, rss_url)
    r.raise_for_status()
    try:
        root = ET.fromstring(r.content)
    except ET.ParseError as e:
        raise TemporaryError(f"RSS-стрічка пошкоджена або це не RSS: {e}") from e

    posts = []
    for item in root.iter():
        if _local(item.tag) not in ("item", "entry"):
            continue

        # посилання: RSS <link>текст</link> або Atom <link href="..."/>
        link = _child_text(item, "link")
        if not link:
            for c in item:
                if _local(c.tag) == "link" and c.get("href") and c.get("rel", "alternate") == "alternate":
                    link = c.get("href")
                    break

        guid = _child_text(item, "guid", "id") or link
        title = html_to_text(_child_text(item, "title"))
        raw_html = _child_text(item, "encoded", "content", "description", "summary")
        text = html_to_text(raw_html)

        # фото: enclosure / media:content / media:thumbnail / перший <img> в описі
        image = None
        for c in item.iter():
            name = _local(c.tag)
            url = c.get("url") or c.get("href")
            if not url:
                continue
            ctype = (c.get("type") or "").lower()
            medium = (c.get("medium") or "").lower()
            if (name == "enclosure" and ctype.startswith("image/")) or \
               (name == "content" and (medium == "image" or ctype.startswith("image/"))) or \
               name == "thumbnail":
                image = url
                break
        if not image and raw_html:
            img = BeautifulSoup(raw_html, "html.parser").find("img", src=True)
            if img:
                image = img["src"]

        # У Facebook-стрічках заголовок часто — просто початок тексту. Тоді не дублюємо його.
        short_title = title.rstrip(".…").strip()
        if short_title and text.startswith(short_title):
            title = ""

        if guid or link:
            posts.append(Post(
                id=guid or link,
                title=title,
                url=link or guid,
                text=text,
                image=urljoin(link, image) if image and link else image,
                date=_child_text(item, "pubdate", "published", "updated"),
            ))
    return posts   # у стрічках зазвичай найновіші першими


# ---------------------------------------------------------------- Telegram

class Telegram:
    def __init__(self, token: str, chat_id: str):
        self.token = token
        self.chat_id = chat_id

    def _hide_token(self, s: str) -> str:
        return s.replace(self.token, "***") if self.token else s

    def call(self, method: str, data: dict, files: dict | None = None) -> dict:
        url = f"https://api.telegram.org/bot{self.token}/{method}"
        last_problem = ""
        for attempt in range(3):
            try:
                r = requests.post(url, data=data, files=files, timeout=60)
            except requests.RequestException as e:
                last_problem = self._hide_token(f"{type(e).__name__}")
                time.sleep(3)
                continue
            try:
                payload = r.json()
            except ValueError:
                payload = {}
            if payload.get("ok"):
                return payload["result"]
            if r.status_code == 429:   # занадто часто — Telegram каже, скільки чекати
                wait = payload.get("parameters", {}).get("retry_after", 5)
                last_problem = f"429, чекаю {wait} с"
                time.sleep(min(int(wait) + 1, 60))
                continue
            if r.status_code >= 500:
                last_problem = f"код {r.status_code}"
                time.sleep(3)
                continue
            raise TelegramError(r.status_code, self._hide_token(str(payload.get("description", r.text[:200]))))
        raise TemporaryError(f"Telegram недоступний ({last_problem})")

    def send_text(self, text_html: str, preview: bool = True) -> None:
        data = {"chat_id": self.chat_id, "text": text_html, "parse_mode": "HTML"}
        if not preview:
            data["link_preview_options"] = json.dumps({"is_disabled": True})
        try:
            self.call("sendMessage", data)
        except TelegramError as e:
            if e.status == 400 and "parse" in e.description.lower():
                # Якщо Telegram не зміг розібрати розмітку — надсилаємо без неї.
                data.pop("parse_mode")
                data["text"] = html_to_text(text_html)[:TEXT_LIMIT]
                self.call("sendMessage", data)
            else:
                raise

    def send_photo(self, photo: bytes, caption_html: str) -> None:
        self.call(
            "sendPhoto",
            {"chat_id": self.chat_id, "caption": caption_html, "parse_mode": "HTML"},
            files={"photo": ("photo.jpg", photo)},
        )


# ---------------------------------------------------------------- форматування повідомлень

def esc(s: str) -> str:
    return html.escape(s, quote=False)


def elen(s: str) -> int:
    """Довжина тексту після екранування (саме її рахує Telegram)."""
    return len(esc(s))


def split_text(text: str, limit: int) -> list[str]:
    """Ділить простий текст на шматки, кожен з яких після екранування <= limit.
    Ріже по абзацах, якщо абзац задовгий — по словах, якщо слово задовге — посимвольно."""
    pieces: list[str] = []
    for para in text.split("\n"):
        if elen(para) <= limit:
            pieces.append(para)
            continue
        cur = ""
        for word in re.findall(r"\S+\s*", para):
            while elen(word) > limit:          # дуже довге "слово" (наприклад, посилання)
                cut = limit
                while elen(word[:cut]) > limit:
                    cut -= 1
                if cur:
                    pieces.append(cur.rstrip())
                    cur = ""
                pieces.append(word[:cut])
                word = word[cut:]
            if elen(cur + word) <= limit:
                cur += word
            else:
                pieces.append(cur.rstrip())
                cur = word
        if cur.strip():
            pieces.append(cur.rstrip())

    chunks: list[str] = []
    cur = None
    for piece in pieces:
        candidate = piece if cur is None else cur + "\n" + piece
        if elen(candidate) <= limit:
            cur = candidate
        else:
            if cur is not None and cur.strip():
                chunks.append(cur.strip())
            cur = piece
    if cur is not None and cur.strip():
        chunks.append(cur.strip())
    return chunks


def link_html(url: str) -> str:
    return f'🔗 <a href="{html.escape(url, quote=True)}">Оригінал публікації</a>'


def build_messages(post: Post, with_photo: bool) -> tuple[str | None, list[str]]:
    """Повертає (підпис до фото або None, [текстові повідомлення])."""
    link = link_html(post.url)
    title_html = f"<b>{esc(post.title)}</b>" if post.title else ""
    text = post.text.strip()

    # 1) Усе вміщується в один підпис до фото.
    if with_photo:
        parts = [p for p in (title_html, esc(text), link) if p]
        full = "\n\n".join(parts)
        if len(full) <= CAPTION_LIMIT:
            return full, []

        # 2) Інакше: фото з коротким підписом (заголовок + посилання), а текст — окремо.
        title = post.title
        if not title:   # немає заголовка — беремо початок тексту
            title = text.split("\n", 1)[0]
        room = CAPTION_LIMIT - len(link) - 10
        if elen(title) > room:
            while elen(title + "…") > room:
                title = title[:-1]
            title = title.rstrip() + "…"
        caption = f"<b>{esc(title)}</b>\n\n{link}" if title else link
        messages = [esc(c) for c in split_text(text, TEXT_LIMIT)] if text else []
        return caption, messages   # посилання вже є в підписі до фото

    # 3) Без фото: заголовок + текст + посилання, розбиті на повідомлення до 4096 символів.
    body = (post.title + "\n\n" + text).strip() if post.title else text
    chunks = split_text(body, TEXT_LIMIT - len(link) - 2) if body else []
    messages = [esc(c) for c in chunks]
    if messages and post.title:
        # Робимо заголовок жирним у першому повідомленні.
        t = esc(post.title)
        if messages[0].startswith(t):
            messages[0] = f"<b>{t}</b>" + messages[0][len(t):]
    if messages:
        messages[-1] += "\n\n" + link
    else:
        messages = [link]
    return None, messages


def download_photo(session: requests.Session, url: str) -> bytes | None:
    try:
        r = session.get(url, timeout=HTTP_TIMEOUT)
    except requests.RequestException as e:
        warn(f"не вдалося завантажити фото ({type(e).__name__}), надсилаю без нього")
        return None
    ctype = r.headers.get("Content-Type", "")
    if r.status_code != 200 or not ctype.startswith("image/") or len(r.content) > MAX_PHOTO_BYTES:
        warn(f"фото недоступне або не підходить (код {r.status_code}, {ctype}), надсилаю без нього")
        return None
    return r.content


def send_post(tg: Telegram, session: requests.Session, post: Post) -> None:
    photo = download_photo(session, post.image) if post.image else None

    if photo:
        caption, messages = build_messages(post, with_photo=True)
        try:
            tg.send_photo(photo, caption)
        except TelegramError as e:
            if e.status != 400:
                raise
            warn(f"Telegram не прийняв фото ({e.description}), надсилаю лише текст")
            photo = None
        else:
            for m in messages:
                tg.send_text(m, preview=False)
            return

    _, messages = build_messages(post, with_photo=False)
    for m in messages:
        tg.send_text(m, preview=True)


# ---------------------------------------------------------------- збережений стан

def load_state() -> dict:
    if STATE_FILE.exists():
        try:
            state = json.loads(STATE_FILE.read_text(encoding="utf-8"))
            if isinstance(state, dict):
                state.setdefault("sources", {})
                return state
        except ValueError:
            warn("sent_posts.json пошкоджений — починаю з нуля")
    return {"sources": {}}


def save_state(state: dict) -> None:
    for src in state["sources"].values():
        src["sent_ids"] = src["sent_ids"][-MAX_IDS_PER_SOURCE:]
    tmp = STATE_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tmp.replace(STATE_FILE)   # атомарний запис: файл не зіпсується, якщо процес обірветься


def touch_keepalive(state: dict) -> None:
    """GitHub вимикає розклад у репозиторіях без активності 60 днів.
    Раз на місяць оновлюємо дату у файлі, щоб був коміт навіть без нових постів."""
    today = date.today()
    try:
        last = date.fromisoformat(state.get("keepalive", ""))
    except ValueError:
        last = None
    if last is None or (today - last).days >= KEEPALIVE_DAYS:
        state["keepalive"] = today.isoformat()


# ---------------------------------------------------------------- головна логіка

def print_preview(posts: list[Post], session: requests.Session, rss: bool) -> None:
    log(f"\nЗнайдено постів: {len(posts)} (найновіші зверху)\n")
    for i, p in enumerate(posts, 1):
        log(f"{i:2}. [{p.date}] {p.title or p.text[:80]}")
        log(f"    {p.url}")
        if p.image:
            log(f"    фото: {p.image}")

    # Показуємо, як виглядатиме повідомлення для найновішого поста.
    if posts:
        p = posts[0]
        if p.needs_details and not rss:
            try:
                fill_site_details(session, p)
            except TemporaryError as e:
                warn(f"не вдалося відкрити сторінку новини: {e}")
        caption, msgs = build_messages(p, with_photo=bool(p.image))
        log("\n" + "=" * 70)
        log("Ось так виглядатиме повідомлення для найновішого поста (HTML-розмітка Telegram):")
        log("=" * 70)
        if caption is not None:
            log(f"[ФОТО] {p.image}\n[ПІДПИС, {len(caption)} симв.]\n{caption}\n")
        for n, m in enumerate(msgs, 1):
            log(f"[ПОВІДОМЛЕННЯ {n}, {len(m)} симв.]\n{m}\n")


def main() -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")   # кирилиця у консолі Windows

    parser = argparse.ArgumentParser(description="Пересилання публікацій посольства в Telegram")
    parser.add_argument("--dry-run", action="store_true",
                        help="лише показати знайдені пости, нічого не надсилати й не зберігати")
    args = parser.parse_args()

    rss_url = os.getenv("RSS_URL", "").strip()
    if rss_url:
        source_key = "rss:" + hashlib.sha256(rss_url.encode()).hexdigest()[:12]
        source_name = "RSS-стрічка"
    else:
        source_key = "site"
        source_name = "сайт usa.mfa.gov.ua"
    log(f"Джерело: {source_name}")

    session = make_session()
    try:
        posts = fetch_rss_posts(session, rss_url) if rss_url else fetch_site_posts(session)
    except (TemporaryError, requests.RequestException) as e:
        warn(f"джерело тимчасово недоступне: {e}. Спробую наступного запуску.")
        return 0

    if args.dry_run:
        print_preview(posts, session, rss=bool(rss_url))
        log("\nТестовий режим: нічого не надіслано й не збережено.")
        return 0

    token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    chat_id = os.getenv("TELEGRAM_CHAT_ID", "").strip()
    if not token or not chat_id:
        log("ПОМИЛКА: не задано TELEGRAM_BOT_TOKEN або TELEGRAM_CHAT_ID (додайте їх у GitHub Secrets).")
        return 1
    tg = Telegram(token, chat_id)

    if not posts:
        warn("не знайдено жодного поста — можливо, змінилась структура джерела.")
        return 0

    state = load_state()
    touch_keepalive(state)
    source = state["sources"].get(source_key)

    try:
        # ---- перший запуск для цього джерела: не розсилаємо старе
        if source is None:
            tg.send_text(
                "✅ <b>Бот запущено!</b>\n\n"
                f"Джерело: {esc(source_name)}.\n"
                f"Наявні пости ({len(posts)}) позначено як уже надіслані — "
                "надалі сюди приходитимуть лише нові публікації."
            )
            state["sources"][source_key] = {
                "sent_ids": [p.id for p in reversed(posts)],
                "since": datetime.now().isoformat(timespec="seconds"),
            }
            save_state(state)
            log(f"Перший запуск: позначено {len(posts)} постів як надіслані, привітання відправлено.")
            return 0

        # ---- звичайний запуск
        sent = set(source["sent_ids"])
        new_posts = [p for p in reversed(posts) if p.id not in sent]   # від старіших до новіших
        log(f"Нових постів: {len(new_posts)}")
        if len(new_posts) > MAX_POSTS_PER_RUN:
            log(f"Надішлю перші {MAX_POSTS_PER_RUN}, решту — наступного запуску.")

        for post in new_posts[:MAX_POSTS_PER_RUN]:
            if post.needs_details:
                fill_site_details(session, post)
            send_post(tg, session, post)
            source["sent_ids"].append(post.id)
            save_state(state)          # зберігаємо після кожного поста — нічого не загубиться
            log(f"Надіслано: {post.title or post.url}")
            time.sleep(1)

    except TemporaryError as e:
        warn(f"{e}. Те, що не встигли надіслати, піде наступного запуску.")
    except TelegramError as e:
        log(f"ПОМИЛКА Telegram: {e.description}")
        if e.status == 401:
            log("Схоже, неправильний TELEGRAM_BOT_TOKEN.")
        elif e.status in (400, 403):
            log("Перевірте TELEGRAM_CHAT_ID і те, що ви натиснули Start у чаті з ботом.")
        save_state(state)
        return 1
    except requests.RequestException as e:
        warn(f"помилка мережі: {type(e).__name__}. Спробую наступного запуску.")

    save_state(state)
    return 0


if __name__ == "__main__":
    sys.exit(main())
