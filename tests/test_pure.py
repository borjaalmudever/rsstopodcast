import json
import re
import xml.etree.ElementTree as ET
from datetime import date, datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

import generar_feed_podcast as feed
import resumen_feeds as rf
import resumen_substack as rs

ROOT = Path(__file__).resolve().parent.parent


# ---------- Texto / TTS ----------

@pytest.mark.parametrize("n, esperado", [
    (0, "cero"),
    (21, "veintiuno"),
    (100, "cien"),
    (101, "ciento uno"),
    (1000, "mil"),
    (1896, "mil ochocientos noventa y seis"),
    (2001, "dos mil uno"),
    (1_000_000, "1000000"),
    (-5, "-5"),
])
def test_numero_a_palabras(n, esperado):
    assert rf.numero_a_palabras(n) == esperado


def test_normalize_for_tts():
    texto = "El 7,4 % de 1.744 € y 1896; 21 mil y uno millones."
    salida = rf.normalize_for_tts(texto)
    assert "siete coma cuatro" in salida
    assert "1.744" not in salida
    assert "mil setecientos cuarenta y cuatro euros" in salida
    assert "mil ochocientos noventa y seis" in salida
    assert "veintiún mil" in salida
    assert "un millones" in salida
    assert "7,4" not in salida
    # Por encima de un millón numero_a_palabras deja la cifra tal cual (comportamiento actual).
    assert rf.numero_a_palabras(1_744_000) == "1744000"


def test_normalize_for_tts_pronunciaciones():
    assert rf.aplicar_pronunciaciones("Lo cuenta jenesaispop.com") == "Lo cuenta Yé-Né-Sé Pop"


@pytest.mark.parametrize("entrada, esperado", [
    ("Uno. Dos", "Uno."),
    ("Uno", ""),
    ("Uno. ", "Uno."),
    ("Uno. Dos.", "Uno. Dos."),
    ("Primera frase. Segunda a medias", "Primera frase."),
])
def test_recortar_a_frase_completa(entrada, esperado):
    assert rf.recortar_a_frase_completa(entrada) == esperado


def test_fechas_en_titulo():
    assert rf._fechas_en_titulo("CURVAS VIERNES 13 NOVIEMBRE 2026", 2026) == {date(2026, 11, 13)}
    assert rf._fechas_en_titulo("(01/02/2026) repaso 2/3", 2026) == {date(2026, 3, 2)}
    assert rf._fechas_en_titulo("2026-11-13", 2026) == {date(2026, 11, 13)}
    assert rf._fechas_en_titulo("31/02", 2026) == set()


def test_build_music_envelope_expr():
    expr = rf.build_music_envelope_expr(10)
    assert expr.startswith("if(lt(t,0.3),")
    assert "if(lt(t,2.1),1.0-(t-0.8)/1.3*(1.0-" in expr
    assert "if(lt(t,11.5)," in expr
    assert "if(lt(t,12.7)," in expr


# ---------- OPML ----------

def test_parse_opml_by_folder(tmp_path):
    opml = tmp_path / "feeds.opml"
    opml.write_text("""<?xml version="1.0"?>
<opml version="2.0"><body>
  <outline title="GEEK">
    <outline title="Xataka" xmlUrl="https://xataka.com/feed" />
    <outline title="Sin url" />
  </outline>
  <outline title="Suelto" xmlUrl="https://suelto.example/feed" />
</body></opml>""", encoding="utf-8")
    folders = rf.parse_opml_by_folder(str(opml))
    assert folders == {
        "GEEK": [("Xataka", "https://xataka.com/feed")],
        "Sin carpeta": [("Suelto", "https://suelto.example/feed")],
    }


def test_opml_cultura_pop_usa_nombres_visibles_simples():
    folders = rf.parse_opml_by_folder(str(ROOT / "iCloud_RSS.opml"))
    nombres = [titulo for titulo, _ in folders["CULTURA POP"]]
    assert "Dazed" in nombres
    assert "Billboard" in nombres
    assert "The Drop by Dazed" not in nombres
    assert "Billboard Music" not in nombres


