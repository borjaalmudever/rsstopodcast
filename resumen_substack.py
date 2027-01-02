#!/usr/bin/env python3
"""
resumen_substack.py
--------------------
Genera la edición especial de los sábados: repaso semanal de las
publicaciones de Substack suscritas, con tres secciones (NOTICIAS DE
INTERNET, HERRAMIENTAS ONLINE, REFLEXIONES DIGITALES) y, en la última, un
comentario por cada fuente narrado por una sola voz, alternando entre la
voz principal del podcast y una segunda voz de Fish Audio.

Reutiliza el pipeline ya construido en resumen_feeds.py (Gemini con Claude
de respaldo, Fish Audio, mezcla con ffmpeg, capítulos ID3, episodes.json)
importándolo como módulo, en vez de duplicar su lógica: como ese script
solo ejecuta main() bajo `if __name__ == "__main__"`, importarlo aquí no
dispara nada.

Pensado para correr como SEGUNDO episodio del sábado (además del episodio
diario de siempre), en un workflow de GitHub Actions aparte — ver
.github/workflows/saturday_substack.yml. Esta primera versión no lleva
música de fondo bajo las secciones (solo cabecera y cierre llevan
música); añadirla más adelante es un cambio local a este fichero.
"""

import argparse
import functools
import json
import math
import os
import re
import sys
import uuid
from datetime import datetime, timedelta, timezone
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import feedparser
import requests

# curl_cffi imita la huella TLS de Chrome; Substack bloquea con 403 las peticiones
# que parecen de un script (como las de GitHub Actions) aunque lleven cabeceras de navegador.
try:
    from curl_cffi import requests as cffi_requests
except ImportError:
    cffi_requests = None

import resumen_feeds as rf

try:
    from google import genai
    from google.genai import types
except ImportError:
    genai = None
    types = None

try:
    import anthropic
except ImportError:
    anthropic = None


SUBSTACK_SECTION_ORDER = ["NOTICIAS DE INTERNET", "HERRAMIENTAS ONLINE", "REFLEXIONES DIGITALES"]
SECCIONES_TEXTO = ("NOTICIAS DE INTERNET", "HERRAMIENTAS ONLINE")

# Pausa de silencio entre bloques de voz (y entre música y voz) al encadenar
# el episodio. Sin música de fondo bajo las secciones esta primera versión,
# así que aquí no hay crossfade musical posible: se usan pausas cortas de
# silencio real en vez de la envolvente de ducking que sí usa el diario.
MUSIC_PAUSE_SEC = 0.6
REFLEXION_PAUSE_SEC = 0.5

SYSTEM_REFLEXION = """Eres locutor/a de la sección REFLEXIONES DIGITALES de un podcast semanal en
español de España que repasa publicaciones de Substack.

Comentas TÚ SOLO/A una única publicación: no es un diálogo, hablas directamente al oyente.

Todo lo que escribes se va a leer EN VOZ ALTA con un sintetizador de voz, así que:

FORMATO
- Prosa continua, sin títulos, viñetas, asteriscos, markdown ni emojis.
- Escribes SIEMPRE en español. No mezclas palabras sueltas en inglés (ni siquiera para números o
  cantidades), salvo nombres propios o títulos que no tengan traducción habitual.

TRATO AL OYENTE
- Te diriges directamente al oyente, en segunda persona del singular: "tú", "te cuento".

CIFRAS Y SÍMBOLOS
- Los números, porcentajes y símbolos van escritos con letras, tal y como se leen.
- Los decimales se escriben con la palabra "coma" separada por espacios entre las dos partes:
  "siete coma cuatro", nunca "siete,cuatro" (coma pegada) ni en cifras ("7,4").
- Los años SIEMPRE van en cifras, nunca escritos con letras.

CONTENIDO
- Resumes lo esencial de la publicación, destacas lo más interesante y añades una reflexión
  personal breve, siempre a partir de lo que dice el texto que se te entrega.
- Como hechos, solo afirmas aquello que aparezca de forma explícita en ese texto; si algo no
  está, no lo inventas.
- Puedes añadir una valoración personal breve ("me parece", "creo que"), siempre presentada
  como opinión y sin añadir datos, causas ni consecuencias que no estén en el texto.
- No deduzcas causas, consecuencias ni comparaciones que el texto no diga explícitamente.
- Si el texto presenta algo como opinión, rumor o previsión, no lo presentes como un hecho
  confirmado; y no uses adjetivos sensacionalistas que el texto no emplee."""


