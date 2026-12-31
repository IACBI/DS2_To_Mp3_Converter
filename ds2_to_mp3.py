#!/usr/bin/env python3
"""
DS2 to MP3 Converter — Command-Line Interface
===============================================
Converts Olympus and Philips DS2 (Digital Speech Standard Pro) files to MP3 or WAV.

The DS2 codec is a CELP (Code-Excited Linear Prediction) speech codec
reverse-engineered from Olympus's DssDecoder.dll. This tool decodes
the audio natively in Python/NumPy without any dependency on ffmpeg,
libav, or external audio conversion binaries.

Usage:
    ds2_to_mp3.py <input.DS2>                   # Convert single file
    ds2_to_mp3.py <input_dir>                   # Convert all DS2 in directory
    ds2_to_mp3.py <input.DS2> -o <output_dir>   # Specify output directory
    ds2_to_mp3.py <input_dir> -b 192            # Set MP3 bitrate (kbps)
    ds2_to_mp3.py --themes                      # Preview the colour themes

Dependencies: numpy, lameenc, mutagen
"""

import argparse
import os
import sys
import time
import traceback
from pathlib import Path
from typing import List, NoReturn, Optional, Tuple

# Import the sibling modules (must be in same directory or on PYTHONPATH)
script_dir = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, script_dir)

from ds2_decoder import (
    DS2_BLOCK_HEADER_SIZE, DS2_HEADER_SIZE, DS2_MAGIC, MP3_BITRATES, DS2Decoder,
    check_output_folder, encode_pcm_to_mp3, parse_ds2_header, write_wav
)
from ds2_ui import (
    AUTO_THEME, THEMES, Console, WaveProgress, format_duration, format_size, plural,
    print_theme_preview, sanitize_for_terminal
)

THEME_VARIABLE = 'DS2_THEME'
CODEBOOK_FILES = ('ds2_lsp_codebook.npz', 'ds2_qp_codebook.npz')


def use_lenient_console_streams() -> None:
    """
    Keep stdout/stderr encodings, but replace characters they cannot encode.

    File names and header text can hold characters that raise UnicodeEncodeError on
    cp1252/cp1254 consoles and in piped output with a legacy code page.
    """
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, 'reconfigure', None)
        if reconfigure is not None:
            reconfigure(errors='replace')


def find_ds2_files(path: str) -> List[str]:
    """
    Find the DS2 files for a path: the file itself, or the files in a folder.

    The .DS2 extension is matched in any letter case. Subfolders and hidden files
    are skipped.
    """
    path = os.path.abspath(path)
    if not os.path.isdir(path):
        return [path] if os.path.isfile(path) else []
    with os.scandir(path) as entries:
        return sorted(
            entry.path for entry in entries
            if entry.name.lower().endswith('.ds2')
            and not entry.name.startswith('.') and entry.is_file()
        )


def output_path_for(ds2_path: str, output_dir: str, wav: bool = False) -> str:
    """Path of the converted file: <name>_converted.mp3 or .wav in output_dir."""
    extension = '.wav' if wav else '.mp3'
    return os.path.join(output_dir, f"{Path(ds2_path).stem}_converted{extension}")


def _file_identity(path: str) -> Optional[Tuple[int, int]]:
    """Identify the directory entry at path. A symlink counts as itself, not its target."""
    try:
        st = os.lstat(path)
    except OSError:
        return None
    return st.st_dev, st.st_ino


