"""Behaviour of the command line around the decoder: selection, options, exit codes."""

import os
import subprocess
import sys

import numpy as np
import pytest

import ds2_decoder as dec
import ds2_to_mp3 as cli
from ds2_fixtures import QP_FORMAT, SP_FORMAT, make_ds2, random_payload

pytest.importorskip("lameenc")
pytest.importorskip("mutagen")


@pytest.fixture
def run(monkeypatch, capsys):
    monkeypatch.delenv(cli.THEME_VARIABLE, raising=False)

    def run(*args):
        monkeypatch.setattr(sys, 'argv', ['ds2_to_mp3.py', *map(str, args)])
        with pytest.raises(SystemExit) as exit_info:
            cli.main()
        return exit_info.value.code, capsys.readouterr()
    return run


def write(path, format_type=SP_FORMAT, seed=1):
    path.write_bytes(make_ds2([(9, random_payload(seed))], format_type))
    return path


def test_folder_is_searched_without_subfolders_or_hidden_files(tmp_path):
    folder = tmp_path / 'rec [1]'  # Brackets are glob syntax and must be taken literally
    (folder / 'sub').mkdir(parents=True)
    for name in ('b.ds2', 'a.DS2', 'c.Ds2', '._a.DS2', 'note.txt', 'sub/d.DS2'):
        write(folder / name)
    (folder / 'folder.DS2').mkdir()

    found = [os.path.basename(path) for path in cli.find_ds2_files(str(folder))]

    assert found == ['a.DS2', 'b.ds2', 'c.Ds2']


@pytest.mark.parametrize('flag, extension', [((), '.mp3'), (('--wav',), '.wav')])
def test_batch_reports_failures_and_keeps_going(tmp_path, run, flag, extension):
    write(tmp_path / 'a.DS2')
    (tmp_path / 'b.DS2').write_bytes(b'RIFF' + bytes(2000))
    write(tmp_path / 'c.DS2', QP_FORMAT)

    code, captured = run(tmp_path, *flag)

    assert code == 1
    assert 'Not a valid DS2 file (magic: 52494646)' in captured.out
    assert '2 of 3 files converted' in captured.out
    assert (tmp_path / f'a_converted{extension}').exists()
    assert (tmp_path / f'c_converted{extension}').exists()


def test_single_file_succeeds_with_exit_code_zero(tmp_path, run):
    source = write(tmp_path / 'a.DS2')

    code, captured = run(source, '-o', tmp_path / 'new' / 'out')

    assert code == 0
    assert captured.err == ''
    assert (tmp_path / 'new' / 'out' / 'a_converted.mp3').exists()


def test_missing_path_and_empty_folder_fail(tmp_path, run):
    assert run(tmp_path / 'nope')[0] == 1
    assert run(tmp_path)[0] == 1


def test_missing_codebook_is_reported_before_any_output(tmp_path, run):
    source = write(tmp_path / 'a.DS2')

    code, captured = run(source, '--codebook-dir', tmp_path, '-o', tmp_path / 'out')

    assert code == 1
    assert 'ds2_qp_codebook.npz' in captured.out
    assert not (tmp_path / 'out').exists()


@pytest.mark.parametrize('bitrate', ['0', '100', '1000'])
def test_undefined_bitrate_is_rejected(tmp_path, run, bitrate):
    code, captured = run(write(tmp_path / 'a.DS2'), '-b', bitrate)

    assert code == 2
    assert 'invalid choice' in captured.err


def test_path_with_control_characters_is_escaped(tmp_path, run):
    code, captured = run('evil\x1b[2J.DS2')

    assert code == 1
    assert '\x1b' not in captured.out


def test_unknown_theme_variable_warns_and_continues(tmp_path, run, monkeypatch):
    source = write(tmp_path / 'a.DS2')
    monkeypatch.setenv(cli.THEME_VARIABLE, 'neon\x1b[31m')

    code, captured = run(source)

    assert code == 0
    assert "Unknown DS2_THEME 'neon\\x1b[31m'" in captured.out


def test_themes_preview_needs_no_input(run):
    code, captured = run('--themes')

    assert code == 0
    assert 'slate' in captured.out


def test_interrupt_exits_with_130_and_leaves_no_partial_output(tmp_path, run, monkeypatch):
    source = write(tmp_path / 'a.DS2')

    def interrupted(self, path):
        raise KeyboardInterrupt

    monkeypatch.setattr(cli.DS2Decoder, 'decode_file', interrupted)

    code, captured = run(source)

    assert code == 130
    assert 'Cancelled' in captured.out
    assert os.listdir(tmp_path) == ['a.DS2']