# ---------- Substacks: última publicación por fuente, con autor y texto largo ----------

def _descargar_feed(feed_title: str, url: str):
    """Descarga un feed. Devuelve (título, contenido) o (título, None) si falla."""
    try:
        if cffi_requests is not None:
            r = cffi_requests.get(url, timeout=30, impersonate="chrome")
        else:
            r = requests.get(url, timeout=30, headers={
                "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                              "(KHTML, like Gecko) Chrome/124.0 Safari/537.36",
                "Accept": "application/rss+xml, application/xml;q=0.9, */*;q=0.8",
            })
        print(f"  [feed] {feed_title}: HTTP {r.status_code}, {len(r.content)} bytes, "
              f"tipo {r.headers.get('content-type', '?')}")
        r.raise_for_status()
        return feed_title, r.content
    except Exception as e:
        print(f"  [aviso] no se pudo leer {feed_title}: {e}")
        return feed_title, None


def _fecha_entrada(entry):
    """Fecha de publicación de una entrada (UTC), o None si no tiene."""
    for key in ("published_parsed", "updated_parsed"):
        if getattr(entry, key, None):
            return datetime(*entry[key][:6], tzinfo=timezone.utc)
    return None


def _entrada_substack(entry, feed_title: str, published: datetime) -> dict:
    """Convierte una entrada de feedparser en el dict que usa el guion."""
    content_list = getattr(entry, "content", None)
    if content_list:
        contenido = rf.strip_html(content_list[0].get("value", ""), parrafos=True)
    else:
        contenido = rf.strip_html(
            getattr(entry, "summary", "") or getattr(entry, "description", ""),
            parrafos=True,
        )
    autor = entry.get("author") or None
    return {
        "feed": rf.aplicar_pronunciaciones(feed_title),
        "title": rf.strip_html(entry.get("title", "") or "Sin título"),
        "author": rf.aplicar_pronunciaciones(autor) if autor else None,
        "content": rf.recortar_texto_a_frase(contenido, 4000),
        "link": entry.get("link", "") or "",
        "published": published,
    }


def fetch_substack_entries(feeds: list, hours: int, now: datetime = None) -> list:
    """Para cada fuente, la entrada más reciente publicada dentro de `hours`
    (si no hay ninguna, esa fuente se omite). A diferencia de
    rf.fetch_recent_entries (pensada para resúmenes cortos multi-noticia),
    aquí interesa UNA sola publicación por fuente con su autor y el texto
    más completo posible, para poder comentarla con detalle."""
    if not feeds:
        return []
    cutoff = (now or datetime.now(timezone.utc)) - timedelta(hours=hours)
    # Las descargas son I/O puro: se hacen en paralelo. Parseo y selección van en orden.
    with ThreadPoolExecutor(max_workers=min(8, len(feeds))) as pool:
        descargas = list(pool.map(lambda f: _descargar_feed(*f), feeds))

    results = []
    for feed_title, contenido in descargas:
        if contenido is None:
            continue
        parsed = feedparser.parse(contenido)
        if not parsed.entries:
            print(f"  [aviso] {feed_title}: 0 entradas (bozo={parsed.bozo})")

        mejor_pub = None
        mejor_entry = None
        for entry in parsed.entries:
            published = _fecha_entrada(entry)
            if not published or published < cutoff:
                continue
            if mejor_pub is None or published > mejor_pub:
                mejor_pub = published
                mejor_entry = entry
        if mejor_entry:
            results.append(_entrada_substack(mejor_entry, feed_title, mejor_pub))
        else:
            print(f"  [info] sin publicaciones de {feed_title} en las últimas {hours}h")
    return rf.deduplicar_entradas(results)