def test_extract_text_no_usa_response_text_y_ignora_partes_no_texto():
    accesos = []

    class Respuesta:
        @property
        def text(self):
            accesos.append(True)
            return "texto equivocado"

    parte_razonamiento = SimpleNamespace(thought=True, text="no debe salir")
    parte_firma = SimpleNamespace(thought_signature=b"firma")
    parte_texto_1 = SimpleNamespace(text="Hola")
    parte_texto_2 = SimpleNamespace(text=" mundo")
    Respuesta.candidates = [
        SimpleNamespace(content=SimpleNamespace(parts=[
            parte_razonamiento, parte_firma, parte_texto_1, parte_texto_2,
        ]))
    ]

    assert rf._extract_text(Respuesta()) == "Hola mundo"
    assert accesos == []


@pytest.mark.parametrize("modelo, esperado", [
    ("gemini-3.5-flash-lite", False),
    ("gemini-3-pro", False),
    ("gemini-2.5-flash", True),
])
def test_modelo_admite_thinking_config(modelo, esperado):
    assert rf._modelo_admite_thinking_config(modelo) is esperado


def test_concatenate_segments_masteriza_final_a_16_lufs_y_128k(monkeypatch):
    capturado = {}
    monkeypatch.setattr(rf, "ejecutar_comando",
                        lambda cmd: capturado.setdefault("cmd", cmd))

    rf.concatenate_segments(
        [Path("intro.mp3"), Path("cuerpo.mp3")],
        Path("final.mp3"),
        master_lufs=rf.VOICE_REF_LUFS,
    )

    cmd = " ".join(map(str, capturado["cmd"]))
    assert "loudnorm=I=-16.0:TP=-1.5:LRA=7" in cmd
    assert "-b:a 128k" in cmd
    assert "-ar 44100" in cmd


def test_write_chapters_escribe_metadatos_del_episodio(tmp_path):
    from mutagen.id3 import ID3

    mp3 = tmp_path / "episodio.mp3"
    mp3.write_bytes(b"")
    rf.write_chapters(mp3, [{"title": "Introducción", "start_ms": 0, "end_ms": 1000}],
                      metadata={
                          "title": "Episodio de prueba",
                          "artist": "Borja Almudever",
                          "album": "Mis feeds al día",
                          "date": "2027-01-02",
                          "genre": "Podcast",
                          "description": "Una descripción breve.",
                      })

    tags = ID3(str(mp3))
    assert str(tags["TIT2"]) == "Episodio de prueba"
    assert str(tags["TPE1"]) == "Borja Almudever"
    assert str(tags["TALB"]) == "Mis feeds al día"
    assert str(tags["TDRC"]) == "2027-01-02"
    assert str(tags["TCON"]) == "Podcast"
    assert str(tags["COMM::spa"]) == "Una descripción breve."
    assert any(frame.FrameID == "CHAP" for frame in tags.values())
    assert any(frame.FrameID == "CTOC" for frame in tags.values())


# ---------- Capítulos ----------

def test_compute_chapters_diario():
    chapters = rf.compute_chapters_diario(
        1000, 500, [("A", 2000), ("B", 3000)], 1500, 800
    )
    assert chapters == [
        {"title": "Introducción", "start_ms": 0.0, "end_ms": 1500},
        {"title": "A", "start_ms": 700, "end_ms": 2700},
        {"title": "B", "start_ms": 1900, "end_ms": 4900},
        {"title": "Cierre", "start_ms": 4100, "end_ms": 5600},
    ]


def test_compute_chapters_substack():
    chapters = rs.compute_chapters_substack(
        1000, 500, [("A", 2000), ("B", 3000)], 1500, 600
    )
    assert chapters == [
        {"title": "Introducción", "start_ms": 0.0, "end_ms": 2100},
        {"title": "A", "start_ms": 2700, "end_ms": 4700},
        {"title": "B", "start_ms": 5300, "end_ms": 8300},
        {"title": "Cierre", "start_ms": 8900, "end_ms": 10400},
    ]


# ---------- Feed RSS ----------

