# climusic

Reproductor de música minimalista para terminal inspirado en **Kew**, escrito en Python 3 sin dependencias `pip` externas (`curses` + `mpv` IPC + `chafa` + `ffprobe`/`ffmpeg`).

## Características

- **Vista "Reproduciendo" con carátulas de alta resolución**:
  - Gráficos nativos en **Kitty / WezTerm / Ghostty** (Kitty Graphics Protocol PNG sin parpadeo).
  - Gráficos nativos **Sixel** en **Konsole** (KDE Plasma) y Foot.
  - Símbolos Unicode de alta resolución (**sextantes + cuadrantes** con espacio de color `din99d`) como fallback universal o dentro de `tmux`.
- **Letras sincronizadas (`.lrc` y embebidas)**: muestra un bloque de 3 líneas en tiempo real debajo de `Siguiente:` (línea anterior atenuada, línea central sincronizada en negrita y color de acento, y línea siguiente atenuada), soportando archivos `.lrc` junto a la pista y etiquetas embebidas (`LYRICS`, `SYNCEDLYRICS`, `USLT`).
- **Integración con KDE Plasma (MPRIS2 / D-Bus)**: controla `climusic` desde el widget multimedia del panel, pantalla de bloqueo, teclas multimedia o KDE Connect, enviando la **carátula en resolución original** (`mpris:artUrl`).
- **Tema de colores dinámico** que extrae automáticamente el color dominante de la carátula actual (`ffmpeg` + proyección `xterm-256`).
- **Biblioteca recursiva organizada por metadatos** (con indexación paralela en segundo plano y caché persistente `ffprobe`), configurable en `config.toml`, por CLI o en vivo con `o`/`O`:
  - `artist_album` (por defecto): Artista → Álbum → Pistas
  - `album`: Álbumes → Pistas
  - `artist`: Artistas → Pistas
  - `genre`: Género → Artista → Álbum → Pistas
  - `folder`: Estructura original de carpetas
- **Cola de reproducción** con reordenamiento, shuffle no destructivo y repeat (`OFF` → `ALL` → `ONE`).
- **Búsqueda rápida** tanto dentro de la TUI (`/`) como desde la línea de comandos (`climusic <consulta>`).
- **Cierre seguro de `mpv`**: al cerrar la ventana de la terminal o terminar `climusic`, el proceso `mpv` se detiene inmediatamente (`SIGHUP`/`SIGTERM` + `PR_SET_PDEATHSIG` en Linux).

## Requisitos del sistema

- Python 3.11+
- `mpv` (obligatorio para reproducción de audio)
- `chafa` (opcional, para renderizar carátulas en terminal)
- `ffmpeg` y `ffprobe` (opcionales, para metadatos, portadas embebidas y colores dinámicos)

## Uso

Ejecuta directamente el script lanzador:

```bash
./climusic
```

O enlázalo a tu `~/.local/bin` para invocarlo desde cualquier carpeta:

```bash
mkdir -p ~/.local/bin
ln -sf "$(pwd)/climusic" ~/.local/bin/climusic
```

### Ejemplos CLI

```bash
# Abrir la TUI en la carpeta de música configurada (organizada por Artista → Álbum)
./climusic

# Cambiar cómo se organiza la biblioteca por defecto (artist_album, album, artist, genre, folder)
./climusic --set-library-mode album
./climusic --set-library-sort year

# Abrir temporalmente agrupado por género
./climusic --library-mode genre

# Buscar y reproducir inmediatamente un álbum, artista o canción
./climusic dark side of the moon

# Reproducir una carpeta o archivo específico
./climusic ~/Música/MiAlbum
./climusic ~/Música/MiAlbum/01.flac

# Iniciar en modo shuffle
./climusic --shuffle ~/Música/Playlist

# Configurar carpeta de música por defecto (~/.config/cli-music/config.toml)
./climusic --set-dir ~/Música
```

## Configuración (`~/.config/cli-music/config.toml`)

```toml
music_dir = "/home/usuario/Música"
volume = 80
show_cover = true
dynamic_theme = true
library_mode = "artist_album" # artist_album | album | artist | genre | folder
library_sort = "name"         # name | year | tracks
```

## Atajos de Teclado

| Tecla | Acción |
| :--- | :--- |
| `Espacio` | Reproducir / Pausar |
| `n` / `>` | Siguiente canción |
| `p` / `<` | Canción anterior (o reiniciar si lleva > 3s) |
| `←` / `→` | Retroceder / Adelantar 5 segundos (en Reproduciendo) |
| `+` / `-` | Subir / Bajar volumen (±5%) |
| `s` | Activar / Desactivar Shuffle |
| `r` | Ciclar Repeat (`OFF` → `ALL` → `ONE`) |
| `1` `2` `3` `4` / `Tab` | Cambiar vista (Reproduciendo / Cola / Biblioteca / Buscar) |
| `/` | Ir a Buscar |
| `↑` / `↓` o `j` / `k` | Navegar listas |
| `Enter` | Reproducir / Abrir grupo |
| `p` (en Biblioteca) | Reproducir grupo completo (artista, álbum, género o carpeta) |
| `o` (en Biblioteca) | Cambiar modo de organización por metadatos y guardar |
| `O` (en Biblioteca) | Cambiar orden (`Nombre` / `Año` / `Pistas`) y guardar |
| `a` | Añadir pista o grupo a la cola |
| `d` / `Supr` | Quitar pista de la cola |
| `J` / `K` | Mover pista abajo / arriba en la cola |
| `c` | Limpiar cola |
| `Backspace` / `←` / `h` | Subir un nivel (en Biblioteca) |
| `?` | Mostrar / Ocultar ayuda |
| `q` | Salir |

## Pruebas

```bash
PYTHONPATH=src python3 -m unittest discover -s tests -v
```

## Editor Gráfico de Metadatos y Letras (`climusic-tagger`)

Incluye una aplicación compañera independiente en **PyQt6** (nativa para KDE Plasma) para editar etiquetas, insertar carátulas embebidas y añadir letras sincronizadas LRC sin recodificar el audio (`metaflac` para FLAC y `ffmpeg -c copy` atómico para MP3/M4A/OGG/OPUS):

```bash
./climusic-tagger
./climusic-tagger ~/Música/MiAlbum
```

- **Explorador y búsqueda por metadatos**: organiza las canciones en árbol por `Artista → Álbum`, `Álbumes`, `Artistas`, `Géneros`, `Todas las pistas` o `Carpetas` (compartiendo la misma caché de metadatos `ffprobe` con `climusic`) y filtra por título, artista, álbum, género o año.
- **Arrastra y suelta** carpetas/pistas, imágenes de carátula o archivos `.lrc`.
- **Editor LRC** con validación en vivo de marcas `[mm:ss.xx]`, importación de `.lrc`, búsqueda opcional en **LRCLIB**, guardado embebido y/o como `.lrc`.
- **Edición en lote**: selecciona varias pistas (`Shift+Click` / `Ctrl+Click`) para aplicar Artista, Álbum, Género, Año o Carátula a todo un álbum sin tocar los títulos ni letras individuales.
