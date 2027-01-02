#!/usr/bin/env python3
"""
resumen_feeds.py
-----------------
Genera UN ÚNICO episodio de podcast al día que recorre todas las carpetas
de un OPML exportado desde Reeder, con capítulos (uno por carpeta) dentro
del propio MP3.

Flujo:
  1. Lee el OPML y agrupa los feeds por carpeta.
  2. Para cada carpeta con novedades, descarga sus entradas recientes y pide
     a Gemini un segmento hablado, seleccionando las noticias más relevantes
     (no solo las más recientes) dentro de un presupuesto de palabras.
  3. Genera una intro (saludo + fecha + efeméride real del día, vía Wikipedia),
     seguida de la cabecera musical, y una música de fondo por sección.
  4. Convierte cada segmento a audio con Fish Audio, lo mezcla con su música
     de fondo y encadena cabecera + secciones + cierre con crossfade.
  5. Escribe capítulos ID3 (uno por segmento) en el MP3 final.
  6. Genera un título llamativo y una descripción de 3 frases con Gemini.
  7. Añade el episodio a docs/episodes.json (un registro por día).

Pensado para correr en GitHub Actions, pero funciona igual en local.

Las llamadas a Gemini van centralizadas en `gemini_generate()`, con system
instruction, temperatura baja, tope de tokens, ajustes de seguridad aptos
para contenido informativo, salida estructurada donde procede y reintentos
con espera exponencial. Si Gemini agota esos reintentos (rachas largas de
503 "high demand" del modelo -lite gratuito), `generate_script()` cae a
Claude como respaldo, siempre que haya ANTHROPIC_API_KEY configurada.

Variables de entorno opcionales:
  GEMINI_MODEL             modelo a usar (por defecto gemini-3.5-flash-lite)
  GEMINI_TEMPERATURE       temperatura de generación (por defecto 0.35)
  GEMINI_SAFETY_THRESHOLD  umbral de los filtros (por defecto BLOCK_ONLY_HIGH)
  ANTHROPIC_API_KEY        si está presente, habilita el respaldo con Claude
  ANTHROPIC_MODEL          modelo de respaldo a usar (por defecto claude-sonnet-5)
"""

import argparse
import functools
import html
import json
import math
import os
import re
import subprocess
import sys
import threading
import time
import unicodedata
import uuid
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import feedparser
import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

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

try:
    from mutagen.id3 import (
        ID3, ID3NoHeaderError, CHAP, CTOC, TIT2, TPE1, TALB, TDRC, TCON,
        COMM, CTOCFlags,
    )
except ImportError:
    ID3 = None

MESES_ES = [
    "enero", "febrero", "marzo", "abril", "mayo", "junio",
    "julio", "agosto", "septiembre", "octubre", "noviembre", "diciembre",
]

# Índice: datetime.weekday() (0 = lunes) -> nombre del día.
DIAS_ES = [
    "lunes", "martes", "miércoles", "jueves", "viernes", "sábado", "domingo",
]

TRANSICIONES = [
    "Vamos ahora con {folder}.",
    "Pasamos a {folder}.",
    "Toca hablar de {folder}.",
    "Seguimos con {folder}.",
]

TZ_LOCAL = ZoneInfo("Europe/Madrid")

PODCAST_TITLE = "Mis feeds al día"
PODCAST_AUTHOR = "Borja Almudever"
PODCAST_GENRE = "Podcast"

# Calidad de salida: 128 kbps evita el techo de 96 kbps en un MP3 con voz y
# música, y el master final aplica una última normalización a -16 LUFS.
AUDIO_BITRATE = "128k"
FINAL_MASTER_TP = -1.5
FINAL_MASTER_LRA = 7

# Un feed que llega corrupto o vacío puede recuperarse en un segundo intento
# (respuestas transitorias del CDN, XML a medio servir, etc.).
FEED_FETCH_RETRIES = 2
FEED_RETRY_DELAY_SEC = 1.0

# Texto máximo por entrada que se envía al modelo. 1.200 caracteres dan
# contexto suficiente (matices, cifras desglosadas, críticas) sin disparar
# el tamaño del prompt.
MATERIAL_MAX_CHARS = 1200


def escribir_texto_atomico(path, texto: str, encoding: str = "utf-8"):
    """Escribe un fichero vía temporal + os.replace, para no dejarlo a medias
    si el proceso muere durante la escritura. Mismo contenido final."""
    path = Path(path)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    tmp.write_text(texto, encoding=encoding)
    os.replace(tmp, path)


def ejecutar_comando(cmd: list):
    """Ejecuta un comando externo (ffmpeg/ffprobe) y, si falla, muestra el
    comando y su stderr antes de propagar el error (sin `capture_output`,
    el diagnóstico se perdía)."""
    result = subprocess.run(cmd, capture_output=True)
    if result.returncode != 0:
        stderr = result.stderr.decode("utf-8", errors="replace")
        print(f"  [error] falló {' '.join(map(str, cmd))}: {stderr.strip()[:2000]}")
        result.check_returncode()
    return result


# El alias "-latest" apunta siempre al último modelo de la familia y puede
# cambiar de un día para otro sin que toques una línea de código. En un cron
# diario conviene FIJAR una versión concreta y actualizarla a mano cuando se
# haya probado. Se puede sobreescribir con GEMINI_MODEL.
GEMINI_MODEL = os.environ.get("GEMINI_MODEL", "gemini-3.5-flash-lite")

# La temperatura por defecto de la API es 1.0. Para un guion de noticias cuya
# premisa es "no inventes nada", bajarla es la mejora más barata que existe:
# reduce la deriva creativa y hace mucho más consistente el cumplimiento de
# las reglas de formato.
GEMINI_TEMPERATURE = float(os.environ.get("GEMINI_TEMPERATURE", "0.35"))

# Reintentos: un 429 o un 503 puntual de Gemini no puede tumbar el episodio
# del día entero en GitHub Actions. Los modelos "-lite" gratuitos tienen
# rachas de alta demanda (503 "This model is currently experiencing high
# demand") que pueden durar más de treinta segundos, así que el presupuesto
# de reintentos tiene que aguantar minuto y medio largo, no solo segundos.
GEMINI_MAX_RETRIES = 6
GEMINI_RETRY_BASE_SEC = 4

# Respaldo cuando Gemini agota sus reintentos (rachas de 503 más largas que
# el presupuesto de arriba): se reintenta el guion con Claude, tal y como se
# hacía antes de adoptar Gemini. Solo se activa si hay ANTHROPIC_API_KEY.
ANTHROPIC_MODEL = os.environ.get("ANTHROPIC_MODEL", "claude-sonnet-5")

# Se descubre en la primera llamada del proceso si GEMINI_MODEL admite
# thinking_config, y se recuerda para el resto de llamadas: evita repetir la
# misma petición fallida (y su reintento) en cada una de las ~7 llamadas que
# hace un episodio completo, ya que el modelo no cambia durante la ejecución.
def _modelo_admite_thinking_config(modelo: str) -> bool:
    """La serie Gemini 3 rechaza thinking_budget en la práctica; no enviarlo
    evita un primer 400 garantizado en cada ejecución."""
    return not (modelo or "").strip().lower().startswith("gemini-3")


_thinking_config_soportado = _modelo_admite_thinking_config(GEMINI_MODEL)

# En cuanto una llamada agota los reintentos de Gemini y cae a Claude, se da
# por caído para el resto de la ejecución: una racha de 503 "high demand"
# dura minutos, no segundos, así que es casi seguro que las llamadas
# siguientes del mismo episodio también fallarán. Sin esto, cada una de las
# ~7 llamadas repetiría el ciclo completo de reintentos (hasta ~124s de
# espera) antes de caer a Claude, en vez de ir directa.
_gemini_caido = False

_RETRYABLE_MARKERS = (
    "429", "500", "502", "503", "504",
    "RESOURCE_EXHAUSTED", "UNAVAILABLE", "INTERNAL", "DEADLINE_EXCEEDED",
    "overloaded", "timeout", "Timeout",
)

# Esto es un pipeline de NOTICIAS: sucesos, guerra, tribunales. Con los
# umbrales por defecto, Gemini puede bloquear una respuesta perfectamente
# legítima y devolver texto vacío, que acabaría llegando mudo al TTS.
# BLOCK_ONLY_HIGH es el umbral más permisivo disponible sin permisos
# especiales (si tu proyecto tiene habilitado OFF/BLOCK_NONE, puedes usarlo).
_SAFETY_THRESHOLD = os.environ.get("GEMINI_SAFETY_THRESHOLD", "BLOCK_ONLY_HIGH")
_SAFETY_CATEGORIES = (
    "HARM_CATEGORY_HARASSMENT",
    "HARM_CATEGORY_HATE_SPEECH",
    "HARM_CATEGORY_SEXUALLY_EXPLICIT",
    "HARM_CATEGORY_DANGEROUS_CONTENT",
)


class GeminiEmptyResponse(RuntimeError):
    """La API respondió pero sin texto utilizable (bloqueo de seguridad,
    corte por tokens antes de emitir nada, etc.)."""


def _safety_settings():
    return [
        types.SafetySetting(category=c, threshold=_SAFETY_THRESHOLD)
        for c in _SAFETY_CATEGORIES
    ]


def _build_config(system_instruction, max_output_tokens, response_schema, sin_thinking):
    kwargs = {
        "temperature": GEMINI_TEMPERATURE,
        "safety_settings": _safety_settings(),
    }
    if system_instruction:
        kwargs["system_instruction"] = system_instruction
    if max_output_tokens:
        kwargs["max_output_tokens"] = max_output_tokens
    if response_schema is not None:
        # Salida estructurada NATIVA: garantiza JSON válido por contrato, en
        # vez de pedirlo con palabras y rescatarlo luego con una expresión
        # regular (que era el patrón necesario con la API anterior).
        kwargs["response_mime_type"] = "application/json"
        kwargs["response_schema"] = response_schema
    if sin_thinking:
        # Los modelos 2.5 Flash-Lite ya vienen sin "thinking", pero si algún
        # día se apunta a un Flash/Pro el razonamiento consume presupuesto de
        # salida y puede provocar cortes con texto vacío. Si el modelo no
        # admite este parámetro, la llamada se reintenta sin él (ver abajo).
        kwargs["thinking_config"] = types.ThinkingConfig(thinking_budget=0)
    return types.GenerateContentConfig(**kwargs)


def _extract_text(response) -> str:
    """Saca el texto ignorando las partes de razonamiento y las firmas de
    Gemini. Se leen las partes directamente (en vez de response.text) para
    no disparar el aviso del SDK por partes no textuales como
    thought_signature."""
    trozos = []
    for cand in (getattr(response, "candidates", None) or []):
        content = getattr(cand, "content", None)
        for part in (getattr(content, "parts", None) or []):
            if getattr(part, "thought", False):
                continue
            text = getattr(part, "text", None)
            if text:
                trozos.append(text)
    return "".join(trozos).strip()


def _motivo_vacio(response) -> str:
    feedback = getattr(response, "prompt_feedback", None)
    if feedback is not None and getattr(feedback, "block_reason", None):
        return f"prompt bloqueado ({feedback.block_reason})"
    try:
        cand = response.candidates[0]
        return f"finish_reason={cand.finish_reason}, safety={getattr(cand, 'safety_ratings', None)}"
    except Exception:
        return "sin candidatos en la respuesta"


def gemini_generate(client, prompt: str, system_instruction: str = None,
                    max_output_tokens: int = None, response_schema=None):
    """Devuelve (texto, truncado_por_limite_de_tokens).

    Añade sobre la llamada pelada: system instruction, temperatura baja,
    tope real de tokens, ajustes de seguridad aptos para noticias, salida
    estructurada opcional y reintentos con espera exponencial.
    """
    global _thinking_config_soportado
    sin_thinking = _thinking_config_soportado
    ultimo_error = None

    intento = 0
    while intento < GEMINI_MAX_RETRIES:
        try:
            config = _build_config(system_instruction, max_output_tokens,
                                   response_schema, sin_thinking)
            response = client.models.generate_content(
                model=GEMINI_MODEL, contents=prompt, config=config,
            )
        except Exception as e:
            mensaje = str(e)
            # Algunos modelos (los de la serie 3) rechazan thinking_budget,
            # pero no siempre lo dicen en el mensaje de error: gemini-3.5
            # -flash-lite, por ejemplo, devuelve un genérico "400
            # INVALID_ARGUMENT: Request contains an invalid argument" sin
            # mencionar "thinking" en ningún sitio. Así que, ante CUALQUIER
            # fallo del primer intento con thinking_config activo, se
            # reintenta una vez sin ese parámetro antes de aplicar la lógica
            # de reintentos normal (no se puede confiar en el texto del
            # mensaje para detectarlo). Este sondeo no cuenta como intento:
            # no puede restarle presupuesto de reintentos a un fallo temporal
            # real (p.ej. un 503 de sobrecarga del modelo).
            if sin_thinking:
                print(f"  [aviso] fallo con thinking_config activo ({mensaje[:120]}), se repite sin ese ajuste")
                sin_thinking = False
                _thinking_config_soportado = False
                continue
            ultimo_error = e
            if any(m in mensaje for m in _RETRYABLE_MARKERS) and intento < GEMINI_MAX_RETRIES - 1:
                espera = GEMINI_RETRY_BASE_SEC * (2 ** intento)
                print(f"  [aviso] fallo temporal de Gemini ({mensaje[:120]}). Reintento en {espera}s")
                time.sleep(espera)
                intento += 1
                continue
            raise

        text = _extract_text(response)
        truncated = False
        try:
            truncated = "MAX_TOKENS" in str(response.candidates[0].finish_reason)
        except Exception:
            pass

        if text:
            return text, truncated

        motivo = _motivo_vacio(response)
        ultimo_error = GeminiEmptyResponse(motivo)
        if intento < GEMINI_MAX_RETRIES - 1:
            espera = GEMINI_RETRY_BASE_SEC * (2 ** intento)
            print(f"  [aviso] Gemini devolvió texto vacío ({motivo}). Reintento en {espera}s")
            time.sleep(espera)
            intento += 1
            continue
        # Fallar de forma RUIDOSA: un texto vacío que siguiera adelante
        # acabaría como un tramo mudo dentro del mp3 sin que nadie se entere.
        raise GeminiEmptyResponse(f"Gemini no devolvió texto utilizable: {motivo}")

    raise ultimo_error or RuntimeError("Gemini: fallo desconocido")


