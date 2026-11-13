#!/usr/bin/env python3
"""Monitor de Investigaciones de Mercado (IM): ISSSTE, IMSS e IMSS-Bienestar.

Detecta IM nuevas, descarga solo sus archivos y los manda a Telegram.
Una IM ya detectada nunca se vuelve a enviar (estado en SQLite).

Uso:
  python monitor_im.py                 # revisión normal (la que corre el timer)
  python monitor_im.py --dry-run       # detecta y descarga, pero no manda ni marca nada
  python monitor_im.py --descubrir issste|imss|bienestar   # vuelca HTML para validar selectores
  python monitor_im.py --probar-descarga [--enviar]         # prueba con la IM más reciente de cada fuente
  python monitor_im.py --fuente imss   # solo una fuente
"""
import argparse
import fcntl
import logging
import os
import random
import re
import shutil
import sqlite3
import sys
import time
import unicodedata
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from urllib.parse import quote, unquote, urljoin, urlparse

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


@dataclass
class Remote:
    """Archivo que excede el límite de Telegram: no se baja, solo se manda el enlace de descarga."""
    name: str
    url: str
    size: int | None = None


def _download(session: requests.Session, url: str, dest_dir: Path, filename: str | None,
              verify: bool, referer: str | None) -> "Path | Remote":
    headers = {"Referer": referer} if referer else None
    with session.get(url, stream=True, timeout=(15, 90), verify=verify, headers=headers) as r:
        r.raise_for_status()
        if not filename:
            cd = r.headers.get("content-disposition", "")
            m = re.search(r'filename\*?=(?:UTF-8\'\')?"?([^";]+)', cd)
            filename = m.group(1) if m else Path(urlparse(url).path).name
        filename = safe_name(filename)
        declared = int(r.headers.get("content-length") or 0)
        if declared > TELEGRAM_MAX_BYTES:
            return Remote(filename, url, declared)
        dest_dir.mkdir(parents=True, exist_ok=True)
        target = dest_dir / filename
        part = target.with_suffix(target.suffix + ".part")
        size, too_big = 0, False
        with open(part, "wb") as f:
            for chunk in r.iter_content(1 << 16):
                size += len(chunk)
                if size > TELEGRAM_MAX_BYTES:
                    too_big = True
                    break
                f.write(chunk)
        if too_big:  # el servidor no declaró el tamaño y resultó grande
            part.unlink(missing_ok=True)
            return Remote(filename, url, None)
        part.replace(target)
    return target


def download(session: requests.Session, url: str, dest_dir: Path, filename: str | None = None,
             referer: str | None = None) -> "Path | Remote":
    try:
        return _download(session, url, dest_dir, filename, session.verify, referer)
    except requests.exceptions.SSLError:
        # Varios sitios .gob.mx sirven la cadena de certificados incompleta (los navegadores la
        # completan solos, requests no). Solo para archivos públicos de issste.gob.mx.
        host = urlparse(url).hostname or ""
        if host.endswith("issste.gob.mx") and os.environ.get("ISSSTE_TLS_FALLBACK", "1") != "0":
            log.warning("Cadena TLS incompleta en %s; reintento sin verificar (archivo público)", host)
            import urllib3
            urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)
            return _download(session, url, dest_dir, filename, False, referer)
        raise


def purge_downloads() -> None:
    """Borra lo descargado en revisiones anteriores: ya fue reportado (o se reintentará desde cero)."""
    if not DOWNLOAD_DIR.exists():
        return
    n = 0
    for child in DOWNLOAD_DIR.iterdir():
        if child.is_dir():
            shutil.rmtree(child, ignore_errors=True)
        else:
            child.unlink(missing_ok=True)
        n += 1
    if n:
        log.info("Limpieza: se borraron %d carpeta(s)/archivo(s) de revisiones anteriores", n)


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
            CREATE TABLE IF NOT EXISTS dlfail(
                source TEXT, key TEXT, n INTEGER DEFAULT 0, PRIMARY KEY(source, key));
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

    def dl_fail(self, source: str, key: str) -> int:
        self.db.execute("INSERT OR IGNORE INTO dlfail(source, key) VALUES(?,?)", (source, key))
        self.db.execute("UPDATE dlfail SET n=n+1 WHERE source=? AND key=?", (source, key))
        self.db.commit()
        return self.db.execute("SELECT n FROM dlfail WHERE source=? AND key=?", (source, key)).fetchone()[0]

    def dl_clear(self, source: str, key: str) -> None:
        self.db.execute("DELETE FROM dlfail WHERE source=? AND key=?", (source, key))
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
            files.append(download(self.s, url, dest, referer=item.url))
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


