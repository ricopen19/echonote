"""Gradio アプリ — エントリーポイント。"""

from __future__ import annotations

import re
import tempfile
from pathlib import Path
from typing import get_args

import gradio as gr

from echonote import config as cfg
from echonote import diarizer, exporter, llm, transcriber, trimmer

_SETTINGS = cfg.load_settings()
_PROMPTS_DIR = Path(__file__).parent / "prompts"
_OLLAMA_URL = "http://localhost:11434/v1"


def _fmt_sec(sec: int) -> str:
    m, s = divmod(sec, 60)
    h, m = divmod(m, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m:02d}:{s:02d}"


def _on_audio_upload(audio_path):
    if audio_path is None:
        return 0.0
    return trimmer.get_duration(audio_path)


def _update_trim_info(start, end, duration):
    if duration <= 0:
        return ""
    s, e, dur = float(start or 0), float(end or 0), float(duration)
    if s <= 0.5 and e >= dur - 0.5:
        return f"全体を転写（{_fmt_sec(int(dur))}）"
    return f"✂️ **{_fmt_sec(int(s))} 〜 {_fmt_sec(int(e))}**（{_fmt_sec(max(0, int(e - s)))} を転写）"


_WAVEFORM_HTML = """
<div id="echonote-player" style="background:#1e1e2e;border-radius:8px;padding:16px;margin:4px 0;user-select:none;">
  <div id="echonote-waveform" style="min-height:100px;cursor:col-resize;"></div>
  <div style="display:flex;align-items:center;gap:12px;margin-top:10px;">
    <button id="echonote-play-btn"
            onclick="if(window.echonoteWS)window.echonoteWS.playPause()"
            style="background:#4a9eff;color:#fff;border:none;border-radius:50%;width:40px;height:40px;cursor:pointer;font-size:16px;display:flex;align-items:center;justify-content:center;flex-shrink:0;">▶</button>
    <span id="echonote-time" style="font-family:monospace;color:#aaa;font-size:13px;flex-shrink:0;">0:00 / 0:00</span>
    <span id="echonote-region-info" style="margin-left:auto;color:#4a9eff;font-size:13px;font-weight:500;"></span>
  </div>
  <p style="color:#555;font-size:11px;margin:8px 0 0;text-align:center;">波形の端をドラッグしてトリム範囲を選択 · クリックで再生位置を移動</p>
</div>
"""

_HEAD_SCRIPT = """<script type="module">
// launch(js=) の実行保証が不明なため head= に script タグを直接注入
import WaveSurfer from 'https://cdn.jsdelivr.net/npm/wavesurfer.js@7/dist/wavesurfer.esm.js';
import RegionsPlugin from 'https://cdn.jsdelivr.net/npm/wavesurfer.js@7/dist/plugins/regions.esm.js';

function fmtSec(s) {
    s = Math.max(0, s);
    const m = Math.floor(s / 60), sec = Math.floor(s % 60);
    return `${m}:${sec.toString().padStart(2, '0')}`;
}

function setGradioNum(elemId, value) {
    const el = document.getElementById(elemId);
    if (!el) return;
    const input = el.querySelector('input[type="number"]');
    if (!input) return;
    const setter = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value').set;
    setter.call(input, String(value));
    input.dispatchEvent(new Event('input', { bubbles: true }));
    input.dispatchEvent(new Event('change', { bubbles: true }));
}

function initPlayer(url) {
    if (window.echonoteWS) { window.echonoteWS.destroy(); window.echonoteWS = null; }
    const container = document.getElementById('echonote-waveform');
    if (!container) { setTimeout(() => initPlayer(url), 200); return; }
    container.innerHTML = '';

    const regions = RegionsPlugin.create();
    const ws = window.echonoteWS = WaveSurfer.create({
        container,
        waveColor: '#4a9eff',
        progressColor: '#1a5eb5',
        height: 100,
        plugins: [regions],
    });
    ws.load(url);

    ws.on('ready', () => {
        const dur = ws.getDuration();
        regions.addRegion({
            start: 0, end: dur,
            color: 'rgba(74,158,255,0.2)',
            drag: true, resize: true,
        });
        const timeEl = document.getElementById('echonote-time');
        if (timeEl) timeEl.textContent = `0:00 / ${fmtSec(dur)}`;
        const infoEl = document.getElementById('echonote-region-info');
        if (infoEl) infoEl.textContent = '';
        setGradioNum('echonote-trim-start', 0);
        setGradioNum('echonote-trim-end', dur);
    });

    ws.on('timeupdate', (t) => {
        const timeEl = document.getElementById('echonote-time');
        if (timeEl) timeEl.textContent = `${fmtSec(t)} / ${fmtSec(ws.getDuration())}`;
        const btn = document.getElementById('echonote-play-btn');
        if (btn) btn.textContent = ws.isPlaying() ? '⏸' : '▶';
    });

    ws.on('finish', () => {
        const btn = document.getElementById('echonote-play-btn');
        if (btn) btn.textContent = '▶';
    });

    regions.on('region-updated', (region) => {
        setGradioNum('echonote-trim-start', region.start);
        setGradioNum('echonote-trim-end', region.end);
        const infoEl = document.getElementById('echonote-region-info');
        if (infoEl) infoEl.textContent = `✂️ ${fmtSec(region.start)} 〜 ${fmtSec(region.end)}`;
    });
}

// ファイル選択時に Object URL を生成 → サーバー URL 形式に依存しない
function _loadFile(file) {
    if (!file) return;
    if (window._echonoteObjUrl) URL.revokeObjectURL(window._echonoteObjUrl);
    window._echonoteObjUrl = URL.createObjectURL(file);
    initPlayer(window._echonoteObjUrl);
}

let watchedInput = null;
let dropWatched = false;
setInterval(() => {
    const container = document.getElementById('echonote-file-input');
    if (!container) return;

    // D&D: Gradio が Svelte で横取りするため change イベントが発火しない
    // → capture フェーズで drop を先取りして dataTransfer から File を取得
    if (!dropWatched) {
        dropWatched = true;
        container.addEventListener('drop', (e) => {
            const file = e.dataTransfer && e.dataTransfer.files && e.dataTransfer.files[0];
            _loadFile(file);
        }, true);
    }

    const fileInput = container.querySelector('input[type="file"]');
    if (!fileInput || fileInput === watchedInput) return;
    watchedInput = fileInput;
    fileInput.addEventListener('change', (e) => {
        _loadFile(e.target.files && e.target.files[0]);
    });
}, 500);
</script>"""