def claude_generate(client, prompt: str, system_instruction: str = None,
                    max_output_tokens: int = None):
    """Igual forma que gemini_generate() (texto, truncado) pero contra
    Claude. Sin reintentos propios: se usa como respaldo puntual cuando
    Gemini ya agotó los suyos, no como ruta principal."""
    kwargs = {
        "model": ANTHROPIC_MODEL,
        "max_tokens": max_output_tokens or 2000,
        "messages": [{"role": "user", "content": prompt}],
    }
    if system_instruction:
        kwargs["system"] = system_instruction
    response = client.messages.create(**kwargs)
    text = "".join(b.text for b in response.content if b.type == "text").strip()
    truncated = response.stop_reason == "max_tokens"
    return text, truncated


def generate_script(gemini_client, claude_client, prompt: str, system_instruction: str = None,
                    max_output_tokens: int = None, response_schema=None):
    """Genera el guion con Gemini y, si agota sus reintentos (típicamente una
    racha larga de 503 "high demand" del modelo -lite gratuito), cae a Claude
    para no perder el episodio del día entero. Sin ANTHROPIC_API_KEY
    configurada (claude_client=None), el fallo de Gemini se propaga igual
    que antes. En cuanto Gemini se confirma caído (ver _gemini_caido), las
    llamadas siguientes de la misma ejecución van directas a Claude."""
    global _gemini_caido
    if not (claude_client is not None and _gemini_caido):
        try:
            return gemini_generate(gemini_client, prompt, system_instruction=system_instruction,
                                   max_output_tokens=max_output_tokens, response_schema=response_schema)
        except Exception as e:
            if claude_client is None:
                raise
            print(f"  [aviso] Gemini agotó sus reintentos ({str(e)[:120]}); se usa Claude como respaldo")
            _gemini_caido = True
    else:
        print("  [aviso] Gemini ya se confirmó caído en esta ejecución; se usa Claude directamente")
    return claude_generate(claude_client, prompt, system_instruction=system_instruction,
                           max_output_tokens=max_output_tokens)

# ---------- Sección de televisión (audiencias de Dos30) ----------
TV_FOLDER = "TELEVISIÓN"
DOS30_FEED_URL = "https://script.google.com/macros/s/AKfycbz4BH6lTQB20IAO4hlLsg1cb5bzLdVKQodfRkmsKsrBD7eUa3J9zRcwLli85mEuOycjVA/exec"
TRANSICION_TV_AUDIENCIA = "Arrancamos repasando las audiencias de ayer, con los datos de Dos Treinta."
TRANSICION_TV_NOTICIAS = "Y vamos ahora con las últimas noticias sobre televisión."
TRANSICION_TV_NOVEDADES = "Comenzamos con las novedades de televisión."


def _es_dos30(url: str) -> bool:
    return (url or "").strip().rstrip("/").lower() == DOS30_FEED_URL.rstrip("/").lower()

# Nombres de fuente que se pronuncian mal por defecto en TTS: se sustituyen
# por una versión fonética antes de pasarlos a Gemini, así el guion ya los
# cita correctamente.
PRONUNCIACIONES = {
    "jenesaispop.com": "Yé-Né-Sé Pop",
    "jenesaispop": "Yé-Né-Sé Pop",
    "variety.com": "Varáieti",
    "variety": "Varáieti",
    "xataka": "Shataka",
    "antena 3 noticias 1": "Antena tres noticias uno",
    "la 1": "La Uno",
    "grand prix": "Gran Priks",
    "23-f": "veintitrés efe",
    # El modelo no siempre reproduce estas palabras fonéticas inventadas tal
    # cual (no son vocabulario real, así que puede variarlas ligeramente al
    # generar texto): estas entradas corrigen las variantes observadas en
    # transcripciones reales, además de la forma "correcta" de arriba.
    "varáyeti": "Varáieti",
    "yé né sé pop": "Yé-Né-Sé Pop",
}


def aplicar_pronunciaciones(texto: str) -> str:
    # Los límites de palabra (\b) evitan que entradas con dígitos sueltos
    # (p.ej. "la 1") se cuelen dentro de otro número más largo como "la 10".
    for original, pronunciacion in PRONUNCIACIONES.items():
        texto = re.sub(r"\b" + re.escape(original) + r"\b", pronunciacion,
                       texto, flags=re.IGNORECASE)
    return texto


# Música de fondo por sección: nombre de carpeta OPML -> mp3 dentro de
# --music-dir. Cualquier carpeta que no aparezca aquí (p.ej. "MEDIA TECH")
# queda excluida del episodio.
SECTION_MUSIC = {
    "TELEVISIÓN": "02_TV.mp3",
    "GEEK": "03_GEEK.mp3",
    "POPCORN": "04_POPCORN.mp3",
    "CULTURA POP": "05_CULTURA.mp3",
}

# Orden fijo del episodio, independiente del orden de las carpetas dentro del
# OPML (que puede cambiar si alguien reordena o edita el fichero a mano).
SECTION_ORDER = ["TELEVISIÓN", "GEEK", "CULTURA POP", "POPCORN"]

CABECERA_FILENAME = "00_CABECERA.mp3"
CIERRE_FILENAME = "06_CIERRE.mp3"

# Envolvente de volumen de la música de fondo bajo cada sección: entra a un
# golpe de entrada ("sting", volumen normal de la pista, similar a la
# cabecera) con una subida rápida ("con fuerza"), y luego baja ("duck") al
# nivel de fondo de forma progresiva y NATURAL: el descenso empieza un poco
# antes de que arranque la voz pero no termina hasta un rato después de que
# la locución ya ha empezado (se solapan), en vez de cortar en seco justo
# antes de la voz. Se mantiene baja mientras se habla, y se desvanece a
# silencio en una cola corta tras terminar la locución.
#
# MUSIC_REF_LUFS es el nivel al que se normaliza cada música (con `loudnorm`)
# ANTES de aplicar la envolvente: es, por tanto, el volumen real del "sting".
# Antes la voz nunca se normalizaba (cada guion salía de Fish Audio con el
# volumen "natural" que le diera la gana, distinto segmento a segmento) y
# cabecera/cierre se usaban tal cual sin pasar por loudnorm, así que
# MUSIC_REF_LUFS solo se había calibrado cerca del nivel crudo de la
# cabecera, nunca contra la voz. Ahora TODO tramo de audio del episodio pasa
# por una única pasada de `loudnorm`: la voz (intro y cada sección) a
# VOICE_REF_LUFS, y la música (golpe de entrada de cada sección, cabecera y
# cierre) a MUSIC_REF_LUFS, calibrado por debajo de VOICE_REF_LUFS para que
# el "sting" no tape la voz. MUSIC_DUCK_DB es cuántos dB por debajo de
# MUSIC_REF_LUFS cae el fondo mientras se habla (la envolvente solo ATENÚA
# desde ese punto, nunca vuelve a normalizar, para no acabar recortando dos
# veces el volumen).
VOICE_REF_LUFS = -16.0          # objetivo de volumen para toda locución (intro y secciones)
MUSIC_PRE_ROLL_SEC = 1.5        # duración de pre-roll antes de que arranque la voz
MUSIC_FADE_IN_SEC = 0.3         # subida rápida hasta el golpe de entrada
MUSIC_DUCK_FADE_SEC = 1.3       # duración de la bajada al nivel de fondo (progresiva)
MUSIC_DUCK_OVERLAP_SEC = 0.6    # cuánto continúa bajando la música tras arrancar la voz
MUSIC_TAIL_SEC = 1.2            # cola tras la voz, antes de silencio (corta)
MUSIC_REF_LUFS = -19.0          # ~3 dB por debajo de VOICE_REF_LUFS
# Baja en la misma proporción (4 dB) que MUSIC_REF_LUFS respecto a su valor
# anterior (-15.0), para que el nivel ABSOLUTO del fondo bajo la voz no
# cambie (-15-26 = -41 antes, -19-22 = -41 ahora): ese nivel de fondo ya se
# dio por bueno en una ronda de ajuste anterior y no debía tocarse — solo
# baja el golpe de entrada/sting, no el fondo bajo la voz.
MUSIC_DUCK_DB = 22.0
# Solape entre pistas consecutivas al encadenarlas (cabecera -> secciones ->
# cierre): cae dentro de las zonas de pre-roll/tail, que son solo música
# (nunca voz), así que el crossfade no puede pisar dos locuciones.
MUSIC_CROSSFADE_SEC = 0.8
# Comprime el rango dinámico de la música ANTES de normalizar/atenuar: sin
# esto, pasajes internos ya de por sí más flojos de la propia canción (no el
# punto de bucle) pueden quedar casi en silencio al sumarles el "duck" y,
# como se repiten en cada vuelta del loop, se notan como un corte periódico.
MUSIC_COMPRESSOR = "acompressor=threshold=-20dB:ratio=4:attack=20:release=250:makeup=2"


# ---------- 1. Parsear el OPML por carpetas ----------

def parse_opml_by_folder(opml_path: str) -> dict:
    tree = ET.parse(opml_path)
    body = tree.getroot().find("body")

    folders = {}
    for outline in body.findall("outline"):
        children = outline.findall("outline")
        if children:
            folder_name = outline.get("title") or outline.get("text") or "Sin nombre"
            feeds = []
            for child in children:
                xml_url = child.get("xmlUrl")
                title = child.get("title") or child.get("text") or xml_url
                if xml_url:
                    feeds.append((title, xml_url))
            folders[folder_name] = feeds
        else:
            xml_url = outline.get("xmlUrl")
            if xml_url:
                folders.setdefault("Sin carpeta", []).append(
                    (outline.get("title") or xml_url, xml_url)
                )
    return folders


# ---------- 2. Descargar entradas recientes ----------

# Sin esto, feedparser se identifica con su propio user-agent por defecto
# ("feedparser/x.y +https://github.com/kurtmckee/feedparser/"), una firma de
# bot muy reconocible. Se ha visto en producción que Substack (y alguna otra
# plataforma de newsletters) responde a ese user-agent con una página de
# reto en vez del XML real; feedparser no lanza ninguna excepción por eso,
# así que el fallo es silencioso: la fuente entera se lee como "0 artículos"
# semana tras semana sin ningún aviso de error. Un user-agent de navegador
# habitual evita ese bloqueo.
USER_AGENT_RSS = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                   "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36")


def strip_html(text: str, parrafos: bool = False) -> str:
    """Limpia HTML de los feeds y desescapa entidades.

    Con `parrafos=True` conserva saltos de línea entre bloques (útil para
    artículos largos de Substack); por defecto devuelve una sola línea apta
    para resúmenes y efemérides.
    """
    text = text or ""
    # Scripts, estilos y comentarios no son contenido informativo.
    text = re.sub(r"(?is)<(script|style|noscript)\b[^>]*>.*?</\1>", " ", text)
    text = re.sub(r"(?s)<!--.*?-->", " ", text)
    if parrafos:
        text = re.sub(r"(?i)<br\s*/?>", "\n", text)
        text = re.sub(r"(?i)</(p|div|li|h[1-6]|blockquote|section|article)\s*>", "\n", text)
        text = re.sub(r"<[^>]+>", " ", text)
        text = html.unescape(text).replace("\xa0", " ")
        lineas = [re.sub(r"\s+", " ", linea).strip() for linea in text.splitlines()]
        return "\n".join(linea for linea in lineas if linea)
    text = re.sub(r"<[^>]+>", " ", text)
    text = html.unescape(text).replace("\xa0", " ")
    return re.sub(r"\s+", " ", text).strip()