def test_qp_file_uses_the_given_codebook_folder(tmp_path):
    # The decoder starts in SP mode, so a QP file makes it load a second codebook.
    source = write(tmp_path / 'a.DS2', QP_FORMAT)
    codebooks = tmp_path / 'codebooks'
    codebooks.mkdir()
    for name in cli.CODEBOOK_FILES:
        with open(os.path.join(cli.script_dir, name), 'rb') as f:
            (codebooks / name).write_bytes(f.read())

    decoder = dec.DS2Decoder(codebook_dir=str(codebooks))
    (codebooks / 'ds2_qp_codebook.npz').unlink()

    with pytest.raises(FileNotFoundError):
        decoder.decode_file(str(source))


@pytest.mark.parametrize('sample_rate', [dec.SP_SAMPLE_RATE, dec.QP_SAMPLE_RATE])
@pytest.mark.parametrize('bitrate', [128, 320])
def test_long_recording_encodes_to_full_length_mp3(tmp_path, sample_rate, bitrate):
    # One encode() call for the whole recording overflowed lameenc's output buffer.
    from mutagen.mp3 import MP3
    seconds = 20
    tone = (np.sin(np.arange(sample_rate * seconds) / 20) * 8000).astype(np.int16)
    out = tmp_path / 'long.mp3'
    calls = []

    dec.encode_pcm_to_mp3(tone, sample_rate, str(out), bitrate,
                          progress=lambda done, total: calls.append((done, total)))

    assert MP3(out).info.length == pytest.approx(seconds, abs=0.2)
    assert calls[-1] == (len(tone), len(tone))


def test_decoder_reports_every_frame(tmp_path):
    source = write(tmp_path / 'a.DS2', QP_FORMAT)
    seen = []

    samples, _ = dec.DS2Decoder(
        progress=lambda done, total, frame: seen.append((done, total, frame.copy()))
    ).decode_file(str(source))

    assert [(done, total) for done, total, _ in seen] == [(i, 9) for i in range(1, 10)]
    assert b''.join(frame.tobytes() for _, _, frame in seen) == samples.tobytes()


def test_id3_tags_carry_the_header_metadata(tmp_path, run):
    from mutagen.mp3 import MP3

    run(write(tmp_path / 'a.DS2'))

    tags = MP3(tmp_path / 'a_converted.mp3').tags
    assert str(tags['TIT2']) == 'DPM 6000 - Recording 5018'
    assert str(tags['TPE1']) == 'DPM 6000'
    assert str(tags['TDRC']) == '2025-01-01 12:00:00'


def test_oversized_file_is_rejected(tmp_path, run, monkeypatch):
    monkeypatch.setattr(dec, 'MAX_FILE_BYTES', 2000)

    code, captured = run(write(tmp_path / 'a.DS2'))

    assert code == 1
    assert 'larger than the 2000-byte limit' in captured.out
    assert os.listdir(tmp_path) == ['a.DS2']


def test_rejected_argument_is_escaped(run):
    code, captured = run('a.DS2', '--evil\x1b[31m')

    assert code == 2
    assert '\\x1b[31m' in captured.err


def test_names_that_share_an_output_do_not_overwrite_each_other(tmp_path, run, monkeypatch):
    first = write(tmp_path / 'a.DS2')
    other = tmp_path / 'other'
    other.mkdir()
    second = write(other / 'a.DS2', seed=2)
    monkeypatch.setattr(cli, 'find_ds2_files', lambda path: [str(first), str(second)])

    code, captured = run(tmp_path)

    assert code == 1
    assert 'already produced a_converted.mp3' in captured.out


def test_diverging_audio_does_not_silence_the_next_segment(tmp_path):
    good = [(4, random_payload(7))]
    corrupt = [(10, b'\xff' * 506)] * 150
    path = tmp_path / 'a.DS2'
    data = bytearray(make_ds2(corrupt + good, QP_FORMAT))
    # 0x01 keeps the corrupt blocks in one segment, so the filter state builds up
    for block in range(1, len(corrupt)):
        data[dec.DS2_HEADER_SIZE + block * dec.DS2_BLOCK_SIZE + 1] = 0x01
    path.write_bytes(data)
    alone = tmp_path / 'b.DS2'
    alone.write_bytes(make_ds2(good, QP_FORMAT))

    samples, _ = dec.DS2Decoder().decode_file(str(path))
    expected, _ = dec.DS2Decoder().decode_file(str(alone))

    assert np.count_nonzero(expected) > 0
    # The de-emphasis filter carries a short tail over from the previous segment.
    assert np.array_equal(samples[-len(expected):][256:], expected[256:])