# ---------- Guiones ----------

def quitar_marcas_voz(texto: str) -> str:
    """Quita las marcas [A]/[B] al inicio de línea antes de pasar el guion al modelo."""
    return re.sub(r"^\[[AB]\]\s*", "", texto, flags=re.M)


def build_bienvenida_substack(dt: datetime, client, claude_client=None) -> str:
    fecha_natural = f"{rf.DIAS_ES[dt.weekday()]} {dt.day} de {rf.MESES_ES[dt.month - 1]}"
    prompt = f"""ENCARGO
Escribe la bienvenida hablada de la edición especial de los sábados de este podcast, que repasa
las publicaciones de Substack de la semana.

- Saluda y di que hoy es {fecha_natural}.
- Anuncia que toca poner los Substack al día (puedes decirlo con esas palabras o una variante muy
  cercana, pero el sentido tiene que ser exactamente ese).
- Extensión: una o dos frases en total.
- Termina justo ahí, sin despedida ni cierre: esto es solo la apertura del episodio.

Responde solo con el texto de la bienvenida."""
    text, _ = rf.generate_script(client, claude_client, prompt, system_instruction=rf.SYSTEM_LOCUTOR,
                                  max_output_tokens=300)
    text = rf.limpiar_texto_guion(text)
    text = rf.recortar_a_frase_completa(text)
    rf.registrar_avisos_linter(
        rf.validar_texto_guion(text, permitir_saludo=True), "bienvenida Substack")
    return rf.normalize_for_tts(text)


def build_reflexion_monologue(source_name: str, entry: dict, client, claude_client=None) -> str:
    """Comentario de una sola voz (resumen + lo más destacado + reflexión
    breve) sobre una publicación. Evita saludar. Ante cualquier fallo, degrada a una frase
    de resumen genérica en vez de reventar el episodio por una sola fuente."""
    prompt = f"""PUBLICACIÓN A COMENTAR
Título: {entry['title']}

Texto:
{entry['content']}

ENCARGO
Comenta la publicación de arriba: resume lo esencial, destaca lo más interesante y añade una
reflexión breve. Entre cuatro y ocho frases en total. No incluyas saludos al inicio.

Responde solo con el texto del comentario."""

    try:
        text, _ = rf.generate_script(client, claude_client, prompt, system_instruction=SYSTEM_REFLEXION,
                                      max_output_tokens=700)
        text = rf.limpiar_texto_guion(text)
        text = rf.recortar_a_frase_completa(text)
        rf.registrar_avisos_linter(
            rf.validar_texto_guion(text), f"reflexión '{source_name}'")
        text = rf.normalize_for_tts(text)
        if not text.strip():
            raise ValueError("respuesta vacía")
        return text
    except Exception as e:
        print(f"  [aviso] no se pudo generar el comentario de '{source_name}' ({str(e)[:120]}); se usa un resumen de reserva")
        return rf.normalize_for_tts(f"Esta semana {source_name} ha publicado {entry['title']}.")


# ---------- Audio: silencio, reintentos de TTS y encadenado con pausas ----------

def _slug(texto: str) -> str:
    """Nombre seguro para ficheros temporales."""
    return re.sub(r"[^\w\-]+", "_", texto)


@functools.lru_cache(maxsize=None)
def _silencio(duracion_sec: float, tmp_dir: str) -> Path:
    """Genera una sola vez por duración el fichero de silencio y devuelve su ruta."""
    ruta = Path(tmp_dir) / f"_silencio_{str(duracion_sec).replace('.', '_')}.mp3"
    cmd = ["ffmpeg", "-y", "-f", "lavfi", "-i", "anullsrc=r=44100:cl=stereo",
           "-t", str(duracion_sec), "-c:a", "libmp3lame", "-b:a", rf.AUDIO_BITRATE, str(ruta)]
    rf.ejecutar_comando(cmd)
    return ruta