def recortar_texto_a_frase(texto: str, max_chars: int) -> str:
    """Recorta material de entrada sin partir una palabra a medias.

    Prefiere el último final de frase dentro del límite; si no hay ninguno
    razonablemente cerca, corta por el último espacio y marca la elipsis.
    """
    texto = (texto or "").strip()
    if len(texto) <= max_chars:
        return texto
    recorte = texto[:max_chars]
    finales = [m.end() for m in re.finditer(r"[.!?…](?=\s|$)", recorte)]
    if finales and finales[-1] >= int(max_chars * 0.4):
        return recorte[:finales[-1]].strip()
    if " " in recorte:
        recorte = recorte[:recorte.rfind(" ")]
    return recorte.rstrip(" ,;:-") + "…"


def _texto_entrada(entry, max_chars: int, parrafos: bool = False) -> str:
    """Texto de una entrada de feed: summary o content, limpio y recortado.

    Se elige el texto más rico de los dos (el más largo tras limpiar HTML):
    muchas fuentes traen un summary breve y un content con el artículo
    completo, y el modelo necesita esos matices para no inventar ni omitir
    contexto.
    """
    summary = strip_html(getattr(entry, "summary", "") or getattr(entry, "description", ""),
                         parrafos=parrafos)
    content = ""
    for bloque in (getattr(entry, "content", None) or []):
        valor = bloque.get("value", "") if isinstance(bloque, dict) else getattr(bloque, "value", "")
        if valor:
            content = strip_html(valor, parrafos=parrafos)
            break
    if not summary:
        elegido = content
    elif content and len(content) > len(summary):
        elegido = content
    else:
        elegido = summary
    return recortar_texto_a_frase(elegido, max_chars)


def _clave_titulo(titulo: str) -> str:
    """Título normalizado para detectar duplicados entre feeds."""
    texto = unicodedata.normalize("NFKD", (titulo or "").lower())
    texto = "".join(c for c in texto if not unicodedata.combining(c))
    return re.sub(r"[^a-z0-9]+", " ", texto).strip()


def deduplicar_entradas(entries: list) -> list:
    """Descarta entradas repetidas por enlace o por título normalizado.

    Se conserva la primera aparición (las entradas llegan ordenadas de más
    reciente a más antigua).
    """
    vistas_url = set()
    vistas_titulo = set()
    salida = []
    duplicadas = 0
    for entry in entries:
        url = (entry.get("link") or "").strip().lower().split("#", 1)[0].rstrip("/")
        titulo = _clave_titulo(entry.get("title", ""))
        if (url and url in vistas_url) or (titulo and titulo in vistas_titulo):
            duplicadas += 1
            continue
        if url:
            vistas_url.add(url)
        if titulo:
            vistas_titulo.add(titulo)
        salida.append(entry)
    if duplicadas:
        print(f"  [info] {duplicadas} entradas duplicadas descartadas")
    return salida


_thread_local = threading.local()


def _sesion_http():
    """Sesión requests propia de cada hilo, con reintentos ante fallos
    transitorios (conexión, timeout, 429/5xx). Se usa una por hilo porque
    requests.Session no es thread-safe."""
    session = getattr(_thread_local, "session", None)
    if session is None:
        retry = Retry(
            total=2,
            connect=2,
            read=2,
            status=2,
            backoff_factor=0.5,
            status_forcelist=(429, 500, 502, 503, 504),
            allowed_methods=frozenset({"GET"}),
            respect_retry_after_header=True,
        )
        adapter = HTTPAdapter(max_retries=retry)
        session = requests.Session()
        session.mount("https://", adapter)
        session.mount("http://", adapter)
        _thread_local.session = session
    return session


def _parse_feed(url: str):
    """Descarga y parsea un feed con timeout. feedparser.parse(url) no admite
    timeout: un feed que no responde bloquearía todo el job."""
    resp = _sesion_http().get(url, headers={"User-Agent": USER_AGENT_RSS}, timeout=20)
    resp.raise_for_status()
    parsed = feedparser.parse(resp.content)
    try:
        parsed["_http_status"] = resp.status_code
        parsed["_http_content_type"] = resp.headers.get("content-type", "")
    except Exception:
        pass
    return parsed


def _fecha_publicacion(entry):
    """Fecha de publicación (UTC) de una entrada de feedparser, o None."""
    for key in ("published_parsed", "updated_parsed"):
        if getattr(entry, key, None):
            return datetime(*entry[key][:6], tzinfo=timezone.utc)
    return None


def _detalle_feed(parsed) -> str:
    """Resumen compacto para diagnosticar un feed vacío o mal parseado."""
    if parsed is None:
        return "sin respuesta parseable"
    partes = [f"bozo={getattr(parsed, 'bozo', False)}"]
    exc = getattr(parsed, "bozo_exception", None)
    if exc:
        partes.append(f"error={exc!r}")
    get = getattr(parsed, "get", None)
    if callable(get):
        estado = get("_http_status")
        ctype = get("_http_content_type")
        if estado:
            partes.append(f"http={estado}")
        if ctype:
            partes.append(f"content-type={ctype}")
    return ", ".join(partes)


def _leer_feed(feed_title: str, url: str):
    """Descarga un feed sin lanzar: devuelve (feed_title, parsed, error).
    Si el parseo llega corrupto y sin entradas, reintenta una vez."""
    parsed = None
    error = None
    for intento in range(1, FEED_FETCH_RETRIES + 1):
        try:
            parsed = _parse_feed(url)
            error = None
        except Exception as e:
            parsed = None
            error = e

        invalido = error is not None or (
            bool(getattr(parsed, "bozo", False)) and not getattr(parsed, "entries", []))
        if not invalido:
            return feed_title, parsed, None
        if intento < FEED_FETCH_RETRIES:
            print(f"  [aviso] {feed_title}: feed inválido ({_detalle_feed(parsed) or error}); "
                  f"reintento {intento}/{FEED_FETCH_RETRIES - 1} en {FEED_RETRY_DELAY_SEC:g}s")
            time.sleep(FEED_RETRY_DELAY_SEC)
    return feed_title, parsed, error


def fetch_recent_entries(feeds: list, hours: int, max_entries: int = 40,
                         now: datetime = None) -> list:
    cutoff = (now or datetime.now(timezone.utc)) - timedelta(hours=hours)
    if not feeds:
        return []
    # Las descargas son I/O puro: en paralelo y manteniendo el orden de
    # entrada con pool.map, de modo que el resultado sea idéntico al secuencial.
    with ThreadPoolExecutor(max_workers=min(8, len(feeds))) as pool:
        descargas = list(pool.map(lambda f: _leer_feed(*f), feeds))

    entries = []
    for feed_title, parsed, error in descargas:
        if error is not None:
            print(f"  [aviso] no se pudo leer {feed_title}: {error}")
            continue
        if not parsed.entries:
            print(f"  [aviso] {feed_title}: 0 entradas ({_detalle_feed(parsed)})")
        elif getattr(parsed, "bozo", False):
            print(f"  [aviso] {feed_title}: feed con avisos de parseo ({_detalle_feed(parsed)})")

        for entry in parsed.entries:
            published = _fecha_publicacion(entry)
            if published and published < cutoff:
                continue

            entries.append({
                "feed": aplicar_pronunciaciones(feed_title),
                "title": strip_html(entry.get("title", "") or "Sin título"),
                "summary": _texto_entrada(entry, max_chars=MATERIAL_MAX_CHARS),
                "link": entry.get("link", "") or "",
                "published": published,
            })
    entries.sort(key=lambda e: e["published"] or datetime.min.replace(tzinfo=timezone.utc), reverse=True)
    entries = deduplicar_entradas(entries)
    # Se recorta solo para no reventar el tamaño del prompt; la SELECCIÓN de
    # cuáles importan de verdad la hace Gemini, no este corte por fecha.
    return entries[:max_entries]


def _fechas_en_titulo(titulo: str, year: int) -> set:
    """Devuelve el conjunto de fechas (date) que el título menciona
    explícitamente, en los formatos habituales: '13 de noviembre',
    '13/11', '13/11/2026', '2026-11-13'. Si el título no menciona ninguna,
    el conjunto está vacío."""
    t = titulo.lower()
    fechas = set()
    meses = [m.lower() for m in MESES_ES]
    # Fecha con el mes escrito, con o sin "de": "13 de noviembre",
    # "13 noviembre 2026". Es la fecha de emisión en los títulos de Dos30
    # ("CURVAS ESP VIERNES 13 NOVIEMBRE 2026").
    for d, mes in re.findall(r"(?<!\d)(\d{1,2})\s+(?:de\s+)?(" + "|".join(meses) + r")\b", t):
        fechas.add((int(d), meses.index(mes) + 1, year))
    # En Dos30 el "(dd/mm/yyyy)" del principio es la fecha de PUBLICACIÓN,
    # no la de emisión, así que no se tiene en cuenta.
    t_sin_publicacion = re.sub(r"\(\s*\d{1,2}/\d{1,2}/\d{2,4}\s*\)", " ", t)
    for d, m, y in re.findall(r"(?<!\d)(\d{1,2})/(\d{1,2})(?:/(\d{4}|\d{2}))?(?!\d)", t_sin_publicacion):
        anio = year if not y else (int(y) if len(y) == 4 else 2000 + int(y))
        fechas.add((int(d), int(m), anio))
    for y, m, d in re.findall(r"(?<!\d)(\d{4})-(\d{2})-(\d{2})", t):
        fechas.add((int(d), int(m), int(y)))

    validas = set()
    for d, m, y in fechas:
        try:
            validas.add(datetime(y, m, d).date())
        except ValueError:
            pass  # p. ej. "31/02": no es una fecha real, se ignora
    return validas


def fetch_audiencia_dos30(now: datetime):
    """Devuelve la última entrada de Dos30 solo si está publicada en las
    últimas 24h y su título lleva la fecha del día anterior (hora de Madrid).
    En cualquier otro caso devuelve None."""
    try:
        parsed = _parse_feed(DOS30_FEED_URL)
    except Exception as e:
        print(f"  [aviso] no se pudo leer Dos30: {e}")
        return None

    fechadas = []
    for entry in parsed.entries:
        pub = _fecha_publicacion(entry)
        if pub:
            fechadas.append((pub, entry))
    if not fechadas:
        print("  [aviso] Dos30 no tiene entradas con fecha")
        return None

    pub, ultima = max(fechadas, key=lambda x: x[0])
    titulo = ultima.get("title", "") or ""

    if now - pub > timedelta(hours=24):
        print(f"  [aviso] la última entrada de Dos30 es de hace más de 24h ({titulo!r}), no se usa")
        return None

    # Solo se descarta si el título fecha la entrada en un día distinto a
    # ayer. Si no menciona ninguna fecha, o menciona la de ayer, se acepta:
    # la publicación de las últimas 24h ya acota la entrada al día de hoy.
    ayer = now.astimezone(TZ_LOCAL).date() - timedelta(days=1)
    fechas_titulo = _fechas_en_titulo(titulo, ayer.year)
    if fechas_titulo and ayer not in fechas_titulo:
        print(f"  [aviso] el título de Dos30 fecha la entrada en otro día ({titulo!r}), no se usa")
        return None

    return {
        "feed": "Dos30 (AUDIENCIAS DE AYER)",
        "title": strip_html(titulo),
        "summary": _texto_entrada(ultima, max_chars=MATERIAL_MAX_CHARS),
        "link": ultima.get("link", "") or "",
        "published": pub,
    }


# ---------- 3. Efeméride real del día (Wikipedia) ----------

def get_efemeride(dt: datetime, max_events: int = 6) -> list:
    headers = {"User-Agent": "ResumenFeedsPodcast/1.0 (uso personal, sin fines comerciales)"}
    url = f"https://es.wikipedia.org/api/rest_v1/feed/onthisday/selected/{dt.month:02d}/{dt.day:02d}"
    try:
        resp = requests.get(url, headers=headers, timeout=15)
        resp.raise_for_status()
        events = resp.json().get("selected", [])[:max_events]
        return [
            {"year": ev.get("year"), "text": strip_html(ev.get("text", ""))}
            for ev in events if ev.get("text")
        ]
    except Exception as e:
        print(f"  [aviso] no se pudo obtener efeméride: {e}")
    return []


# ---------- 4. Normalización de texto para TTS ----------

_UNIDADES = ["", "uno", "dos", "tres", "cuatro", "cinco", "seis", "siete", "ocho", "nueve"]
_DIEZ_A_DIECINUEVE = ["diez", "once", "doce", "trece", "catorce", "quince",
                       "dieciséis", "diecisiete", "dieciocho", "diecinueve"]
_DECENAS = ["", "", "veinte", "treinta", "cuarenta", "cincuenta", "sesenta", "setenta", "ochenta", "noventa"]
# 21-29 no son "veinti" + unidad a pelo: veintidós/veintitrés/veintiséis
# llevan tilde que no sale de una concatenación simple.
_VEINTIUNO_A_VEINTINUEVE = ["veintiuno", "veintidós", "veintitrés", "veinticuatro", "veinticinco",
                            "veintiséis", "veintisiete", "veintiocho", "veintinueve"]