def test_build_rss_escapa_atributos():
    episodio = {
        "guid": "g1",
        "title": "Título con & y <cosas>",
        "description": "Descripción",
        "pub_date": "2026-01-02T10:00:00+00:00",
        "mp3_url": 'https://example.com/a"b.mp3',
        "file_size": 10,
        "duration_seconds": 61,
        "image_url": 'https://example.com/i"m.jpg',
    }
    rss = feed.build_rss([episodio], "https://example.com/base/", "https://example.com",
                         "Título", "Desc", "@autor")
    root = ET.fromstring(rss)
    item = root.find("./channel/item")
    assert item.find("enclosure").get("url") == 'https://example.com/a"b.mp3'
    assert item.find("{http://www.itunes.com/dtds/podcast-1.0.dtd}image").get("href") == 'https://example.com/i"m.jpg'
    assert item.find("title").text == "Título con & y <cosas>"


def test_build_rss_orden_por_fecha_real():
    eps = [
        {"guid": "a", "title": "Antiguo", "description": "", "pub_date": "2026-01-01T23:00:00-02:00",
         "mp3_url": "u1", "duration_seconds": 1},
        {"guid": "b", "title": "Nuevo", "description": "", "pub_date": "2026-01-02T00:30:00+00:00",
         "mp3_url": "u2", "duration_seconds": 1},
    ]
    rss = feed.build_rss(eps, "https://example.com", "https://example.com", "t", "d", "a")
    root = ET.fromstring(rss)
    titulos = [i.find("title").text for i in root.findall("./channel/item")]
    # 2026-01-01T23:00-02:00 == 2026-01-02T01:00Z, posterior a 00:30Z
    assert titulos == ["Antiguo", "Nuevo"]


def test_build_rss_dorado():
    episodes = json.loads((ROOT / "docs" / "episodes.json").read_text(encoding="utf-8"))
    actual = (ROOT / "docs" / "podcast.xml").read_text(encoding="utf-8")
    generado = feed.build_rss(
        episodes,
        "https://borjaalmudever.github.io/rsstopodcast",
        "https://borja.almudever.com",
        "Mis feeds al día",
        "Resumen diario en audio de mis feeds, generado automáticamente.",
        "@borjaalmudever",
    )
    patron = re.compile(r"<lastBuildDate>.*?</lastBuildDate>")
    assert patron.sub("<lastBuildDate/>", generado) == patron.sub("<lastBuildDate/>", actual)


# ---------- Escritura atómica ----------

def test_escribir_texto_atomico(tmp_path):
    destino = tmp_path / "datos.json"
    rf.escribir_texto_atomico(destino, '{"a": 1}')
    assert destino.read_text(encoding="utf-8") == '{"a": 1}'
    assert list(tmp_path.glob("*.tmp")) == []
    assert list(tmp_path.glob(".*.tmp")) == []


def test_fetch_recent_entries_sin_feeds():
    assert rf.fetch_recent_entries([], 24) == []
    assert rs.fetch_substack_entries([], 168) == []


def test_leer_feed_reintenta_feed_bozo_sin_entradas(monkeypatch):
    malo = SimpleNamespace(bozo=True, entries=[], bozo_exception=ValueError("xml roto"))
    bueno = SimpleNamespace(bozo=False, entries=[{"title": "ok"}])
    llamadas = []

    def fake_parse(url):
        llamadas.append(url)
        return malo if len(llamadas) == 1 else bueno

    esperas = []
    monkeypatch.setattr(rf, "_parse_feed", fake_parse)
    monkeypatch.setattr(rf.time, "sleep", lambda segundos: esperas.append(segundos))

    titulo, parsed, error = rf._leer_feed("Fuente", "https://example.com/feed")

    assert titulo == "Fuente"
    assert parsed is bueno
    assert error is None
    assert len(llamadas) == 2
    assert esperas == [rf.FEED_RETRY_DELAY_SEC]


def test_leer_feed_no_reintenta_si_el_feed_tiene_entradas(monkeypatch):
    valido = SimpleNamespace(bozo=False, entries=[{"title": "ok"}])
    llamadas = []

    def fake_parse(url):
        llamadas.append(url)
        return valido

    monkeypatch.setattr(rf, "_parse_feed", fake_parse)
    monkeypatch.setattr(rf.time, "sleep", lambda _: pytest.fail("no debería esperar"))

    _, parsed, error = rf._leer_feed("Fuente", "https://example.com/feed")

    assert parsed is valido
    assert error is None
    assert len(llamadas) == 1


# ---------- Material de entrada ----------

