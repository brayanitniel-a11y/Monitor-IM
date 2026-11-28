import sys
import tempfile
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import monitor_im as m  # noqa: E402

IMSS_HTML = """
<ul>
 <li><a href="/sites/all/statics/compras/im/IM-213-26.zip">IM 213-26 Oxígeno Medicinal Domiciliario</a></li>
 <li><a href="/sites/all/statics/compras/im/IM-174-26.zip">IM 174-26 Algo .zip</a></li>
 <li><a href="/sites/all/statics/compras/im/IM-191.rar">IM 191</a></li>
 <li><a href="/sites/all/statics/compras/im/IM-213-26.zip">duplicado</a></li>
 <li><a href="/otra/cosa.html">no es IM</a></li>
</ul>"""

ISSSTE_LIST = """
<a href="/issste/documentos/consulta-de-investigacion-de-mercado">volver</a>
<article><a href="/issste/documentos/im-123-2026-medicamento?state=published">IM 123-2026 Medicamento</a></article>
<article><a href="/issste/documentos/im-124-2026-material">IM 124-2026 Material</a></article>
<a href="/issste/prensa/otra">otra sección</a>
<a href="/issste/documentos/im-123-2026-medicamento">IM 123-2026 Medicamento</a>"""

ISSSTE_SUB = """
<a href="/cms/uploads/attachment/file/900/Anexo_T%C3%A9cnico_IM123.pdf">Anexo Técnico</a>
<a href="/cms/uploads/attachment/file/901/FOCON_IM123.xlsx">FO CON</a>
<a href="/cms/uploads/attachment/file/902/Oficio.pdf">Oficio de solicitud</a>
<a href="https://www.gob.mx/issste">inicio</a>"""


def test_imss():
    items = m.parse_imss(IMSS_HTML)
    assert [i.key for i in items] == ["im-213-26.zip", "im-174-26.zip", "im-191.rar"], items
    assert items[0].title == "IM 213-26 Oxígeno Medicinal Domiciliario"
    assert items[1].title == "IM 174-26 Algo"
    assert items[0].url == "https://www.imss.gob.mx/sites/all/statics/compras/im/IM-213-26.zip"


def test_issste_list():
    items = m.parse_issste_list(ISSSTE_LIST, m.ISSSTE_LIST_URL)
    assert [i.key for i in items] == ["/issste/documentos/im-123-2026-medicamento",
                                      "/issste/documentos/im-124-2026-material"], items


def test_issste_attachments():
    wanted, others = m.parse_issste_attachments(ISSSTE_SUB, "https://www.gob.mx/issste/documentos/x")
    assert len(wanted) == 2 and others == ["Oficio de solicitud"], (wanted, others)


def test_limpieza_de_revisiones_anteriores():
    import requests
    with tempfile.TemporaryDirectory() as d:
        m.DOWNLOAD_DIR = Path(d) / "dl"
        (m.DOWNLOAD_DIR / "imss" / "im-1").mkdir(parents=True)
        (m.DOWNLOAD_DIR / "imss" / "im-1" / "a.zip").write_bytes(b"x")
        (m.DOWNLOAD_DIR / "suelto.txt").write_bytes(b"x")
        m.purge_downloads()
        assert list(m.DOWNLOAD_DIR.iterdir()) == []
        m.purge_downloads()  # sin carpeta o vacía no truena
        m.DOWNLOAD_DIR = Path(d) / "no-existe"
        m.purge_downloads()


def test_respaldo_tls_solo_issste():
    import requests
    calls = []

    def fake(session, url, dest, filename, verify, referer):
        calls.append((url, verify))
        if verify:
            raise requests.exceptions.SSLError("cadena incompleta")
        return Path("ok")

    sess = type("S", (), {"verify": True})()
    with mock.patch.object(m, "_download", fake):
        assert m.download(sess, "https://www.issste.gob.mx/images/x.pdf", Path("."), referer="r") == Path("ok")
        assert calls == [("https://www.issste.gob.mx/images/x.pdf", True), ("https://www.issste.gob.mx/images/x.pdf", False)]
        calls.clear()
        try:
            m.download(sess, "https://otro.gob.mx/x.pdf", Path("."))
            assert False, "debía fallar"
        except requests.exceptions.SSLError:
            pass
        assert calls == [("https://otro.gob.mx/x.pdf", True)]  # sin respaldo fuera de issste.gob.mx