# Centenas SIEMPRE en masculino: se usan para leer años ("mil ochocientos
# noventa y seis"), que llevan artículo masculino implícito ("el año..."),
# y como red de seguridad genérica para cualquier otro dígito suelto que se
# cuele en el guion. 500/700/900 son irregulares (quinientos/setecientos/
# novecientos, no "cincocientos/sietecientos/nuevecientos").
_CENTENAS = ["", "ciento", "doscientos", "trescientos", "cuatrocientos", "quinientos",
             "seiscientos", "setecientos", "ochocientos", "novecientos"]


def _dos_digitos_a_palabras(n: int) -> str:
    if n < 10:
        return _UNIDADES[n]
    if n < 20:
        return _DIEZ_A_DIECINUEVE[n - 10]
    if n < 30:
        return "veinte" if n == 20 else _VEINTIUNO_A_VEINTINUEVE[n - 21]
    decena, unidad = divmod(n, 10)
    if unidad == 0:
        return _DECENAS[decena]
    return f"{_DECENAS[decena]} y {_UNIDADES[unidad]}"


def _tres_digitos_a_palabras(n: int) -> str:
    if n == 100:
        return "cien"
    centena, resto = divmod(n, 100)
    partes = []
    if centena:
        partes.append(_CENTENAS[centena])
    if resto:
        partes.append(_dos_digitos_a_palabras(resto))
    return " ".join(partes)


def numero_a_palabras(n: int) -> str:
    """Convierte un entero a su forma en palabras en español. Pensado sobre
    todo para años (de ahí las centenas siempre en masculino), pero sirve de
    red de seguridad genérica para cualquier dígito suelto que llegue hasta
    aquí: según las reglas del locutor, todo número que no sea un año se
    escribe ya en letras, así que lo que sobrevive como dígitos sueltos es
    casi siempre un año. Por encima de un millón, o en negativos, se deja el
    número tal cual en vez de arriesgar una conversión incorrecta."""
    if n == 0:
        return "cero"
    if n < 0 or n >= 1_000_000:
        return str(n)
    if n < 1000:
        return _tres_digitos_a_palabras(n)
    miles, resto = divmod(n, 1000)
    prefijo = "mil" if miles == 1 else f"{_tres_digitos_a_palabras(miles)} mil"
    if resto == 0:
        return prefijo
    return f"{prefijo} {_tres_digitos_a_palabras(resto)}"


def normalize_for_tts(text: str) -> str:
    """Red de seguridad: convierte símbolos y dígitos sueltos a palabras,
    por si el modelo deja alguno sin transcribir a texto natural.

    Los años se piden en cifras a propósito (ver SYSTEM_LOCUTOR): así se
    evita que el modelo los deletree mal él mismo (p.ej. "mil cuatrovecientos"
    en vez de "mil cuatrocientos"). Pero el sintetizador de voz (Fish Audio)
    tiene su propio conversor de cifras a palabras, y ese conversor se ha
    visto en producción leyendo centenas en femenino ("mil ochocientas
    noventa y seis" para 1896, en vez de "ochocientos"). Para no depender de
    lo que haga el TTS con un número, aquí se convierten explícitamente
    todos los dígitos sueltos a palabras ANTES de enviar el texto a Fish
    Audio, con numero_a_palabras() (que sí tiene el género correcto)."""
    text = aplicar_pronunciaciones(text)
    text = text.replace("%", " por ciento")
    text = re.sub(r"(\d)\s*€", r"\1 euros", text)
    text = text.replace("€", "euros")
    text = re.sub(r"\$\s*(\d)", r"\1 dólares", text)
    text = text.replace("&", " y ")
    text = text.replace("#", " almohadilla ")
    # Decimales en cifras ("7,4") antes que el conversor de enteros sueltos:
    # si no, "7" y "4" se convertirían por separado y la coma se quedaría
    # pegada entre las dos palabras sin pronunciarse ("siete,cuatro").
    text = re.sub(r"\b(\d+),(\d+)\b",
                  lambda m: f"{numero_a_palabras(int(m.group(1)))} coma {numero_a_palabras(int(m.group(2)))}",
                  text)
    # Cifras con puntos de millar al estilo español ("1.744.000") también
    # antes que el conversor de enteros sueltos: si no, cada tramo entre
    # puntos se convertiría por separado y los puntos se quedarían sueltos
    # sin pronunciar ("uno.setecientos cuarenta y cuatro.cero").
    text = re.sub(r"\b\d{1,3}(?:\.\d{3})+\b",
                  lambda m: numero_a_palabras(int(m.group(0).replace(".", ""))),
                  text)
    text = re.sub(r"\b\d+\b", lambda m: numero_a_palabras(int(m.group(0))), text)
    # Apócope: "uno"/"veintiuno" pierden la "o" (o cambian a "veintiún")
    # delante de "mil" o "millón/millones", tanto si vienen de
    # numero_a_palabras() como si el modelo ya los escribió en palabras
    # ("noventa y uno mil" -> "noventa y un mil", "veintiuno mil" ->
    # "veintiún mil").
    text = re.sub(r"\bveintiuno(?=\s+(?:mil|millones?)\b)", "veintiún", text)
    text = re.sub(r"\buno(?=\s+(?:mil|millones?)\b)", "un", text)
    text = re.sub(r"\s+", " ", text).strip()
    return text


# ---------- 5. Guiones con Gemini ----------

# La persona y las reglas de estilo que NO cambian de una llamada a otra van
# en la system instruction, no repetidas dentro de cada prompt: Gemini las
# respeta de forma bastante más consistente ahí que embebidas en el turno de
# usuario, y además quedan fuera del texto variable.
SYSTEM_LOCUTOR = """Eres el guionista y locutor de un podcast de noticias y actualidad en español de España.

Todo lo que escribes se va a leer EN VOZ ALTA con un sintetizador de voz, así que:

FORMATO
- Escribes prosa continua en texto plano: frases seguidas, tal y como se pronuncian.
- Un único bloque de texto corrido, sin títulos, sin viñetas, sin guiones de lista, sin asteriscos, sin markdown y sin emojis.
- Escribes SIEMPRE en español. No mezclas palabras sueltas en inglés (ni siquiera para números o cantidades: "doscientos", nunca "two hundred" ni "dos hundred"), salvo nombres propios o títulos de obras que no tengan traducción habitual.

TRATO AL OYENTE
- Hablas siempre con UNA sola persona, en segunda persona del singular: "tú", "tienes", "te cuento", "esto te interesa".

CIFRAS Y SÍMBOLOS
- Los números, porcentajes, precios y símbolos van escritos con letras, tal y como se leen: "quince por ciento", "treinta euros", "cien millones", "y" en lugar del ampersand.
- Los decimales se escriben con la palabra "coma" separada por espacios entre las dos partes: "siete coma cuatro", nunca "siete,cuatro" (coma pegada) ni en cifras ("7,4"): una coma sin la palabra "coma" no se lee en voz alta, se oye como una pausa muda.
- Los años SIEMPRE van en cifras, nunca escritos con letras: "1992", no "mil novecientos noventa y dos". Deletrear un año a mano es la fuente más habitual de números mal formados ("mil cuatrovecientos" en vez de "mil cuatrocientos"); las cifras se convierten a palabras de forma fiable más adelante, antes de generar el audio.
- Las centenas (doscientos/doscientas, trescientos/trescientas, cuatrocientos/cuatrocientas... novecientos/novecientas) concuerdan en género con lo que cuentan. Por defecto usa la forma masculina ("trescientos euros", "cuatrocientos empleados", "novecientos mil espectadores"), y solo la femenina cuando lo contado es explícitamente femenino ("trescientas personas", "novecientas páginas"). Ante la duda, masculino.

VERACIDAD
- Solo afirmas aquello que aparezca de forma explícita en los datos que te llegan en cada encargo.
- Cuando un dato no está en esos materiales, lo omites y continúas con el resto: prefieres contar menos cosas que rellenar un hueco.
- No deduzcas causas, consecuencias, comparaciones ni relaciones entre noticias que la fuente no diga explícitamente.
- Si el material presenta algo como rumor, filtración, previsión o acusación no confirmada, no lo presentes como hecho: usa "según", "apunta", "podría" o la fórmula con la que lo matice la fuente.
- No uses adjetivos interpretativos o sensacionalistas ("trágico", "arrasó", "conmovió profundamente" y similares) salvo que aparezcan en el material; cuenta el hecho con un tono neutro.
- No atribuyas declaraciones ni intenciones que no aparezcan recogidas en el material.
- No inventes títulos, fechas, cifras, nombres ni detalles que no aparezcan explícitos en el material. Si falta un dato (por ejemplo, el título de una obra o una fecha), omítelo; no lo completes de memoria ni lo deduzcas.
- No fundas dos hechos o fechas distintos del mismo material en uno solo ni presentes un anuncio, avance o teaser como si fuera el hecho posterior.
- No amplíes periodos, cantidades, modelos, versiones ni plurales: si la fuente habla de una serie, de un periodo concreto o de un modelo concreto, no lo presentes como varios, como un periodo mayor o como otro modelo.
- Si la fuente menciona críticas, protestas, aclaraciones, acusaciones o riesgos relevantes para entender la noticia, no los ocultes: menciónalos brevemente y con atribución, con el mismo tono neutro.
- La fuente directa es el medio del material. Si ese medio cita a otro, dilo explícitamente ("según X, que cita a Y"); no atribuyas a un medio algo que no ha publicado ni presentes valoraciones o citas como hechos objetivos."""


SYSTEM_VERIFICADOR = SYSTEM_LOCUTOR + """

TAREA DE VERIFICACIÓN
No escribes un guion nuevo: revisas un borrador existente contra los materiales originales que se te dan en el encargo.

- Comprueba cada afirmación del borrador contra los materiales y corrige o elimina lo que no esté respaldado.
- Corrige títulos, fechas, cifras, nombres, alcances, plurales o atribuciones imprecisas.
- Si el borrador omite un matiz crítico que sí aparece en los materiales y cambia el sentido, añádelo brevemente y con atribución.
- No añadas información que no esté en los materiales.
- Conserva la extensión aproximada, el arranque, el cierre, el tono y el formato hablado del borrador; no metas saludos, presentaciones, despedidas ni markdown.
- Si no hay nada que corregir, devuelve el borrador tal cual.

Devuelve únicamente el texto final revisado, sin explicaciones ni avisos."""

SYSTEM_META = """Eres el editor de un podcast de noticias y actualidad en español de España.

Redactas el titular y la descripción del episodio a partir del guion que se te entrega.
Escribes en español natural, sin markdown, y ciñéndote exclusivamente a lo que el guion dice."""


def _tope_tokens(word_budget: int) -> int:
    """Tope real de tokens de salida a partir del presupuesto de palabras.

    El presupuesto por sí solo es una sugerencia que ningún modelo sabe
    contar; esto es el freno de emergencia que impide que un segmento se
    desmadre. Se deja margen holgado (en español un token va por debajo de
    una palabra) para que el corte, si llega, caiga después del contenido
    útil y lo recorte `recortar_a_frase_completa`.
    """
    return int(word_budget * 2.6) + 300


def build_intro_script(dt: datetime, efemerides: list, client, claude_client=None) -> str:
    # El día de la semana se calcula aquí y se le da hecho al modelo: si no
    # se le da, el modelo lo "adivina" por su cuenta y puede acertar el día
    # y mes pero fallar el día de la semana (visto en producción: dijo
    # "jueves" en una fecha que era sábado).
    fecha_natural = f"{DIAS_ES[dt.weekday()]} {dt.day} de {MESES_ES[dt.month - 1]}"
    if efemerides:
        opciones = "\n".join(f"- Año {e['year']}: {e['text']}" for e in efemerides)
        efemeride_txt = f"""Efemérides reales de hoy — elige UNA sola, la que te parezca más
interesante o llamativa PARA UNA AUDIENCIA DE ESPAÑA, y cuéntala con tus
propias palabras de forma natural:

{opciones}

La efeméride que menciones tiene que ser una de esta lista, y mencionas
exactamente una."""
    else:
        efemeride_txt = "Hoy no hay efeméride: da los buenos días, di la fecha y termina ahí."

    prompt = f"""{efemeride_txt}

ENCARGO
Escribe la introducción hablada del episodio de hoy.

- Empieza saludando con "Buenos días" y di que hoy es {fecha_natural}, exactamente así (día de la
  semana, día del mes y mes): no calcules ni cambies el día de la semana, usa el que se te da aquí.
  Esta frase de la fecha NO lleva ningún año: ni el actual ni el de la efeméride.
- Si hay efeméride, enlázala con una frase que deje claro que su año es DISTINTO al de hoy, del tipo
  "Tal día como hoy, en el año {{año}}..." o "Hace [n] años, un día como hoy...": el año de la
  efeméride va siempre dentro de esa frase de enlace, nunca pegado a la fecha de hoy como si fuera
  la misma frase. Mal: "hoy es miércoles doce de agosto de dos mil". Bien: "hoy es miércoles doce de
  agosto. Tal día como hoy, en el año dos mil, ...".
- Extensión: de dos a cuatro frases en total.
- Los únicos datos históricos que puedes dar son los de la lista de arriba.
- Termina justo después del saludo/efeméride, sin ninguna despedida ni
  cierre ("que tengas un buen día", "nos vemos", "hasta luego"...): esto es
  solo la apertura del episodio, no el final, así que no se dice adiós
  todavía.

Responde solo con el texto de la introducción."""
    text, _ = generate_script(client, claude_client, prompt, system_instruction=SYSTEM_LOCUTOR,
                              max_output_tokens=400)
    text = limpiar_texto_guion(text)
    text = recortar_a_frase_completa(text)
    registrar_avisos_linter(
        validar_texto_guion(text, permitir_saludo=True), "introducción")
    return normalize_for_tts(text)