def test_strip_html_desescapa_y_quita_scripts():
    html = "<p>Hola &amp; adi&oacute;s</p><script>alert(1)</script><p>Dos&nbsp;l&iacute;nea</p>"
    assert rf.strip_html(html) == "Hola & adiós Dos línea"
    assert rf.strip_html(html, parrafos=True) == "Hola & adiós\nDos línea"


@pytest.mark.parametrize("texto, max_chars, esperado", [
    ("Uno. Dos.", 20, "Uno. Dos."),
    ("Primera frase. Segunda frase muy larga", 20, "Primera frase."),
    ("palabra1 palabra2 palabra3", 15, "palabra1…"),
])
def test_recortar_texto_a_frase(texto, max_chars, esperado):
    assert rf.recortar_texto_a_frase(texto, max_chars) == esperado


def test_texto_entrada_usa_content_si_summary_es_corto():
    entry = SimpleNamespace(
        summary="Corto.",
        description="",
        content=[{"value": "<p>Un contenido mucho más completo para el guion.</p>"}],
    )
    assert rf._texto_entrada(entry, 200) == "Un contenido mucho más completo para el guion."


def test_texto_entrada_prefiere_content_si_es_mas_rico_que_summary():
    summary = "Resumen con matices suficientes para superar los doscientos caracteres. " * 3
    contenido = "Contenido completo con la aclaración importante. " * 30
    entry = SimpleNamespace(
        summary=summary,
        description="",
        content=[{"value": f"<p>{contenido}</p>"}],
    )
    assert len(summary) >= 200
    assert rf._texto_entrada(entry, 1200).startswith("Contenido completo con la aclaración importante.")


def test_texto_entrada_usa_summary_si_es_mas_largo_que_content():
    summary = "Resumen más rico y detallado que el contenido. " * 20
    entry = SimpleNamespace(
        summary=summary,
        description="",
        content=[{"value": "<p>Corto.</p>"}],
    )
    assert rf._texto_entrada(entry, 1200).startswith("Resumen más rico y detallado")


class _EntradaFeed(dict):
    __getattr__ = dict.__getitem__


def test_fetch_recent_entries_amplia_el_material_a_1200_caracteres(monkeypatch):
    texto_largo = " ".join(f"palabra{i}" for i in range(300)) + "."
    entry = _EntradaFeed(
        title="Titular",
        link="https://example.com/a",
        summary="",
        description="",
        content=[{"value": f"<p>{texto_largo}</p>"}],
        published_parsed=(2027, 1, 2, 7, 0, 0, 0, 0, 0),
    )
    parsed = SimpleNamespace(bozo=False, entries=[entry])
    monkeypatch.setattr(rf, "_leer_feed", lambda title, url: (title, parsed, None))

    entries = rf.fetch_recent_entries(
        [("Fuente", "https://example.com/feed")], 24,
        now=datetime(2027, 1, 2, 9, tzinfo=timezone.utc),
    )

    assert len(entries[0]["summary"]) > 600
    assert len(entries[0]["summary"]) <= rf.MATERIAL_MAX_CHARS


def test_deduplicar_entradas_por_url_y_titulo():
    entries = [
        {"title": "Una noticia", "link": "https://example.com/a#frag"},
        {"title": "Otra cosa", "link": "https://example.com/a/"},
        {"title": "Una noticia", "link": "https://otro.example/b"},
        {"title": "Distinta", "link": "https://example.com/c"},
    ]
    assert [e["title"] for e in rf.deduplicar_entradas(entries)] == ["Una noticia", "Distinta"]


# ---------- Linter determinista ----------

def test_limpiar_texto_guion():
    texto = "**Hola** ,esto es una prueba. en una línea con [enlace](https://x.com)."
    assert rf.limpiar_texto_guion(texto) == "Hola, esto es una prueba. En una línea con enlace."


def test_limpiar_texto_guion_respeta_abreviaturas():
    texto = "El Sr. Pérez llegó. EE.UU. y la UE. etc. y más."
    assert rf.limpiar_texto_guion(texto) == texto


