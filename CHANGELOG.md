# Changelog

All notable changes to this project are documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/).

## [Unreleased]

### Added

- A new terminal interface. The progress line draws the recording's waveform as it is
  decoded, with the percentage and time left. It is redrawn in place at most 12 times a
  second, and only on an interactive terminal.
- Six colour themes (`slate`, `forest`, `ember`, `orchid`, `daylight`, `mono`), chosen
  with `--theme` or the `DS2_THEME` environment variable. `--themes` previews them.
  `NO_COLOR` is respected.
- `--no-animation` turns the progress line off.

### Security

- Files larger than 256 MiB are rejected before they are read. A file with zero frame
  counts used to pass the 12-hour check at any size.
- When an existing private output file is replaced on Linux or macOS, the temporary file
  is private too. It used to be readable by other users until it was renamed.
- Paths and command-line error messages are escaped like header text before printing.
- DS2 frame counts from block headers are clamped to what the encoded payload can
  hold (plus one trailing partial frame), so work is proportional to the real
  payload rather than the declared count. A warning is printed when clamping happens.
- The 12-hour cap (`MAX_AUDIO_SECONDS`) limits the declared duration and so bounds
  decode work. Decoded samples go into one preallocated buffer sized to the clamped
  frame count, instead of per-frame chunks plus a concatenated copy.
- Output files (WAV and MP3) are written to a temporary file in the destination
  directory and renamed into place, so an existing symlink at the output path is
  replaced rather than written through.
- The temporary file is created with `O_EXCL` under a random name, so an existing
  file or symlink at that name is never opened. For a new output its mode is `0666`, so the OS applies
  the umask as it does for any new file. The process umask is never read or changed.
  An existing regular file at the output path keeps its mode.
- Header strings (device, author, date, duration) and error messages are printed with
  control, format (bidi overrides, zero-width characters), line/paragraph separator,
  private-use and surrogate characters escaped. Tracebacks are printed sanitized too.
- Dependencies, including indirect ones, are pinned with SHA-256 hashes in
  `requirements.txt` and `requirements-dev.txt`, so pip refuses a changed package.
- CI runs the test suite with read-only token permissions and without persisted
  checkout credentials. Dependabot checks pip and GitHub Actions monthly.
- Added `SECURITY.md` with the private reporting process.

### Changed

- Decoding is about 9 times faster, with identical output.
- Long recordings need less memory: decoded audio is stored as 16-bit samples, and MP3
  and WAV data are written to disk in chunks.
- **Behavior change:** `-b` accepts only the bitrates MP3 defines at 44.1 kHz. Other
  values used to be rounded by the encoder or fail after decoding.
- **Behavior change:** folder mode matches the `.DS2` extension in any letter case and
  skips files whose name starts with a dot.
- Dates that are unset or impossible are left out of the output and the MP3 tags.
- **Behavior change:** block-header frame counts above what the payload can hold
  are clamped to the payload, with a warning. Valid files decode byte-identically.
- **Behavior change:** files longer than 12 hours are rejected.
- Minimum supported Python version is now 3.12.
- CI runs on Ubuntu and Windows across Python 3.12, 3.13 and 3.14.

### Fixed

- MP3 conversion failed with "LAME encoding failed" on SP recordings longer than about
  7 seconds at the default bitrate, and on QP recordings at 192 kbps and above.
- `--codebook-dir` was ignored for QP files.
- Folders with `[` or `]` in their name were reported as empty.
- A long corrupt stretch could silence or distort the rest of a recording. The decoder
  now resets itself when its filter diverges, so the audio after the damage recovers.
- An error while writing ID3 tags could leave a damaged MP3 in place of a good one.
- A file that declares too many frames no longer gets an extra frame of made-up audio
  when its payload ends exactly on a frame boundary.
- Two inputs in one batch that map to the same output name no longer overwrite each
  other. The second one is reported as failed.
- A file that ends inside a block now causes a warning. The partial block was dropped
  silently.
- An output folder that cannot be written to is reported before decoding starts.
- Ctrl+C and a closed output pipe end the program without a traceback.
- The CLI no longer crashes with `UnicodeEncodeError` when its output encoding
  cannot represent the banner characters (legacy Windows code pages, piped output
  with ASCII encoding). Unencodable characters are replaced instead.

### Removed

- The undocumented command line in `ds2_decoder.py` and its helpers `decode_ds2_to_wav`
  and `decode_ds2_to_mp3`. Use `ds2_to_mp3.py`.