_INVALID_FNAME = re.compile(r'[/\\:*?"<>|\x00-\x1f]')


def _list_templates() -> list[str]:
    return sorted(p.stem for p in _PROMPTS_DIR.glob("*.txt"))


def _load_prompt(name: str) -> str:
    path = _PROMPTS_DIR / f"{name}.txt"
    return path.read_text(encoding="utf-8") if path.exists() else ""


def _build_prompt(template_text: str, segments: list[cfg.Settings]) -> str:
    transcript = exporter.segments_to_transcript(segments)
    return template_text.replace("{transcript}", transcript)


# ── Tab 1: 文字起こし ──────────────────────────────────────────────────────────

def _model_cached(model_size: str) -> bool:
    """faster-whisper モデルがローカルにキャッシュ済みか確認する。"""
    import glob
    import os
    cache = os.path.expanduser("~/.cache/huggingface/hub")
    pattern = f"{cache}/models--Systran--faster-whisper-{model_size}"
    return bool(glob.glob(pattern))


def _do_transcribe(audio_path, engine, model_size, language, do_diarize, diarize_backend, n_speakers_val, chunk_minutes_str, trim_start, trim_end):
    if audio_path is None:
        raise gr.Error("音声ファイルをアップロードしてください。")

    duration = trimmer.get_duration(audio_path)
    if trim_start > 0 or (duration > 0 and trim_end < duration - 1):
        audio_path = trimmer.trim(audio_path, trim_start, trim_end if trim_end > 0 else 0)

    chunk_minutes = int(chunk_minutes_str.replace("分", ""))
    llm.try_unload(_SETTINGS.effective_llm_url(), _SETTINGS.effective_llm_model())

    engine_key = "moonshine" if engine == "Moonshine" else "whisper"
    if engine_key == "moonshine":
        init_status = "⏳ Moonshine モデルを読み込み中（初回はダウンロードあり）..."
    elif _SETTINGS.platform.value == "mac":
        init_status = "⏳ モデルを読み込み中..."
    elif not _model_cached(model_size):
        init_status = f"⬇️ faster-whisper/{model_size} モデルをダウンロード中（初回のみ）..."
    else:
        init_status = "⏳ モデルを読み込み中..."

    yield [], "", gr.update(visible=False), gr.update(visible=False), init_status, gr.update(choices=["全話者"], value="全話者")

    status = {"text": "🔄 文字起こし中..."}

    def on_chunk(idx: int, total: int, start_min: float, end_min: float) -> None:
        if total == 1:
            status["text"] = "🔄 文字起こし中..."
        else:
            status["text"] = (
                f"🔄 チャンク {idx + 1} / {total} 処理中"
                f"（{start_min:.0f}〜{end_min:.0f} 分）"
            )

    segments: list[dict] = []
    try:
        for seg in transcriber.transcribe_stream(
            audio_path,
            model_size=model_size,
            language=language,
            settings=_SETTINGS,
            on_chunk=on_chunk,
            chunk_minutes=chunk_minutes,
            engine=engine_key,
        ):
            segments.append(seg)
            yield (
                segments,
                exporter.segments_to_transcript(segments),
                gr.update(visible=False),
                gr.update(visible=False),
                status["text"],
                gr.update(choices=["全話者"], value="全話者"),
            )
    except Exception as e:
        import traceback
        traceback.print_exc()
        raise gr.Error(f"{type(e).__name__}: {e}") from e

    if not do_diarize:
        done = f"✅ 文字起こし完了（{len(segments)} セグメント）"
        yield segments, exporter.segments_to_transcript(segments), gr.update(visible=False), gr.update(visible=False), done, gr.update(choices=["全話者"], value="全話者")
        return

    n_speakers = int(n_speakers_val) if n_speakers_val else None

    diarize_status = "⏳ 話者分離中（数分かかります）..."
    yield segments, exporter.segments_to_transcript(segments), gr.update(visible=False), gr.update(visible=False), diarize_status, gr.update(choices=["全話者"], value="全話者")
    try:
        segments, backend = diarizer.diarize(audio_path, _SETTINGS.effective_hf_token(), segments, n_speakers=n_speakers, backend=diarize_backend)
    except (ValueError, ImportError) as e:
        raise gr.Error(str(e)) from e
    except Exception as e:
        import traceback
        traceback.print_exc()
        raise gr.Error(f"話者分離エラー: {type(e).__name__}: {e}") from e

    speakers = sorted({s.get("speaker", "") for s in segments if s.get("speaker")})
    df_data = [[spk, ""] for spk in speakers]
    done = f"✅ 文字起こし + 話者分離完了（{len(segments)} セグメント / {backend}）"
    yield (
        segments,
        exporter.segments_to_transcript(segments),
        gr.update(value=df_data, visible=True),
        gr.update(visible=True),
        done,
        gr.update(choices=["全話者"] + speakers, value="全話者"),
    )


