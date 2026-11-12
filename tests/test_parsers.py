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
