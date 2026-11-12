#!/usr/bin/env python3
"""Monitor de Investigaciones de Mercado (IM): ISSSTE, IMSS e IMSS-Bienestar.

Detecta IM nuevas, descarga solo sus archivos y los manda a Telegram.
Una IM ya detectada nunca se vuelve a enviar (estado en SQLite).

Uso:
  python monitor_im.py                 # revisión normal (la que corre el timer)
  python monitor_im.py --dry-run       # detecta y descarga, pero no manda ni marca nada
  python monitor_im.py --descubrir issste|imss|bienestar   # vuelca HTML para validar selectores
  python monitor_im.py --fuente imss   # solo una fuente
"""
import argparse
import fcntl
import logging
import os
import random
import re
import sqlite3
import sys
import time
import unicodedata
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import unquote, urljoin, urlparse

import requests
from bs4 import BeautifulSoup
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

BASE = Path(__file__).resolve().parent
STATE_DIR = BASE / "state"
DOWNLOAD_DIR = BASE / "descargas"
LOG_DIR = BASE / "logs"

UA = "Mozilla/5.0 (X11; Linux x86_64) monitor-im/1.0"
ISSSTE_LIST_URL = "https://www.gob.mx/issste/documentos/consulta-de-investigacion-de-mercado"
IMSS_LIST_URL = "https://www.imss.gob.mx/proveedores/investigaciones-mercado"
BIENESTAR_INDEX_URL = "https://www.imssbienestar.gob.mx/index.html"
IMSS_FILES_PATH = "/sites/all/statics/compras/im/"
# Archivos que interesan de cada IM del ISSSTE: anexo técnico y FOCON / FO CON.
ISSSTE_WANTED = re.compile(r"anexo\s*tecnico|\bfo\s*con\b|focon")
TELEGRAM_MAX_BYTES = 49 * 1024 * 1024
MAX_DOWNLOAD_BYTES = 300 * 1024 * 1024

log = logging.getLogger("monitor_im")


# ----------------------------------------------------------------- utilidades
def load_env(path: Path) -> None:
    if not path.exists():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))


def norm(text: str) -> str:
    """Minúsculas, sin acentos, separadores -> espacio."""
    text = unicodedata.normalize("NFKD", unquote(text or ""))
    text = "".join(c for c in text if not unicodedata.combining(c)).lower()
    return re.sub(r"[\s_\-\.]+", " ", text).strip()


def safe_name(name: str) -> str:
    name = re.sub(r"[^\w.\- ]+", "_", unquote(name)).strip(" ._")
    return name[:150] or "archivo"


def make_session() -> requests.Session:
    s = requests.Session()
    s.headers["User-Agent"] = UA
    retry = Retry(total=3, backoff_factor=2, status_forcelist=(429, 500, 502, 503, 504),
                  allowed_methods=("GET",))
    s.mount("https://", HTTPAdapter(max_retries=retry))
    s.mount("http://", HTTPAdapter(max_retries=retry))
    s.verify = os.environ.get("VERIFY_TLS", "1") != "0"
    return s


def polite_pause() -> None:
    time.sleep(random.uniform(1.5, 3.5))


def download(session: requests.Session, url: str, dest_dir: Path, filename: str | None = None) -> Path:
    dest_dir.mkdir(parents=True, exist_ok=True)
    with session.get(url, stream=True, timeout=(15, 90)) as r:
        r.raise_for_status()
        if not filename:
            cd = r.headers.get("content-disposition", "")
            m = re.search(r'filename\*?=(?:UTF-8\'\')?"?([^";]+)', cd)
            filename = m.group(1) if m else Path(urlparse(url).path).name
        target = dest_dir / safe_name(filename)
        part = target.with_suffix(target.suffix + ".part")
        size = 0
        with open(part, "wb") as f:
            for chunk in r.iter_content(1 << 16):
                size += len(chunk)
                if size > MAX_DOWNLOAD_BYTES:
                    part.unlink(missing_ok=True)
                    raise RuntimeError(f"Archivo demasiado grande: {url}")
                f.write(chunk)
        part.replace(target)
    return target


# ------------------------------------------------------------------- modelo
@dataclass
class Item:
    source: str
    key: str            # identificador estable (no cambia entre revisiones)
    title: str
    url: str = ""       # subpágina o archivo
    meta: dict = field(default_factory=dict)