def convert_file(ds2_path: str, output_dir: str, bitrate: int = 128,
                 codebook_dir: Optional[str] = None, wav: bool = False,
                 console: Optional[Console] = None, label: str = '') -> Optional[str]:
    """
    Convert a single DS2 file to MP3 or WAV.

    Args:
        ds2_path: Path to input DS2 file
        output_dir: Directory for the output file
        bitrate: MP3 bitrate in kbps, ignored for WAV
        codebook_dir: Directory containing codebook .npz files
        wav: Write WAV instead of MP3
        console: Where to report progress. Defaults to stdout
        label: Position in the batch, shown before the file name

    Returns:
        Path to the output file, or None on failure
    """
    ui = console or Console.detect()
    filename = os.path.basename(ds2_path)
    output_path = output_path_for(ds2_path, output_dir, wav)
    prefix = f"{label}  " if label else ''
    indent = 2 + len(prefix)
    pad = ' ' * indent

    ui.line(f"  {ui.paint(prefix, 'muted')}"
            f"{ui.paint(sanitize_for_terminal(filename), 'accent', bold=True)}")

    try:
        with open(ds2_path, 'rb') as f:
            magic = f.read(len(DS2_MAGIC))
            if magic != DS2_MAGIC:
                ui.status('fail', f"Not a valid DS2 file (magic: {magic.hex() or 'none'})", indent)
                return None
            # Only the header and the first block header are needed here
            header = parse_ds2_header(magic + f.read(DS2_HEADER_SIZE + DS2_BLOCK_HEADER_SIZE))

        mode = 'QP' if header.codec_mode >= 6 else 'SP'
        for details in ui.flow(indent, header.device_model, header.author,
                               header.creation_datetime,
                               f"{mode} {header.sample_rate // 1000} kHz"):
            ui.line(f"{pad}{ui.paint(details, 'muted')}")

        started = time.monotonic()
        with WaveProgress(ui, indent) as progress:
            decoder = DS2Decoder(codebook_dir=codebook_dir, progress=progress.decoded)
            samples, header = decoder.decode_file(ds2_path)

            if wav:
                write_wav(output_path, samples, decoder.sample_rate)
            else:
                metadata = {
                    'title': f"{header.device_model} - Recording {header.file_id}",
                    'artist': header.author if header.author else header.device_model,
                    'date': header.creation_datetime,
                }
                encode_pcm_to_mp3(samples, decoder.sample_rate, output_path,
                                  bitrate=bitrate, metadata=metadata,
                                  progress=progress.encoded)
            if ui.animate and len(samples):
                wave = progress.waveform(progress.final_columns())
            else:
                wave = ''
        elapsed = time.monotonic() - started

        if wave:
            ui.line(f"{pad}{wave}")
        first, *rest = ui.flow(
            indent + 2,
            os.path.basename(output_path),
            format_duration(len(samples) / decoder.sample_rate),
            format_size(os.path.getsize(output_path)),
            f"{elapsed:.1f} s",
        )
        ui.status('ok', first, indent)
        for more in rest:
            ui.line(f"{pad}  {more}")
        return output_path

    except Exception as e:
        ui.status('fail', f"ERROR - {e}", indent)
        # No verbose flag exists, so the traceback is printed sanitized. Line breaks
        # are split on '\n' only, so they are kept while other characters are escaped.
        trace = traceback.format_exc().split('\n')
        print('\n'.join(sanitize_for_terminal(line) for line in trace), file=sys.stderr)
        return None


class _PreviewThemes(argparse.Action):
    """--themes: print the preview and exit without needing an input path."""

    def __call__(self, parser: argparse.ArgumentParser, *args: object) -> None:
        print_theme_preview(Console.detect())
        parser.exit()


class _Parser(argparse.ArgumentParser):
    """Escapes error messages, which quote arguments such as odd file names."""

    def error(self, message: str) -> NoReturn:
        super().error(sanitize_for_terminal(message))