def test_validar_texto_guion():
    avisos = rf.validar_texto_guion("Hola, esto es una prueba. Esto es otra cosa", word_budget=100)
    assert "empieza con saludo" in avisos
    assert "no termina en frase completa" in avisos
    assert any(a.startswith("corto:") for a in avisos)
    repetido = rf.validar_texto_guion("Por otro lado, uno. Por otro lado, dos.")
    assert any("conector repetido" in a for a in repetido)
    assert rf.validar_texto_guion("") == ["texto vacío"]


# ---------- Metadatos del episodio ----------

def test_validar_meta_episodio_valida():
    meta, errores = rf.validar_meta_episodio({
        "titular": "Resumen diario de noticias de hoy",
        "descripcion": "Una frase. Dos frases. Tres frases.",
    })
    assert errores == []
    assert meta["titular"] == "Resumen diario de noticias de hoy"


@pytest.mark.parametrize("data, fragmento", [
    ({"titular": "Corto", "descripcion": "Una frase."}, "titular con 1 palabras"),
    ({"titular": "Resumen diario de noticias de hoy", "descripcion": "Uno. Dos. Tres. Cuatro."},
     "4 frases"),
    ({"titular": "Resumen diario de noticias de hoy"}, "descripcion ausente"),
    ({"titular": "**Resumen** diario de noticias de hoy", "descripcion": "Una frase."},
     "markdown"),
])
def test_validar_meta_episodio_rechaza(data, fragmento):
    meta, errores = rf.validar_meta_episodio(data)
    assert meta == {}
    assert any(fragmento in e for e in errores)


# ---------- Instrucciones de guion ----------

def _capturar_prompt_segmento(monkeypatch, folder_name, word_budget):
    capturado = {}

    def fake_generate(client, claude_client, prompt, system_instruction=None, **kwargs):
        capturado["prompt"] = prompt
        capturado["system"] = system_instruction
        return "Texto de prueba completo.", False

    monkeypatch.setattr(rf, "generate_script", fake_generate)
    entry = {
        "feed": "Fuente",
        "title": "Titular",
        "summary": "Resumen",
        "published": datetime.now(),
    }
    rf.build_folder_segment(folder_name, [entry], None, word_budget,
                            dt=datetime.now(), verify=False)
    return capturado


def test_instrucciones_de_sistema_genericas():
    assert "podcast de noticias y actualidad" in rf.SYSTEM_LOCUTOR
    assert "podcast de noticias y actualidad" in rf.SYSTEM_META
    assert "podcast diario" not in rf.SYSTEM_LOCUTOR
    assert "podcast diario" not in rf.SYSTEM_META


def test_system_locutor_reglas_de_veracidad_ampliadas():
    reglas = rf.SYSTEM_LOCUTOR.lower()
    for fragmento in [
        "no inventes títulos",
        "no fundas dos hechos",
        "no amplíes periodos",
        "no los ocultes",
        "la fuente directa",
    ]:
        assert fragmento in reglas


def test_build_folder_segment_verifica_antes_de_normalizar(monkeypatch):
    llamadas = []

    def fake_generate(client, claude_client, prompt, system_instruction=None, **kwargs):
        llamadas.append({"prompt": prompt, "system": system_instruction})
        if len(llamadas) == 1:
            return "El precio sube 7,4 euros según la fuente.", False
        return "El precio sube 8,5 euros según la fuente.", False

    monkeypatch.setattr(rf, "generate_script", fake_generate)
    entry = {
        "feed": "Fuente",
        "title": "Titular",
        "summary": "El precio sube 8,5 euros.",
        "published": datetime.now(),
    }

    salida = rf.build_folder_segment("GEEK", [entry], None, 120, dt=datetime.now())

    assert len(llamadas) == 2
    assert "El precio sube 7,4 euros" in llamadas[1]["prompt"]
    assert "El precio sube 8,5 euros" in llamadas[1]["prompt"]
    assert llamadas[1]["system"] == rf.SYSTEM_VERIFICADOR
    assert salida == "El precio sube ocho coma cinco euros según la fuente."