def test_aviso_si_falla_descarga():
    class FakeTG:
        def __init__(self): self.msgs = []
        def message(self, t): self.msgs.append(t)
        def document(self, p, c): self.msgs.append("doc")

    class Args: dry_run = False

    with tempfile.TemporaryDirectory() as d:
        m.DOWNLOAD_DIR = Path(d) / "dl"
        st, tg = m.State(Path(d) / "t.db"), FakeTG()
        base = '<a href="/sites/all/statics/compras/im/IM-1-26.zip">IM 1</a>'
        nuevo = base + '<a href="/sites/all/statics/compras/im/IM-2-26.zip">IM 2</a>'
        page = [base]

        def boom(session, url, dest, filename=None, referer=None):
            raise RuntimeError("403 Forbidden")

        with mock.patch.object(m.Imss, "_get", lambda self, url: page[0]), \
                mock.patch.object(m, "polite_pause", lambda: None):
            m.run_source(m.Imss, st, tg, None, Args)      # línea base
            page[0] = nuevo
            with mock.patch.object(m, "download", boom):
                m.run_source(m.Imss, st, tg, None, Args)  # falla -> avisa
                m.run_source(m.Imss, st, tg, None, Args)  # 2.º intento: no repite el aviso
        avisos = [t for t in tg.msgs if "no pude descargar" in t]
        assert len(avisos) == 1 and "403 Forbidden" in avisos[0], tg.msgs
        assert "im-2-26.zip" not in st.known("IMSS")  # no se marca: se reintenta


def test_mensaje_sin_novedad():
    from datetime import datetime
    now = datetime(2026, 11, 12, 18, 45)
    msg = m.no_news_message({"ISSSTE": "sin_novedad", "IMSS": "nuevas"}, now)
    assert msg == "SIN NOVEDAD EN IM ISSSTE\nRevisión: 12/11/2026 18:45", msg
    msg = m.no_news_message({"ISSSTE": "error", "IMSS": "sin_novedad"}, now)
    assert msg == "SIN NOVEDAD EN IM IMSS\n⚠️ No se pudo revisar: ISSSTE\nRevisión: 12/11/2026 18:45", msg
    assert m.no_news_message({"ISSSTE": "nuevas", "IMSS": "baseline"}, now) is None
    assert "sin_novedad" not in (m.no_news_message({"IMSS": "error"}, now) or "")  # error != sin novedad


def test_estados_de_revision():
    class FakeTG:
        def __init__(self): self.msgs = []
        def message(self, t): self.msgs.append(t)
        def document(self, p, c): self.msgs.append("doc")

    class Args: dry_run = False

    with tempfile.TemporaryDirectory() as d:
        m.DOWNLOAD_DIR = Path(d) / "dl"
        st, tg = m.State(Path(d) / "t.db"), FakeTG()
        page = [IMSS_HTML]

        def fake_download(session, url, dest, filename=None, referer=None):
            dest.mkdir(parents=True, exist_ok=True)
            p = dest / Path(url).name
            p.write_bytes(b"x")
            return p

        with mock.patch.object(m.Imss, "_get", lambda self, url: page[0]), \
                mock.patch.object(m, "download", fake_download), \
                mock.patch.object(m, "polite_pause", lambda: None):
            assert m.run_source(m.Imss, st, tg, None, Args) == "baseline"
            assert m.run_source(m.Imss, st, tg, None, Args) == "sin_novedad"
            page[0] = IMSS_HTML.replace("</ul>", '<li><a href="/sites/all/statics/compras/im/IM-300-26.zip">IM 300-26 N</a></li></ul>')
            assert m.run_source(m.Imss, st, tg, None, Args) == "nuevas"
            assert m.run_source(m.Imss, st, tg, None, Args) == "sin_novedad"  # ya reportada: no se repite
            page[0] = ""  # listado vacío con registros previos = falla, no "sin novedad"
            assert m.run_source(m.Imss, st, tg, None, Args) == "error"


class _Resp:
    def __init__(self, headers, chunks):
        self.headers, self._chunks = headers, chunks
    def __enter__(self): return self
    def __exit__(self, *a): return False
    def raise_for_status(self): pass
    def iter_content(self, n): return iter(self._chunks)


class _Sess:
    verify = True
    def __init__(self, resp): self.resp = resp
    def get(self, url, **kw): return self.resp