BIENESTAR_ROW = re.compile(
    r"^\s*(?:\d+\s*:\s*|\d+\s+)?(?P<code>[^:]+?)\s*:\s*(?P<title>.+?)\s+FECHA DE ENV[ÍI]O DE SOLICITUD\s*:\s*(?P<envio>.+?)"
    r"\s+FECHA L[ÍI]MITE DE RECEPCI[ÓO]N\s*:\s*(?P<limite>.+?)"
    r"\s+FECHA L[ÍI]MITE DE RECEPCI[ÓO]N DE DUDAS\s*:\s*(?P<dudas>.+?)"
    r"(?:\s+FECHA L[ÍI]MITE DE RECEPCI[ÓO]N POR AMPLIACI[ÓO]N DE PLAZO\s*:\s*(?P<ampl>.+?))?"
    r"(?:\s+DESCARGAR)?\s*$",
    re.I | re.S)


def parse_bienestar(html: str, base_url: str = BIENESTAR_INDEX_URL) -> list[Item]:
    """La página tiene ~34 tablas ocultas; las IM son las filas con fechas y un enlace DESCARGAR."""
    soup = BeautifulSoup(html, "lxml")
    items, seen = [], set()
    for tr in soup.find_all("tr"):
        if tr.find("tr"):
            continue
        a = tr.find("a", href=True)
        if not a or "descargar" not in norm(a.get_text()):
            continue
        text = " ".join(tr.get_text(" ").split())
        if "fecha" not in text.lower():
            continue
        url = urljoin(base_url, a["href"].strip().replace("\\", "/"))
        m = BIENESTAR_ROW.match(text)
        if m:
            code, title = m["code"].strip(), m["title"].strip()
            meta = {"fecha_envio": m["envio"].strip(), "limite_recepcion": m["limite"].strip(),
                    "limite_dudas": m["dudas"].strip()}
            if m["ampl"]:
                meta["ampliacion_plazo"] = m["ampl"].strip()
        else:
            code, title, meta = Path(urlparse(url).path).stem, text[:200], {}
        key = norm(code)
        if not key or key in seen:
            continue
        seen.add(key)
        items.append(Item("IMSS-Bienestar", key, f"{code}: {title}", url, meta))
    return items


class Bienestar:
    """Cada IM trae un enlace DESCARGAR directo al zip. Primero se intenta con HTML simple;
    solo si el listado no viene en el HTML se usa un navegador (Playwright) para renderizarlo."""
    name = "IMSS-Bienestar"
    slug = "bienestar"

    def __init__(self, session, **_):
        self.s = session

    def list_items(self, **_) -> list[Item]:
        url = os.environ.get("BIENESTAR_LIST_URL") or BIENESTAR_INDEX_URL
        r = self.s.get(url, timeout=(15, 60))
        r.raise_for_status()
        items = parse_bienestar(r.text, url)
        if items:
            return items
        log.info("IMSS-Bienestar: el HTML simple no trae el listado; uso navegador")
        return parse_bienestar(self._render(url), url)

    def _render(self, url: str) -> str:
        from playwright.sync_api import sync_playwright
        with sync_playwright() as pw:
            browser = pw.chromium.launch(headless=True)
            try:
                page = browser.new_context(user_agent=UA).new_page()
                page.set_default_timeout(30000)
                page.goto(url, wait_until="domcontentloaded")
                try:
                    page.get_by_text(re.compile(r"investigaciones\s+de\s+mercado", re.I)).first.click(timeout=5000)
                except Exception:
                    pass
                page.wait_for_selector("text=DESCARGAR", state="attached", timeout=30000)
                return page.content()
            finally:
                browser.close()

    def fetch_files(self, item: Item, dest: Path) -> list[Path]:
        polite_pause()
        return [download(self.s, item.url, dest)]

    def close(self):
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
        r = session.get(BIENESTAR_INDEX_URL, timeout=(15, 60))
        (out / "listado.html").write_text(r.text, encoding="utf-8")
        items = parse_bienestar(r.text)
        print(f"HTTP {r.status_code} | HTML simple: {len(items)} IM")
        if not items:
            print("El HTML simple no trae el listado; probando con navegador (Playwright)...")
            html = Bienestar(session)._render(BIENESTAR_INDEX_URL)
            (out / "render.html").write_text(html, encoding="utf-8")
            items = parse_bienestar(html)
            print(f"Navegador: {len(items)} IM")
        for i in items[:10]:
            print(f"  {i.key} | {i.title[:90]} | {i.meta} | {i.url}")
    print(f"Archivos de diagnóstico en {out}")