def _rename_speakers(items: list[dict], df) -> list[dict]:
    """話者表の名前を話者ラベルから付け直す。ラベルは "label" に保ち、名前が空欄ならラベルに戻す。"""
    rows = df.values.tolist() if hasattr(df, "values") else (df or [])
    mapping = {
        str(row[0]): str(row[1]).strip()
        for row in rows
        if len(row) >= 2 and row[0] and row[1] is not None and str(row[1]).strip()
    }
    updated = []
    for item in items:
        label = item.get("label") or item.get("speaker", "")
        updated.append({**item, "label": label, "speaker": mapping.get(label, label) if label else ""})
    return updated


def _do_apply_speakers(segments: list[dict], df):
    updated = _rename_speakers(segments, df)
    new_speakers = sorted({s.get("speaker", "") for s in updated if s.get("speaker")})
    return updated, exporter.segments_to_transcript(updated), gr.update(choices=["全話者"] + new_speakers, value="全話者")


def _do_filter_transcript(segments: list[dict], speaker: str) -> str:
    if not segments or speaker == "全話者":
        return exporter.segments_to_transcript(segments)
    filtered = [s for s in segments if s.get("speaker") == speaker]
    return exporter.segments_to_transcript(filtered)


# ── セクション検出ヘルパー ───────────────────────────────────────────────────────

def _section_text(section_segments: list[dict]) -> str:
    lines = []
    for s in section_segments:
        speaker = s.get("speaker", "")
        prefix = f"{speaker}: " if speaker else ""
        lines.append(f"{prefix}{s['text'].strip()}")
    return "\n".join(lines)


_SHOW: list[str] = []
_HIDE: list[str] = ["echonote-hidden"]


def _build_section_ui(sections: list, page: int) -> tuple:
    """nav_outputs (16 要素) に対応するタプルを返す。
    visible トグルの代わりに elem_classes で表示制御し Gradio 6 の DOM 再挿入バグを回避する。
    """
    n = len(sections)
    if n == 0:
        return (
            0,
            gr.update(value=""),
            gr.update(value="", visible=False),
            gr.update(elem_classes=_HIDE),           # copy_btn
            *[gr.update(elem_classes=_HIDE) for _ in range(7)],
            gr.update(elem_classes=_HIDE),           # prev
            gr.update(elem_classes=_HIDE),           # next
            gr.update(value=""),                     # display
            gr.update(elem_classes=_HIDE),           # jump_input
            gr.update(elem_classes=_HIDE),           # jump_btn
        )
    page = max(0, min(page, n - 1))
    text = _section_text(sections[page])
    header = f"**セクション {page + 1} / {n}**"
    if n <= 7:
        btn_updates = [
            gr.update(
                value=str(i + 1), elem_classes=_SHOW,
                variant="primary" if i == page else "secondary",
            ) if i < n else gr.update(elem_classes=_HIDE)
            for i in range(7)
        ]
        return (
            page,
            gr.update(value=header),
            gr.update(value=text, visible=True),
            gr.update(elem_classes=_SHOW),           # copy_btn
            *btn_updates,
            gr.update(elem_classes=_HIDE),           # prev
            gr.update(elem_classes=_HIDE),           # next
            gr.update(value=""),                     # display
            gr.update(elem_classes=_HIDE),           # jump_input
            gr.update(elem_classes=_HIDE),           # jump_btn
        )
    return (
        page,
        gr.update(value=header),
        gr.update(value=text, visible=True),
        gr.update(elem_classes=_SHOW),               # copy_btn
        *[gr.update(elem_classes=_HIDE) for _ in range(7)],
        gr.update(elem_classes=_SHOW),               # prev
        gr.update(elem_classes=_SHOW),               # next
        gr.update(value=f"{page + 1} / {n}"),        # display
        gr.update(elem_classes=_SHOW),               # jump_input
        gr.update(elem_classes=_SHOW),               # jump_btn
    )


