"""Command-line entrypoint for climusic."""

from __future__ import annotations

import argparse
import os
import shutil
import sys
from pathlib import Path
from typing import Sequence

from climusic import __version__
from climusic.config import DEFAULT_CONFIG_FILE, AppConfig
from climusic.library import MusicLibrary, is_audio_file
from climusic.models import CoverProtocol, LibraryMode, LibrarySort, Track
from climusic.ui.app import MusicApp

_MODE_CHOICES = [m.value for m in LibraryMode]
_SORT_CHOICES = [s.value for s in LibrarySort]
_PROTO_CHOICES = [p.value for p in CoverProtocol]


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="climusic",
        description="Reproductor de música minimalista para terminal inspirado en Kew.",
        epilog=(
            "Ejemplos:\n"
            "  climusic                                   Abre la TUI organizada por Artista/Álbum\n"
            "  climusic pink floyd                        Busca y reproduce la mejor coincidencia\n"
            "  climusic ~/Música/Album                    Reproduce directamente una carpeta o archivo\n"
            "  climusic --set-dir ~/Música                Guarda la carpeta de música por defecto\n"
            "  climusic --set-library-mode album          Organiza la biblioteca por álbumes\n"
            "  climusic --library-mode genre              Abre temporalmente agrupado por género\n"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument(
        "target",
        nargs="*",
        help="Ruta a archivo/carpeta de audio o término de búsqueda rápida en la biblioteca.",
    )
    parser.add_argument(
        "--dir",
        dest="music_dir",
        type=str,
        default=None,
        help="Usa temporalmente esta carpeta como raíz de la biblioteca.",
    )
    parser.add_argument(
        "--set-dir",
        dest="set_dir",
        type=str,
        default=None,
        help="Guarda la carpeta de música por defecto en ~/.config/cli-music/config.toml.",
    )
    parser.add_argument(
        "--library-mode",
        choices=_MODE_CHOICES,
        default=None,
        help="Organización temporal de la biblioteca: artist_album, album, artist, genre o folder.",
    )
    parser.add_argument(
        "--set-library-mode",
        choices=_MODE_CHOICES,
        default=None,
        help="Guarda la organización por defecto de la biblioteca en config.toml.",
    )
    parser.add_argument(
        "--library-sort",
        choices=_SORT_CHOICES,
        default=None,
        help="Orden temporal de grupos en biblioteca: name, year o tracks.",
    )
    parser.add_argument(
        "--set-library-sort",
        choices=_SORT_CHOICES,
        default=None,
        help="Guarda el orden por defecto de grupos en config.toml.",
    )
    parser.add_argument(
        "-s",
        "--shuffle",
        action="store_true",
        help="Inicia la reproducción en modo aleatorio (shuffle).",
    )
    parser.add_argument(
        "--no-cover",
        action="store_true",
        help="Desactiva el renderizado de carátulas en terminal.",
    )
    parser.add_argument(
        "--cover-protocol",
        choices=_PROTO_CHOICES,
        default=None,
        help="Protocolo gráfico para carátulas: auto (Kitty/Sixel/Sextantes), kitty, sixel o symbols.",
    )
    parser.add_argument(
        "--set-cover-protocol",
        choices=_PROTO_CHOICES,
        default=None,
        help="Guarda el protocolo gráfico de carátulas por defecto en config.toml.",
    )
    parser.add_argument(
        "--no-dynamic-theme",
        action="store_true",
        help="Desactiva los colores dinámicos extraídos de la carátula.",
    )
    parser.add_argument(
        "--no-mpris",
        action="store_true",
        help="Desactiva la integración con el control multimedia MPRIS2 (KDE Plasma).",
    )
    parser.add_argument(
        "--version",
        action="version",
        version=f"%(prog)s {__version__}",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    config = AppConfig.load()

    config_changed = False
    if args.set_dir:
        new_dir = Path(os.path.expanduser(args.set_dir)).resolve()
        if not new_dir.exists() or not new_dir.is_dir():
            print(f"Error: la carpeta no existe: {new_dir}", file=sys.stderr)
            return 1
        config.music_dir = new_dir
        config_changed = True

    if args.set_library_mode:
        config.library_mode = args.set_library_mode
        config_changed = True

    if args.set_library_sort:
        config.library_sort = args.set_library_sort
        config_changed = True

    if args.set_cover_protocol:
        config.cover_protocol = args.set_cover_protocol
        config_changed = True

    if config_changed:
        saved_path = config.save()
        print(
            f"Configuración guardada en {saved_path} "
            f"(carpeta={config.music_dir}, modo={config.library_mode}, "
            f"orden={config.library_sort}, carátula={config.cover_protocol})"
        )
        if (
            not args.target
            and not args.music_dir
            and not args.library_mode
            and not args.library_sort
            and not args.cover_protocol
        ):
            return 0

    if shutil.which("mpv") is None:
        print(
            "Error: no se encontró 'mpv' en el sistema. Instálalo para reproducir audio.",
            file=sys.stderr,
        )
        return 1

    if args.music_dir:
        config.music_dir = Path(os.path.expanduser(args.music_dir)).resolve()
    if args.library_mode:
        config.library_mode = args.library_mode
    if args.library_sort:
        config.library_sort = args.library_sort
    if args.cover_protocol:
        config.cover_protocol = args.cover_protocol
    if args.no_cover:
        config.show_cover = False
    if args.no_dynamic_theme:
        config.dynamic_theme = False
    if args.no_mpris:
        config.mpris_enabled = False

    initial_tracks: list[Track] = []
    library_root = config.music_dir

    if args.target:
        raw_target = " ".join(args.target).strip()
        candidate_path = Path(os.path.expanduser(raw_target))
        if candidate_path.exists():
            resolved = candidate_path.resolve()
            if resolved.is_dir():
                library_root = resolved
                library = MusicLibrary(library_root, cache_dir=config.cache_dir)
                initial_tracks = library.scan()
                if not initial_tracks:
                    print(f"No se encontraron archivos de audio en: {resolved}", file=sys.stderr)
                    return 1
            elif is_audio_file(resolved):
                library_root = resolved.parent
                library = MusicLibrary(library_root, cache_dir=config.cache_dir)
                library.scan()
                track = library.tracks_by_path.get(resolved)
                initial_tracks = [track] if track is not None else []
            else:
                print(f"Error: archivo de audio no soportado: {resolved}", file=sys.stderr)
                return 1
        else:
            library = MusicLibrary(library_root, cache_dir=config.cache_dir)
            library.scan()
            initial_tracks = library.resolve_cli_query(raw_target)
            if not initial_tracks and any(not t.metadata_loaded for t in library.tracks):
                library.enrich_tracks_background(library.tracks)
                initial_tracks = library.resolve_cli_query(raw_target)
            if not initial_tracks:
                print(f"No se encontraron coincidencias para «{raw_target}» en {library_root}.", file=sys.stderr)
                return 1
    else:
        library = MusicLibrary(library_root, cache_dir=config.cache_dir)
        library.scan()

    app = MusicApp(
        config=config,
        library=library,
        initial_tracks=initial_tracks,
        start_shuffle=args.shuffle,
        persist_config_path=DEFAULT_CONFIG_FILE,
    )
    return app.run()


if __name__ == "__main__":
    raise SystemExit(main())