def recortar_a_frase_completa(texto: str) -> str:
    """Si el texto termina a media frase, recorta hasta el último punto,
    exclamación o interrogación completo, para no dejar pasar nunca una
    idea a medias al audio.

    Se llama SIEMPRE (no solo cuando la API marca truncado), así que un
    punto final seguido de espacio (`\\s`) no basta: la respuesta de la API
    normalmente termina justo en el punto, sin espacio de sobra detrás. Por
    eso el final de frase también cuenta como válido si el punto está al
    final de la cadena (`$`), no solo si le sigue un espacio.

    Si no hay NINGUNA frase completa (el corte llegó dentro de la primera
    frase), no hay nada seguro que devolver: se descarta todo y se
    devuelve cadena vacía, en vez de dejar pasar un fragmento a media
    palabra (visto en producción: una sección se cortaba en mitad de una
    palabra porque este caso no estaba cubierto)."""
    texto = texto.rstrip()
    finales = [m.end() for m in re.finditer(r"[\.\!\?](?=\s|$)", texto)]
    if not finales:
        return ""
    ultimo = finales[-1]
    # Si el texto ya termina justo en una frase completa (con poco margen
    # de diferencia), no tocamos nada.
    if len(texto) - ultimo <= 2:
        return texto
    return texto[:ultimo].strip()


_CONECTORES_REPETIBLES = (
    "cambiando de tercio", "en la misma línea", "por otro lado",
    "en otro orden de cosas", "para terminar", "por su parte",
    "siguiendo con", "en cuanto a", "en relación con",
)
_ABREVIATURAS = {
    "etc", "sr", "sra", "srta", "dr", "dra", "ud", "uds", "num", "núm",
    "art", "avda", "av", "vs", "p", "ej", "cc", "aa", "sl", "sa",
}


def contar_palabras(texto: str) -> int:
    return len(re.findall(r"[A-Za-zÁÉÍÓÚÜÑáéíóúüñ0-9]+", texto or ""))


def _token_antes(texto: str, pos: int) -> str:
    encontrado = re.search(r"([A-Za-zÁÉÍÓÚÜÑáéíóúüñ.]+)$", texto[:pos])
    return encontrado.group(1) if encontrado else ""


def _es_token_abreviado(token: str) -> bool:
    if token.lower().strip(".") in _ABREVIATURAS:
        return True
    if "." in token and token.replace(".", "").isupper():
        return True
    return len(token) > 1 and token.isupper()


def contar_frases(texto: str) -> int:
    """Cuenta frases terminadas, ignorando abreviaturas y siglas."""
    texto = (texto or "").strip()
    if not texto:
        return 0
    finales = [
        m.end() for m in re.finditer(r"[.!?…]+(?=\s|$)", texto)
        if not _es_token_abreviado(_token_antes(texto, m.start()))
    ]
    if not finales:
        return 1
    frases = len(finales)
    if texto[finales[-1]:].strip():
        frases += 1
    return frases


def _capitalizar_tras_puntuacion(texto: str) -> str:
    def reemplazo(m):
        signo, espacio, letra = m.groups()
        token = _token_antes(texto, m.start())
        es_abreviatura = token.lower().strip(".") in _ABREVIATURAS
        es_siglas = (
            ("." in token and token.replace(".", "").isupper())
            or (len(token) > 1 and token.isupper())
        )
        if es_siglas:
            return signo + espacio + letra
        if es_abreviatura:
            return signo + (espacio or " ") + letra
        if letra.islower():
            letra = letra.upper()
        return signo + " " + letra

    return re.sub(r"([.!?…]+)(\s*)([A-Za-zÁÉÍÓÚÜÑáéíóúüñ])", reemplazo, texto)


def limpiar_texto_guion(texto: str) -> str:
    """Limpieza determinista y barata del texto antes de pasarlo al TTS.

    No corrige contenido ni llama al modelo: quita markdown, enlaces, URLs y
    emojis, normaliza espacios y arregla mayúsculas y puntuación mecánicas.
    """
    texto = texto or ""
    texto = re.sub(r"!?\[([^\]]*)\]\([^)]+\)", r"\1", texto)
    texto = re.sub(r"(?i)\b(?:https?://|www\.)\S+", "", texto)
    texto = re.sub(r"(?m)^\s{0,3}#{1,6}\s*", "", texto)
    texto = re.sub(r"(?m)^\s{0,3}(?:[-*+•]|\d+[.)])\s+", "", texto)
    texto = re.sub(r"[*`]+", "", texto)
    texto = re.sub(r"__([^_]+)__", r"\1", texto)
    texto = re.sub(r"[\U0001F000-\U0001FAFF\u2600-\u27BF\uFE0F]", "", texto)
    texto = re.sub(r"\s+", " ", texto).strip()
    texto = re.sub(r"\s+([,.;:!?…])", r"\1", texto)
    texto = re.sub(r"([,;:])([A-Za-zÁÉÍÓÚÜÑáéíóúüñ])", r"\1 \2", texto)
    texto = _capitalizar_tras_puntuacion(texto)
    if texto and texto[0].islower():
        texto = texto[0].upper() + texto[1:]
    return texto.strip()


def validar_texto_guion(texto: str, word_budget: int = None,
                        permitir_saludo: bool = False,
                        permitir_despedida: bool = False) -> list:
    """Devuelve avisos de formato/estilo; nunca bloquea ni reescribe."""
    avisos = []
    texto = (texto or "").strip()
    if not texto:
        return ["texto vacío"]
    if re.search(r"(\*\*|__|`|\n\s*#|^\s*[-*+•]\s)", texto, re.M):
        avisos.append("restos de markdown")
    if re.search(r"(?i)https?://|www\.", texto):
        avisos.append("URL en el texto")
    if not permitir_saludo and re.match(
            r"(?i)(hola|buenos días|buenas tardes|buenas noches|bienvenid[oa]s?)\b", texto):
        avisos.append("empieza con saludo")
    if not permitir_despedida and re.search(
            r"(?i)(que tengas (un )?(buen|gran) (día|tarde|noche)|nos vemos|"
            r"hasta luego|hasta mañana|hasta pronto|un saludo)\s*[.!?…]*$", texto):
        avisos.append("termina con despedida")
    minuscula = texto.lower()
    for conector in _CONECTORES_REPETIBLES:
        veces = len(re.findall(re.escape(conector), minuscula))
        if veces > 1:
            avisos.append(f"conector repetido '{conector}' ({veces} veces)")
    if re.search(r"\s+[,.;:!?…]", texto):
        avisos.append("espacio antes de puntuación")
    if re.search(r"[.!?…][a-záéíóúüñ]", texto):
        avisos.append("falta espacio tras puntuación")
    if re.search(r"[,;:][A-Za-zÁÉÍÓÚÜÑáéíóúüñ]", texto):
        avisos.append("falta espacio tras coma o dos puntos")
    if texto[0].islower():
        avisos.append("empieza en minúscula")
    if not re.search(r"[.!?…][\"'»”)]*$", texto):
        avisos.append("no termina en frase completa")
    if word_budget:
        palabras = contar_palabras(texto)
        if palabras < int(word_budget * 0.5):
            avisos.append(f"corto: {palabras} palabras para ~{word_budget}")
        elif palabras > int(word_budget * 1.4):
            avisos.append(f"largo: {palabras} palabras para ~{word_budget}")
    return avisos


def registrar_avisos_linter(avisos: list, etiqueta: str):
    if avisos:
        print(f"  [aviso] linter '{etiqueta}': " + "; ".join(avisos))


def verificar_segmento(texto: str, material: str, etiqueta: str,
                       word_budget: int, client, claude_client=None) -> str:
    """Pase de verificación factual de un segmento contra sus materiales.

    Devuelve el texto corregido por el modelo o, ante cualquier fallo o
    salida sospechosa (vacía, truncada, demasiado corta o larga), el
    borrador original intacto para no romper el episodio.
    """
    if not (texto or "").strip():
        return texto

    prompt = f"""Revisa este borrador ({etiqueta}) contra sus materiales originales.

MATERIALES ORIGINALES
{material}

BORRADOR
{texto}

ENCARGO
Comprueba cada afirmación del borrador contra los materiales y corrige solo
lo que no esté respaldado o sea impreciso:
- títulos, fechas, cifras, nombres, modelos, versiones, periodos o plurales
  que no coincidan con los materiales o los amplíen;
- hechos o fechas distintos que el borrador mezcle como si fueran uno;
- atribuciones al medio equivocado o a un medio que solo aparece citado por
  otro;
- valoraciones, opiniones o citas presentadas como hechos objetivos;
- críticas, protestas, aclaraciones, acusaciones o riesgos relevantes que la
  fuente destaque y el borrador oculte o edulcore.
Si el borrador omite un matiz crítico que sí está en los materiales, añádelo
brevemente y con atribución. No añadas ninguna información que no esté en los
materiales. Conserva la extensión aproximada del borrador (unas {word_budget}
palabras), el arranque, el cierre, el tono y el formato hablado; no metas
saludos, presentaciones, despedidas ni markdown. Si no hay nada que corregir,
devuelve el borrador tal cual.

Devuelve únicamente el texto final revisado, sin explicaciones ni avisos."""

    try:
        revisado, truncado = generate_script(
            client, claude_client, prompt,
            system_instruction=SYSTEM_VERIFICADOR,
            max_output_tokens=_tope_tokens(word_budget),
        )
    except Exception as e:
        print(f"  [aviso] verificación '{etiqueta}' falló ({str(e)[:120]}); "
              f"se usa el borrador sin revisar")
        return texto

    if truncado:
        print(f"  [aviso] verificación '{etiqueta}' se quedó sin espacio de tokens; "
              f"se usa el borrador sin revisar")
        return texto

    revisado = recortar_a_frase_completa(limpiar_texto_guion(revisado))
    if not revisado.strip():
        print(f"  [aviso] verificación '{etiqueta}' devolvió texto vacío; "
              f"se usa el borrador sin revisar")
        return texto

    palabras_borrador = contar_palabras(texto)
    palabras_revisado = contar_palabras(revisado)
    minimo = max(1, int(palabras_borrador * 0.6))
    maximo = int(word_budget * 1.4)
    if palabras_revisado < minimo or palabras_revisado > maximo:
        print(f"  [aviso] verificación '{etiqueta}' devolvió {palabras_revisado} palabras "
              f"(borrador: {palabras_borrador}, presupuesto: {word_budget}); "
              f"se usa el borrador sin revisar")
        return texto

    if revisado != texto:
        print(f"  [info] verificación '{etiqueta}': se aplican correcciones")
    return revisado


# Muestra de tono y formato. Gemini aprende más de un ejemplo que de otra
# viñeta de reglas: aquí ve de un vistazo la prosa corrida, la fuente citada
# dentro de la frase, las cifras con letras y el enlace entre dos temas
# relacionados. El contenido es inventado a propósito para que no pueda
# colarse en el guion real.
EJEMPLO_SEGMENTO = """El Confidencial cuenta que la compañía cerrará su planta de Vitoria a final de año, con unos cuatrocientos empleos afectados; la dirección lo achaca a la caída de pedidos, aunque el comité de empresa lo discute y ya ha convocado paros para la semana que viene. Con esto enlaza otra historia que publica Expansión: el sector encadena tres trimestres de descensos y las previsiones para el año que viene tampoco invitan al optimismo."""