def _do_detect_sections(segments, gap_sec):
    if not segments:
        raise gr.Error("先に文字起こしを実行してください。")
    sections = exporter.split_by_gap(segments, float(gap_sec))
    return (sections,) + _build_section_ui(sections, 0)


def _nav_prev(sections, page):
    return _build_section_ui(sections, max(0, int(page) - 1))


def _nav_next(sections, page):
    return _build_section_ui(sections, min(len(sections) - 1, int(page) + 1))


def _nav_jump(sections, jump_val):
    n = len(sections)
    page = max(0, min(int(jump_val or 1) - 1, n - 1))
    return _build_section_ui(sections, page)


def _make_nav_page(idx: int):
    def _fn(sections):
        return _build_section_ui(sections, idx)
    return _fn


# ── Tab 2: 記録生成 ───────────────────────────────────────────────────────────

def _on_template_change(template_label: str) -> str:
    return _load_prompt(template_label)


def _do_save_overwrite(name: str, content: str) -> str:
    if not name:
        return "⚠️ テンプレートが選択されていません。"
    (_PROMPTS_DIR / f"{name}.txt").write_text(content, encoding="utf-8")
    return f"✅ 「{name}」を保存しました。"


def _do_create_template(new_name: str, content: str):
    new_name = new_name.strip()
    if not new_name:
        return gr.update(), gr.update(), "⚠️ テンプレート名を入力してください。"
    if _INVALID_FNAME.search(new_name):
        return gr.update(), gr.update(), "⚠️ テンプレート名に使えない文字が含まれています。"
    if (_PROMPTS_DIR / f"{new_name}.txt").exists():
        return gr.update(), gr.update(), f"⚠️「{new_name}」は既に存在します。"
    (_PROMPTS_DIR / f"{new_name}.txt").write_text(content, encoding="utf-8")
    choices = _list_templates()
    return gr.update(choices=choices, value=new_name), "", f"✅ 「{new_name}」を作成しました。"


def _do_delete_template(name: str):
    if not name:
        return gr.update(), gr.update(), "⚠️ テンプレートが選択されていません。"
    if len(_list_templates()) <= 1:
        return gr.update(), gr.update(), "⚠️ 最後のテンプレートは削除できません。"
    (_PROMPTS_DIR / f"{name}.txt").unlink(missing_ok=True)
    remaining = _list_templates()
    new_val = remaining[0] if remaining else ""
    return (
        gr.update(choices=remaining, value=new_val),
        gr.update(value=_load_prompt(new_val) if new_val else ""),
        f"🗑️ 「{name}」を削除しました。",
    )


def _do_generate(segments, prompt_template, llm_url, llm_model):
    import gc
    if not segments:
        raise gr.Error("先に文字起こしを実行してください。")

    prompt = _build_prompt(prompt_template, segments)

    output = ""
    try:
        for chunk in llm.complete(prompt, base_url=llm_url, model=llm_model, stream=True):
            output += chunk
            yield output
    except llm.LLMConnectionError as e:
        raise gr.Error(str(e)) from e
    except llm.LLMError as e:
        raise gr.Error(str(e)) from e
    finally:
        gc.collect()


def _do_download_md(content: str):
    if not content:
        raise gr.Error("先に記録を生成してください。")
    with tempfile.NamedTemporaryFile(suffix=".md", delete=False, mode="w", encoding="utf-8") as tmp:
        tmp.write(content)
        return gr.update(value=tmp.name, visible=True)


def _do_download_docx(content: str):
    if not content:
        raise gr.Error("先に記録を生成してください。")
    data = exporter.to_docx(content)
    with tempfile.NamedTemporaryFile(suffix=".docx", delete=False, mode="wb") as tmp:
        tmp.write(data)
        return gr.update(value=tmp.name, visible=True)


# ── Tab 3: 貼り付け転写 ───────────────────────────────────────────────────────

def _aligned_to_text(aligned: list[dict]) -> str:
    return "\n\n".join(f"【{b['speaker']}】\n{b['text']}" for b in aligned)