def concat_with_pauses(paths: list, pause_sec: float, out_path: Path, tmp_dir: Path):
    """Concatena varios mp3 intercalando un silencio corto entre cada uno,
    para una pausa natural entre tramos de voz (o entre música y voz) sin
    necesidad de crossfade musical, que aquí no aplica al no haber música
    de fondo bajo las secciones."""
    if len(paths) == 1:
        rf.concatenate_segments(paths, out_path)
        return
    silencio = _silencio(pause_sec, str(tmp_dir))
    intercalados = []
    for i, p in enumerate(paths):
        intercalados.append(p)
        if i < len(paths) - 1:
            intercalados.append(silencio)
    rf.concatenate_segments(intercalados, out_path)


def compute_chapters_substack(bienvenida_ms: float, cabecera_ms: float,
                              section_durations_ms: list, cierre_ms: float,
                              pause_ms: float) -> list:
    """Calcula los capítulos de la edición Substack a partir de las duraciones.
    section_durations_ms: lista de tuplas (nombre, duración_ms) en orden."""
    intro_end = bienvenida_ms + pause_ms + cabecera_ms
    chapters = [{"title": "Introducción", "start_ms": 0.0, "end_ms": intro_end}]
    cursor_ms = intro_end
    for folder_name, dur in section_durations_ms:
        cursor_ms += pause_ms
        chapters.append({"title": folder_name, "start_ms": cursor_ms, "end_ms": cursor_ms + dur})
        cursor_ms += dur
    cursor_ms += pause_ms
    chapters.append({"title": "Cierre", "start_ms": cursor_ms, "end_ms": cursor_ms + cierre_ms})
    return chapters


# ---------- Main ----------