def test_archivo_grande_solo_enlace():
    url = "https://cdn.example/im/IM CSG 0104 2026.zip"
    with tempfile.TemporaryDirectory() as d, mock.patch.object(m, "TELEGRAM_MAX_BYTES", 100):
        dest = Path(d) / "x"
        # tamaño declarado mayor al límite: no se baja nada
        r = m._download(_Sess(_Resp({"content-length": "500"}, [b"x"] * 5)), url, dest, None, True, None)
        assert isinstance(r, m.Remote) and r.size == 500 and r.url == url and not dest.exists()
        # sin tamaño declarado pero grande: se corta, se borra el parcial y se devuelve el enlace
        r = m._download(_Sess(_Resp({}, [b"x" * 60, b"x" * 60])), url, dest, None, True, None)
        assert isinstance(r, m.Remote) and r.size is None and list(dest.glob("*")) == []
        # chico: se descarga normal
        r = m._download(_Sess(_Resp({"content-length": "10"}, [b"x" * 10])), url, dest, None, True, None)
        assert isinstance(r, Path) and r.read_bytes() == b"x" * 10


def test_deliver_enlace_si_excede():
    class FakeTG:
        def __init__(self): self.msgs, self.docs = [], []
        def message(self, t): self.msgs.append(t)
        def document(self, p, c): self.docs.append(p.name)

    tg = FakeTG()
    it = m.Item("IMSS", "k", "IM 9 Algo")
    big = m.Remote("IM CSG 0104.zip", "https://cdn.example/im/IM CSG 0104.zip", 80 * 1024 * 1024)
    m.deliver(tg, it, [big])
    assert tg.docs == [] and len(tg.msgs) == 1
    assert "80 MB" in tg.msgs[0] and "https://cdn.example/im/IM%20CSG%200104.zip" in tg.msgs[0], tg.msgs[0]


class _TG:
    def __init__(self): self.msgs, self.docs = [], []
    def message(self, t): self.msgs.append(t)
    def document(self, p, c): self.docs.append(p.name)


class _Args:
    dry_run = False


def _isste_items(*keys):
    return [m.Item("ISSSTE", f"/issste/documentos/{k}", f"IM {k}", f"https://x/{k}") for k in keys]


def test_issste_reintenta_y_se_recupera():
    """Falla el listado 2 veces y a la 3.ª funciona: 3 intentos, espera de 10 min entre ellos, un solo aviso."""
    with tempfile.TemporaryDirectory() as d:
        m.DOWNLOAD_DIR = Path(d) / "dl"
        st, tg = m.State(Path(d) / "t.db"), _TG()
        st.mark(_isste_items("viejo")[0], "baseline")
        llamadas, esperas = [], []

        def listar(self, **kw):
            llamadas.append(1)
            if len(llamadas) < 3:
                raise requests_exc("ConnectTimeout")
            return _isste_items("viejo")

        requests_exc = lambda msg: RuntimeError(msg)
        with mock.patch.object(m.Issste, "list_items", listar), \
                mock.patch.object(m.time, "sleep", lambda s: esperas.append(s)), \
                mock.patch.object(m, "polite_pause", lambda: None):
            status = m.run_with_retries(m.Issste, st, tg, None, _Args)
        assert status == "sin_novedad", status
        assert len(llamadas) == 3 and esperas == [600, 600], (llamadas, esperas)
        assert len([t for t in tg.msgs if "Reintento en 10 min" in t]) == 1, tg.msgs
        assert not any("falló 3 revisiones" in t for t in tg.msgs)
        assert st.db.execute("SELECT fails FROM health WHERE source='ISSSTE'").fetchone()[0] == 0


def test_issste_agota_reintentos_sin_bucle():
    """Siempre falla: 1 intento + 3 reintentos y se detiene; cuenta como UNA revisión fallida."""
    with tempfile.TemporaryDirectory() as d:
        m.DOWNLOAD_DIR = Path(d) / "dl"
        st, tg = m.State(Path(d) / "t.db"), _TG()
        st.mark(_isste_items("viejo")[0], "baseline")
        llamadas, esperas = [], []

        def listar(self, **kw):
            llamadas.append(1)
            raise RuntimeError("ConnectTimeout")

        with mock.patch.object(m.Issste, "list_items", listar), \
                mock.patch.object(m.time, "sleep", lambda s: esperas.append(s)):
            status = m.run_with_retries(m.Issste, st, tg, None, _Args)
        assert status == "error"
        assert len(llamadas) == 4 and esperas == [600, 600, 600], (len(llamadas), esperas)
        assert st.db.execute("SELECT fails FROM health WHERE source='ISSSTE'").fetchone()[0] == 1
        assert len([t for t in tg.msgs if "Reintento en 10 min" in t]) == 1
        msg = m.no_news_message({"ISSSTE": status}, m.now_local())
        assert "No se pudo revisar: ISSSTE" in msg and "SIN NOVEDAD" not in msg