def _do_paste_diarize(audio_path, paste_text, n_speakers_val, min_turn_sec):
    if audio_path is None:
        raise gr.Error("音声ファイルをアップロードしてください。")
    if not paste_text or not paste_text.strip():
        raise gr.Error("テキストを貼り付けてください。")

    n_speakers = None
    if n_speakers_val:
        n_speakers = max(2, int(n_speakers_val))

    yield [], "⏳ 話者分離中（数分かかります）...", "", gr.update(visible=False), gr.update(visible=False), gr.update(visible=False), gr.update(choices=["全話者"], value="全話者"), gr.update(visible=False)

    try:
        timeline = diarizer.diarize_standalone(audio_path, n_speakers=n_speakers, min_turn_sec=float(min_turn_sec or 2.0))
    except (ValueError, ImportError) as e:
        raise gr.Error(str(e)) from e
    except Exception as e:
        raise gr.Error(f"話者分離エラー: {type(e).__name__}: {e}") from e

    aligned = diarizer.align_text_to_speakers(paste_text, timeline)
    output = _aligned_to_text(aligned)
    speakers = sorted({b["speaker"] for b in aligned})
    df_data = [[spk, ""] for spk in speakers]
    n_detected = len({t["speaker"] for t in timeline})

    yield (
        aligned,
        f"✅ 完了（{n_detected}話者検出）",
        output,
        gr.update(value=df_data, visible=True),
        gr.update(visible=True),
        gr.update(visible=True),
        gr.update(choices=["全話者"] + speakers, value="全話者"),
        gr.update(visible=True),
    )


def _do_paste_apply_speakers(aligned: list[dict], df):
    updated = _rename_speakers(aligned, df)
    new_speakers = sorted({b["speaker"] for b in updated})
    return updated, _aligned_to_text(updated), gr.update(choices=["全話者"] + new_speakers, value="全話者", interactive=True)


def _do_paste_filter(aligned: list[dict], speaker: str) -> str:
    if not aligned or speaker == "全話者":
        return _aligned_to_text(aligned)
    return _aligned_to_text([b for b in aligned if b["speaker"] == speaker])


def _do_paste_refine(aligned: list[dict], llm_url: str, llm_model: str):
    if not aligned:
        raise gr.Error("先に話者分離を実行してください。")
    try:
        updated = diarizer.refine_speakers_with_llm(aligned, llm_url, llm_model)
    except Exception as e:
        raise gr.Error(f"LLM補正エラー: {e}") from e
    updated = [{**b, "label": b["speaker"]} for b in updated]  # 補正結果を新しいラベルにする
    new_speakers = sorted({b["speaker"] for b in updated})
    df_data = [[spk, ""] for spk in new_speakers]
    return (
        updated,
        _aligned_to_text(updated),
        gr.update(value=df_data, visible=True),
        gr.update(choices=["全話者"] + new_speakers, value="全話者"),
    )


def _do_paste_download(content: str):
    if not content:
        raise gr.Error("先に話者分離を実行してください。")
    with tempfile.NamedTemporaryFile(suffix=".txt", delete=False, mode="w", encoding="utf-8") as tmp:
        tmp.write(content)
        return gr.update(value=tmp.name, visible=True)


def _detect_ollama():
    try:
        import requests as _req
        resp = _req.get("http://localhost:11434/api/tags", timeout=5)
        if resp.status_code == 200:
            if models := [m["name"] for m in resp.json().get("models", [])]:
                return gr.update(choices=models, value=models[0]), "✅ Ollama が見つかりました。"
            return gr.update(), "⚠️ Ollama は起動していますがモデルがありません。"
    except Exception:
        pass
    return gr.update(), "⚠️ Ollama が見つかりません。インストールされているか確認してください。"


def _apply_settings(model, token):
    _SETTINGS.ui_overrides["llm_url"] = _OLLAMA_URL
    _SETTINGS.ui_overrides["llm_model"] = model
    _SETTINGS.ui_overrides["hf_token"] = token
    reachable = llm.check_endpoint(_OLLAMA_URL)
    status = "✅ 設定を保存しました。" if reachable else "✅ 設定を保存しました。（Ollama はオフライン）"
    return _OLLAMA_URL, model, status


# ── UI 構築 ───────────────────────────────────────────────────────────────────

