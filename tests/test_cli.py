"""Behaviour of the command line around the decoder: selection, options, exit codes."""

import os
import sys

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
    import numpy as np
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