def test_qp_frame_budget_adds_no_frame_when_the_payload_divides_evenly():
    assert dec._qp_frames_supported(28 * 506) == 253
    assert dec._qp_frames_supported(506) == 10


@pytest.mark.skipif(os.name == 'nt', reason='POSIX permission bits')
def test_rewriting_a_private_output_never_exposes_the_temp_file(tmp_path):
    out = tmp_path / 'out.wav'
    out.write_bytes(b'old')
    os.chmod(out, 0o600)

    fd, path = dec._create_temp_beside(str(out))
    os.close(fd)

    assert os.stat(path).st_mode & 0o077 == 0


@pytest.mark.parametrize('stamp', [bytes(12), b'\xff' * 12, b' ' * 12, b'259999999999'])
def test_unset_or_impossible_date_is_left_out(tmp_path, run, stamp):
    from mutagen.mp3 import MP3
    path = write(tmp_path / 'a.DS2')
    data = bytearray(path.read_bytes())
    data[0x26:0x32] = stamp
    path.write_bytes(data)

    code, captured = run(path)

    assert code == 0
    assert 'DPM 6000 · SP 12 kHz' in captured.out
    assert 'TDRC' not in MP3(tmp_path / 'a_converted.mp3').tags


def test_file_cut_inside_a_block_warns(tmp_path, run):
    path = tmp_path / 'a.DS2'
    path.write_bytes(make_ds2([(12, random_payload(i)) for i in range(3)])[:-1])

    code, captured = run(path)

    assert code == 0
    assert 'ends inside a block; ignoring the last 511 bytes' in captured.out


def test_unwritable_output_folder_fails_before_decoding(tmp_path, run, monkeypatch):
    def refuse(directory):
        raise PermissionError('folder is read-only')

    def unexpected(*args):
        raise AssertionError('decoded before checking the folder')

    monkeypatch.setattr(cli, 'check_output_folder', refuse)
    monkeypatch.setattr(cli, 'convert_file', unexpected)

    code, captured = run(write(tmp_path / 'a.DS2'))

    assert code == 1
    assert 'folder is read-only' in captured.out


def test_closed_pipe_ends_without_a_traceback(tmp_path):
    source = write(tmp_path / 'a.DS2')
    reader, writer = os.pipe()
    os.close(reader)
    try:
        result = subprocess.run([sys.executable, cli.__file__, str(source)],
                                stdout=writer, stderr=subprocess.PIPE, timeout=120)
    finally:
        os.close(writer)

    assert result.returncode == 1
    assert b'Traceback' not in result.stderr


def test_header_padding_is_not_shown(tmp_path):
    data = bytearray(write(tmp_path / 'a.DS2').read_bytes())
    data[0x240:0x240 + 30] = b'Ann'.ljust(30, b'\xff')

    assert dec.parse_ds2_header(bytes(data)).author == 'Ann'


def test_symlink_to_another_output_is_replaced_not_mistaken_for_it(tmp_path, run):
    write(tmp_path / 'a.DS2')
    write(tmp_path / 'b.DS2', seed=2)
    link = tmp_path / 'b_converted.mp3'
    try:
        link.symlink_to(tmp_path / 'a_converted.mp3')
    except OSError as exc:
        pytest.skip(f'symlinks unavailable on this platform: {exc}')

    code, captured = run(tmp_path)

    assert code == 0
    assert not link.is_symlink()


CLOSED_PIPE_CASES = {
    'themes': "sys.argv[1:] = ['--themes']",
    'help': "sys.argv[1:] = ['--help']",
    'interrupt': "sys.argv[1:] = ['x']\n"
                 "def run(args, ui): raise KeyboardInterrupt\n"
                 "cli.run = run",
}


@pytest.mark.parametrize('case', CLOSED_PIPE_CASES)
def test_closed_pipe_is_quiet_on_every_exit_path(case):
    code = f"import sys, ds2_to_mp3 as cli\n{CLOSED_PIPE_CASES[case]}\ncli.main()"
    reader, writer = os.pipe()
    os.close(reader)
    try:
        result = subprocess.run([sys.executable, '-c', code], cwd=cli.script_dir,
                                stdout=writer, stderr=subprocess.PIPE, timeout=120)
    finally:
        os.close(writer)

    assert result.stderr == b''
    if case == 'interrupt':
        assert result.returncode == 130