def test_build_folder_segment_usa_borrador_si_falla_verificacion(monkeypatch):
    llamadas = []

    def fake_generate(client, claude_client, prompt, system_instruction=None, **kwargs):
        llamadas.append(prompt)
        if len(llamadas) == 1:
            return "Borrador inicial con 8,5.", False
        raise RuntimeError("fallo del revisor")

    monkeypatch.setattr(rf, "generate_script", fake_generate)
    entry = {
        "feed": "Fuente",
        "title": "Titular",
        "summary": "Resumen",
        "published": datetime.now(),
    }

    salida = rf.build_folder_segment("GEEK", [entry], None, 120, dt=datetime.now())

    assert len(llamadas) == 2
    assert salida == "Borrador inicial con ocho coma cinco."


def test_build_folder_segment_usa_borrador_si_verificacion_truncada(monkeypatch):
    llamadas = []

    def fake_generate(client, claude_client, prompt, system_instruction=None, **kwargs):
        llamadas.append(prompt)
        if len(llamadas) == 1:
            return "Borrador inicial con 8,5.", False
        return "Texto revisado que no debe usarse.", True

    monkeypatch.setattr(rf, "generate_script", fake_generate)
    entry = {
        "feed": "Fuente",
        "title": "Titular",
        "summary": "Resumen",
        "published": datetime.now(),
    }

    salida = rf.build_folder_segment("GEEK", [entry], None, 120, dt=datetime.now())

    assert len(llamadas) == 2
    assert salida == "Borrador inicial con ocho coma cinco."


def test_build_audiencia_dos30_verifica_el_resumen(monkeypatch):
    llamadas = []

    def fake_generate(client, claude_client, prompt, system_instruction=None, **kwargs):
        llamadas.append({"prompt": prompt, "system": system_instruction})
        if len(llamadas) == 1:
            return "El liderazgo es del 14,0%.", False
        return "El liderazgo es del 15,1%.", False

    monkeypatch.setattr(rf, "generate_script", fake_generate)
    entry = {
        "title": "CURVAS ESP DESPUÉS",
        "summary": "El liderazgo es del 15,1%.",
        "published": datetime(2027, 1, 2, 8, 38, tzinfo=timezone.utc),
    }

    salida = rf.build_audiencia_dos30_segment(entry, datetime.now(timezone.utc), None)

    assert len(llamadas) == 2
    assert "El liderazgo es del 14,0%." in llamadas[1]["prompt"]
    assert "El liderazgo es del 15,1%." in llamadas[1]["prompt"]
    assert llamadas[1]["system"] == rf.SYSTEM_VERIFICADOR
    assert salida == "El liderazgo es del quince coma uno por ciento."


def test_prompt_segmento_sin_filtro_obsoleto_de_variety(monkeypatch):
    prompt = _capturar_prompt_segmento(monkeypatch, "CULTURA POP", 300)["prompt"]
    assert "Variety mezcla" not in prompt
    assert "descarta las de cine o series" not in prompt
    assert "portada" not in prompt


def test_prompt_segmento_ajusta_noticias_y_frases(monkeypatch):
    prompt = _capturar_prompt_segmento(monkeypatch, "GEEK", 120)["prompt"]
    prompt = re.sub(r"\s+", " ", prompt)
    assert "las 2 noticias" in prompt
    assert "unas 60 palabras por noticia" in prompt
    assert "dos y cuatro frases" in prompt
    assert "Si hay menos noticias de las indicadas" in prompt


def test_prompt_seccion_substack_usa_contexto_semanal(monkeypatch):
    semanal = _capturar_prompt_segmento(monkeypatch, "NOTICIAS DE INTERNET", 300)["prompt"]
    diario = _capturar_prompt_segmento(monkeypatch, "GEEK", 300)["prompt"]
    assert semanal.startswith('Sección de la edición de esta semana: "NOTICIAS DE INTERNET"')
    assert diario.startswith('Sección del episodio de hoy: "GEEK"')


def test_system_reflexion_distingue_hechos_y_opinion():
    system = re.sub(r"\s+", " ", rs.SYSTEM_REFLEXION)
    assert "Como hechos" in system
    assert "valoración personal" in system
    assert "presentada como opinión" in system


def test_quitar_marcas_voz():
    texto = "Bienvenida.\n\n[A] Vamos con...\n\n[B] Vamos con...\n\nTexto [A] interior."
    assert rs.quitar_marcas_voz(texto) == (
        "Bienvenida.\n\nVamos con...\n\nVamos con...\n\nTexto [A] interior."
    )