def build_audiencia_dos30_segment(entry: dict, dt: datetime, client, claude_client=None,
                                  verify: bool = True) -> str:
    """Resume la publicación de Dos30 con las audiencias de ayer. Va en su
    propia llamada para poder cerrarla siempre con Directo al Grano y Y ahora
    Sonsoles, y dejar después el paso fijo a las noticias de televisión."""
    if not entry:
        return ""

    pub = entry.get("published")
    fecha = "fecha desconocida"
    if pub:
        local = pub.astimezone(TZ_LOCAL)
        fecha = f"{DIAS_ES[local.weekday()]} {local.day} de {MESES_ES[local.month - 1]}"

    material = f"- {entry.get('title', '')} (publicado el {fecha}): {entry.get('summary', '')}"
    prompt = f"""Sección de televisión del episodio de hoy: resumen de las audiencias de ayer publicadas por Dos30.

MATERIAL (título, fecha de publicación y resumen):
{material}

ENCARGO
Escribe el segmento hablado con las audiencias de ayer, en unas 250 palabras.
Primero resume todo el contenido del material: liderazgos, cadenas, bloques,
programas destacados y sus cifras. Después cierra el segmento mencionando los
datos de Directo al Grano y de Y ahora Sonsoles, pero solo si aparecen en el
material; si no aparecen, no los menciones.

REGLAS
- Cita solo cifras (share o espectadores) que aparezcan escritas literalmente en el material. No inventes, no redondees y no deduzcas ninguna.
- La transición que suena justo antes ya ha anunciado la sección y de qué
  fuente vienen los datos. No vuelvas a nombrar Dos30 ni a dar la fecha
  de emisión, y no anuncies lo que vas a contar: empieza directamente con
  el dato principal.
- Puedes referirte a los datos como "de ayer".
- El cierre con Directo al Grano y Y ahora Sonsoles va al final, después de todo el resumen.
- Sin saludos, sin despedida y sin nombrar la sección.
- Frases completas y sin markdown.

Responde solo con el texto del segmento."""

    text, truncated = generate_script(
        client, claude_client, prompt,
        system_instruction=SYSTEM_LOCUTOR,
        max_output_tokens=_tope_tokens(250),
    )
    text = limpiar_texto_guion(text)
    text_recortado = recortar_a_frase_completa(text)
    if text_recortado != text:
        motivo = "se quedó sin espacio de tokens" if truncated else "terminó a media frase"
        print(f"  [aviso] el resumen de Dos30 {motivo}, se recorta a la última frase completa")
    if verify:
        text_recortado = verificar_segmento(
            text_recortado, material, "Dos30", 250, client,
            claude_client=claude_client)
    registrar_avisos_linter(
        validar_texto_guion(text_recortado, word_budget=250), "Dos30")
    return normalize_for_tts(text_recortado)


def build_folder_segment(folder_name: str, entries: list, client, word_budget: int,
                          dt: datetime = None, claude_client=None,
                          verify: bool = True) -> str:
    if not entries:
        return ""

    ref_dt_articulos = dt or datetime.now(timezone.utc)

    def _fecha_articulo(e):
        pub = e.get("published")
        if not pub:
            return "fecha desconocida"
        horas = max(0, int((ref_dt_articulos - pub).total_seconds() // 3600))
        return f"{DIAS_ES[pub.weekday()]} {pub.day} de {MESES_ES[pub.month - 1]} (hace {horas}h)"

    # La fecha de cada artículo va en los materiales para que el modelo
    # pueda razonar sobre si un dato sigue vigente o es un resto de días
    # atrás (ver instrucción específica de TV más abajo).
    articles_text = "\n\n".join(
        f"- {e['title']} ({e['feed']}, publicado el {_fecha_articulo(e)}): {e['summary']}"
        for e in entries
    )

    # Aproximadamente cuántas noticias caben en el presupuesto. Es un ancla
    # mucho más fiable que la cifra de palabras: el modelo no sabe contar
    # palabras, pero sí sabe contar noticias y frases.
    n_noticias = max(1, min(8, round(word_budget / 80)))
    palabras_por_noticia = max(40, round(word_budget / n_noticias))

    instruccion_especifica = ""
    # OJO: la carpeta se llama "TELEVISIÓN" en SECTION_MUSIC. Comparar contra
    # "TV" a secas hacía que este bloque no se aplicara nunca.
    if folder_name.strip().upper() in {"TV", "TELEVISIÓN", "TELEVISION"}:
        # Este segmento solo recibe noticias de televisión: el resumen de
        # audiencias de Dos30 tiene su propia llamada (ver
        # build_audiencia_dos30_segment) y se une en main().
        instruccion_especifica = """
PRIORIDADES DE ESTA SECCIÓN
- Empieza directamente con la noticia más relevante de televisión.
- No cites cifras de audiencia, share ni espectadores.
"""

    encabezado_seccion = "Sección del episodio de hoy"
    if folder_name.strip().upper() in {"NOTICIAS DE INTERNET", "HERRAMIENTAS ONLINE"}:
        encabezado_seccion = "Sección de la edición de esta semana"

    prompt = f"""{encabezado_seccion}: "{folder_name}"

MATERIALES DISPONIBLES (título, fuente y resumen). Hay bastantes más de los
que caben en el tiempo asignado, y esa es la idea: sobran a propósito.

{articles_text}

ENCARGO
Escribe el segmento hablado de esta sección.

SELECCIÓN
- Quédate con las {n_noticias} noticias (arriba o abajo, según den de sí) que
  más le importen al oyente por relevancia, no por ser las más recientes.
- Descarta sin miramientos lo menor, lo repetido y lo de relleno: el resto de
  artículos se quedan fuera y no pasa nada.
- Si hay menos noticias de las indicadas, usa todas las disponibles que
  merezcan la pena.
- Si dos artículos cuentan la misma noticia, cuéntala una sola vez y cita
  ambas fuentes; no la repitas como si fueran dos asuntos distintos.
- Agrupa los temas relacionados y enlázalos entre sí, de forma que el segmento
  se escuche como un relato y no como una lista leída una por una.
- Los enlaces entre noticias ("siguiendo en España", "en la misma línea",
  "por otro lado"...) tienen que ser ciertos: usa "siguiendo en España" solo
  si la noticia que sigue ocurre de verdad en España, y así con cualquier
  otro enlace de lugar o tema. Si dos noticias seguidas no comparten ese
  hilo, engánchalas con una transición neutra o cambia de frase, pero nunca
  con un enlace que contradiga el contenido real.
- No uses conectores que impliquen causa, consecuencia, oposición o
  comparación ("a pesar de", "lo que supone", "en una línea muy cercana" y
  similares) si la fuente no establece esa relación; ante la duda, usa una
  transición neutra ("En otro orden", "Por su parte", "Cambiando de tema").
- Varía los conectores entre noticias: no repitas la misma fórmula
  ("cambiando de tercio" u otra) más de una vez dentro de este segmento.
- Cuando varias noticias hablen de personas (artistas, famosos, deportistas),
  coloca primero a las más conocidas por el público general y deja para el
  final a los perfiles emergentes o menos reconocibles, que además son los
  primeros candidatos a caerse si falta espacio.

EXTENSIÓN
- Alrededor de {word_budget} palabras en total, unas {palabras_por_noticia}
  palabras por noticia: entre dos y cuatro frases por noticia según el espacio.
- Si ves que se te va de las manos, quita una noticia entera antes que alargar
  las frases.
- Cierra siempre con una frase terminada. Terminar antes de lo previsto con
  una idea completa es mejor resultado que llegar al límite a mitad de una.

ARRANQUE Y CIERRE
- La transición que suena justo antes ya ha anunciado la sección: tu primera
  palabra forma parte ya de la primera noticia, sin saludos, sin
  presentaciones y sin nombrar la sección.
- Termina también en la última noticia, sin despedida.

FUENTES
- Cada noticia lleva su fuente dicha dentro de la frase, de forma natural:
  "según publica El País...", "The Verge cuenta que...". No queda ninguna
  noticia sin decir de dónde sale.
{instruccion_especifica}
EJEMPLO DE TONO Y FORMATO
El contenido de este ejemplo es inventado y no tiene ninguna relación con las
noticias de hoy; fíjate únicamente en la forma:

{EJEMPLO_SEGMENTO}

Responde solo con el texto del segmento."""

    text, truncated = generate_script(
        client, claude_client, prompt,
        system_instruction=SYSTEM_LOCUTOR,
        max_output_tokens=_tope_tokens(word_budget),
    )
    # Se recorta SIEMPRE a la última frase completa, no solo cuando la API
    # marca `truncated`: esa marca puede no llegar aunque el texto quede
    # incompleto, y recortar_a_frase_completa() es un no-op sobre un texto
    # que ya termina bien, así que no hay coste en aplicarlo siempre.
    text = limpiar_texto_guion(text)
    text_recortado = recortar_a_frase_completa(text)
    if text_recortado != text:
        motivo = "se quedó sin espacio de tokens" if truncated else "terminó a media frase"
        print(f"  [aviso] el segmento '{folder_name}' {motivo}, se recorta a la última frase completa")
    if verify:
        text_recortado = verificar_segmento(
            text_recortado, articles_text, f"segmento '{folder_name}'",
            word_budget, client, claude_client=claude_client)
    registrar_avisos_linter(
        validar_texto_guion(text_recortado, word_budget=word_budget),
        f"segmento '{folder_name}'",
    )
    return normalize_for_tts(text_recortado)


# Contrato de la respuesta: con la salida estructurada nativa el JSON llega
# válido por construcción, así que ni hace falta pedirlo con palabras ni
# rescatarlo con una expresión regular.
if types is not None:
    ESQUEMA_META = types.Schema(
        type=types.Type.OBJECT,
        properties={
            "titular": types.Schema(
                type=types.Type.STRING,
                description="Titular llamativo y breve, de seis a diez palabras, sobre lo más interesante del episodio.",
            ),
            "descripcion": types.Schema(
                type=types.Type.STRING,
                description="Resumen de lo más llamativo del episodio, máximo tres frases, sin markdown.",
            ),
        },
        required=["titular", "descripcion"],
    )
else:
    ESQUEMA_META = None


def validar_meta_episodio(data):
    """Valida titular y descripción; devuelve (meta, lista_de_errores)."""
    errores = []
    if not isinstance(data, dict):
        return {}, ["la respuesta no es un objeto JSON"]
    resultado = {}
    for campo in ("titular", "descripcion"):
        valor = data.get(campo)
        if not isinstance(valor, str) or not valor.strip():
            errores.append(f"{campo} ausente o vacío")
            continue
        if re.search(r"(\*\*|__|`|^\s*[-*+•]\s|https?://|www\.)", valor, re.M | re.I):
            errores.append(f"{campo} contiene markdown o URL")
            continue
        resultado[campo] = limpiar_texto_guion(valor)
    if "titular" in resultado:
        palabras = contar_palabras(resultado["titular"])
        if not 6 <= palabras <= 10:
            errores.append(f"titular con {palabras} palabras (se esperaban 6-10)")
    if "descripcion" in resultado:
        frases = contar_frases(resultado["descripcion"])
        if frases == 0 or frases > 3:
            errores.append(f"descripción con {frases} frases (máximo 3)")
    if errores:
        return {}, errores
    return resultado, []


def build_title_and_description(date_str: str, guion_final: str, client, claude_client=None) -> dict:
    prompt = f"""Este es el guion COMPLETO y DEFINITIVO del episodio de hoy ({date_str})
de un podcast de resumen de noticias — es exactamente lo que se va a leer en
voz alta, palabra por palabra:

---
{guion_final}
---

ENCARGO
Escribe el titular y la descripción de este episodio:
- "titular": llamativo y breve, de seis a diez palabras, sobre lo más
  interesante de lo que se cuenta hoy.
- "descripcion": lo más llamativo del episodio en un máximo de tres frases.

REGLA MÁS IMPORTANTE: el titular y la descripción se construyen únicamente con
cosas que aparezcan literalmente en el guion de arriba. Cualquier noticia,
dato o nombre que no esté en ese texto se queda fuera, por relevante que te
parezca o por bien que lo conozcas por otra vía. Ante la duda de si algo se
cuenta o no en el guion, se queda fuera.

Devuelve ÚNICAMENTE un JSON válido (sin texto adicional antes ni después, sin
markdown, sin bloques de código) con esta forma exacta:
{{"titular": "...", "descripcion": "..."}}"""

    try:
        raw, _ = generate_script(client, claude_client, prompt, system_instruction=SYSTEM_META,
                                 max_output_tokens=600, response_schema=ESQUEMA_META)
        data = json.loads(raw)
        meta, errores = validar_meta_episodio(data)
        if errores:
            raise ValueError("; ".join(errores))
        return meta
    except Exception as e:
        # Antes este fallo degradaba en silencio; ahora al menos queda en el log.
        print(f"  [aviso] no se pudo generar título/descripción ({e}); se usa el texto por defecto")
        return {"titular": "Resumen del día", "descripcion": "Resumen de noticias del día."}


# ---------- 6. Texto -> Audio con Fish Audio ----------

def text_to_speech_fish(text: str, out_path: Path, api_key: str,
                         model: str = "s2.1-pro-free", reference_id: str = None):
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
        "model": model,
    }
    payload = {
        "text": text,
        "format": "mp3",
        "temperature": 0.5,
        "top_p": 0.5,
        "max_new_tokens": 8192,
    }
    if reference_id:
        payload["reference_id"] = reference_id

    resp = requests.post("https://api.fish.audio/v1/tts", headers=headers, json=payload, timeout=180)
    resp.raise_for_status()
    out_path.write_bytes(resp.content)


def text_to_speech_fish_con_reintentos(text: str, out_path: Path, api_key: str,
                                       model: str = "s2.1-pro-free", reference_id: str = None,
                                       etiqueta: str = "", max_intentos: int = 5):
    """Llama a Fish Audio y reintenta con espera creciente ante
    429/500/502/503/504 o errores transitorios de red. Cualquier otro error
    se propaga sin reintentar."""
    for intento in range(1, max_intentos + 1):
        try:
            text_to_speech_fish(text, out_path, api_key, model=model, reference_id=reference_id)
            return
        except requests.exceptions.HTTPError as e:
            codigo = getattr(e.response, "status_code", None)
            if codigo not in (429, 500, 502, 503, 504) or intento == max_intentos:
                raise
            espera = 10 * intento
            print(f"  [aviso] Fish Audio {codigo} en '{etiqueta}', reintento {intento}/{max_intentos - 1} en {espera}s")
            time.sleep(espera)
        except (requests.exceptions.ConnectionError, requests.exceptions.Timeout) as e:
            if intento == max_intentos:
                raise
            espera = 10 * intento
            print(f"  [aviso] Fish Audio {type(e).__name__} en '{etiqueta}', "
                  f"reintento {intento}/{max_intentos - 1} en {espera}s")
            time.sleep(espera)


@functools.lru_cache(maxsize=64)
def _duracion_cached(path_str: str, mtime_ns: int, size: int) -> float:
    result = subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries", "format=duration",
         "-of", "default=noprint_wrappers=1:nokey=1", path_str],
        capture_output=True, text=True,
    )
    if result.returncode != 0:
        print(f"  [error] falló ffprobe sobre {path_str}: {result.stderr.strip()[:2000]}")
        result.check_returncode()
    return float(result.stdout.strip())