def test_issste_descarga_pendiente_se_reintenta_sin_duplicar():
    """A se envía a la primera; B falla y se envía en el reintento. Nadie se manda dos veces."""
    with tempfile.TemporaryDirectory() as d:
        m.DOWNLOAD_DIR = Path(d) / "dl"
        st, tg = m.State(Path(d) / "t.db"), _TG()
        st.mark(_isste_items("viejo")[0], "baseline")
        intentos_b = []

        def fetch(self, item, dest):
            if item.key.endswith("/b"):
                intentos_b.append(1)
                if len(intentos_b) == 1:
                    raise RuntimeError("ReadTimeout")
            dest.mkdir(parents=True, exist_ok=True)
            f = dest / (item.key.rsplit("/", 1)[-1] + ".pdf")
            f.write_bytes(b"x")
            return [f]

        with mock.patch.object(m.Issste, "list_items", lambda self, **kw: _isste_items("viejo", "a", "b")), \
                mock.patch.object(m.Issste, "fetch_files", fetch), \
                mock.patch.object(m.time, "sleep", lambda s: None), \
                mock.patch.object(m, "polite_pause", lambda: None):
            status = m.run_with_retries(m.Issste, st, tg, None, _Args)
        assert status == "nuevas", status
        assert sorted(tg.docs) == ["a.pdf", "b.pdf"], tg.docs  # una vez cada uno
        assert not any("no pude descargar" in t for t in tg.msgs), tg.msgs  # sin alerta: se recuperó
        assert st.db.execute("SELECT COUNT(*) FROM dlfail").fetchone()[0] == 0


def test_imss_no_reintenta_y_dry_run_tampoco():
    with tempfile.TemporaryDirectory() as d:
        st, tg = m.State(Path(d) / "t.db"), _TG()
        st.mark(m.Item("IMSS", "x", "X"), "baseline")
        esperas = []
        with mock.patch.object(m.Imss, "_get", lambda self, url: ""), \
                mock.patch.object(m.time, "sleep", lambda s: esperas.append(s)):
            assert m.run_with_retries(m.Imss, st, tg, None, _Args) == "error"
        assert esperas == []

        class DryArgs:
            dry_run = True
        llamadas = []

        def listar(self, **kw):
            llamadas.append(1)
            raise RuntimeError("x")

        with mock.patch.object(m.Issste, "list_items", listar), \
                mock.patch.object(m.time, "sleep", lambda s: esperas.append(s)):
            m.run_with_retries(m.Issste, st, tg, None, DryArgs)
        assert len(llamadas) == 1 and esperas == []


def test_only_new_and_baseline():
    with tempfile.TemporaryDirectory() as d:
        st = m.State(Path(d) / "t.db")
        a, b = m.Item("IMSS", "a", "A"), m.Item("IMSS", "b", "B")
        assert st.count("IMSS") == 0
        st.mark(a, "baseline")
        assert st.known("IMSS") == {"a"}
        assert [i.key for i in [a, b] if i.key not in st.known("IMSS")] == ["b"]
        assert st.fail("IMSS") == (1, 0)
        st.ok("IMSS")
        assert st.fail("IMSS") == (1, 0)


def test_run_source_flow():
    """Primera corrida = línea base sin envíos; segunda = solo la IM nueva, una vez."""
    class FakeTG:
        def __init__(self): self.docs, self.msgs = [], []
        def message(self, t): self.msgs.append(t)
        def document(self, p, c): self.docs.append(p.name)

    class Args: dry_run = False

    with tempfile.TemporaryDirectory() as d:
        m.DOWNLOAD_DIR = Path(d) / "dl"
        st, tg = m.State(Path(d) / "t.db"), FakeTG()
        listing = [IMSS_HTML]

        def fake_download(session, url, dest, filename=None):
            dest.mkdir(parents=True, exist_ok=True)
            p = dest / Path(url).name
            p.write_bytes(b"x")
            return p

        with mock.patch.object(m.Imss, "_get", lambda self, url: listing[0]), \
                mock.patch.object(m, "download", fake_download), \
                mock.patch.object(m, "polite_pause", lambda: None):
            m.run_source(m.Imss, st, tg, None, Args)
            assert tg.docs == [] and "línea base" in tg.msgs[0] or "registrada con 3" in tg.msgs[0]
            listing[0] = IMSS_HTML.replace("</ul>", '<li><a href="/sites/all/statics/compras/im/IM-300-26.zip">IM 300-26 Nueva</a></li></ul>')
            m.run_source(m.Imss, st, tg, None, Args)
            m.run_source(m.Imss, st, tg, None, Args)
            assert tg.docs == ["IM-300-26.zip"], tg.docs  # una sola vez


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_"):
            fn()
            print("ok", name)