def build_parser() -> argparse.ArgumentParser:
    parser = _Parser(
        description='Convert Olympus and Philips DS2 dictation files to MP3 or WAV.',
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""\
examples:
  %(prog)s recording.DS2               convert a single file
  %(prog)s ./recordings/               convert every DS2 file in a folder
  %(prog)s recording.DS2 -o ./output/  write to another folder
  %(prog)s ./recordings/ -b 192        use 192 kbps
  %(prog)s recording.DS2 --wav         write WAV instead of MP3
""")
    parser.add_argument('input', help='DS2 file, or folder containing DS2 files')

    output = parser.add_argument_group('output')
    output.add_argument('-o', '--output', help='output folder (default: same as input)')
    output.add_argument('-b', '--bitrate', type=int, default=128, choices=MP3_BITRATES,
                        metavar='KBPS',
                        help='MP3 bitrate: ' + ', '.join(map(str, MP3_BITRATES))
                             + ' (default: 128)')
    output.add_argument('--wav', action='store_true', help='write WAV instead of MP3')
    output.add_argument('--codebook-dir', default=script_dir,
                        help='folder containing the codebook .npz files (default: script folder)')

    appearance = parser.add_argument_group('appearance')
    appearance.add_argument('--theme', choices=(AUTO_THEME, *THEMES), metavar='NAME',
                            help=f"colour theme: {', '.join((AUTO_THEME, *THEMES))} "
                                 f"(default: ${THEME_VARIABLE}, or auto)")
    appearance.add_argument('--themes', action=_PreviewThemes, nargs=0,
                            help='preview the colour themes and exit')
    appearance.add_argument('--no-animation', action='store_true',
                            help='do not draw the live progress line')
    return parser


def run(args: argparse.Namespace, ui: Console) -> int:
    """Convert everything args.input refers to and return the exit code."""
    if not os.path.exists(args.input):
        ui.status('fail', f"Path does not exist: {args.input}")
        return 1
    ds2_files = find_ds2_files(args.input)
    if not ds2_files:
        ui.status('fail', f"No DS2 files found in {args.input}")
        return 1

    missing = [name for name in CODEBOOK_FILES
               if not os.path.isfile(os.path.join(args.codebook_dir, name))]
    if missing:
        ui.status('fail', f"Codebook not found in {args.codebook_dir}: {', '.join(missing)}")
        return 1

    source = os.path.abspath(args.input)
    source_dir = os.path.dirname(source) if os.path.isfile(source) else source
    output_dir = os.path.abspath(args.output) if args.output else source_dir
    os.makedirs(output_dir, exist_ok=True)
    check_output_folder(output_dir)

    ui.line()
    ui.line(f"  {ui.paint('DS2 Converter', 'accent', bold=True)}")
    ui.line()
    ui.field('Input', source)
    ui.field('Output', output_dir)
    if len(ds2_files) > 1:
        ui.field('Files', f"{len(ds2_files):,}")
    ui.field('Format', 'WAV, 16-bit mono' if args.wav else f"MP3, {args.bitrate} kbps")
    if os.path.isfile(source) and not source.lower().endswith('.ds2'):
        ui.status('warn', 'The input does not have a .DS2 extension, trying it anyway')

    started = time.monotonic()
    failed = []
    written = set()
    total = len(ds2_files)
    for i, ds2_path in enumerate(ds2_files, 1):
        ui.line()
        label = f"{i:>{len(str(total))}}/{total}" if total > 1 else ''
        output_path = output_path_for(ds2_path, output_dir, args.wav)
        identity = _file_identity(output_path)
        if identity is not None and identity in written:
            # a.DS2 next to a.ds2, or names that differ only in case when the output
            # folder is on a case-insensitive filesystem
            ui.status('fail', f"{os.path.basename(ds2_path)}: skipped, another file in this "
                              f"batch already produced {os.path.basename(output_path)}")
            failed.append(ds2_path)
        elif convert_file(ds2_path, output_dir, args.bitrate, args.codebook_dir,
                          args.wav, ui, label):
            written.add(_file_identity(output_path))
        else:
            failed.append(ds2_path)

    elapsed = time.monotonic() - started
    ui.line()
    if total == 1:
        return 1 if failed else 0
    if not failed:
        ui.status('ok', f"{plural(total, 'file')} converted in {elapsed:.1f} s")
    else:
        kind = 'warn' if written else 'fail'
        ui.status(kind, f"{len(written)} of {plural(total, 'file')} converted "
                        f"in {elapsed:.1f} s, {len(failed)} failed")
        for ds2_path in failed:
            ui.line(f"    {sanitize_for_terminal(os.path.basename(ds2_path))}")
    ui.line()
    return 1 if failed else 0


def main() -> None:
    use_lenient_console_streams()
    ui = Console.detect()
    code = 1
    try:
        try:
            args = build_parser().parse_args()
            theme = args.theme or os.environ.get(THEME_VARIABLE) or AUTO_THEME
            known = theme == AUTO_THEME or theme in THEMES
            ui = Console.detect(theme if known else AUTO_THEME, animate=not args.no_animation)
            if not known:
                ui.status('warn', f"Unknown {THEME_VARIABLE} '{theme}', using {AUTO_THEME}")
            code = run(args, ui)
        except SystemExit as e:  # argparse: --help, --themes and invalid arguments
            code = e.code if isinstance(e.code, int) else 0
        except KeyboardInterrupt:
            code = 130
            ui.line()
            ui.status('warn', 'Cancelled')
        except OSError as e:
            ui.status('fail', str(e))
        sys.stdout.flush()
    except OSError:
        # The reader of a pipe went away (EPIPE, or EINVAL on Windows). Python would
        # fail once more when it flushes stdout at exit, so stdout is redirected.
        os.dup2(os.open(os.devnull, os.O_WRONLY), sys.stdout.fileno())
    sys.exit(code)


if __name__ == '__main__':
    main()