def get_duration_seconds(mp3_path: Path) -> float:
    p = Path(mp3_path)
    st = p.stat()
    return _duracion_cached(str(p), st.st_mtime_ns, st.st_size)


def _loudnorm_pass(in_path: Path, out_path: Path, target_lufs: float, true_peak: float):
    """Una única pasada de ffmpeg `loudnorm` (medición y corrección en el
    mismo paso, sin dos pasadas): de sobra para un pipeline desatendido que
    ya se ajusta a oído, número a número, tras cada episodio real."""
    cmd = ["ffmpeg", "-y", "-i", str(in_path), "-af",
           f"loudnorm=I={target_lufs}:TP={true_peak}:LRA=7",
           "-c:a", "libmp3lame", "-b:a", AUDIO_BITRATE, str(out_path)]
    ejecutar_comando(cmd)


def normalize_voice_audio(in_path: Path, out_path: Path):
    """Normaliza una locución (intro o sección) a VOICE_REF_LUFS antes de
    que llegue a mix_section_audio()/concatenate_segments(): da a todos los
    tramos hablados del episodio el mismo suelo de volumen, aunque Fish
    Audio los devuelva con niveles naturales distintos."""
    _loudnorm_pass(in_path, out_path, VOICE_REF_LUFS, true_peak=-1.5)


def normalize_jingle_audio(in_path: Path, out_path: Path):
    """Normaliza cabecera/cierre a MUSIC_REF_LUFS, el mismo nivel al que se
    normaliza el golpe de entrada de la música de cada sección: cabecera y
    cierre dejan de ser una excepción más alta que el resto del episodio."""
    _loudnorm_pass(in_path, out_path, MUSIC_REF_LUFS, true_peak=-2.0)


def concatenate_segments(segment_paths: list, out_path: Path, master_lufs: float = None):
    inputs = []
    for p in segment_paths:
        inputs += ["-i", str(p)]
    n = len(segment_paths)
    # Cada segmento pasa por aformat antes del concat: los segmentos hablados
    # (Fish Audio) y los mp3 de música/jingles suministrados aparte pueden
    # venir con sample rate o número de canales distintos, y el filtro
    # `concat` exige que todas las entradas compartan formato.
    normalize = "".join(
        f"[{i}:a:0]aformat=sample_rates=44100:channel_layouts=stereo[a{i}];" for i in range(n)
    )
    concat_inputs = "".join(f"[a{i}]" for i in range(n))
    filter_complex = normalize + f"{concat_inputs}concat=n={n}:v=0:a=1"
    if master_lufs is not None:
        # Última pasada sobre el episodio ya completo: compensa la deriva de
        # las normalizaciones por tramo y garantiza el suelo de volumen final.
        filter_complex += (
            f",loudnorm=I={master_lufs}:TP={FINAL_MASTER_TP}:LRA={FINAL_MASTER_LRA}"
        )
    filter_complex += "[out]"
    cmd = ["ffmpeg", "-y", *inputs, "-filter_complex", filter_complex,
           "-map", "[out]", "-ar", "44100",
           "-c:a", "libmp3lame", "-b:a", AUDIO_BITRATE, str(out_path)]
    ejecutar_comando(cmd)


def db_to_amplitude(db: float) -> float:
    return 10 ** (db / 20)


def build_music_envelope_expr(voice_duration: float) -> str:
    """Expresión ffmpeg (filtro `volume`, eval=frame) que dibuja la
    envolvente de la música de fondo de una sección, en amplitud RELATIVA al
    nivel ya normalizado por `loudnorm` (1.0 = MUSIC_REF_LUFS, el volumen del
    golpe de entrada): entra YA sonando al nivel de fondo (nunca en silencio
    absoluto, para no dejar un hueco muerto justo tras la sección anterior),
    sube rápido al golpe de entrada, y baja al nivel de fondo de forma
    progresiva empezando un poco antes de que arranque la voz y terminando
    un poco después (se solapan, en vez de cortar en seco antes de la
    locución), se mantiene baja mientras se habla, y se desvanece a silencio
    en una cola corta al terminar la sección."""
    fade_in_end = MUSIC_FADE_IN_SEC
    duck_end = MUSIC_PRE_ROLL_SEC + MUSIC_DUCK_OVERLAP_SEC
    duck_start = duck_end - MUSIC_DUCK_FADE_SEC
    voice_end = MUSIC_PRE_ROLL_SEC + voice_duration
    tail_end = voice_end + MUSIC_TAIL_SEC
    bg = db_to_amplitude(-MUSIC_DUCK_DB)
    return (
        f"if(lt(t,{fade_in_end}),{bg}+(t/{fade_in_end})*(1.0-{bg}),"
        f"if(lt(t,{duck_start}),1.0,"
        f"if(lt(t,{duck_end}),1.0-(t-{duck_start})/{MUSIC_DUCK_FADE_SEC}*(1.0-{bg}),"
        f"if(lt(t,{voice_end}),{bg},"
        f"if(lt(t,{tail_end}),{bg}*(1-(t-{voice_end})/{MUSIC_TAIL_SEC}),0)))))"
    )


def mix_section_audio(voice_path: Path, music_path: Path, out_path: Path):
    """Mezcla la voz de una sección con su música de fondo: pre-roll musical
    antes de la voz, música baja bajo la locución, fade out al terminar."""
    voice_duration = get_duration_seconds(voice_path)
    total_len = MUSIC_PRE_ROLL_SEC + voice_duration + MUSIC_TAIL_SEC
    envelope = build_music_envelope_expr(voice_duration)
    pre_roll_ms = int(round(MUSIC_PRE_ROLL_SEC * 1000))

    filter_complex = (
        # `aloop` opera sobre las muestras ya decodificadas (bucle continuo,
        # sin reabrir el contenedor mp3 en cada vuelta) y `acompressor` nivela
        # los pasajes internos más flojos de la propia música ANTES de
        # normalizar/atenuar, para que no se noten como microsilencios al
        # repetirse en cada vuelta del loop.
        f"[1:a]aloop=loop=-1:size=2147483647,atrim=0:{total_len},asetpts=PTS-STARTPTS,"
        f"aformat=sample_rates=44100:channel_layouts=stereo,"
        f"{MUSIC_COMPRESSOR},"
        f"loudnorm=I={MUSIC_REF_LUFS}:TP=-2:LRA=7,"
        f"volume=eval=frame:volume='{envelope}'[music];"
        f"[0:a]aformat=sample_rates=44100:channel_layouts=stereo,"
        f"adelay={pre_roll_ms}|{pre_roll_ms}[voice];"
        f"[music][voice]amix=inputs=2:duration=longest:normalize=0[out]"
    )
    cmd = [
        "ffmpeg", "-y",
        "-i", str(voice_path),
        "-i", str(music_path),
        "-filter_complex", filter_complex,
        "-map", "[out]", "-t", str(total_len),
        "-c:a", "libmp3lame", "-b:a", AUDIO_BITRATE, str(out_path),
    ]
    ejecutar_comando(cmd)


def crossfade_chain(paths: list, out_path: Path, crossfade_sec: float = MUSIC_CROSSFADE_SEC):
    """Encadena varios mp3 ya mezclados (voz + música) solapando ligeramente
    la música de sus bordes (pre-roll/tail, sin voz) con `acrossfade`, en vez
    de pegarlos secos con `concat`."""
    inputs = []
    for p in paths:
        inputs += ["-i", str(p)]

    fmt_parts = [
        f"[{i}:a]aformat=sample_rates=44100:channel_layouts=stereo[f{i}]" for i in range(len(paths))
    ]
    if len(paths) == 1:
        filter_complex = "[0:a]aformat=sample_rates=44100:channel_layouts=stereo[out]"
    else:
        xfade_parts = []
        prev_label = "f0"
        for i in range(1, len(paths)):
            out_label = f"xf{i}" if i < len(paths) - 1 else "out"
            xfade_parts.append(
                f"[{prev_label}][f{i}]acrossfade=d={crossfade_sec}:c1=tri:c2=tri[{out_label}]"
            )
            prev_label = out_label
        filter_complex = ";".join(fmt_parts + xfade_parts)

    cmd = ["ffmpeg", "-y", *inputs, "-filter_complex", filter_complex,
           "-map", "[out]", "-c:a", "libmp3lame", "-b:a", AUDIO_BITRATE, str(out_path)]
    ejecutar_comando(cmd)


def write_chapters(mp3_path: Path, chapters: list, metadata: dict = None):
    """chapters: lista de dicts {title, start_ms, end_ms}"""
    if ID3 is None:
        print("  [aviso] mutagen no disponible, se omiten los capítulos")
        return
    try:
        tags = ID3(str(mp3_path))
    except ID3NoHeaderError:
        tags = ID3()

    child_ids = []
    for i, ch in enumerate(chapters):
        elem_id = f"chp{i}"
        child_ids.append(elem_id)
        tags.add(CHAP(
            element_id=elem_id,
            start_time=int(ch["start_ms"]),
            end_time=int(ch["end_ms"]),
            start_offset=0xFFFFFFFF,
            end_offset=0xFFFFFFFF,
            sub_frames=[TIT2(text=[ch["title"]])],
        ))
    tags.add(CTOC(
        element_id="toc",
        flags=CTOCFlags.TOP_LEVEL | CTOCFlags.ORDERED,
        child_element_ids=child_ids,
        sub_frames=[TIT2(text=["Capítulos"])],
    ))
    if metadata:
        # Ficha del episodio en el propio MP3: muchos reproductores y
        # cargadores muestran estos campos sin leer el feed.
        campos = [
            ("title", TIT2),
            ("artist", TPE1),
            ("album", TALB),
            ("date", TDRC),
            ("genre", TCON),
        ]
        for clave, frame_cls in campos:
            valor = metadata.get(clave)
            if valor:
                tags.add(frame_cls(encoding=3, text=[str(valor)]))
        descripcion = metadata.get("description")
        if descripcion:
            tags.add(COMM(encoding=3, lang="spa", desc="", text=[str(descripcion)]))
    tags.save(str(mp3_path), v2_version=3)


def locucion_normalizada(text: str, raw_path: Path, out_path: Path, api_key: str,
                         model: str, reference_id: str = None):
    """TTS de una locución (intro o sección) seguido de su normalización de volumen."""
    text_to_speech_fish_con_reintentos(text, raw_path, api_key, model=model,
                                       reference_id=reference_id, etiqueta=out_path.stem)
    normalize_voice_audio(raw_path, out_path)


def compute_chapters_diario(intro_dur_ms: float, cabecera_dur_ms: float,
                            section_durations_ms: list, cierre_dur_ms: float,
                            crossfade_ms: float) -> list:
    """Calcula los capítulos del episodio diario a partir de las duraciones.
    section_durations_ms: lista de tuplas (nombre, duración_ms) en orden."""
    chapters = [{"title": "Introducción", "start_ms": 0.0,
                 "end_ms": intro_dur_ms + cabecera_dur_ms}]
    cursor_ms = intro_dur_ms + cabecera_dur_ms
    for folder_name, dur in section_durations_ms:
        cursor_ms -= crossfade_ms
        chapters.append({"title": folder_name, "start_ms": cursor_ms, "end_ms": cursor_ms + dur})
        cursor_ms += dur
    cursor_ms -= crossfade_ms
    chapters.append({"title": "Cierre", "start_ms": cursor_ms, "end_ms": cursor_ms + cierre_dur_ms})
    return chapters


# ---------- Main ----------

