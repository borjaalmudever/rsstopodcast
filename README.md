# rsstopodcast

Generador automático de un podcast diario a partir de un OPML de Reeder
(`iCloud_RSS.opml`), con una edición especial de Substack los sábados.

## Estructura

- `resumen_feeds.py`: pipeline diario. Lee el OPML, descarga los feeds, pide
  los guiones a Gemini (con Claude como respaldo), sintetiza la voz con Fish
  Audio, mezcla música con ffmpeg, escribe capítulos ID3 y añade el episodio a
  `docs/episodes.json`.
- `resumen_substack.py`: edición de los sábados. Reutiliza el pipeline
  anterior (`import resumen_feeds as rf`) para las secciones de noticias y
  herramientas, y añade los comentarios de Substack con dos voces.
- `generar_feed_podcast.py`: reconstruye `docs/podcast.xml` (RSS compatible
  con Apple Podcasts) a partir de `docs/episodes.json`.
- `docs/`: contenido publicado en GitHub Pages (MP3, portadas, feed y
  `episodes.json`).
- `transcripts/`: transcripciones internas y texto de los guiones.
- `assets/music/`: cabecera, cierre y música de fondo por sección.
- `.github/workflows/`: `daily.yml` (episodio diario) y
  `saturday_substack.yml` (edición de los sábados), disparados mediante
  `workflow_dispatch` desde un cron externo. Ambos comparten grupo de
  concurrencia para no pisarse al escribir `docs/episodes.json`.

## Variables de entorno

- `GEMINI_API_KEY` (obligatoria) y `GEMINI_MODEL` / `GEMINI_TEMPERATURE` /
  `GEMINI_SAFETY_THRESHOLD` (opcionales).
- `FISH_API_KEY` (obligatoria) y `FISH_REFERENCE_ID` (voz principal, pasada
  como `--fish-reference-id`).
- `ANTHROPIC_API_KEY` y `ANTHROPIC_MODEL` (opcionales; respaldo si Gemini se
  satura).
- En GitHub Actions, `PODCAST_BASE_URL` y `FISH_REFERENCE_ID` se definen como
  variables del repo; las claves API van en los secretos.

## Uso local

```bash
pip install -r requirements.txt
python resumen_feeds.py iCloud_RSS.opml \
  --hours 24 --target-minutes 15 \
  --base-url "https://usuario.github.io/repo" \
  --fish-reference-id "..." 
python generar_feed_podcast.py --base-url "https://usuario.github.io/repo" \
  --website "https://borja.almudever.com"
```

## Tests

```bash
pip install -r requirements-dev.txt
pytest
```

Los tests cubren las funciones puras de texto/TTS, el cálculo de capítulos,
el parseo del OPML, la escritura atómica y un test dorado que compara
`build_rss()` con el `docs/podcast.xml` actual (ignorando `lastBuildDate`).

## Notas

- Los feeds se descargan en paralelo; el audio/TTS se genera de forma
  secuencial para no depender de la concurrencia de Fish Audio.
- Las escrituras de `episodes.json`, `podcast.xml` y transcripciones se hacen
  de forma atómica.
