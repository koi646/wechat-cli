"""Local audio conversion and whisper.cpp inference, always in a private temporary directory."""
import subprocess
import wave
from pathlib import Path
from tempfile import TemporaryDirectory


class AudioError(ValueError):
    pass


def run_tool(args):
    try:
        subprocess.run(args, check=True, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                       stderr=subprocess.DEVNULL, timeout=180)
    except FileNotFoundError as exc:
        raise AudioError(f'missing local dependency: {args[0]}') from exc
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired) as exc:
        raise AudioError(f'{args[0]} failed or timed out') from exc


def check_model(model):
    if not model:
        raise AudioError('configure a local ggml .bin model with --model, WECHAT_CLI_MODEL, or config.json (voice_model)')
    path = Path(model).expanduser()
    if path.suffix.lower() == '.gguf':
        raise AudioError('GGUF is incompatible; use a whisper.cpp ggml .bin model')
    try:
        with path.open('rb') as f:
            magic = f.read(4)
    except OSError as exc:
        raise AudioError('cannot open local model; check --model') from exc
    if magic != b'lmgg' or path.suffix.lower() != '.bin':
        raise AudioError('expected whisper.cpp ggml .bin; GGUF is incompatible')
    return path.resolve()


def packets(data, pos):
    if pos >= len(data):
        raise AudioError('empty or truncated audio header')
    while pos < len(data):
        if pos + 2 > len(data):
            raise AudioError('truncated packet length')
        size = int.from_bytes(data[pos:pos + 2], 'little')
        pos += 2
        if not size or pos + size > len(data):
            raise AudioError('invalid audio packet length')
        yield data[pos:pos + size]
        pos += size


def _find_libopus():
    from ctypes.util import find_library

    name = find_library('opus')
    if name:
        return name
    for candidate in (
        '/opt/homebrew/lib/libopus.dylib',
        '/opt/homebrew/lib/libopus.0.dylib',
        '/usr/local/lib/libopus.dylib',
        '/usr/local/lib/libopus.0.dylib',
    ):
        if Path(candidate).is_file():
            return candidate
    return None


def opus_pcm(data, out):
    import ctypes as ct

    name = _find_libopus()
    if not name:
        raise AudioError('missing local dependency: libopus')
    lib = ct.CDLL(name)
    lib.opus_decoder_create.argtypes = [ct.c_int, ct.c_int, ct.POINTER(ct.c_int)]
    lib.opus_decoder_create.restype = ct.c_void_p
    lib.opus_decode.argtypes = [ct.c_void_p, ct.c_char_p, ct.c_int32, ct.POINTER(ct.c_int16),
                                ct.c_int, ct.c_int]
    lib.opus_decoder_destroy.argtypes = [ct.c_void_p]
    lib.opus_decoder_destroy.restype = None
    err = ct.c_int()
    decoder = lib.opus_decoder_create(16000, 1, ct.byref(err))
    if not decoder:
        raise AudioError('cannot initialize libopus')
    try:
        pcm = (ct.c_int16 * 1920)()  # 120 ms is the maximum Opus packet duration.
        for packet in packets(data, 16):
            samples = lib.opus_decode(decoder, packet, len(packet), pcm, len(pcm), 0)
            if samples <= 0:
                raise AudioError('invalid Opus packet')
            out.writeframesraw(ct.string_at(pcm, samples * 2))
    finally:
        lib.opus_decoder_destroy(decoder)


def convert(data, directory, wav):
    opus = data.startswith(b'#!OPUS_RAW_V1')
    silk = data.startswith(b'\x02#!SILK_V3')
    if opus or silk:
        with wave.open(str(wav), 'wb') as out:
            out.setparams((1, 2, 16000, 0, 'NONE', ''))
            if opus:
                opus_pcm(data, out)
            else:
                for packet in packets(data, 10):
                    if len(packet) > 1024:
                        raise AudioError('invalid SILK packet size')
                try:
                    import pilk
                except ImportError as exc:
                    raise AudioError('missing optional Python dependency: pilk') from exc
                src, pcm = directory / 'audio.silk', directory / 'audio.pcm'
                src.write_bytes(data)
                try:
                    pilk.decode(str(src), str(pcm), pcm_rate=16000)
                except Exception as exc:
                    raise AudioError('invalid SILK audio') from exc
                if not pcm.is_file() or not pcm.stat().st_size:
                    raise AudioError('empty SILK recording')
                out.writeframes(pcm.read_bytes())
        return
    source = directory / 'input'
    source.write_bytes(data)
    # Restrict demuxers and protocols to self-contained local audio.
    run_tool(['ffmpeg', '-nostdin', '-v', 'error', '-protocol_whitelist', 'file',
              '-format_whitelist', 'wav,aiff,ogg,flac,mp3', '-i', str(source),
              '-map', '0:a:0', '-ar', '16000', '-ac', '1', '-c:a', 'pcm_s16le', str(wav)])


def recognize(data, model, whisper_cli='whisper-cli', language='auto'):
    with TemporaryDirectory(prefix='wechat-voice-') as name:
        directory = Path(name)
        wav = directory / 'voice.wav'
        convert(data, directory, wav)
        prefix = directory / 'transcript'
        tool = (whisper_cli or 'whisper-cli').strip() or 'whisper-cli'
        if tool.startswith('~') or '/' in tool or '\\' in tool:
            tool = str(Path(tool).expanduser())
        lang = (language or 'auto').strip() or 'auto'
        run_tool([tool, '-ng', '-m', str(model), '-l', lang, '-f', str(wav),
                  '-otxt', '-of', str(prefix)])
        path = prefix.with_suffix('.txt')
        if not path.is_file():
            raise AudioError('whisper-cli did not write a transcript')
        text = path.read_text(encoding='utf-8').strip()
        if not text:
            raise AudioError('whisper-cli returned empty text')
        return text