def build_ui() -> gr.Blocks:
    settings = _SETTINGS
    _tpls = _list_templates()
    default_prompt = _load_prompt(_tpls[0]) if _tpls else ""

    with gr.Blocks(title="Echonote", fill_height=False) as demo:
        gr.Markdown("# Echonote 🎧\n音声ファイルから構造化テキスト記録を生成します。")

        segments_state = gr.State([])

        with gr.Tabs():
            # ── Tab 1 ──────────────────────────────────────────────────────
            with gr.TabItem("📝 文字起こし"):
                duration_state = gr.State(0.0)

                with gr.Row():
                    with gr.Column(scale=2):
                        audio_input = gr.File(
                            label="音声ファイル",
                            file_types=["audio"],
                            type="filepath",
                            elem_id="echonote-file-input",
                        )
                        gr.HTML(_WAVEFORM_HTML)
                        # trim 値を JS → Python に渡す（CSS 非表示 — visible=False だと DOM から消える）
                        trim_start_num = gr.Number(
                            value=0.0, visible=True,
                            elem_id="echonote-trim-start",
                            elem_classes=["echonote-hidden"],
                            label="trim_start",
                        )
                        trim_end_num = gr.Number(
                            value=0.0, visible=True,
                            elem_id="echonote-trim-end",
                            elem_classes=["echonote-hidden"],
                            label="trim_end",
                        )
                        trim_info_md = gr.Markdown("")
                    with gr.Column(scale=1):
                        engine_radio = gr.Radio(
                            label="エンジン",
                            choices=["Whisper", "Moonshine"],
                            value="Whisper",
                        )
                        model_dd = gr.Dropdown(
                            label="Whisper モデル",
                            choices=transcriber.WHISPER_MODELS,
                            value="small",
                        )
                        lang_dd = gr.Dropdown(
                            label="言語",
                            choices=["ja", "en", "auto"],
                            value=settings.effective_language(),
                        )
                        diarize_chk = gr.Checkbox(
                            label="話者分離を実行（pyannote のときのみ HF トークン必須）",
                            value=False,
                        )
                        diarize_backend_dd = gr.Dropdown(
                            label="話者分離の方式",
                            choices=list(get_args(diarizer.DiarizeBackend)) if diarizer.NEMOTRON_AVAILABLE else ["auto"],
                            value="auto",
                            info="nemotron: 最大8話者・話者数は自動推定（失敗時は auto にフォールバック）",
                        )
                        diarize_n_speakers = gr.Number(
                            label="話者数（空欄で自動検出）",
                            value=None,
                            precision=0,
                            minimum=0,  # 空欄は 0 で届く。0・空欄は自動推定
                            maximum=20,
                            info="参加者全員の人数を入力（ほぼ聞くだけの参加者も含む）",
                        )
                        chunk_dd = gr.Dropdown(
                            label="チャンク分割（長音声OOM対策）",
                            choices=["3分", "5分", "10分"],
                            value="5分",
                        )

                transcribe_btn = gr.Button("▶ 文字起こし開始", variant="primary")
                status_md = gr.Markdown("")
                transcript_box = gr.Textbox(
                    label="文字起こし結果",
                    lines=15,
                    interactive=False,
                    placeholder="文字起こし結果がここに表示されます",
                    elem_id="echonote-transcript",
                )
                copy_no_ts_btn = gr.Button(
                    "📋 タイムスタンプなしでコピー", size="sm", variant="secondary",
                )

                filter_speaker_dd = gr.Dropdown(
                    label="話者で絞り込み",
                    choices=["全話者"],
                    value="全話者",
                )
                speakers_df = gr.Dataframe(
                    headers=["話者", "名前"],
                    datatype=["str", "str"],
                    label="話者リネーム（名前を入力して「適用」）",
                    interactive=True,
                    visible=False,
                )
                apply_speakers_btn = gr.Button("話者名を適用", visible=False)

                gr.Markdown("---")
                sections_state = gr.State([])
                sec_page_state = gr.State(0)

                with gr.Row():
                    gap_slider = gr.Slider(
                        label="無音ギャップ閾値（秒）",
                        minimum=2, maximum=30, value=5, step=1,
                        scale=3,
                    )
                    detect_btn = gr.Button("🔍 セクションを検出", scale=1, variant="secondary")

                with gr.Row():
                    section_header_md = gr.Markdown("")
                    copy_section_btn = gr.Button(
                        "📋 コピー", size="sm", variant="secondary",
                        visible=True, elem_classes=["echonote-hidden"], scale=0,
                    )

                with gr.Row():
                    num_btns = [
                        gr.Button(
                            str(i + 1), size="sm", variant="secondary",
                            visible=True, elem_classes=["echonote-hidden"], min_width=40, scale=0,
                        )
                        for i in range(7)
                    ]
                    prev_btn_sec = gr.Button(
                        "◀", size="sm", visible=True, elem_classes=["echonote-hidden"], min_width=40, scale=0,
                    )
                    page_display_md = gr.Markdown("")
                    next_btn_sec = gr.Button(
                        "▶", size="sm", visible=True, elem_classes=["echonote-hidden"], min_width=40, scale=0,
                    )

                with gr.Row():
                    jump_input = gr.Number(
                        label="ページ番号", minimum=1, value=1, step=1,
                        visible=True, elem_classes=["echonote-hidden"], scale=1, precision=0,
                    )
                    jump_btn = gr.Button(
                        "移動", size="sm", visible=True, elem_classes=["echonote-hidden"], scale=0,
                    )

                section_text_box = gr.Textbox(
                    label="セクション内容",
                    lines=10,
                    interactive=False,
                    visible=False,
                    elem_id="echonote-section-text",
                )

                audio_input.change(
                    fn=_on_audio_upload,
                    inputs=[audio_input],
                    outputs=[duration_state],
                )
                trim_start_num.change(
                    fn=_update_trim_info,
                    inputs=[trim_start_num, trim_end_num, duration_state],
                    outputs=trim_info_md,
                )
                trim_end_num.change(
                    fn=_update_trim_info,
                    inputs=[trim_start_num, trim_end_num, duration_state],
                    outputs=trim_info_md,
                )
                engine_radio.change(
                    fn=lambda e: (gr.update(visible=e == "Whisper"), gr.update(visible=e == "Whisper")),
                    inputs=[engine_radio],
                    outputs=[model_dd, chunk_dd],
                )
                transcribe_btn.click(
                    fn=_do_transcribe,
                    inputs=[audio_input, engine_radio, model_dd, lang_dd, diarize_chk, diarize_backend_dd, diarize_n_speakers, chunk_dd, trim_start_num, trim_end_num],
                    outputs=[segments_state, transcript_box, speakers_df, apply_speakers_btn, status_md, filter_speaker_dd],
                )
                apply_speakers_btn.click(
                    fn=_do_apply_speakers,
                    inputs=[segments_state, speakers_df],
                    outputs=[segments_state, transcript_box, filter_speaker_dd],
                )
                filter_speaker_dd.change(
                    fn=_do_filter_transcript,
                    inputs=[segments_state, filter_speaker_dd],
                    outputs=[transcript_box],
                )
                copy_no_ts_btn.click(
                    fn=None,
                    js="""() => {
                        const ta = document.querySelector('#echonote-transcript textarea');
                        if (!ta || !ta.value) return;
                        const text = ta.value
                            .split('\\n')
                            .map(l => l.replace(/^\\[\\d+:\\d{2} - \\d+:\\d{2}\\] /, ''))
                            .join('\\n');
                        navigator.clipboard.writeText(text).catch(() => {});
                    }""",
                )

                copy_section_btn.click(
                    fn=None,
                    js="""() => {
                        const ta = document.querySelector('#echonote-section-text textarea');
                        if (ta) navigator.clipboard.writeText(ta.value).catch(() => {});
                    }""",
                )
                nav_outputs = [
                    sec_page_state, section_header_md, section_text_box, copy_section_btn,
                    *num_btns, prev_btn_sec, next_btn_sec, page_display_md,
                    jump_input, jump_btn,
                ]
                detect_btn.click(
                    fn=_do_detect_sections,
                    inputs=[segments_state, gap_slider],
                    outputs=[sections_state] + nav_outputs,
                )
                prev_btn_sec.click(
                    fn=_nav_prev,
                    inputs=[sections_state, sec_page_state],
                    outputs=nav_outputs,
                )
                next_btn_sec.click(
                    fn=_nav_next,
                    inputs=[sections_state, sec_page_state],
                    outputs=nav_outputs,
                )
                jump_btn.click(
                    fn=_nav_jump,
                    inputs=[sections_state, jump_input],
                    outputs=nav_outputs,
                )
                for i, _nb in enumerate(num_btns):
                    _nb.click(
                        fn=_make_nav_page(i),
                        inputs=[sections_state],
                        outputs=nav_outputs,
                    )

            # ── Tab 2 ──────────────────────────────────────────────────────
            with gr.TabItem("📄 記録生成"):
                with gr.Row():
                    template_dd = gr.Dropdown(
                        label="テンプレート",
                        choices=_tpls,
                        value=_tpls[0] if _tpls else None,
                        scale=2,
                    )
                    save_tpl_btn = gr.Button("💾 上書き保存", scale=0, size="sm", variant="secondary")
                    del_tpl_btn = gr.Button("🗑️ 削除", scale=0, size="sm", variant="stop")
                with gr.Row():
                    new_tpl_name = gr.Textbox(
                        label="新規テンプレート名", placeholder="例：面接メモ", scale=2,
                    )
                    new_tpl_btn = gr.Button("➕ 新規保存", scale=0, size="sm", variant="secondary")
                tpl_status_md = gr.Markdown("")
                prompt_box = gr.Textbox(
                    label="プロンプト（編集可能）",
                    value=default_prompt,
                    lines=8,
                )
                generate_btn = gr.Button("▶ 記録を生成", variant="primary")
                preview_box = gr.Textbox(
                    label="生成結果プレビュー",
                    lines=20,
                    interactive=False,
                    placeholder="生成結果がここに表示されます",
                )
                with gr.Row():
                    download_md_btn = gr.Button("📥 Markdown をダウンロード")
                    download_docx_btn = gr.Button("📥 Word をダウンロード")
                download_file = gr.File(label="ダウンロード", visible=False)

                template_dd.change(fn=_on_template_change, inputs=template_dd, outputs=prompt_box)
                save_tpl_btn.click(
                    fn=_do_save_overwrite,
                    inputs=[template_dd, prompt_box],
                    outputs=tpl_status_md,
                )
                new_tpl_btn.click(
                    fn=_do_create_template,
                    inputs=[new_tpl_name, prompt_box],
                    outputs=[template_dd, new_tpl_name, tpl_status_md],
                )
                del_tpl_btn.click(
                    fn=_do_delete_template,
                    inputs=[template_dd],
                    outputs=[template_dd, prompt_box, tpl_status_md],
                )

                llm_url_state = gr.State(settings.effective_llm_url())
                llm_model_state = gr.State(settings.effective_llm_model())

                generate_btn.click(
                    fn=_do_generate,
                    inputs=[segments_state, prompt_box, llm_url_state, llm_model_state],
                    outputs=preview_box,
                )

                download_md_btn.click(fn=_do_download_md, inputs=preview_box, outputs=download_file)
                download_docx_btn.click(fn=_do_download_docx, inputs=preview_box, outputs=download_file)

            # ── Tab 3 ──────────────────────────────────────────────────────
            with gr.TabItem("📋 貼り付け転写"):
                paste_aligned_state = gr.State([])

                with gr.Row():
                    with gr.Column(scale=1):
                        paste_audio = gr.File(
                            label="音声ファイル",
                            file_types=["audio"],
                            type="filepath",
                        )
                        paste_n_speakers = gr.Number(
                            label="話者数（空欄で自動検出）",
                            value=None,
                            precision=0,
                            minimum=0,  # 空欄は 0 で届く。0・空欄は自動推定
                            maximum=20,
                        )
                        paste_min_turn = gr.Slider(
                            label="最短ターン長（秒）— 短い誤検出を除去",
                            minimum=0.0,
                            maximum=5.0,
                            value=2.0,
                            step=0.5,
                        )
                        paste_btn = gr.Button("▶ 話者分離を実行", variant="primary")
                    with gr.Column(scale=2):
                        paste_text_input = gr.Textbox(
                            label="文字起こしテキストを貼り付け",
                            lines=15,
                            placeholder="iOSボイスメモやその他の文字起こし結果をここに貼り付けてください",
                        )

                paste_status_md = gr.Markdown("")
                paste_filter_dd = gr.Dropdown(
                    label="話者で絞り込み",
                    choices=["全話者"],
                    value="全話者",
                )
                paste_result_box = gr.Textbox(
                    label="話者付きテキスト",
                    lines=20,
                    interactive=False,
                    placeholder="話者分離結果がここに表示されます",
                )
                paste_speakers_df = gr.Dataframe(
                    headers=["話者", "名前"],
                    datatype=["str", "str"],
                    label="話者リネーム（名前を入力して「適用」）",
                    interactive=True,
                    visible=False,
                )
                paste_apply_btn = gr.Button("話者名を適用", visible=False)
                paste_refine_btn = gr.Button("✨ LLMで話者名を補正", visible=False, variant="secondary")
                paste_download_btn = gr.Button("📥 テキストをダウンロード", visible=False)
                paste_download_file = gr.File(label="ダウンロード", visible=False)

                paste_btn.click(
                    fn=_do_paste_diarize,
                    inputs=[paste_audio, paste_text_input, paste_n_speakers, paste_min_turn],
                    outputs=[
                        paste_aligned_state, paste_status_md, paste_result_box,
                        paste_speakers_df, paste_apply_btn, paste_download_btn,
                        paste_filter_dd, paste_refine_btn,
                    ],
                )
                paste_apply_btn.click(
                    fn=_do_paste_apply_speakers,
                    inputs=[paste_aligned_state, paste_speakers_df],
                    outputs=[paste_aligned_state, paste_result_box, paste_filter_dd],
                )
                paste_refine_btn.click(
                    fn=_do_paste_refine,
                    inputs=[paste_aligned_state, llm_url_state, llm_model_state],
                    outputs=[paste_aligned_state, paste_result_box, paste_speakers_df, paste_filter_dd],
                )
                paste_filter_dd.change(
                    fn=_do_paste_filter,
                    inputs=[paste_aligned_state, paste_filter_dd],
                    outputs=[paste_result_box],
                )
                paste_download_btn.click(
                    fn=_do_paste_download,
                    inputs=[paste_result_box],
                    outputs=[paste_download_file],
                )

            # ── Tab 4 ──────────────────────────────────────────────────────
            with gr.TabItem("⚙️ 設定"):
                with gr.Row():
                    llm_model_input = gr.Dropdown(
                        label="LLM モデル",
                        choices=[settings.effective_llm_model()],
                        value=settings.effective_llm_model(),
                        allow_custom_value=True,
                    )
                    detect_ollama_btn = gr.Button("Ollama を検出する", scale=0, size="sm")
                hf_token_input = gr.Textbox(
                    label="HuggingFace トークン（話者分離用）",
                    value=settings.effective_hf_token(),
                    type="password",
                )
                save_btn = gr.Button("設定を適用", variant="secondary")
                save_status = gr.Markdown("")

                detect_ollama_btn.click(
                    fn=_detect_ollama,
                    outputs=[llm_model_input, save_status],
                )
                save_btn.click(
                    fn=_apply_settings,
                    inputs=[llm_model_input, hf_token_input],
                    outputs=[llm_url_state, llm_model_state, save_status],
                )

    return demo


_HIDE_CSS = ".echonote-hidden { display: none !important; }"


def main():
    demo = build_ui()
    demo.launch(head=_HEAD_SCRIPT, css=_HIDE_CSS)


if __name__ == "__main__":
    main()