MESES = {m: i for i, m in enumerate(
    "enero febrero marzo abril mayo junio julio agosto septiembre octubre noviembre diciembre".split(), 1)}


def parse_fecha_es(text: str):
    """'12 de noviembre de 2026, 13:32' -> datetime (o None)."""
    from datetime import datetime
    m = re.search(r"(\d{1,2}) de ([a-z]+) de (\d{4})(?:,? (\d{1,2}):(\d{2}))?", norm(text or ""))
    if not m or m[2] not in MESES:
        return None
    return datetime(int(m[3]), MESES[m[2]], int(m[1]), int(m[4] or 0), int(m[5] or 0))


def newest_first(items: list[Item]) -> list[Item]:
    """Si todas traen fecha de envío (IMSS-Bienestar, orden aleatorio) se ordenan por ella; si no, queda el orden del sitio."""
    dated = [(parse_fecha_es(i.meta.get("fecha_envio", "")), i) for i in items]
    if items and all(d for d, _ in dated):
        return [i for _, i in sorted(dated, key=lambda t: t[0], reverse=True)]
    return list(items)


def probe_downloads(session, tg: "Telegram | None" = None, per_source: int = 1) -> None:
    """Prueba real: descarga la(s) IM más reciente(s) de cada fuente y, si hay Telegram, las envía
    marcadas como PRUEBA. No toca el estado: no afecta qué IM se consideran nuevas."""
    purge_downloads()
    for slug, cls in SOURCES.items():
        src = cls(session)
        print(f"== {src.name}")
        try:
            for it in newest_first(src.list_items(max_pages=1))[:per_source]:
                try:
                    files = src.fetch_files(it, DOWNLOAD_DIR / "_prueba" / slug / safe_name(it.key.strip("/").replace("/", "_")))
                    print(f"  OK  {it.title[:70]} -> {[f'{f.name} ({f.stat().st_size} bytes)' if isinstance(f, Path) else f'{f.name} -> SOLO ENLACE ({f.size} bytes)' for f in files]}"
                          + ("" if files else f"  SIN anexo técnico/FOCON; otros adjuntos: {it.meta.get('otros_adjuntos')}"))
                    if tg:
                        deliver(tg, it, files, prefix="🧪 PRUEBA — IM más reciente de")
                        print("      enviada a Telegram")
                except Exception as e:
                    print(f"  ERROR {it.title[:70]} -> {type(e).__name__}: {e}")
                    if tg:
                        tg.message(f"🧪 PRUEBA — ⚠️ {src.name}: falló «{it.title[:100]}»\n{type(e).__name__}: {str(e)[:300]}")
        except Exception as e:
            print(f"  ERROR al listar: {type(e).__name__}: {e}")
            if tg:
                tg.message(f"🧪 PRUEBA — ⚠️ {src.name}: falló al listar\n{type(e).__name__}: {str(e)[:300]}")
        finally:
            src.close()


# ------------------------------------------------------------------ principal
def run_source(cls, state: State, tg: Telegram | None, session, args) -> str:
    """Devuelve: baseline | nuevas | pendiente | sin_novedad | dry | error."""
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
            return "baseline"

        new = [i for i in items if i.key not in known]
        log.info("%s: %d en listado, %d nuevas", src.name, len(items), len(new))
        delivered = failed = 0
        for it in new:
            dest = DOWNLOAD_DIR / src.slug / safe_name(it.key.strip("/").replace("/", "_"))
            try:
                files = src.fetch_files(it, dest)
            except Exception as e:
                log.error("%s: falló la descarga de %s: %s (se reintenta en la próxima revisión)",
                          src.name, it.title, e)
                failed += 1
                n = state.dl_fail(src.name, it.key)
                if tg and not args.dry_run and n in (1, 6):
                    tg.message(f"⚠️ IM {src.name}: no pude descargar «{it.title[:120]}» (intento {n}).\n"
                               f"{type(e).__name__}: {str(e)[:250]}\nLo reintento en la próxima revisión.\n{it.url}")
                continue
            if args.dry_run:
                log.info("[dry-run] %s | %s | %s", it.key, it.title, [f.name for f in files])
                continue
            deliver(tg, it, files)
            state.mark(it, "enviada" if files else "sin_archivos")
            state.dl_clear(src.name, it.key)
            delivered += 1
        state.ok(src.name)
        if args.dry_run:
            return "dry"
        return "nuevas" if delivered else ("pendiente" if failed else "sin_novedad")
    except Exception as e:
        log.exception("%s: error en la revisión", src.name)
        fails, notified = state.fail(src.name)
        if tg and fails >= 3 and not notified and not args.dry_run:
            tg.message(f"⚠️ Monitor IM: {src.name} falló {fails} revisiones seguidas. Último error: {e}")
            state.set_notified(src.name)
        return "error"
    finally:
        src.close()