# --------------------------------------------------------------- Telegram
class Telegram:
    def __init__(self, token: str, chat_id: str):
        self.api = f"https://api.telegram.org/bot{token}"
        self.chat_id = chat_id
        self.http = requests.Session()

    def message(self, text: str) -> None:
        r = self.http.post(f"{self.api}/sendMessage", timeout=30, data={
            "chat_id": self.chat_id, "text": text[:4000], "disable_web_page_preview": True})
        r.raise_for_status()

    def document(self, path: Path, caption: str) -> None:
        with open(path, "rb") as f:
            r = self.http.post(f"{self.api}/sendDocument", timeout=300,
                               data={"chat_id": self.chat_id, "caption": caption[:1000]},
                               files={"document": (path.name, f)})
        r.raise_for_status()


# ------------------------------------------------------------------ estado
class State:
    def __init__(self, path: Path):
        path.parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(path)
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS seen(
                source TEXT, key TEXT, title TEXT, first_seen TEXT, status TEXT,
                PRIMARY KEY(source, key));
            CREATE TABLE IF NOT EXISTS health(
                source TEXT PRIMARY KEY, fails INTEGER DEFAULT 0, notified INTEGER DEFAULT 0);
        """)

    def count(self, source: str) -> int:
        return self.db.execute("SELECT COUNT(*) FROM seen WHERE source=?", (source,)).fetchone()[0]

    def known(self, source: str) -> set[str]:
        return {r[0] for r in self.db.execute("SELECT key FROM seen WHERE source=?", (source,))}

    def mark(self, item: Item, status: str) -> None:
        self.db.execute("INSERT OR REPLACE INTO seen VALUES(?,?,?,datetime('now','localtime'),?)",
                        (item.source, item.key, item.title, status))
        self.db.commit()

    def fail(self, source: str) -> tuple[int, int]:
        self.db.execute("INSERT OR IGNORE INTO health(source) VALUES(?)", (source,))
        self.db.execute("UPDATE health SET fails=fails+1 WHERE source=?", (source,))
        self.db.commit()
        return self.db.execute("SELECT fails, notified FROM health WHERE source=?", (source,)).fetchone()

    def set_notified(self, source: str) -> None:
        self.db.execute("UPDATE health SET notified=1 WHERE source=?", (source,))
        self.db.commit()

    def ok(self, source: str) -> None:
        self.db.execute("INSERT OR REPLACE INTO health VALUES(?,0,0)", (source,))
        self.db.commit()


# ------------------------------------------------------------------ fuentes
class Imss:
    """Lista estática; cada enlace baja directo el zip/rar de la IM."""
    name = "IMSS"
    slug = "imss"

    def __init__(self, session, **_):
        self.s = session

    def list_items(self, **_) -> list[Item]:
        return parse_imss(self._get(IMSS_LIST_URL))

    def _get(self, url: str) -> str:
        r = self.s.get(url, timeout=(15, 60))
        r.raise_for_status()
        return r.text

    def fetch_files(self, item: Item, dest: Path) -> list[Path]:
        polite_pause()
        return [download(self.s, item.url, dest)]

    def close(self):
        pass


def parse_imss(html: str) -> list[Item]:
    soup = BeautifulSoup(html, "lxml")
    items, seen = [], set()
    for a in soup.find_all("a", href=True):
        href = a["href"]
        if IMSS_FILES_PATH not in href:
            continue
        url = urljoin(IMSS_LIST_URL, href)
        key = Path(urlparse(url).path).name.lower()
        if key in seen:
            continue
        seen.add(key)
        title = re.sub(r"\.(zip|rar)\s*$", "", " ".join(a.get_text(" ").split()), flags=re.I).strip() or key
        items.append(Item("IMSS", key, title, url))
    return items


class Issste:
    """gob.mx: listado de documentos -> subpágina -> adjuntos (anexo técnico y FOCON)."""
    name = "ISSSTE"
    slug = "issste"

    def __init__(self, session, **_):
        self.s = session
        self.last_unmatched: list[str] = []

    def list_items(self, max_pages: int = 2, **_) -> list[Item]:
        items, seen = [], set()
        for page in range(1, max_pages + 1):
            url = ISSSTE_LIST_URL if page == 1 else f"{ISSSTE_LIST_URL}?page={page}"
            r = self.s.get(url, timeout=(15, 60))
            r.raise_for_status()
            found = parse_issste_list(r.text, url)
            new = [i for i in found if i.key not in seen]
            if not new:
                break
            for i in new:
                seen.add(i.key)
                items.append(i)
            polite_pause()
        return items

    def fetch_files(self, item: Item, dest: Path) -> list[Path]:
        polite_pause()
        r = self.s.get(item.url, timeout=(15, 60))
        r.raise_for_status()
        wanted, others = parse_issste_attachments(r.text, item.url)
        item.meta["otros_adjuntos"] = others
        files = []
        for url, label in wanted:
            polite_pause()
            files.append(download(self.s, url, dest))
        return files

    def close(self):
        pass


def parse_issste_list(html: str, base_url: str) -> list[Item]:
    soup = BeautifulSoup(html, "lxml")
    listing_path = urlparse(ISSSTE_LIST_URL).path.rstrip("/")
    items, seen = [], set()
    for a in soup.find_all("a", href=True):
        url = urljoin(base_url, a["href"]).split("#")[0].split("?")[0]
        path = urlparse(url).path.rstrip("/")
        if not path.startswith("/issste/documentos/") or path == listing_path:
            continue
        title = " ".join(a.get_text(" ").split())
        if not title or path in seen:
            continue
        seen.add(path)
        items.append(Item("ISSSTE", path, title, url))
    return items


def parse_issste_attachments(html: str, base_url: str) -> tuple[list[tuple[str, str]], list[str]]:
    """Devuelve ([(url, etiqueta)] de anexo técnico/FOCON, [nombres de otros adjuntos])."""
    soup = BeautifulSoup(html, "lxml")
    wanted, others, seen = [], [], set()
    for a in soup.find_all("a", href=True):
        href = a["href"]
        is_file = ("/cms/uploads/attachment/" in href
                   or re.search(r"\.(pdf|docx?|xlsx?|zip|rar|7z)(\?|$)", href, re.I))
        if not is_file:
            continue
        url = urljoin(base_url, href)
        if url in seen:
            continue
        seen.add(url)
        label = " ".join(a.get_text(" ").split()) or Path(urlparse(url).path).name
        haystack = norm(label + " " + Path(urlparse(url).path).name)
        if ISSSTE_WANTED.search(haystack):
            wanted.append((url, label))
        else:
            others.append(label)
    return wanted, others


class Bienestar:
    """El listado se arma en la página (tabla); la descarga es un botón que entrega un zip.
    Se usa Playwright porque el HTML estático no trae las filas. Validar con --descubrir bienestar."""
    name = "IMSS-Bienestar"
    slug = "bienestar"

    def __init__(self, session, **_):
        self.s = session
        self._pw = self._browser = self.page = None
        self.rows = {}

    def _open(self):
        from playwright.sync_api import sync_playwright
        self._pw = sync_playwright().start()
        self._browser = self._pw.chromium.launch(headless=True)
        ctx = self._browser.new_context(accept_downloads=True, user_agent=UA)
        self.page = ctx.new_page()
        self.page.set_default_timeout(30000)
        url = os.environ.get("BIENESTAR_LIST_URL") or BIENESTAR_INDEX_URL
        self.page.goto(url, wait_until="domcontentloaded")
        if not os.environ.get("BIENESTAR_LIST_URL"):
            self.page.get_by_text(re.compile(r"investigaciones\s+de\s+mercado", re.I)).first.click()
        self.page.wait_for_selector("table tr td", timeout=30000)

    def _pick_table(self):
        """La página tiene varias tablas: se elige la que tiene encabezados de solicitudes de IM."""
        tables = self.page.locator("table").all()
        for t in tables:
            head = norm(" ".join((t.locator("tr").first.text_content() or "").split()))
            if "solicitud" in head and ("dudas" in head or "recepcion" in head):
                return t
        log.warning("IMSS-Bienestar: no encontré la tabla por encabezados; uso la de más filas")
        return max(tables, key=lambda t: t.locator("tr").count())

    def list_items(self, **_) -> list[Item]:
        self._open()
        items = []
        for idx, tr in enumerate(self._pick_table().locator("tr").all()):
            cells = [" ".join(c.inner_text().split()) for c in tr.locator("td").all()]
            if len(cells) < 5:
                continue
            consecutivo, solicitud, f_envio, f_limite, f_dudas = cells[:5]
            key = norm(solicitud)[:160]
            if not key:
                continue
            item = Item("IMSS-Bienestar", key, solicitud, meta={
                "consecutivo": consecutivo, "fecha_envio": f_envio,
                "limite_recepcion": f_limite, "limite_dudas": f_dudas})
            self.rows[key] = tr
            items.append(item)
        return items

    def fetch_files(self, item: Item, dest: Path) -> list[Path]:
        dest.mkdir(parents=True, exist_ok=True)
        row = self.rows[item.key]
        target = row.locator("a, button").last
        with self.page.expect_download(timeout=120000) as dl:
            target.click()
        d = dl.value
        path = dest / safe_name(d.suggested_filename)
        d.save_as(path)
        polite_pause()
        return [path]

    def close(self):
        for obj in (self._browser, self._pw):
            try:
                if obj:
                    obj.close() if hasattr(obj, "close") else obj.stop()
            except Exception:
                pass


SOURCES = {c.slug: c for c in (Issste, Imss, Bienestar)}


# --------------------------------------------------------------- descubrir
def discover(slug: str, session) -> None:
    out = STATE_DIR / "descubrir" / slug
    out.mkdir(parents=True, exist_ok=True)
    if slug in ("issste", "imss"):
        url = ISSSTE_LIST_URL if slug == "issste" else IMSS_LIST_URL
        r = session.get(url, timeout=(15, 60))
        (out / "listado.html").write_text(r.text, encoding="utf-8")
        items = parse_issste_list(r.text, url) if slug == "issste" else parse_imss(r.text)
        print(f"HTTP {r.status_code} | {len(items)} elementos detectados. Primeros 10:")
        for i in items[:10]:
            print(f"  {i.key} | {i.title} | {i.url}")
        if slug == "issste" and items:
            sub = session.get(items[0].url, timeout=(15, 60))
            (out / "subpagina.html").write_text(sub.text, encoding="utf-8")
            wanted, others = parse_issste_attachments(sub.text, items[0].url)
            print(f"Subpágina de ejemplo: {items[0].url}\n  anexo técnico/FOCON: {wanted}\n  otros: {others}")
    else:
        from playwright.sync_api import sync_playwright
        with sync_playwright() as pw:
            b = pw.chromium.launch(headless=True)
            page = b.new_context(user_agent=UA).new_page()
            json_urls, reqs = [], []
            page.on("response", lambda resp: json_urls.append(resp.url)
                    if "json" in (resp.headers.get("content-type") or "") else None)
            page.on("request", lambda r: reqs.append(f"{r.method} {r.url}")
                    if r.resource_type in ("xhr", "fetch") else None)
            page.goto(BIENESTAR_INDEX_URL, wait_until="networkidle")
            page.get_by_text(re.compile(r"investigaciones\s+de\s+mercado", re.I)).first.click()
            page.wait_for_timeout(5000)
            (out / "render.html").write_text(page.content(), encoding="utf-8")
            page.screenshot(path=str(out / "pantalla.png"), full_page=True)
            print("URL actual:", page.url)
            print("Frames:", [f.url for f in page.frames])
            tables = page.locator("table")
            print("Tablas:", tables.count(), "| filas totales:", page.locator("table tr").count())
            for ti in range(min(tables.count(), 20)):
                t = tables.nth(ti)
                rows = t.locator("tr")
                head = " | ".join(" ".join((c.text_content() or "").split())
                                  for c in t.locator("th").all()[:8])
                print(f"- tabla {ti}: filas={rows.count()} visible={t.is_visible()} encabezado=[{head}]")
                shown = 0
                for ri in range(rows.count()):
                    tds = rows.nth(ri).locator("td")
                    if tds.count() == 0:
                        continue
                    cells = [" ".join((c.text_content() or "").split())[:60] for c in tds.all()]
                    ctrl = rows.nth(ri).locator("a, button").evaluate_all(
                        "els => els.map(e => e.tagName + ' [' + (e.textContent||'').trim().slice(0,20)"
                        " + '] href=' + (e.getAttribute('href')||'')"
                        " + ' onclick=' + (e.getAttribute('onclick')||'').slice(0,80))")
                    print("    fila", ri, cells, ctrl)
                    shown += 1
                    if shown == 2:
                        break
            paging = page.get_by_text(re.compile(r"mostrando|registros|entradas|siguiente", re.I)).all_inner_texts()
            print("Texto de paginación:", [" ".join(p.split())[:80] for p in paging[:6]])
            print("Peticiones XHR/fetch:", *reqs[:30], sep="\n  ")
            print("Respuestas JSON vistas:", *json_urls, sep="\n  ")
            b.close()
    print(f"Archivos de diagnóstico en {out}")


# ------------------------------------------------------------------ principal
def run_source(cls, state: State, tg: Telegram | None, session, args) -> None:
    src = cls(session)
    baseline_pages = int(os.environ.get("ISSSTE_BASELINE_PAGES", "15"))
    routine_pages = int(os.environ.get("ISSSTE_PAGES", "2"))
    try:
        first_run = state.count(src.name) == 0
        items = src.list_items(max_pages=baseline_pages if first_run else routine_pages)
        known = state.known(src.name)

        if not items:
            raise RuntimeError("El listado salió vacío (¿cambió la página o falló la carga?)")

        if first_run:
            log.info("%s: línea base de %d IM (no se envían)", src.name, len(items))
            if not args.dry_run:
                for it in items:
                    state.mark(it, "baseline")
                if tg:
                    tg.message(f"✅ Monitor IM listo: {src.name} registrada con {len(items)} IM existentes. "
                               f"Desde ahora solo avisaré las nuevas.")
            state.ok(src.name)
            return

        new = [i for i in items if i.key not in known]
        log.info("%s: %d en listado, %d nuevas", src.name, len(items), len(new))
        for it in new:
            dest = DOWNLOAD_DIR / src.slug / safe_name(it.key.strip("/").replace("/", "_"))
            try:
                files = src.fetch_files(it, dest)
            except Exception as e:
                log.error("%s: falló la descarga de %s: %s (se reintenta en la próxima revisión)",
                          src.name, it.title, e)
                continue
            if args.dry_run:
                log.info("[dry-run] %s | %s | %s", it.key, it.title, [f.name for f in files])
                continue
            deliver(tg, it, files)
            state.mark(it, "enviada" if files else "sin_archivos")
        state.ok(src.name)
    except Exception as e:
        log.exception("%s: error en la revisión", src.name)
        fails, notified = state.fail(src.name)
        if tg and fails >= 3 and not notified and not args.dry_run:
            tg.message(f"⚠️ Monitor IM: {src.name} falló {fails} revisiones seguidas. Último error: {e}")
            state.set_notified(src.name)
    finally:
        src.close()


def deliver(tg: Telegram | None, item: Item, files: list[Path]) -> None:
    head = f"🆕 IM {item.source}: {item.title}"
    extra = "\n".join(f"{k.replace('_', ' ')}: {v}" for k, v in item.meta.items()
                      if k != "otros_adjuntos" and v)
    if extra:
        head += "\n" + extra
    if tg is None:
        log.warning("Sin Telegram configurado: %s", head)
        return
    if not files:
        tg.message(head + f"\n⚠️ No encontré anexo técnico ni FOCON. Revisar: {item.url}"
                   + (f"\nAdjuntos vistos: {', '.join(item.meta.get('otros_adjuntos', [])[:8])}"
                      if item.meta.get("otros_adjuntos") else ""))
        return
    for f in files:
        if f.stat().st_size > TELEGRAM_MAX_BYTES:
            tg.message(f"{head}\n⚠️ {f.name} pesa más de 49 MB y Telegram no lo permite. "
                       f"Está en el servidor: {f}")
        else:
            tg.document(f, head)


def main() -> int:
    load_env(BASE / ".env")
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--fuente", choices=SOURCES)
    ap.add_argument("--descubrir", choices=SOURCES)
    ap.add_argument("--sin-espera", action="store_true", help="omite la espera aleatoria inicial")
    args = ap.parse_args()

    LOG_DIR.mkdir(exist_ok=True)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s",
                        handlers=[logging.FileHandler(LOG_DIR / "monitor_im.log"), logging.StreamHandler()])
    session = make_session()

    if args.descubrir:
        discover(args.descubrir, session)
        return 0

    STATE_DIR.mkdir(exist_ok=True)
    lock = open(STATE_DIR / ".lock", "w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        log.warning("Ya hay otra revisión de IM corriendo; salgo.")
        return 0

    try:
        os.nice(10)  # prioridad baja: no compite con los otros monitores
    except OSError:
        pass
    if not args.sin_espera and not args.dry_run:
        time.sleep(random.uniform(0, float(os.environ.get("JITTER_SECONDS", "90"))))

    token, chat = os.environ.get("TELEGRAM_BOT_TOKEN"), os.environ.get("TELEGRAM_CHAT_ID")
    tg = Telegram(token, chat) if token and chat else None
    state = State(STATE_DIR / "im.db")
    for slug in ([args.fuente] if args.fuente else SOURCES):
        run_source(SOURCES[slug], state, tg, session, args)
    return 0


if __name__ == "__main__":
    sys.exit(main())