def main():
    parser = argparse.ArgumentParser(description="Genera la edición especial de los sábados (Substacks)")
    parser.add_argument("opml_path")
    parser.add_argument("--hours", type=int, default=168, help="Ventana de publicaciones a considerar (por defecto una semana)")
    parser.add_argument("--docs-dir", default="docs")
    parser.add_argument("--base-url", required=True)
    parser.add_argument("--fish-reference-id", default=None, help="Voz A: la locutora/el locutor habitual del podcast")
    parser.add_argument("--fish-reference-id-2", default="f336da44e4044a7fbeb624f2ff89f100",
                         help="Voz B: segunda voz que narra, alternando con la principal, los "
                              "comentarios de REFLEXIONES DIGITALES")
    parser.add_argument("--fish-model", default="s2.1-pro-free")
    parser.add_argument("--music-dir", default="assets/music", help="Carpeta con la cabecera y el cierre")
    parser.add_argument("--target-minutes", type=float, default=15.0,
                         help="Duración objetivo de NOTICIAS DE INTERNET + HERRAMIENTAS ONLINE")
    parser.add_argument("--episode-image", default="substack_cover.jpg",
                         help="Fichero de portada (episode art) dentro de --docs-dir, servido en "
                              "{base-url}/{episode-image} y declarado como <itunes:image> del episodio")
    args = parser.parse_args()

    if genai is None or types is None:
        sys.exit("Falta instalar el SDK: pip install google-genai")
    for var in ("GEMINI_API_KEY", "FISH_API_KEY"):
        if var not in os.environ:
            sys.exit(f"Falta la variable de entorno {var}")

    docs_dir = Path(args.docs_dir)
    audio_dir = docs_dir / "audio"
    audio_dir.mkdir(parents=True, exist_ok=True)
    transcripts_dir = Path("transcripts")
    transcripts_dir.mkdir(parents=True, exist_ok=True)

    tmp_dir = Path("tmp_audio_substack")
    tmp_dir.mkdir(parents=True, exist_ok=True)

    music_dir = Path(args.music_dir)
    required_music_files = [rf.CABECERA_FILENAME, rf.CIERRE_FILENAME]
    missing_music = [f for f in required_music_files if not (music_dir / f).exists()]
    if missing_music:
        sys.exit(f"Faltan ficheros de música en {music_dir}: {', '.join(missing_music)}")

    # Episode art: todo episodio de esta edición lleva la misma portada,
    # distinta de la del canal (docs/cover.jpg), declarada como
    # <itunes:image> propia del <item> en el feed.
    episode_image_path = docs_dir / args.episode_image
    if not episode_image_path.exists():
        sys.exit(f"Falta el episode art en {episode_image_path}")
    base_url = args.base_url.rstrip("/")
    episode_image_url = f"{base_url}/{args.episode_image}"

    episodes_path = docs_dir / "episodes.json"
    episodes = json.loads(episodes_path.read_text(encoding="utf-8")) if episodes_path.exists() else []
    now = datetime.now(timezone.utc)
    date_str = now.strftime("%Y-%m-%d")

    client = genai.Client(api_key=os.environ["GEMINI_API_KEY"])
    claude_client = None
    if anthropic is not None and os.environ.get("ANTHROPIC_API_KEY"):
        claude_client = anthropic.Anthropic(api_key=os.environ["ANTHROPIC_API_KEY"])
    else:
        print("  [aviso] ANTHROPIC_API_KEY no configurada: sin respaldo si Gemini se satura")
    print(f"Modelo de guion: {rf.GEMINI_MODEL} (temperatura {rf.GEMINI_TEMPERATURE})")

    folders = rf.parse_opml_by_folder(args.opml_path)

    # --- NOTICIAS DE INTERNET / HERRAMIENTAS ONLINE: como una sección normal del diario ---
    folder_entries = {}
    for folder_name in SECCIONES_TEXTO:
        feeds = folders.get(folder_name, [])
        if not feeds:
            continue
        print(f"== {folder_name} ({len(feeds)} feeds) ==")
        entries = rf.fetch_recent_entries(feeds, args.hours, now=now)
        print(f"  {len(entries)} artículos disponibles en las últimas {args.hours}h")
        if entries:
            folder_entries[folder_name] = entries

    # --- REFLEXIONES DIGITALES: última publicación por fuente ---
    reflexiones_feeds = folders.get("REFLEXIONES DIGITALES", [])
    reflexiones_entries = []
    if reflexiones_feeds:
        print(f"== REFLEXIONES DIGITALES ({len(reflexiones_feeds)} feeds) ==")
        reflexiones_entries = fetch_substack_entries(reflexiones_feeds, args.hours, now=now)
        print(f"  {len(reflexiones_entries)} fuentes con publicación nueva en las últimas {args.hours}h")

    if not folder_entries and not reflexiones_entries:
        print("Sin novedades en ninguna sección esta semana. No se genera la edición Substack.")
        return

    # --- Presupuesto de palabras (solo para las 2 secciones normales; los
    # comentarios de REFLEXIONES DIGITALES se generan uno por fuente, sin
    # presupuesto de palabras propio) ---
    WPM = 160
    total_budget = int(args.target_minutes * WPM)
    word_budgets = {}
    if folder_entries:
        weights = {f: math.sqrt(len(e)) for f, e in folder_entries.items()}
        total_weight = sum(weights.values())
        for f in folder_entries:
            budget = int(total_budget * weights[f] / total_weight)
            # Tope más alto que en el diario (que reparte 15 min entre 4
            # secciones): aquí como mucho hay 2 secciones de texto
            # (NOTICIAS DE INTERNET/HERRAMIENTAS ONLINE) compitiendo por el
            # mismo presupuesto de 15 min, así que cada una puede necesitar
            # bastante más margen para no quedarse corta.
            word_budgets[f] = max(120, min(budget, 900))

    print("Generando bienvenida...")
    bienvenida_text = build_bienvenida_substack(now, client, claude_client)

    transicion_fija = {
        "NOTICIAS DE INTERNET": "Vamos con las noticias de internet.",
        "HERRAMIENTAS ONLINE": "Seguimos con las herramientas online.",
        "REFLEXIONES DIGITALES": "Y vamos con las reflexiones digitales.",
    }
    primera_seccion = True

    def _abre_seccion(folder_name):
        nonlocal primera_seccion
        if primera_seccion:
            primera_seccion = False
            return f"Empezamos con las novedades sobre {folder_name.lower()}."
        return transicion_fija[folder_name]

    # --- Segmentos de texto: NOTICIAS DE INTERNET / HERRAMIENTAS ONLINE ---
    segment_texts = {}
    for folder_name in SECCIONES_TEXTO:
        if folder_name not in folder_entries:
            continue
        print(f"Generando segmento: {folder_name} (~{word_budgets[folder_name]} palabras)")
        cuerpo = rf.build_folder_segment(folder_name, folder_entries[folder_name], client,
                                          word_budgets[folder_name], dt=now, claude_client=claude_client)
        if not cuerpo.strip():
            print(f"  [aviso] segmento vacío para '{folder_name}', se omite la sección")
            continue
        transicion = _abre_seccion(folder_name)
        segment_texts[folder_name] = f"{transicion} {cuerpo}"

    # --- REFLEXIONES DIGITALES: apertura (voz principal) + un comentario por
    # fuente, alternando entre voz secundaria y principal, empezando por la
    # secundaria (fuente 1: B, fuente 2: A, fuente 3: B...) ---
    reflexiones_clip_texts = []
    reflexiones_voice_specs = []  # lista de (texto, voz)
    if reflexiones_entries:
        apertura_seccion = _abre_seccion("REFLEXIONES DIGITALES")
        reflexiones_voice_specs.append((apertura_seccion, "A"))
        reflexiones_clip_texts.append(f"[A] {apertura_seccion}")
        for i, entry in enumerate(reflexiones_entries):
            voz = "B" if i % 2 == 0 else "A"
            fuente = entry["feed"]
            autor = entry.get("author")
            if autor:
                frase_apertura = f"Vamos con la última publicación de {fuente}, de {autor}."
            else:
                frase_apertura = f"Vamos con la última publicación de {fuente}."
            frase_apertura = rf.normalize_for_tts(frase_apertura)

            print(f"  Generando comentario ({'voz secundaria' if voz == 'B' else 'voz principal'}): {fuente}")
            comentario = build_reflexion_monologue(fuente, entry, client, claude_client)
            texto_completo = f"{frase_apertura} {comentario}"
            reflexiones_voice_specs.append((texto_completo, voz))
            reflexiones_clip_texts.append(f"[{voz}] {texto_completo}")

    if not segment_texts and not reflexiones_voice_specs:
        print("No se pudo generar ningún segmento hoy. No se genera la edición Substack.")
        return

    # --- Título y descripción ---
    print("Generando descripción del episodio...")
    partes_transcripcion = [bienvenida_text] + list(segment_texts.values()) + reflexiones_clip_texts
    guion_texto = "\n\n".join(partes_transcripcion)
    meta = rf.build_title_and_description(
        date_str, quitar_marcas_voz(guion_texto), client, claude_client)
    episode_title = f"{now.day} de {rf.MESES_ES[now.month - 1]} — EDICIÓN SUBSTACK"
    episode_description = meta.get("descripcion", "Resumen de las publicaciones de Substack de la semana.")

    rf.escribir_texto_atomico(transcripts_dir / f"{date_str}_substack.txt", guion_texto)

    # --- Voz ---
    print("Generando audio con Fish Audio...")
    fish_key = os.environ["FISH_API_KEY"]
    voice_ids = {"A": args.fish_reference_id, "B": args.fish_reference_id_2}

    def _synth(text, voz, idx, tag):
        safe_tag = _slug(tag)
        raw_path = tmp_dir / f"{safe_tag}_{idx}_raw.mp3"
        norm_path = tmp_dir / f"{safe_tag}_{idx}.mp3"
        rf.text_to_speech_fish_con_reintentos(text, raw_path, fish_key, model=args.fish_model,
                                              reference_id=voice_ids[voz], etiqueta=tag)
        rf.normalize_voice_audio(raw_path, norm_path)
        return norm_path

    bienvenida_path = _synth(bienvenida_text, "A", 0, "bienvenida")

    section_clip_paths = {}
    for folder_name, texto in segment_texts.items():
        section_clip_paths[folder_name] = [_synth(texto, "A", 0, folder_name)]

    if reflexiones_voice_specs:
        clips = [_synth(texto, voz, i, "reflexiones") for i, (texto, voz) in enumerate(reflexiones_voice_specs)]
        section_clip_paths["REFLEXIONES DIGITALES"] = clips

    ordered_sections_present = [f for f in SUBSTACK_SECTION_ORDER if f in section_clip_paths]
    section_merged_paths = {}
    for folder_name in ordered_sections_present:
        clips = section_clip_paths[folder_name]
        safe = _slug(folder_name)
        merged_path = tmp_dir / f"seccion_{safe}.mp3"
        concat_with_pauses(clips, REFLEXION_PAUSE_SEC, merged_path, tmp_dir)
        section_merged_paths[folder_name] = merged_path

    print("  Encadenando bienvenida, cabecera, secciones y cierre...")
    cabecera_path = tmp_dir / "cabecera_norm.mp3"
    cierre_path = tmp_dir / "cierre_norm.mp3"
    rf.normalize_jingle_audio(music_dir / rf.CABECERA_FILENAME, cabecera_path)
    rf.normalize_jingle_audio(music_dir / rf.CIERRE_FILENAME, cierre_path)

    all_blocks = [bienvenida_path, cabecera_path] + [section_merged_paths[f] for f in ordered_sections_present] + [cierre_path]
    final_mp3 = audio_dir / f"episodio_substack_{date_str}.mp3"
    concat_with_pauses(all_blocks, MUSIC_PAUSE_SEC, final_mp3, tmp_dir)

    # --- Capítulos ---
    pause_ms = MUSIC_PAUSE_SEC * 1000
    cabecera_dur = rf.get_duration_seconds(cabecera_path) * 1000
    bienvenida_dur = rf.get_duration_seconds(bienvenida_path) * 1000
    chapters = compute_chapters_substack(
        bienvenida_dur,
        cabecera_dur,
        [(folder_name, rf.get_duration_seconds(section_merged_paths[folder_name]) * 1000)
         for folder_name in ordered_sections_present],
        rf.get_duration_seconds(cierre_path) * 1000,
        pause_ms,
    )

    rf.write_chapters(final_mp3, chapters, metadata={
        "title": episode_title,
        "artist": rf.PODCAST_AUTHOR,
        "album": rf.PODCAST_TITLE,
        "date": date_str,
        "genre": rf.PODCAST_GENRE,
        "description": episode_description,
    })

    duration_seconds = rf.get_duration_seconds(final_mp3)
    file_size = final_mp3.stat().st_size

    episodes.append({
        "guid": str(uuid.uuid4()),
        "title": episode_title,
        "description": episode_description,
        "pub_date": now.isoformat(),
        "mp3_url": f"{base_url}/audio/{final_mp3.name}",
        "file_size": file_size,
        "duration_seconds": int(duration_seconds),
        "chapters": [{"title": c["title"], "start_ms": int(c["start_ms"])} for c in chapters],
        "image_url": episode_image_url,
    })
    rf.escribir_texto_atomico(episodes_path, json.dumps(episodes, indent=2, ensure_ascii=False))
    print(f"\nListo. Edición Substack generada: {final_mp3.name} ({duration_seconds/60:.1f} min)")


if __name__ == "__main__":
    main()
