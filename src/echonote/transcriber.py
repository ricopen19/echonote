"""転写モジュール — Haas-ja（sherpa-onnx）/ mlx-whisper ラッパー。プラットフォーム統一出力を返す。"""

from __future__ import annotations

import gc
import os
import shutil
import subprocess
import sys
import tempfile
import wave
from collections.abc import Callable
from contextlib import suppress
from pathlib import Path
from typing import TYPE_CHECKING, Literal

import psutil

if TYPE_CHECKING:
    import numpy as np

Segment = dict  # {"start": float, "end": float, "text": str}
Engine = Literal["haas", "whisper"]

WHISPER_MODELS = ["tiny", "base", "small", "medium", "large-v2", "large-v3", "large-v3-turbo"]

_SAMPLE_RATE = 16_000
_CHUNK_SECONDS = 30
_mlx_model_cache: dict = {}

# Haas-ja
_HAAS_MODEL_REPO = "csukuangfj/sherpa-onnx-nemo-haas-ja-v1.0-int8"
_HAAS_MODEL_FILES = (
    "encoder.int8.onnx",
    "decoder.int8.onnx",
    "joiner.int8.onnx",
    "tokens.txt",
)
_HAAS_MODEL_DIR = Path.home() / ".cache" / "echonote" / "haas-ja-int8"
_HAAS_MIN_CUT_SEC = 22
_HAAS_MAX_CHUNK_SEC = 30
_HAAS_ENERGY_FRAME = 640  # 40ms @ 16kHz
_HAAS_PAUSE_SEC = 1.0
_HAAS_MAX_SEG_SEC = 10.0
_HAAS_END_PAD_SEC = 0.3
_HAAS_SENTENCE_END = ("。", "？", "！", "?", "!")
_WORD_START = (" ", "▁")  # SentencePiece の語頭。sherpa-onnx は空白で返す
_haas_cache: dict = {}  # recognizer のシングルトンキャッシュ

# Windows: システム環境の古い ORT DLL が sherpa-onnx に混入するのを防ぐため
# venv の onnxruntime capi を PE ローダーの検索パスに明示的に追加する。
if sys.platform == "win32":
    try:
        import onnxruntime as _ort

        os.add_dll_directory(str(Path(_ort.__file__).parent / "capi"))
        del _ort
    except Exception:
        pass