def deliver(tg: Telegram | None, item: Item, files: list[Path], prefix: str = "🆕 IM") -> None:
    head = f"{prefix} {item.source}: {item.title}"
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
        if isinstance(f, Remote):
            mb = f" ({f.size / 1048576:.0f} MB)" if f.size else ""
            tg.message(f"{head}\n📎 {f.name}{mb} pesa más de lo que permite Telegram (50 MB).\n"
                       f"Descárgalo aquí:\n{quote(f.url, safe='%:/?&=#+@,;~')}")
        else:
            tg.document(f, head)


def now_local() -> datetime:
    try:
        from zoneinfo import ZoneInfo
        return datetime.now(ZoneInfo(os.environ.get("TZ_NAME", "America/Mexico_City")))
    except Exception:
        return datetime.now()


def no_news_message(statuses: dict[str, str], now: datetime) -> str | None:
    """'SIN NOVEDAD EN IM ...' para las fuentes sin IM nuevas, con la fecha de la revisión.
    Una fuente que falló no se reporta como 'sin novedad': se avisa aparte."""
    sin = [n.upper() for n, st in statuses.items() if st == "sin_novedad"]
    err = [n.upper() for n, st in statuses.items() if st == "error"]
    if not sin and not err:
        return None
    lines = []
    if sin:
        lines.append(f"SIN NOVEDAD EN IM {', '.join(sin)}")
    if err:
        lines.append(f"⚠️ No se pudo revisar: {', '.join(err)}")
    lines.append(f"Revisión: {now:%d/%m/%Y %H:%M}")
    return "\n".join(lines)


def main() -> int:
    load_env(BASE / ".env")
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--fuente", choices=SOURCES)
    ap.add_argument("--descubrir", choices=SOURCES)
    ap.add_argument("--sin-espera", action="store_true", help="omite la espera aleatoria inicial")
    ap.add_argument("--probar-descarga", action="store_true",
                    help="descarga la IM más reciente de cada fuente a descargas/_prueba (no toca el estado)")
    ap.add_argument("--enviar", action="store_true",
                    help="con --probar-descarga: además envía esas IM a Telegram marcadas como PRUEBA")
    ap.add_argument("--cantidad", type=int, default=1, help="con --probar-descarga: IM por fuente (default 1)")
    args = ap.parse_args()

    LOG_DIR.mkdir(exist_ok=True)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s",
                        handlers=[logging.FileHandler(LOG_DIR / "monitor_im.log"), logging.StreamHandler()])
    session = make_session()

    if args.descubrir:
        discover(args.descubrir, session)
        return 0
    if args.probar_descarga:
        token, chat = os.environ.get("TELEGRAM_BOT_TOKEN"), os.environ.get("TELEGRAM_CHAT_ID")
        if args.enviar and not (token and chat):
            print("Falta TELEGRAM_BOT_TOKEN / TELEGRAM_CHAT_ID: no puedo enviar.")
            return 1
        probe_downloads(session, Telegram(token, chat) if args.enviar else None, args.cantidad)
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
    purge_downloads()
    if not args.sin_espera and not args.dry_run:
        time.sleep(random.uniform(0, float(os.environ.get("JITTER_SECONDS", "90"))))

    token, chat = os.environ.get("TELEGRAM_BOT_TOKEN"), os.environ.get("TELEGRAM_CHAT_ID")
    tg = Telegram(token, chat) if token and chat else None
    state = State(STATE_DIR / "im.db")
    statuses = {}
    for slug in ([args.fuente] if args.fuente else SOURCES):
        cls = SOURCES[slug]
        statuses[cls.name] = run_source(cls, state, tg, session, args)
    msg = no_news_message(statuses, now_local())
    if msg:
        log.info(msg.replace("\n", " | "))
        if tg and not args.dry_run:
            tg.message(msg)
    return 0


if __name__ == "__main__":
    sys.exit(main())