def main():
    parser = argparse.ArgumentParser(description="Genera un único episodio diario de podcast a partir de las carpetas de Reeder")
    parser.add_argument("opml_path")
    parser.add_argument("--hours", type=int, default=24)
    parser.add_argument("--docs-dir", default="docs")
    parser.add_argument("--base-url", required=True)
    parser.add_argument("--fish-reference-id", default=None)
    parser.add_argument("--fish-model", default="s2.1-pro-free")
    parser.add_argument("--music-dir", default="assets/music",
                         help="Carpeta con la cabecera, el cierre y la música de fondo de cada sección")
    parser.add_argument("--target-minutes", type=float, default=15.0,
                         help="Duración objetivo del episodio en minutos")
    parser.add_argument("--folders", nargs="*", default=None)
    args = parser.parse_args()

    if genai is None or types is None:
        sys.exit("Falta instalar el SDK: pip install google-genai")
    for var in ("GEMINI_API_KEY", "FISH_API_KEY"):
        if var not in os.environ:
            sys.exit(f"Falta la variable de entorno {var}")

    docs_dir = Path(args.docs_dir)
    audio_dir = docs_dir / "audio"
    audio_dir.mkdir(parents=True, exist_ok=True)
    # Las transcripciones son de uso interno: se guardan FUERA de docs/, así
    # no se publican en GitHub Pages.
    transcripts_dir = Path("transcripts")
    transcripts_dir.mkdir(parents=True, exist_ok=True)

    tmp_dir = Path("tmp_audio")
    tmp_dir.mkdir(parents=True, exist_ok=True)

    music_dir = Path(args.music_dir)
    required_music_files = [CABECERA_FILENAME, CIERRE_FILENAME, *SECTION_MUSIC.values()]
    missing_music = [f for f in required_music_files if not (music_dir / f).exists()]
    if missing_music:
        sys.exit(f"Faltan ficheros de música en {music_dir}: {', '.join(missing_music)}")

    episodes_path = docs_dir / "episodes.json"
    episodes = json.loads(episodes_path.read_text(encoding="utf-8")) if episodes_path.exists() else []

    client = genai.Client(api_key=os.environ["GEMINI_API_KEY"])
    claude_client = None
    if anthropic is not None and os.environ.get("ANTHROPIC_API_KEY"):
        claude_client = anthropic.Anthropic(api_key=os.environ["ANTHROPIC_API_KEY"])
    else:
        print("  [aviso] ANTHROPIC_API_KEY no configurada: sin respaldo si Gemini se satura")
    print(f"Modelo de guion: {GEMINI_MODEL} (temperatura {GEMINI_TEMPERATURE})")
    folders = parse_opml_by_folder(args.opml_path)
    if args.folders:
        folders = {k: v for k, v in folders.items() if k in args.folders}
    # Solo se locutan las carpetas con música de fondo asignada (ver
    # SECTION_MUSIC); el resto (p.ej. "MEDIA TECH") queda fuera del episodio.
    folders = {k: v for k, v in folders.items() if k in SECTION_MUSIC}

    now = datetime.now(timezone.utc)
    date_str = now.strftime("%Y-%m-%d")

    # La efeméride (Wikipedia) es independiente de los feeds: se pide en
    # paralelo mientras se descargan y procesan las carpetas.
    efemeride_pool = ThreadPoolExecutor(max_workers=1)
    fut_efemeride = efemeride_pool.submit(get_efemeride, now)

    # --- Recopilar entradas por carpeta ---
    folder_entries = {}

    for folder_name, feeds in folders.items():
        if folder_name == TV_FOLDER:
            # El feed de Dos30 se trata aparte (audiencia de ayer, ver abajo)
            feeds = [(t, u) for t, u in feeds if not _es_dos30(u)]
        print(f"== {folder_name} ({len(feeds)} feeds) ==")
        entries = fetch_recent_entries(feeds, args.hours, now=now)
        print(f"  {len(entries)} artículos disponibles en las últimas {args.hours}h")
        if entries:
            folder_entries[folder_name] = entries

    # --- Televisión: la última entrada de Dos30 va primero, solo si es de
    # ayer y está publicada en las últimas 24h. Después, el resto de noticias
    # de televisión (ya recogidas arriba, sin el feed de Dos30). ---
    audiencia_tv = None
    if TV_FOLDER in folders:
        audiencia_tv = fetch_audiencia_dos30(now)
        if audiencia_tv:
            folder_entries[TV_FOLDER] = [audiencia_tv] + folder_entries.get(TV_FOLDER, [])
        else:
            print("Sin audiencias de ayer en Dos30 publicadas en las últimas 24h.")

    if not folder_entries:
        fut_efemeride.cancel()
        efemeride_pool.shutdown(wait=False, cancel_futures=True)
        print("Sin novedades en ninguna carpeta hoy. No se genera episodio.")
        return

    # Orden fijo del episodio (ver SECTION_ORDER), no el orden de inserción
    # (que depende de en qué orden aparecen las carpetas en el OPML).
    folder_entries = {k: folder_entries[k] for k in SECTION_ORDER if k in folder_entries}

    # --- Presupuesto de palabras por carpeta (proporcional, no solo recencia) ---
    WPM = 160
    total_budget = int(args.target_minutes * WPM)
    intro_budget = 60
    remaining = max(total_budget - intro_budget, 300)

    weights = {f: math.sqrt(len(e)) for f, e in folder_entries.items()}
    total_weight = sum(weights.values())
    word_budgets = {}
    for f in folder_entries:
        budget = int(remaining * weights[f] / total_weight)
        word_budgets[f] = max(120, min(budget, 600))

    # --- Efeméride + intro ---
    efemeride = fut_efemeride.result()
    efemeride_pool.shutdown(wait=True)
    print("Generando introducción...")
    intro_text = build_intro_script(now, efemeride, client, claude_client)

    # --- Segmentos por carpeta ---
    segment_texts = {}
    transicion_idx = 0
    primera_seccion = True
    for folder_name, entries in folder_entries.items():
        print(f"Generando segmento: {folder_name} (~{word_budgets[folder_name]} palabras)")
        con_audiencia = False
        if folder_name == TV_FOLDER and audiencia_tv:
            # Primero el resumen de audiencias de Dos30, después el paso fijo
            # y las noticias de televisión (el resto de entradas de la sección).
            cuerpo_aud = build_audiencia_dos30_segment(audiencia_tv, now, client, claude_client)
            noticias_tv = [e for e in entries if e is not audiencia_tv]
            cuerpo_news = ""
            if noticias_tv:
                cuerpo_news = build_folder_segment(folder_name, noticias_tv, client,
                                                   max(120, word_budgets[folder_name] - 150),
                                                   dt=now, claude_client=claude_client)
            con_audiencia = bool(cuerpo_aud.strip())
            if con_audiencia and cuerpo_news.strip():
                cuerpo = f"{cuerpo_aud} {TRANSICION_TV_NOTICIAS} {cuerpo_news}"
            else:
                cuerpo = cuerpo_aud if con_audiencia else cuerpo_news
        else:
            cuerpo = build_folder_segment(folder_name, entries, client, word_budgets[folder_name],
                                          dt=now, claude_client=claude_client)
        if not cuerpo.strip():
            # Sin cuerpo, la sección sería solo la transición seguida de
            # música: mejor dejarla fuera del episodio que emitir el hueco.
            print(f"  [aviso] segmento vacío para '{folder_name}', se omite la sección")
            continue
        # La transición se decide DESPUÉS de confirmar que la sección tiene
        # contenido: así "Empezamos con..." siempre cae en la sección que de
        # verdad abre el episodio, no en una que luego resulte vacía.
        if folder_name == TV_FOLDER:
            transicion = TRANSICION_TV_AUDIENCIA if con_audiencia else TRANSICION_TV_NOVEDADES
        elif primera_seccion:
            transicion = f"Empezamos con las novedades sobre {folder_name}."
        else:
            transicion = TRANSICIONES[transicion_idx % len(TRANSICIONES)].format(folder=folder_name)
            transicion_idx += 1
        primera_seccion = False
        segment_texts[folder_name] = f"{transicion} {cuerpo}"

    if not segment_texts:
        print("No se pudo generar ningún segmento hoy. No se genera episodio.")
        return

    # --- Título y descripción (basados en el guion REAL ya escrito, no en
    # las noticias en bruto antes de seleccionar, para que nunca mencionen
    # algo que luego no se cuenta) ---
    print("Generando título y descripción del episodio...")
    guion_noticias = "\n\n".join(segment_texts.values())
    meta = build_title_and_description(date_str, guion_noticias, client, claude_client)
    episode_title = f"{now.day} de {MESES_ES[now.month - 1]} — {meta.get('titular', 'Resumen del día')}"
    episode_description = meta.get("descripcion", "Resumen de noticias del día.")

    # --- Guardar transcripción interna completa ---
    full_transcript = intro_text + "\n\n" + "\n\n".join(segment_texts.values())
    escribir_texto_atomico(transcripts_dir / f"{date_str}.txt", full_transcript)

    # --- Voz: intro + una locución por sección ---
    print("Generando audio con Fish Audio...")
    intro_path_raw = tmp_dir / "intro_raw.mp3"
    intro_path = tmp_dir / "intro.mp3"
    locucion_normalizada(intro_text, intro_path_raw, intro_path, os.environ["FISH_API_KEY"],
                         args.fish_model, args.fish_reference_id)

    ordered_sections = list(segment_texts.keys())
    section_mixed_paths = {}
    section_durations_ms = {}
    for folder_name in ordered_sections:
        safe = re.sub(r"[^\w\-]+", "_", folder_name.strip())
        voice_path_raw = tmp_dir / f"voz_{safe}_raw.mp3"
        voice_path = tmp_dir / f"voz_{safe}.mp3"
        # Cada sección es una llamada TTS independiente y puede volver con un
        # volumen natural distinto: normalizar aquí, antes de mezclar, es lo
        # que evita que la voz salte de nivel entre secciones.
        locucion_normalizada(segment_texts[folder_name], voice_path_raw, voice_path,
                             os.environ["FISH_API_KEY"], args.fish_model, args.fish_reference_id)
        print(f"  Mezclando música de fondo: {folder_name}")
        mixed_path = tmp_dir / f"mix_{safe}.mp3"
        mix_section_audio(voice_path, music_dir / SECTION_MUSIC[folder_name], mixed_path)
        section_mixed_paths[folder_name] = mixed_path
        section_durations_ms[folder_name] = get_duration_seconds(mixed_path) * 1000

    # La cabecera y el cierre se encadenan con crossfade igual que las
    # secciones entre sí: sus bordes son música pura (cabecera no lleva voz,
    # y el borde de la última sección es su cola de fade-out reservada), así
    # que solapar un poco evita el hueco de silencio que deja el corte seco
    # justo cuando la cabecera/el cierre ya están casi en silencio de por sí.
    print("  Encadenando cabecera, secciones y cierre con crossfade musical...")
    cabecera_path = tmp_dir / "cabecera_norm.mp3"
    cierre_path = tmp_dir / "cierre_norm.mp3"
    normalize_jingle_audio(music_dir / CABECERA_FILENAME, cabecera_path)
    normalize_jingle_audio(music_dir / CIERRE_FILENAME, cierre_path)
    chain_paths = [cabecera_path] + [section_mixed_paths[f] for f in ordered_sections] + [cierre_path]
    body_path = tmp_dir / "cuerpo_completo.mp3"
    crossfade_chain(chain_paths, body_path)

    final_mp3 = audio_dir / f"episodio_{date_str}.mp3"
    concatenate_segments([intro_path, body_path], final_mp3, master_lufs=VOICE_REF_LUFS)

    # --- Capítulos ---
    # Dentro del tramo con crossfade, cada unión se solapa MUSIC_CROSSFADE_SEC
    # segundos, así que ese solape se resta al offset acumulado para que los
    # capítulos sigan cuadrando con el audio real.
    crossfade_ms = MUSIC_CROSSFADE_SEC * 1000

    # La cabecera suena pegada al saludo/efeméride y forma parte del mismo
    # bloque de introducción: no es un capítulo aparte en la metadata.
    intro_dur = get_duration_seconds(intro_path) * 1000
    cabecera_dur = get_duration_seconds(cabecera_path) * 1000
    chapters = compute_chapters_diario(
        intro_dur,
        cabecera_dur,
        [(folder_name, section_durations_ms[folder_name]) for folder_name in ordered_sections],
        get_duration_seconds(cierre_path) * 1000,
        crossfade_ms,
    )

    write_chapters(final_mp3, chapters, metadata={
        "title": episode_title,
        "artist": PODCAST_AUTHOR,
        "album": PODCAST_TITLE,
        "date": date_str,
        "genre": PODCAST_GENRE,
        "description": episode_description,
    })

    duration_seconds = get_duration_seconds(final_mp3)
    file_size = final_mp3.stat().st_size

    episodes.append({
        "guid": str(uuid.uuid4()),
        "title": episode_title,
        "description": episode_description,
        "pub_date": now.isoformat(),
        "mp3_url": f"{args.base_url.rstrip('/')}/audio/{final_mp3.name}",
        "file_size": file_size,
        "duration_seconds": int(duration_seconds),
        "chapters": [{"title": c["title"], "start_ms": int(c["start_ms"])} for c in chapters],
    })
    escribir_texto_atomico(episodes_path, json.dumps(episodes, indent=2, ensure_ascii=False))
    print(f"\nListo. Episodio generado: {final_mp3.name} ({duration_seconds/60:.1f} min)")


if __name__ == "__main__":
    main()