def _get_cpu_threads() -> int:
    """CPU スレッド数を返す。ECHONOTE_CPU_THREADS 環境変数でオーバーライド可能。

    デフォルト: 物理コア数 // 2（HT/SMT を除いた実コアの半分）。
    """
    env = os.environ.get("ECHONOTE_CPU_THREADS", "")
    if env.isdigit() and int(env) > 0:
        return int(env)
    physical = psutil.cpu_count(logical=False) or 2
    return max(1, physical // 2)


def haas_models_cached() -> bool:
    """Haas モデルがローカルにキャッシュ済みか返す。"""
    return all((_HAAS_MODEL_DIR / f).exists() for f in _HAAS_MODEL_FILES)


def _ensure_haas_assets() -> Path:
    """Haas モデルディレクトリを返す。未DLなら自動ダウンロード。"""
    from huggingface_hub import snapshot_download

    _HAAS_MODEL_DIR.mkdir(parents=True, exist_ok=True)

    if not haas_models_cached():
        print("[transcriber] Haas モデルをダウンロード中（初回のみ）...", flush=True)
        snapshot_download(
            repo_id=_HAAS_MODEL_REPO,
            local_dir=str(_HAAS_MODEL_DIR),
            allow_patterns=list(_HAAS_MODEL_FILES),
        )

    return _HAAS_MODEL_DIR


def _get_haas_recognizer():
    """Haas recognizer をシングルトンとして返す。"""
    import sherpa_onnx

    if "recognizer" not in _haas_cache:
        model_dir = _ensure_haas_assets()
        _haas_cache["recognizer"] = sherpa_onnx.OfflineRecognizer.from_transducer(
            encoder=str(model_dir / "encoder.int8.onnx"),
            decoder=str(model_dir / "decoder.int8.onnx"),
            joiner=str(model_dir / "joiner.int8.onnx"),
            tokens=str(model_dir / "tokens.txt"),
            model_type="nemo_transducer",
            num_threads=_get_cpu_threads(),
            provider="cpu",
        )
    return _haas_cache["recognizer"]


def _split_haas_chunks(audio: np.ndarray) -> list[tuple[int, np.ndarray]]:
    """16kHz 音声を 30 秒以下の塊に分割する（22〜30 秒でエネルギー最小の箇所を切る）。"""
    if len(audio) == 0:
        return []

    max_samples = _HAAS_MAX_CHUNK_SEC * _SAMPLE_RATE
    min_cut = _HAAS_MIN_CUT_SEC * _SAMPLE_RATE
    chunks: list[tuple[int, np.ndarray]] = []
    offset = 0

    while len(audio) - offset > max_samples:
        stop = min(max_samples, len(audio) - offset - _SAMPLE_RATE)
        end = stop - stop % _HAAS_ENERGY_FRAME
        region = audio[offset + min_cut : offset + end].reshape(-1, _HAAS_ENERGY_FRAME)
        min_idx = int((region**2).mean(axis=1).argmin())
        cut = min_cut + min_idx * _HAAS_ENERGY_FRAME + _HAAS_ENERGY_FRAME // 2
        chunks.append((offset, audio[offset : offset + cut]))
        offset += cut

    chunks.append((offset, audio[offset:]))
    return chunks


def _segmentize_haas_tokens(
    tokens: list[str],
    timestamps: list[float],
    chunk_start_sec: float,
    chunk_end_sec: float,
) -> list[Segment]:
    """トークン列と時刻列（塊先頭からの秒）を区切り条件に従ってセグメント化する。"""
    segments: list[Segment] = []
    cur: dict | None = None

    def _flush() -> None:
        if cur is None:
            return
        text = cur["text"].replace("▁", "").strip()
        if text:
            segments.append(
                {
                    "start": cur["start"],
                    "end": min(cur["last"] + _HAAS_END_PAD_SEC, chunk_end_sec),
                    "text": text,
                }
            )

    prev_tok = ""
    for tok, ts in zip(tokens, timestamps):
        st = chunk_start_sec + ts
        # 空白（または ▁）始まりのトークンは語の頭。その直後の続きトークンは同じ語なので切らない
        inside_word = prev_tok.startswith(_WORD_START) and not tok.startswith(_WORD_START)
        prev_tok = tok
        if cur is not None and not inside_word and (
            st - cur["last"] >= _HAAS_PAUSE_SEC or st - cur["start"] >= _HAAS_MAX_SEG_SEC
        ):
            _flush()
            cur = None
        if cur is None:
            cur = {"start": st, "text": "", "last": st}
        cur["text"] += tok
        cur["last"] = st
        if tok.endswith(_HAAS_SENTENCE_END):
            _flush()
            cur = None

    _flush()
    return segments


def _stream_haas(
    audio_path: str,
    on_chunk: Callable[[int, int, float, float], None] | None = None,
):
    """Haas-ja（sherpa-onnx）で音声を転写し、セグメントを順次 yield する。"""
    import numpy as np

    recognizer = _get_haas_recognizer()

    # 16kHz WAV に変換
    fd, tmp_wav = tempfile.mkstemp(suffix=".wav")
    os.close(fd)
    try:
        subprocess.run(
            ["ffmpeg", "-y", "-i", audio_path, "-ar", str(_SAMPLE_RATE), "-ac", "1", "-c:a", "pcm_s16le", tmp_wav],
            capture_output=True,
            check=True,
        )
        with wave.open(tmp_wav) as wf:
            frames = wf.readframes(wf.getnframes())
            audio = np.frombuffer(frames, dtype=np.int16).astype(np.float32) / 32768.0
    finally:
        with suppress(OSError):
            os.unlink(tmp_wav)

    chunks = _split_haas_chunks(audio)
    total = len(chunks)
    for idx, (start_sample, samples) in enumerate(chunks):
        chunk_start_sec = start_sample / _SAMPLE_RATE
        chunk_end_sec = chunk_start_sec + len(samples) / _SAMPLE_RATE

        if on_chunk:
            on_chunk(idx, total, chunk_start_sec / 60, chunk_end_sec / 60)

        stream = recognizer.create_stream()
        stream.accept_waveform(_SAMPLE_RATE, samples)
        recognizer.decode_stream(stream)
        result = stream.result

        if len(result.timestamps) != len(result.tokens):
            # 時刻が取れない版では本文を落とさず、塊全体を1セグメントにする
            if text := result.text.strip():
                yield {"start": chunk_start_sec, "end": chunk_end_sec, "text": text}
            continue

        yield from _segmentize_haas_tokens(
            result.tokens,
            result.timestamps,
            chunk_start_sec=chunk_start_sec,
            chunk_end_sec=chunk_end_sec,
        )


def _check_ffmpeg() -> None:
    if shutil.which("ffmpeg") is None:
        raise RuntimeError(
            "ffmpeg が見つかりません。インストールしてください。\n"
            "  Windows: https://ffmpeg.org/download.html\n"
            "  Mac: brew install ffmpeg"
        )


def _patch_mlx_model_cache() -> None:
    """mlx-whisper の load_model にモジュールレベルキャッシュを注入する。"""
    try:
        import mlx_whisper.load_models as _lm
    except ImportError:
        return
    if getattr(_lm, "_echonote_patched", False):
        return
    _orig = _lm.load_model

    def _cached(path_or_hf_repo: str):
        if path_or_hf_repo not in _mlx_model_cache:
            _mlx_model_cache[path_or_hf_repo] = _orig(path_or_hf_repo)
        return _mlx_model_cache[path_or_hf_repo]

    _lm.load_model = _cached
    _lm._echonote_patched = True


def _stream_mlx_whisper(
    audio_path: str,
    model_size: str,
    language: str,
):
    import mlx_whisper

    _patch_mlx_model_cache()

    _MODEL_MAP = {
        "large-v3-turbo": "mlx-community/whisper-large-v3-turbo",
        "large-v3": "mlx-community/whisper-large-v3",
        "medium": "mlx-community/whisper-medium",
        "small": "mlx-community/whisper-small",
        "base": "mlx-community/whisper-base",
        "tiny": "mlx-community/whisper-tiny",
    }
    repo = _MODEL_MAP.get(model_size, f"mlx-community/whisper-{model_size}")
    lang = language if language != "auto" else None
    chunk_samples = _SAMPLE_RATE * _CHUNK_SECONDS

    audio = mlx_whisper.audio.load_audio(audio_path)
    try:
        offset = 0
        while offset < len(audio):
            chunk = audio[offset : offset + chunk_samples]
            offset_sec = offset / _SAMPLE_RATE
            result = mlx_whisper.transcribe(chunk, path_or_hf_repo=repo, language=lang)
            for s in result.get("segments", []):
                text = s["text"].strip()
                if text:
                    yield {"start": s["start"] + offset_sec, "end": s["end"] + offset_sec, "text": text}
            try:
                import mlx.core as mx

                mx.clear_cache()
            except AttributeError:
                pass
            offset += chunk_samples
    finally:
        _mlx_model_cache.clear()
        gc.collect()


def transcribe_stream(
    audio_path: str | Path,
    engine: Engine = "haas",
    model_size: str = "large-v3-turbo",
    language: str = "ja",
    on_chunk: Callable[[int, int, float, float], None] | None = None,
):
    """音声ファイルを転写し、セグメントを順次 yield する。

    engine: "haas"（デフォルト・日本語専用）または "whisper"（Mac のみ mlx-whisper）。
    on_chunk(idx, total, start_min, end_min): 区間処理開始時に呼ばれるコールバック。
    """
    _check_ffmpeg()
    audio_path = str(audio_path)

    if engine == "haas":
        yield from _stream_haas(audio_path, on_chunk=on_chunk)
        return

    if engine == "whisper":
        if sys.platform != "darwin":
            raise RuntimeError("Whisper エンジンは Mac（mlx-whisper）でのみ利用できます。")
        try:
            yield from _stream_mlx_whisper(audio_path, model_size, language)
        except ImportError as e:
            raise RuntimeError(
                "mlx-whisper がインストールされていません。`uv sync --extra mac` を実行してください。"
            ) from e
        return

    raise ValueError(f"未対応のエンジンです: {engine}")


def transcribe(
    audio_path: str | Path,
    engine: Engine = "haas",
    model_size: str = "large-v3-turbo",
    language: str = "ja",
) -> list[Segment]:
    """音声ファイルを転写して [{start, end, text}] を返す。"""
    return list(
        transcribe_stream(
            audio_path,
            engine=engine,
            model_size=model_size,
            language=language,
        )
    )
