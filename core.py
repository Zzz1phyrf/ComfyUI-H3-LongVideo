"""Host-independent segmentation, camera scaffolds and project persistence."""
import copy
import hashlib
import json
import math
import os
from pathlib import Path
import re
import threading
import uuid

import numpy as np

from .diagnostics import redact_plan_errors
from .director_rules import default_config, validate_config
from .storage import project_roots

LOCK = threading.RLock()


def project_path(root, project_id):
    if not re.fullmatch(r"[0-9a-f]{32}", str(project_id)):
        raise ValueError("项目编号无效，请先运行音频分析节点。")
    root = Path(root).resolve()
    for owner in project_roots(root):
        result = (owner / project_id).resolve()
        if result.parent != owner:
            raise ValueError("项目路径越界。")
        if (result/'state/segments.json').is_file():
            return result
    return root/project_id


def _relocate_portable_path(root, raw):
    """Map moved portable-ComfyUI absolute paths back into the active root safely."""
    if not raw.is_absolute() or ".." in raw.parts:
        return None
    parts = raw.parts
    candidates = []
    if re.fullmatch(r"[0-9a-f]{32}", root.name):
        for i in range(len(parts) - 2):
            if parts[i] == "projects" and parts[i + 1] == root.name:
                candidates.append(root.joinpath(*parts[i + 2:]))
    else:
        for i, part in enumerate(parts):
            if part in ("H3LongVideo", "H3TalkingRH"):
                candidates.append(root.joinpath(*parts[i:]))
    for candidate in candidates:
        resolved = candidate.resolve()
        if resolved.is_relative_to(root) and resolved.exists():
            return resolved
    return None


def inside(root, path):
    root = Path(root).resolve()
    raw = Path(path)
    resolved = raw.resolve()
    if resolved.is_relative_to(root):
        return resolved
    relocated = _relocate_portable_path(root, raw)
    if relocated is not None:
        return relocated
    raise ValueError("文件不属于当前项目。")


REFERENCE_MIRROR_ROOT = "H3LV"
MAX_SEGMENT_REFERENCES = 6
REFERENCE_IMAGE_EXTENSIONS = {".png", ".jpg", ".jpeg", ".webp", ".bmp", ".gif"}
MAX_REFERENCE_BYTES = 32 * 1024 * 1024


def reference_directory(directory):
    return Path(directory)/"refs"


def normalize_reference_names(value, directory=None):
    """Validate the ordered per-segment reference list without reordering it."""
    if value in (None, ""):
        return []
    if not isinstance(value, (list, tuple)):
        raise ValueError("分段参考图必须按顺序保存为列表。")
    names = []
    for item in value:
        name = str(item or "").strip()
        if not name:
            raise ValueError("分段参考图存在空白项，请重新选择图片。")
        if Path(name).name != name:
            raise ValueError("参考图文件名无效。")
        names.append(name)
    if len(names) > MAX_SEGMENT_REFERENCES:
        raise ValueError(f"每段最多 {MAX_SEGMENT_REFERENCES} 张参考图。")
    if directory is not None:
        root = reference_directory(directory)
        for name in names:
            if not (root/name).is_file():
                raise ValueError(f"参考图已丢失：{name}。请在分段卡片中重新上传。")
    return names


def store_reference(directory, index, filename, content):
    """Persist one uploaded picture inside the project and return its stored name."""
    suffix = Path(str(filename or "")).suffix.lower()
    if suffix not in REFERENCE_IMAGE_EXTENSIONS:
        raise ValueError("参考图只支持 PNG、JPG、WEBP、BMP 或 GIF 格式。")
    if not content:
        raise ValueError("上传的参考图内容为空。")
    if len(content) > MAX_REFERENCE_BYTES:
        raise ValueError("单张参考图不能超过 32 MiB。")
    from PIL import Image, UnidentifiedImageError
    import io
    try:
        with Image.open(io.BytesIO(content)) as image:
            image.verify()
    except (UnidentifiedImageError, OSError, ValueError):
        raise ValueError('上传内容不是有效图片。') from None
    root = reference_directory(directory)
    root.mkdir(parents=True, exist_ok=True)
    name = f"seg{int(index):04d}_{uuid.uuid4().hex[:8]}{suffix}"
    temporary = root/f".{name}.tmp"
    temporary.write_bytes(content)
    os.replace(temporary, root/name)
    return name


def remove_reference(directory, name):
    root = reference_directory(directory)
    path = inside(root, root/str(name))
    if path.is_file():
        path.unlink()
    return path.name


# Distinguishes "not supplied" from an explicit value when saving a project.
UNSET = object()


def normalize_default_reference_count(value):
    """Normalize the project-wide fallback count for unconfigured segments.

    None keeps the legacy behaviour: every connected canvas reference is used.
    """
    if value is None or value == "":
        return None
    try:
        count = int(value)
    except (TypeError, ValueError) as exc:
        raise ValueError("默认参考图张数必须是整数。") from exc
    if not 0 <= count <= MAX_SEGMENT_REFERENCES:
        raise ValueError(f"默认参考图张数必须在 0 到 {MAX_SEGMENT_REFERENCES} 之间。")
    return count


def output_preview(output_root, path, fps=24):
    """Describe an output file for review, native and VHS video previews."""
    if not path:
        return None
    output_root = Path(output_root).resolve()
    path = inside(output_root, path)
    if not path.is_file():
        return None
    relative = path.relative_to(output_root)
    subfolder = "" if relative.parent == Path(".") else relative.parent.as_posix()
    video_format = {".mp4": "h264-mp4", ".webm": "webm", ".mkv": "mkv"}.get(path.suffix.lower(), "h264-mp4")
    return {"filename": path.name, "subfolder": subfolder, "type": "output",
            "format": f"video/{video_format}", "frame_rate": float(fps), "fullpath": str(path)}


def state_file(directory, name):
    if Path(name).name != str(name):
        raise ValueError("项目状态文件名无效。")
    return Path(directory) / "state" / str(name)


def audio_file(directory, name):
    if Path(name).name != str(name):
        raise ValueError("项目音频文件名无效。")
    return Path(directory) / "audio" / str(name)


def read_plan(root, project_id):
    with LOCK:
        plan = json.loads(state_file(project_path(root, project_id), "segments.json").read_text(encoding="utf-8"))
    redact_plan_errors(plan)
    return plan


def project_name(value):
    if not isinstance(value, str):
        raise ValueError("项目名称须为文本。")
    name = value.strip()
    if len(name) > 80 or any(ord(char) < 32 or ord(char) == 127 for char in name):
        raise ValueError("项目名称最多 80 个字符，须写在一行内。")
    return name


def read_project_transcript(directory, plan):
    """Read ASR data, reconstructing enough text timing for legacy project review."""
    path = state_file(directory, "transcript.json")
    if path.is_file():
        try:
            return json.loads(path.read_text(encoding="utf-8")), False
        except (OSError, json.JSONDecodeError):
            pass
    segments = [{"start": float(row["start"]), "end": float(row["end"]),
                 "text": str(row.get("text", "")).strip()}
                for row in plan.get("segments", []) if str(row.get("text", "")).strip()]
    if not segments:
        raise ValueError("这个旧项目缺少语音识别缓存，也没有可恢复的分段文本。请重新运行音频分析。")
    return {"segments": segments, "words": []}, True


def write_plan(root, plan):
    with LOCK:
        directory = project_path(root, plan["id"])
        state = directory / "state"
        state.mkdir(parents=True, exist_ok=True)
        redact_plan_errors(plan)
        temp = state / f".segments-{uuid.uuid4().hex}.tmp"
        temp.write_text(json.dumps(plan, ensure_ascii=False, indent=2), encoding="utf-8")
        temp.replace(state / "segments.json")


def frames_for(seconds, edit_frames):
    return 5 + 17 * math.ceil((max(124, math.ceil(seconds * 24), edit_frames) - 5) / 17)


def preview_bounds(plan, index, start=None, end=None, boundary=False):
    """Resolve a bounded, unsaved segment preview without changing the plan."""
    row = plan["segments"][int(index)]
    sr = int(plan["sample_rate"])
    if (start is None) != (end is None):
        raise ValueError("试听起止时间必须同时提供。")
    if start is None:
        a, b = int(row["start_sample"]), int(row["end_sample"])
    else:
        start, end = float(start), float(end)
        if not math.isfinite(start) or not math.isfinite(end):
            raise ValueError("试听时间无效。")
        a, b = round(start*sr), round(end*sr)
        if a < 0 or b > int(plan["samples"]) or b <= a:
            raise ValueError("试听范围必须位于原曲内，且结束时间晚于开始时间。")
        if b-a > round((float(plan["max_seconds"])+1/sr)*sr):
            raise ValueError("试听片段超过最长分段时长。")
    if boundary:
        a, b = max(0, b-2*sr), min(int(plan["samples"]), b+2*sr)
    return a, b


def envelope(audio, sr):
    if not len(audio) or not np.isfinite(audio).all():
        raise ValueError("音频为空或含无效数值。")
    if audio.ndim == 1:
        audio = audio[:, None]
    hop = max(1, round(sr * .02))
    power = np.mean(np.square(audio.astype(np.float64)), axis=1)
    starts = np.arange(0, len(audio), hop)
    blocks = np.add.reduceat(power, starts) / np.minimum(hop, len(audio) - starts)
    smooth = np.convolve(np.pad(blocks, (2, 2), mode="edge"), np.ones(5) / 5, mode="valid")
    return starts, 10 * np.log10(np.maximum(smooth, 1e-12))


def _mono(audio):
    return audio.astype(np.float64) if audio.ndim == 1 else np.mean(audio.astype(np.float64), axis=1)


def waveform_peaks(audio, bins=1200):
    mono = np.abs(_mono(audio))
    if not len(mono):
        return []
    edges = np.linspace(0, len(mono), min(bins, len(mono)) + 1, dtype=int)
    peaks = [float(np.max(mono[edges[i]:edges[i+1]])) for i in range(len(edges)-1)]
    scale = np.percentile(peaks, 99) if peaks else 1
    return [round(min(1, value/max(scale, 1e-9)), 4) for value in peaks]


def audit_asr_transcript(transcript, duration, silence_threshold=2.0):
    """Quarantine isolated Whisper timestamp anomalies without deleting raw text."""
    result = copy.deepcopy(transcript or {})
    segments = list(result.get("segments") or [])
    duration = max(0.0, float(duration or 0))

    def lexical_words(segment):
        words = []
        for word in segment.get("words") or []:
            value = str(word.get("word") or "").strip()
            if any(character.isalnum() or "\u4e00" <= character <= "\u9fff"
                   for character in value):
                words.append(word)
        return words[:8]

    for index, segment in enumerate(segments):
        segment.pop("suspicious", None)
        segment.pop("suspicion_reason", None)
        words = lexical_words(segment)
        if not words:
            continue
        score = 0.0
        for word in words:
            probability = float(word.get("probability") or 0)
            word_duration = max(0.0, float(word.get("end") or 0)
                                - float(word.get("start") or 0))
            if probability < .15:
                score += 1
            if word_duration < .133:
                score += (.133-word_duration)*15
            if word_duration > 2:
                score += word_duration-2
        anomalous = score >= 3 or score+.01 >= len(words)
        previous_end = float(segments[index-1].get("end") or 0) if index else 0.0
        next_start = (float(segments[index+1].get("start") or duration)
                      if index+1 < len(segments) else duration)
        gap_before = max(0.0, float(segment.get("start") or 0)-previous_end)
        gap_after = max(0.0, next_start-float(segment.get("end") or 0))
        if anomalous and gap_before > silence_threshold and gap_after > silence_threshold:
            segment["suspicious"] = True
            segment["suspicion_reason"] = (
                "词级时间戳异常，且前后均存在较长无识别文字区")

    result["segments"] = segments
    nested_words = [dict(word, suspicious=bool(segment.get("suspicious")))
                    for segment in segments for word in segment.get("words") or []]
    if nested_words:
        result["words"] = nested_words
    else:
        result["words"] = [dict(word) for word in result.get("words") or []]
    result["suspicious_segments"] = [
        {"start": segment.get("start"), "end": segment.get("end"),
         "text": segment.get("text", ""), "reason": segment["suspicion_reason"]}
        for segment in segments if segment.get("suspicious")]
    return result


def zero_crossing(audio, starts, sr):
    mono = _mono(audio)
    signs = mono >= 0
    changes = np.r_[0, signs[1:] != signs[:-1]].astype(np.int32)
    prefix = np.r_[0, np.cumsum(changes)]
    width = max(1, round(sr*.04))
    ends = np.minimum(len(mono), starts + width)
    return (prefix[ends]-prefix[starts]) / np.maximum(1, ends-starts)


def rhythm_analysis(audio, sr, hop_seconds=.02):
    """Return an approximate beat grid used only after vocal-safety scoring."""
    mono = _mono(audio)
    hop, width = max(1, round(sr*hop_seconds)), max(32, round(sr*.04))
    window = np.hanning(width)
    flux, previous = [], None
    for start in range(0, max(1, len(mono)-width+1), hop):
        frame = mono[start:start+width]
        if len(frame) < width:
            frame = np.pad(frame, (0, width-len(frame)))
        magnitude = np.abs(np.fft.rfft(frame*window))
        flux.append(0 if previous is None else float(np.maximum(0, magnitude-previous).sum()))
        previous = magnitude
    flux = np.asarray(flux, dtype=np.float64)
    if len(flux) < 80 or np.max(flux) <= 0:
        return {"tempo_bpm": None, "confidence": 0, "beats": [], "bars": []}
    flux /= np.percentile(flux, 95) or 1
    flux = np.maximum(0, flux-np.median(flux))
    min_lag = max(1, round(60/180/hop_seconds))
    max_lag = min(len(flux)//3, round(60/60/hop_seconds))
    scores = np.asarray([np.dot(flux[lag:], flux[:-lag]) for lag in range(min_lag, max_lag+1)])
    if not len(scores) or np.max(scores) <= 0:
        return {"tempo_bpm": None, "confidence": 0, "beats": [], "bars": []}
    lag = int(np.argmax(scores))+min_lag
    period = lag*hop_seconds
    anchor_index = int(np.argmax(flux[:min(len(flux), max(lag*4, 1))]))
    anchor = anchor_index*hop_seconds
    duration = len(audio)/sr
    first = anchor-math.ceil(anchor/period)*period
    beats = np.arange(first, duration+.5*period, period)
    beats = beats[(beats >= 0) & (beats <= duration)]
    sampled = [flux[min(len(flux)-1, round(t/hop_seconds))] for t in beats]
    phase = max(range(min(4, len(sampled))), key=lambda p: sum(sampled[p::4]), default=0)
    bars = beats[phase::4]
    confidence = float(np.clip(np.max(scores)/(np.mean(scores)+1e-9)/4, 0, 1))
    return {"tempo_bpm": round(60/period, 2), "confidence": round(confidence, 3),
            "beats": [round(float(t), 3) for t in beats], "bars": [round(float(t), 3) for t in bars]}


def _sections(lines, starts, active, sr, duration, minimum=2):
    recognized = np.zeros(len(starts), dtype=bool)
    for line in lines:
        recognized |= (starts/sr < line["end"]) & ((starts+.02*sr)/sr > line["start"])
    quiet_text = ~recognized & ~active
    sections, i = [], 0
    while i < len(quiet_text):
        if not quiet_text[i]:
            i += 1
            continue
        j = i+1
        while j < len(quiet_text) and quiet_text[j]:
            j += 1
        a, b = starts[i]/sr, min((starts[j-1]/sr)+.02, duration)
        if b-a >= minimum:
            if a <= .25:
                kind = "intro"
            elif b >= duration-.25:
                kind = "outro"
            else:
                kind = "interlude"
            sections.append({"start": round(a, 3), "end": round(b, 3), "kind": kind,
                             "confidence": "medium", "reason": "无识别文字且分离人声活动较低"})
        i = j
    return sections


def segmentation(audio, sr, transcript, mode, maximum, target, mix_audio=None, return_analysis=False):
    if not 5 <= maximum <= 15 or not 5 <= target <= maximum:
        raise ValueError("首版测试范围：5 ≤ 目标时长 ≤ 最长时长 ≤ 15 秒。")
    # Choose the duration budget before ranking acoustic cut quality. Otherwise
    # a costly extra cut can make every target choose the same long ASR phrases.
    minimum_samples = min(len(audio), math.ceil(4 * sr))
    maximum_samples = math.floor(maximum * sr)
    minimum_count = math.ceil(len(audio) / maximum_samples)
    maximum_count = len(audio) // max(1, minimum_samples)
    if minimum_count > maximum_count:
        raise ValueError("音频无法完整拆成4秒至所设最长时长的片段，请增大最长时长。")
    count = min(maximum_count, max(minimum_count, round(len(audio) / sr / target)))
    # Allow nearby phrase endings (20% above target). Relax only as necessary
    # to cover the full audio without a short tail, never beyond maximum.
    preferred_samples = min(maximum_samples, max(math.floor(target * 1.2 * sr),
                                                math.ceil(len(audio) / count)))
    starts, db = envelope(audio, sr)
    transcript = audit_asr_transcript(transcript, len(audio)/sr)
    all_lines = transcript.get("segments", [])
    lines = [line for line in all_lines if not line.get("suspicious")]
    suspicious_lines = [line for line in all_lines if line.get("suspicious")]
    words = [word for word in transcript.get("words", []) if not word.get("suspicious")]
    noise, voice = np.percentile(db, [15, 85])
    dynamic = max(6, float(voice-noise))
    quiet_threshold = min(float(np.median(db)-8), float(noise+.35*dynamic))
    active_threshold = float(noise+.55*dynamic)
    active = db > active_threshold
    zcr = zero_crossing(audio, starts, sr)
    zcr_high = float(np.percentile(zcr, 75))
    rhythm = rhythm_analysis(audio if mix_audio is None else mix_audio, sr)
    beat_points = rhythm["beats"]
    phrase_ranges = [(min(a["end"], b["start"])-.75, max(a["end"], b["start"])+.75)
                     for a, b in zip(lines, lines[1:])]
    candidates = {}

    def word_overlap(t):
        return [w["word"] for w in words if w["start"]+.02 < t < w["end"]-.02]

    def quiet_span(i):
        a = b = i
        while a > 0 and db[a-1] <= quiet_threshold: a -= 1
        while b+1 < len(db) and db[b+1] <= quiet_threshold: b += 1
        return a, b, (b-a+1)*.02

    def add(point, reason, penalty, warnings=None, kind="valley", confidence=.5):
        point = int(np.clip(point, 1, len(audio)-1))
        i = min(len(db)-1, int(np.searchsorted(starts, point)))
        overlap = word_overlap(point/sr)
        item = {"sample": point, "db": float(db[i]), "reason": reason, "penalty": penalty,
                "warnings": list(warnings or []), "kind": kind, "confidence_score": confidence,
                "overlap": bool(overlap), "protected_words": overlap}
        if overlap:
            item["warnings"].append("切点与估计字时间戳重叠："+"/".join(overlap))
            item["penalty"] += 20
            item["confidence_score"] = min(item["confidence_score"], .15)
        old = candidates.get(point)
        if old is None or item["penalty"] < old["penalty"]:
            candidates[point] = item

    for i in range(1, len(db) - 1):
        if db[i] <= db[i - 1] and db[i] < db[i + 1] and db[i] <= min(db[max(0, i-15):i+16]):
            a, b, span = quiet_span(i)
            previous = float(np.mean(db[max(0, i-10):i])) if i else db[i]
            following = float(np.mean(db[i+1:min(len(db), i+6)])) if i+1 < len(db) else db[i]
            if span >= .08:
                add(starts[i], "持续低人声区", 4, kind="quiet", confidence=.65)
            elif previous-db[i] >= 6 and following <= quiet_threshold+4:
                add(starts[i], "拖音衰减后的能量落点", 3, kind="drag_end", confidence=.72)
            elif zcr[i] >= zcr_high and db[i] < active_threshold:
                add(starts[i], "疑似换气附近的低能量区", 3.5, ["气口为声学估计，需要试听"], "breath", .62)
            else:
                add(starts[i], "人声局部低谷（非已确认句尾）", 7,
                    ["可能在句中，需要试听"], "valley", .4)

    # Faster-Whisper often makes adjacent lyric segments touch exactly even when
    # the waveform contains a clear cadence gap. Search each ASR boundary window
    # directly instead of requiring it to have survived the generic-minimum pass.
    for first, second in zip(lines, lines[1:]):
        center = (float(first["end"])+float(second["start"]))/2
        indices = [i for i, sample in enumerate(starts)
                   if center-.75 <= sample/sr <= center+.75 and not word_overlap(sample/sr)]
        if not indices:
            continue
        i = min(indices, key=lambda n: db[n])
        span = quiet_span(i)[2]
        if db[i] <= quiet_threshold and span >= .06:
            add(starts[i], "分句附近的持续低能量区", 0, kind="phrase_gap", confidence=.92)
        elif db[i] < active_threshold:
            add(starts[i], "分句附近的人声低谷", 3,
                ["低谷较短，需要试听确认"], "phrase_valley", .64)
        point = round(center*sr)
        if .02 < center < len(audio)/sr-.02 and not word_overlap(center):
            add(point, "ASR 分句边界", 5,
                ["分句处没有清晰持续低谷，需要检查唱音拖尾"], "phrase_boundary", .55)

    for lo, hi in phrase_ranges:
        options = []
        for point, c in candidates.items():
            if not lo <= point/sr <= hi or c["db"] > quiet_threshold or c["overlap"]:
                continue
            i = int(np.searchsorted(starts, point))
            if quiet_span(i)[2] >= .08:
                options.append(c)
        if options:
            chosen = min(options, key=lambda c: c["db"])
            chosen.update(reason="分句附近的持续低能量区", penalty=0, kind="phrase_gap", confidence_score=.92)
            chosen["warnings"] = []

    sections = _sections(lines, starts, active, sr, len(audio)/sr)
    for section in sections:
        for t, edge in ((section["start"], "开始"), (section["end"], "结束")):
            if .05 < t < len(audio)/sr-.05 and not word_overlap(t):
                add(round(t*sr), f"疑似{section['kind']} {edge}边界", 2, ["无人声段为声学估计，需要试听"],
                    "section", .75)

    # Word boundaries are fallback candidates for overlong phrases, never unflagged safe cuts.
    for word in words:
        point = round(word["end"] * sr)
        if 0 < point < len(audio) and point not in candidates:
            add(point, "估计词界回退", 12, ["词界回退，可能截断唱歌拖音"], "word_fallback", .28)
    # Preserve full coverage even for silence, ASR failure or sustained notes.
    fallback_points = {round(t * sr) for t in np.arange(target, len(audio) / sr, target)}
    fallback_points.update(round(i * len(audio) / count) for i in range(1, count))
    for point in sorted(fallback_points):
        if point not in candidates:
            warnings = ["无可靠切点，按时长回退，必须检查"]
            i = min(len(db)-1, int(np.searchsorted(starts, point)))
            if active[i]: warnings.append("强制切点可能落在持续唱音区")
            add(point, "时长强制回退", 40, warnings, "forced", .08)
    candidates[0] = {"sample": 0, "db": -120, "penalty": 0, "warnings": [], "reason": "音频开始",
                     "kind": "endpoint", "confidence_score": 1, "overlap": False, "protected_words": []}
    candidates[len(audio)] = {"sample": len(audio), "db": -120, "penalty": 0, "warnings": [], "reason": "音频结束",
                              "kind": "endpoint", "confidence_score": 1, "overlap": False, "protected_words": []}
    points = sorted(candidates)
    costs, prev = {0: 0}, {}
    levels = [c["db"] for c in candidates.values() if c["kind"] == "phrase_gap"]
    quiet, loud = np.percentile(levels if levels else db, [10, 90])
    for j, end in enumerate(points[1:], 1):
        costs[end] = float("inf")
        for start in reversed(points[:j]):
            duration = (end-start) / sr
            if end-start > preferred_samples:
                break
            if end-start < minimum_samples:
                continue
            c = candidates[end]
            level = 0 if end == len(audio) else float(np.clip((c["db"]-quiet)/max(loud-quiet, 1), 0, 1))
            beat_cost = 0
            if end != len(audio) and beat_points:
                beat_cost = min(abs(end/sr-b) for b in beat_points) / max(60/(rhythm["tempo_bpm"] or 120), .2)
                beat_cost = min(.5, beat_cost)*.35
            score = costs.get(start, float("inf")) + .5 + ((duration-target)/4)**2 + c["penalty"] + 2*level + beat_cost
            if score < costs[end]:
                costs[end], prev[end] = score, start
    if len(audio) not in prev:
        raise ValueError("无法构造完整分段，请调整目标时长。")
    boundaries = [len(audio)]
    while boundaries[-1]:
        boundaries.append(prev[boundaries[-1]])
    boundaries.reverse()
    selected = set(boundaries)
    rows = []
    for start, end in zip(boundaries, boundaries[1:]):
        related = [line["text"] for line in lines if start/sr <= (line["start"]+line["end"])/2 < end/sr]
        suspicious = [line for line in suspicious_lines
                      if max(start/sr, float(line["start"])) < min(end/sr, float(line["end"]))]
        mask = (starts >= start) & (starts < end)
        level = float(np.median(db[mask])) if mask.any() else -120
        warnings = list(candidates[end]["warnings"])
        if suspicious:
            warnings.insert(0, "疑似 ASR 识别幻觉，已从切点和人声判断中忽略")
        rows.append({"start_sample": start, "end_sample": end, "text": " / ".join(related),
                     "asr_suspicious_text": " / ".join(str(line.get("text") or "").strip()
                                                         for line in suspicious),
                     "energy_db": level, "reason": candidates[end]["reason"],
                     "warnings": warnings,
                     "boundary_kind": candidates[end]["kind"],
                     "boundary_confidence": round(float(candidates[end]["confidence_score"]), 3),
                     "vocal_state": "含识别人声" if related else "人声状态不确定"})
    if not return_analysis:
        return rows
    diagnostics = []
    ranked = sorted(candidates.values(), key=lambda c: (c["sample"] not in selected, c["penalty"], c["sample"]))[:600]
    for c in sorted(ranked, key=lambda c: c["sample"]):
        diagnostics.append({"time": round(c["sample"]/sr, 3), "kind": c["kind"], "reason": c["reason"],
            "confidence": round(float(c["confidence_score"]), 3), "selected": c["sample"] in selected,
            "protected": c["overlap"], "warnings": c["warnings"]})
    analysis = {"schema": 2, "duration": len(audio)/sr, "waveform": {
        "original": waveform_peaks(audio if mix_audio is None else mix_audio), "vocals": waveform_peaks(audio)},
        "phrases": [{"start": round(float(s["start"]), 3), "end": round(float(s["end"]), 3),
                     "text": s["text"]} for s in lines],
        "protected_words": [{"start": round(float(w["start"]), 3), "end": round(float(w["end"]), 3),
                             "text": w["word"]} for w in words],
        "asr_suspicions": list(transcript.get("suspicious_segments") or []),
        "sections": sections, "rhythm": rhythm, "candidates": diagnostics,
        "thresholds_db": {"quiet": round(quiet_threshold, 2), "active": round(active_threshold, 2)},
        "limitations": ["气口、拖音和无人声段均为声学估计，必须试听确认", "节拍仅用于安全候选间的次级择优"]}
    return rows, analysis


def camera_plan(mode, index, count, energy, median, previous_camera="", previous_frame="medium close-up"):
    if mode == "speaking":
        return "medium close-up", "medium close-up", "a steady locked-off camera"
    framing = "medium close-up" if index == 0 else previous_frame
    if index == 0:
        return framing, "medium shot", (
            "a restrained physical dolly out from chest-up to waist-up framing; "
            "the singer changes scale gently while reference-stage landmarks become more readable")
    if index == count-1:
        if framing == "medium shot":
            return framing, "medium close-up", (
                "a restrained physical dolly in from waist-up to chest-up framing; "
                "the singer grows gently in frame with visible background parallax")
        return framing, framing, (
            "a very slow lateral camera truck through a small arc; "
            "background landmarks shift subtly while the singer's scale remains constant")
    if energy > median and "dolly in" not in previous_camera and framing == "medium shot":
        return framing, "medium close-up", (
            "a deliberate physical dolly in from waist-up to chest-up framing, "
            "with visible foreground/background parallax and the singer's face kept readable")
    direction, background = ("left", "right") if "dolly in" in previous_camera else ("right", "left")
    return framing, framing, (
        f"a slow lateral camera truck to the {direction} through a small arc on the same side of the performer; "
        f"the background landmarks visibly slide {background} relative to the singer while {framing} framing is maintained")


def director_preferences(plan):
    """Normalize local-rule controls while keeping legacy saved projects readable."""
    supplied = plan.get("director") or {}
    performance = supplied.get("performance_intensity", "auto")
    note = str(supplied.get("note", plan.get("visual_brief", "")) or "").strip()
    if performance not in {"auto", "restrained", "natural", "energetic"}:
        performance = "auto"
    rules = (validate_config(supplied["rule_config"])
             if isinstance(supplied.get("rule_config"), dict) else default_config())
    return {"mode": "rule", "performance_intensity": performance,
            "note": note, "rule_config": rules,
            "schedule_seed": str(supplied.get("schedule_seed") or plan.get("id") or "h3lv"),
            "rule_revision": str(supplied.get("rule_revision") or "legacy")}


REFERENCE_LAYOUT_ALIASES = {
    "single_composite": "single_composite",
    "单图：图1人物+场景": "single_composite",
    "单图：人物+场景": "single_composite",
    "solo_scene": "solo_scene",
    "单人+场景：图1人物，图2场景": "solo_scene",
    "双图：图1人物，图2场景": "solo_scene",
}

REFERENCE_ROLE_LABELS = {
    "performer": "主表演者",
    "performer_environment": "人物与环境同图",
    "performer_reference": "人物补充参考",
    "environment": "场景环境",
    "appearance": "服装或外形参考",
    "prop": "道具参考",
    "other": "其他可见参考",
    "ignore": "不参与提示词",
}


def dynamic_reference_manifest(definitions, picture_count=None):
    """Validate user-declared roles without inferring meaning from image count."""
    if isinstance(definitions, str):
        try:
            definitions = json.loads(definitions or "[]")
        except json.JSONDecodeError as exc:
            raise ValueError("参考图职责设置无法读取，请重新打开“设置参考图职责”保存。") from exc
    if isinstance(definitions, dict):
        definitions = definitions.get("assets", [])
    if not isinstance(definitions, list):
        raise ValueError("参考图职责必须是按图片顺序保存的列表。")
    count = int(picture_count if picture_count is not None else len(definitions))
    if not 1 <= count <= MAX_SEGMENT_REFERENCES:
        raise ValueError(f"请连接 1至{MAX_SEGMENT_REFERENCES} 张参考图。")
    if len(definitions) != count:
        raise ValueError(f"已连接 {count} 张图，但参考图职责保存了 {len(definitions)} 项；请重新确认。")
    assets = []
    for index, supplied in enumerate(definitions, 1):
        if not isinstance(supplied, dict):
            raise ValueError(f"图{index}的参考职责无效。")
        role = str(supplied.get("role") or "unspecified").strip()
        if role not in REFERENCE_ROLE_LABELS:
            raise ValueError(f"图{index}尚未指定参考职责，请打开“设置参考图职责”。")
        name = str(supplied.get("name") or REFERENCE_ROLE_LABELS[role]).strip()[:80]
        if role == "other" and not str(supplied.get("name") or "").strip():
            raise ValueError(f"图{index}选择了“其他可见参考”，请填写它的名称。")
        asset = {"id": f"ref_{index:02d}", "picture": index,
                 "role": role, "name": name}
        snapshot = str(supplied.get("snapshot") or "").strip()
        if snapshot:
            asset["snapshot"] = snapshot
        assets.append(asset)
    primary = [item for item in assets if item["role"] in {"performer", "performer_environment"}]
    if len(primary) != 1:
        raise ValueError("参考图职责中需要且只能指定1张“主表演者”或“人物与环境同图”。")
    performer_pictures = [item["picture"] for item in assets
                          if item["role"] in {"performer", "performer_environment",
                                              "performer_reference", "appearance"}]
    # A combined performer/environment image still defines only Subject 1.
    # It must not recreate the old single-picture bug by inventing Subject 2.
    environment_pictures = [item["picture"] for item in assets if item["role"] == "environment"]
    subjects = []
    subjects.append({"id": "performer_1", "subject": 1, "kind": "performer",
                     "name": primary[0]["name"], "pictures": performer_pictures,
                     "includes_environment": primary[0]["role"] == "performer_environment"})
    next_subject = 2
    if environment_pictures:
        subjects.append({"id": "environment", "subject": next_subject, "kind": "environment",
                         "name": "环境", "pictures": environment_pictures})
        next_subject += 1
    for item in assets:
        if item["role"] in {"prop", "other"}:
            subjects.append({"id": item["id"], "subject": next_subject,
                             "kind": item["role"], "name": item["name"],
                             "pictures": [item["picture"]]})
            next_subject += 1
    environment = next((item for item in subjects if item["kind"] == "environment"), None)
    return {"schema": 3, "layout": "dynamic", "picture_count": count,
            "assets": assets, "subjects": subjects,
            "performers": [{"id": "performer_1", "subject": 1,
                            "picture": primary[0]["picture"], "pictures": performer_pictures,
                            "speaker": "S1"}],
            "environment": ({"id": "environment", "subject": environment["subject"],
                             "picture": environment_pictures[0], "pictures": environment_pictures}
                            if environment else None)}

def reference_manifest(layout="solo_scene"):
    """Return one stable picture/Subject contract for the whole project."""
    layout = REFERENCE_LAYOUT_ALIASES.get(str(layout), str(layout))
    if layout not in {"single_composite", "solo_scene"}:
        raise ValueError("双人图片组合已停用；请选择单图或双图单人模式。")
    performers = [{"id": "performer_1", "subject": 1, "picture": 1, "speaker": "S1"}]
    environment_picture = 1 if layout == "single_composite" else 2
    environment = {"id": "environment", "subject": 2, "picture": environment_picture}
    picture_count = 1 if layout == "single_composite" else 2
    return {"schema": 2, "layout": layout, "picture_count": picture_count,
            "performers": performers, "environment": environment}


def normalize_reference_manifest(plan):
    supplied = plan.get("references")
    if isinstance(supplied, dict) and supplied.get("schema") == 3:
        manifest = dynamic_reference_manifest(supplied.get("assets", []), supplied.get("picture_count"))
    elif isinstance(supplied, dict) and supplied.get("layout"):
        manifest = reference_manifest(supplied["layout"])
    else:
        # Legacy projects used Picture 1 as performer and Picture 2 as environment.
        manifest = reference_manifest("solo_scene")
    plan["references"] = manifest
    return manifest


def reference_brief_lines(manifest, mode="singing"):
    if manifest.get("schema") == 3:
        parts = []
        for subject in manifest["subjects"]:
            pictures = "、".join(f"<Picture {number}>" for number in subject["pictures"])
            if subject["kind"] == "performer":
                suffix = "及同图可见环境；环境不单独编号" if subject.get("includes_environment") else ""
                role = f"{pictures}=主表演者 <Subject {subject['subject']}>{suffix}"
            elif subject["kind"] == "environment":
                role = f"{pictures}=场景环境 <Subject {subject['subject']}>"
            else:
                role = f"{pictures}={subject['name']} <Subject {subject['subject']}>"
            parts.append(role)
        vocal_action = "说话" if mode == "speaking" else "唱歌"
        return "参考：动态参考图；" + "；".join(parts) + \
            f"。 <Audio 1>=<Subject 1> 的{vocal_action}参考。\n"
    performer = manifest["performers"][0]
    environment = manifest["environment"]
    if manifest["layout"] == "single_composite":
        reference = (f"参考：单图；<Picture {performer['picture']}>=人物 <Subject 1> "
                     "与同图可见环境；环境不单独编号。")
    else:
        reference = (f"参考：双图；<Picture {performer['picture']}>=人物 <Subject 1>；"
                     f"<Picture {environment['picture']}>=环境 <Subject {environment['subject']}>。")
    vocal_action = "说话" if mode == "speaking" else "唱歌"
    return reference + f" <Audio 1>=<Subject 1> 的{vocal_action}参考。\n"


def energy_bands(rows):
    values = np.asarray([float(row.get("energy_db", -20)) for row in rows], dtype=float)
    if len(values) < 2 or float(np.max(values)-np.min(values)) < 3:
        return ["medium"]*len(rows)
    low, high = np.quantile(values, [.33, .67])
    return ["low" if value <= low else ("high" if value >= high else "medium")
            for value in values]


def performance_direction(preference, band):
    resolved = preference if preference != "auto" else {
        "low": "restrained", "medium": "natural", "high": "energetic"}[band]
    return {
        "restrained": "restrained music-driven expression with small head, shoulder and free-hand motion",
        "natural": "natural music-driven expression with controlled head, shoulder and free-hand motion",
        "energetic": "engaged music-driven expression with clear but controlled head, shoulder and free-hand motion",
    }[resolved]


def _start_composition(index, band, rows, sizes, previous_end, states, angles=None,
                       seed_key="", avoid_axis_cross=True):
    target_size = sizes[0] if band == "high" else sizes[-1] if band == "low" else sizes[len(sizes)//2]
    if index == 0:
        return target_size, "front"
    if len(sizes) > 1 and states and states[-1]["camera_start"] == target_size:
        target_size = min((size for size in sizes if size != target_size),
                          key=lambda size: sum(state["camera_start"] == size for state in states))
    angles = list(angles or ["front", "front three-quarter right", "front three-quarter left"])
    candidates = []
    previous_angle = previous_end["angle"]
    previous_side = "right" if "right" in previous_angle else ("left" if "left" in previous_angle else "front")
    for framing in sizes:
        for angle in angles:
            if framing == previous_end["framing"] and angle == previous_angle:
                continue
            side = "right" if "right" in angle else ("left" if "left" in angle else "front")
            # A direct left-quarter/right-quarter reversal crosses the readable
            # performance axis and is harder to read than returning through front.
            if avoid_axis_cross and previous_side != "front" and side != "front" and side != previous_side:
                continue
            score = 0.0
            if framing != target_size:
                score += 1.5
            changes = int(framing != previous_end["framing"])+int(angle != previous_angle)
            if changes == 1:
                score += .25
            if states and angle == states[-1]["camera_start_angle"]:
                score += .3
            tie = hashlib.sha256(
                f"{seed_key}|composition|{index}|{framing}|{angle}".encode("utf-8")
            ).hexdigest()
            candidates.append((score, tie, framing, angle))
    _, _, framing, angle = min(candidates)
    return framing, angle


def _movement_type_family(value):
    if value.startswith("truck_") or value == "lateral":
        return "lateral"
    if value.startswith("arc_") or value == "arc":
        return "arc"
    if value.startswith("dolly_") or value in {"dolly in", "dolly out"}:
        return "dolly"
    if value in {"micro_reframe", "micro reframe"}:
        return "micro"
    return value


def _select_movement(rules, band, states, seed_key):
    candidates = list(rules["energy_movements"][band])
    previous_family = _movement_type_family(
        states[-1].get("camera_move_type") or states[-1].get("camera_move_family", "")
    ) if states else None
    if rules.get("no_adjacent_same_family") and previous_family:
        filtered = [item for item in candidates if _movement_type_family(item) != previous_family]
        if filtered:
            candidates = filtered

    if rules.get("alternate_lateral_direction"):
        last_lateral = next((state for state in reversed(states)
                             if _movement_type_family(state.get("camera_move_type") or
                                state.get("camera_move_family", "")) == "lateral"), None)
        if last_lateral and last_lateral.get("camera_move_direction") in {"left", "right"}:
            opposite = "truck_right" if last_lateral["camera_move_direction"] == "left" else "truck_left"
            if opposite in candidates:
                candidates = [item for item in candidates
                              if _movement_type_family(item) != "lateral" or item == opposite]

    if not candidates:
        raise ValueError(f"唱歌规则在 {band} 能量下没有可用的非重复运镜。")
    return min(candidates, key=lambda item: hashlib.sha256(
        f"{seed_key}|movement|{len(states)}|{band}|{item}".encode("utf-8")
    ).hexdigest())


def _movement_for(framing, angle, band, activity, sizes, states, rules=None, seed_key=""):
    rules = rules or default_config()["singing"]
    resolved = activity if activity != "auto" else {
        "low": "moderate", "medium": "moderate", "high": "dynamic"}[band]
    if resolved == "steady":
        resolved = "moderate"
    rules = copy.deepcopy(rules)
    if resolved == "dynamic":
        pool = [move for move in rules["energy_movements"][band] if move != "micro_reframe"]
        if len({_movement_type_family(move) for move in pool}) < 2:
            pool = list(dict.fromkeys(pool + ["truck_left", "truck_right", "dolly_in", "dolly_out"]))
        rules["energy_movements"][band] = pool
    position = sizes.index(framing)
    feasible = [move for move in rules["energy_movements"][band]
                if not (move == "dolly_in" and position == 0)
                and not (move == "dolly_out" and position == len(sizes)-1)]
    # At a framing limit, use motion that does not require a wider/tighter crop.
    rules["energy_movements"][band] = feasible or ["truck_left", "truck_right", "arc_left", "arc_right"]
    planned = _select_movement(rules, band, states, seed_key)
    if planned in {"dolly_in", "dolly_out"}:
        inward = planned == "dolly_in"
        position = sizes.index(framing)
        end = sizes[max(0, position-1) if inward else min(len(sizes)-1, position+1)]
        direction = "forward" if inward else "backward"
        family = "dolly in" if inward else "dolly out"
        return (end, family, direction,
                f"a smooth physical {family} from {framing} to {end}, with readable subject-scale change and coherent scene parallax",
                f"{family} motion is already readable at the cut",
                f"{family} motion remains active at the cut", planned)
    if planned == "micro_reframe":
        pace = "barely perceptible" if band == "low" else "restrained"
        return (framing, "micro reframe", "", (
                f"a {pace} tripod-based breathing reframe around the established composition; "
                "the performer stays readable within the same environment"),
                "micro-reframing is already gently readable at the cut",
                "micro-reframing remains active at the cut", planned)
    if planned in {"arc_left", "arc_right"}:
        direction = "left" if planned == "arc_left" else "right"
        return (framing, "arc", direction, (
                f"a short shallow arc move a few degrees to the {direction} around the performer; "
                f"{framing} scale remains readable while the camera reveals coherent background parallax"),
                f"shallow arc motion to the {direction} is already gently readable at the cut",
                f"shallow arc motion to the {direction} remains active at the cut", planned)
    direction = "left" if planned == "truck_left" else "right"
    background = "right" if direction == "left" else "left"
    speed = "slow" if resolved == "moderate" else "deliberate"
    move = (f"a {speed} lateral camera truck to the {direction} at a constant viewing angle; "
            f"background landmarks shift briefly {background} relative to the singer while {framing} framing is maintained; "
            "the move stays short and does not become continuous background travel")
    if resolved == "dynamic":
        move = (f"a continuous smooth physical camera truck to the {direction} over about one performer body-width; "
                f"background landmarks show clear sustained lateral parallax relative to the performer while {framing} is maintained; "
                "the composition visibly changes from opening to ending and the camera remains in motion")
    return (framing, "lateral", direction, move,
            f"lateral motion to the {direction} is already gently readable at the cut",
            f"lateral motion to the {direction} remains active at the cut", planned)


def _cut_relationship(previous_end, framing, angle, previous_state, current_family, current_direction):
    size_changed = framing != previous_end["framing"]
    angle_changed = angle != previous_end["angle"]
    if size_changed and angle_changed:
        strategy = "shot-size plus angle cut"
        reason = "both scale and camera angle change in one controlled editorial step"
        risk = "low"
    elif size_changed:
        strategy = "shot-size cut"
        reason = "shot size changes while the viewing axis remains readable"
        risk = "medium"
    elif angle_changed:
        strategy = "30-degree angle cut"
        reason = "camera angle carries the cut because only one shot size is allowed"
        risk = "review"
    else:
        strategy = "matched-action cut"
        reason = "composition is retained only because visible motion supplies the edit transition"
        risk = "review"
    if (previous_state and previous_state.get("camera_move_family") == current_family == "lateral"
            and previous_state.get("camera_move_direction") == current_direction):
        reason += "; screen-direction camera motion remains compatible across the cut"
    elif previous_state and (previous_state.get("camera_move_family") == "steady" or current_family == "steady"):
        reason += "; the composition change makes the motion contrast readable"
    return strategy, reason, risk


def _arc_ending_angle(angle, direction, allowed_angles):
    angle_order = ["front three-quarter left", "front", "front three-quarter right"]
    position = angle_order.index(angle)
    step = -1 if direction == "left" else 1
    candidate = angle_order[max(0, min(len(angle_order) - 1, position + step))]
    return candidate if candidate in allowed_angles else angle


def camera_sequence(mode, rows, director=None):
    """Plan the full editorial sequence from relative audio evidence and prior camera state."""
    prefs = director or {"performance_intensity": "auto", "note": "",
                         "rule_config": default_config()}
    rules = validate_config(prefs.get("rule_config") or default_config())
    if mode == "speaking":
        speaking = rules["speaking"]
        framing, angle, movement = speaking["framing"], speaking["angle"], speaking["movement"]
        camera_move = "a steady locked-off camera" if movement == "steady" else movement
        return [{
            "camera_start": framing, "camera_end": framing,
            "camera_start_angle": angle, "camera_end_angle": angle,
            "camera_move": camera_move,
            "entry_cut_strategy": "opening" if index == 0 else "locked-camera continuity cut",
            "entry_cut_risk": "low", "entry_cut_reason": "the fixed-camera composition is unchanged",
            "entry_motion_state": "still", "exit_motion_state": "still",
            "previous_end_framing": framing, "previous_end_angle": angle,
            "exit_cut_strategy": "locked-camera continuity cut" if index + 1 < len(rows) else "ending",
            "camera_move_family": "steady", "camera_move_direction": "", "camera_move_type": "steady",
            "relative_energy": "medium",
            "performance_direction": "restrained fixed-camera spoken delivery with direct gaze and compact natural gestures",
            "composition_anchor": "reference-consistent subject placement, gaze and body framing",
        } for index in range(len(rows))]
    singing = rules["singing"]
    # Singing composition and movement now come from the editable local rules.
    size_order = ["close-up", "medium close-up", "medium shot", "full shot"]
    sizes = [size for size in size_order if size in singing["allowed_framings"]]
    angles = list(singing["allowed_angles"])
    seed_key = f"{prefs.get('schedule_seed', 'h3lv')}|{prefs.get('rule_revision', 'legacy')}"
    bands = energy_bands(rows)
    states = []
    previous_end = {"framing": "medium close-up", "angle": "front", "motion": "still"}
    for index, row in enumerate(rows):
        band = bands[index]
        framing, angle = _start_composition(
            index, band, rows, sizes, previous_end, states, angles=angles,
            seed_key=seed_key, avoid_axis_cross=singing.get("avoid_direct_axis_cross", True))
        ending, family, direction, move, entry_motion, exit_motion, movement_type = _movement_for(
            framing, angle, band, "auto", sizes, states,
            rules=singing, seed_key=seed_key)
        ending_angle = angle
        if family == "arc":
            ending_angle = _arc_ending_angle(angle, direction, angles)
        if index == 0:
            strategy, reason, risk = "opening", "no preceding edit", "low"
        else:
            strategy, reason, risk = _cut_relationship(previous_end, framing, angle, states[-1], family, direction)
        states.append({
            "camera_start": framing, "camera_end": ending,
            "camera_start_angle": angle, "camera_end_angle": ending_angle,
            "camera_move": move, "entry_cut_strategy": strategy,
            "entry_cut_risk": risk, "entry_cut_reason": reason,
            "entry_motion_state": entry_motion, "exit_motion_state": exit_motion,
            "previous_end_framing": previous_end["framing"],
            "previous_end_angle": previous_end["angle"],
            "camera_move_family": family, "camera_move_direction": direction,
            "camera_move_type": movement_type,
            "camera_activity": "auto",
            "relative_energy": band,
            "performance_direction": performance_direction(prefs["performance_intensity"], band),
            "composition_anchor": "performer remains readable, with room in the direction of movement and a consistent environment",
        })
        previous_end = {"framing": ending, "angle": ending_angle, "motion": exit_motion}
    for index, state in enumerate(states):
        state["exit_cut_strategy"] = states[index + 1]["entry_cut_strategy"] if index + 1 < len(states) else "ending"
    return states


def framing_crop(framing):
    if framing == "medium close-up":
        return "胸部以上构图；画面下沿稳定在腰部以上，不出现骨盆和腿部"
    if framing == "medium shot":
        return "腰部以上构图；画面下沿稳定在腰线，不出现骨盆和腿部"
    return framing


def _zh_framing(value):
    return {"close-up": "近景（头部与肩部）", "medium close-up": "中近景（胸部以上）", "medium shot": "中景（腰部以上）", "full shot": "全身景（头顶至双脚完整入画）"}.get(value, value)


def _zh_angle(value):
    return {"front": "正面", "front three-quarter left": "正面左前侧约30度",
            "front three-quarter right": "正面右前侧约30度"}.get(value, value)


def _zh_cut(value):
    return {"opening": "开场", "shot-size plus angle cut": "景别与机位同时变化的硬切",
            "shot-size cut": "景别变化硬切", "30-degree angle cut": "约30度机位变化硬切",
            "matched-action cut": "动作匹配切镜", "ending": "结束"}.get(value, value)


def _zh_risk(value):
    return {"low": "低", "medium": "中", "review": "需要重点检查"}.get(value, value)


def _zh_performance(value, mode="singing"):
    if mode == "speaking":
        return "克制自然的固定机位口播，保持正面视线和稳定坐姿或站姿，只做小幅头部、肩部和手势动作"
    if value.startswith("restrained"):
        return "克制的音乐表演，以小幅头部、肩部和空闲手动作回应音乐"
    if value.startswith("engaged"):
        return "投入而受控的音乐表演，头部、肩部和空闲手动作清晰可见"
    return "自然且受控的音乐表演，头部、肩部和空闲手动作适中"


def _zh_camera_operation(row, framing, ending):
    family = row.get("camera_move_family")
    direction = row.get("camera_move_direction")
    if family == "steady":
        return "固定机位，人物与背景构图保持稳定"
    if family == "dolly in":
        return f"摄影机平稳前移，从{_zh_framing(framing)}推进至{_zh_framing(ending)}，取景范围逐步收紧，人物身体比例与服装保持一致，背景产生自然视差"
    if family == "dolly out":
        return f"摄影机平稳后移，从{_zh_framing(framing)}拉远至{_zh_framing(ending)}，取景范围逐步扩大，人物身体比例与服装保持一致，逐步露出原有场景"
    if family == "micro reframe":
        return "摄影机做小幅构图调整，人物保持清晰可读，场景空间关系连贯"
    if family == "arc":
        side = "左侧" if direction == "left" else "右侧"
        return (f"摄影机实体向{side}环绕人物约20度，人物可随运镜自然偏离中心，保持完整的当前景别裁切，"
                "背景产生清晰但克制的局部视差；不是原地摇镜")
    side = "左侧" if direction == "left" else "右侧"
    background = "右移" if direction == "left" else "左移"
    if (row.get("camera_activity") == "dynamic"
            or row.get("camera_activity") == "auto" and row.get("relative_energy") == "high"):
        return (f"摄影机沿水平轨道向{side}持续平稳横移约一个人物身宽的距离，人物可随运镜自然偏离中心，"
                "保持完整的当前景别裁切，背景地标与人物产生清晰、持续的横向视差，开场到结尾的构图明显改变")
    return f"摄影机向{side}短距离平稳横移，人物可随运镜自然偏离中心，保持完整的当前景别裁切，背景短暂向画面{background}产生视差"


def _zh_motion(row, entry=True):
    family = row.get("camera_move_family")
    if family == "steady" or not family:
        return "静止"
    direction = row.get("camera_move_direction")
    if family == "dolly in":
        return "前移运镜已自然进行" if entry else "前移运镜保持进行"
    if family == "dolly out":
        return "后移运镜已自然进行" if entry else "后移运镜保持进行"
    if family == "micro reframe":
        return "轻微构图调整已自然进行" if entry else "轻微构图调整保持进行"
    if family == "arc":
        side = "左" if direction == "left" else "右"
        return f"向{side}小弧线运镜已自然进行" if entry else f"向{side}小弧线运镜保持进行"
    side = "左" if direction == "left" else "右"
    return f"向{side}横移已自然进行" if entry else f"向{side}横移保持进行"


def segment_audio_context(plan, row):
    """Classify a segment from saved acoustic evidence without inventing certainty."""
    if str(row.get("text") or "").strip():
        return {"role": "vocal", "section": "", "reason": "本段含识别人声"}
    sr = float(plan.get("sample_rate") or 1)
    start = float(row.get("start_sample", 0)) / sr
    end = float(row.get("end_sample", 0)) / sr
    duration = max(end - start, 1e-9)
    best = None
    for section in (plan.get("audio_structure") or {}).get("sections") or []:
        overlap = max(0.0, min(end, float(section.get("end", 0)))
                      - max(start, float(section.get("start", 0))))
        if best is None or overlap > best[0]:
            best = (overlap, section)
    if best and best[0] / duration >= .6:
        kind = str(best[1].get("kind") or "interlude")
        return {"role": "instrumental", "section": kind,
                "reason": str(best[1].get("reason") or "疑似无人声区")}
    return {"role": "uncertain", "section": "", "reason": "未识别出文字，人声状态需试听确认"}


def _audio_section_zh(value):
    return {"intro": "前奏", "interlude": "间奏", "outro": "尾奏"}.get(value, "无人声段")


def _environment_camera(row):
    family = row.get("camera_move_family")
    direction = row.get("camera_move_direction")
    if family == "steady":
        return "固定机位，保持参考场景的空间结构、透视、灯光和地标位置稳定"
    if family == "dolly in":
        return "摄影机平稳向参考场景内部推进，逐步揭示空间纵深，场景地标产生自然视差"
    if family == "dolly out":
        return "摄影机平稳后移，逐步扩大参考场景的可见范围，保持空间结构和灯光连续"
    if family == "micro reframe":
        return "摄影机做小幅构图调整，重新组织场景地标与留白，空间关系保持连贯"
    side = "左侧" if direction == "left" else "右侧"
    if family == "arc":
        return f"摄影机沿参考场景向{side}做约20度小弧线移动，地标产生清晰但克制的空间视差"
    return f"摄影机向{side}短距离平稳横移，参考场景地标产生连续横向视差"


def segment_brief(plan, row, framing, ending, move, previous_frame):
    mode = plan["mode"]
    visual_type = row.get("visual_type", "performance")
    audio_role = row.get("audio_role", "uncertain")
    section = _audio_section_zh(row.get("audio_section"))
    if visual_type == "environment":
        task = "空镜环境"
        sound = (f"疑似{section}；不出现人物，不要求口型同步，只按本段音乐节奏组织环境变化"
                 if audio_role == "instrumental" else
                 "不出现人物，不要求口型同步；原曲由最终工作流恢复")
        opening = "沿参考场景既有构图开场，保持空间结构、地标、材质、灯光和透视关系"
        subject = "仅呈现指定环境及其原有可见元素，不新增人物、字幕、歌词文字或图形覆盖"
        camera = _environment_camera(row)
        ending_text = "结束在可自然承接下一分段的空间构图，保持参考场景身份和光线连续"
    elif mode == "speaking":
        task = "人物口播" if visual_type == "performance" else "人物氛围表演"
        sound = ("人物跟随本段人声做自然可见口型，停顿和呼吸与音频一致"
                 if visual_type == "performance" else
                 "人物不说话、不做口型，只以视线、呼吸和克制动作回应本段声音")
        opening = "沿用参考画面的原有构图，保持人物位置、人物尺度、身体可见范围、头顶留白和裁切边界"
        subject = ("自然口播，保留眨眼、呼吸和克制的小幅头部、肩部与手势动作"
                   if visual_type == "performance" else
                   "人物保持闭口，以自然眨眼、呼吸、视线和小幅身体动作维持画面生命感")
        camera = "全程固定机位单一连续镜头，背景透视和构图跨段保持一致"
        ending_text = "保持与开场一致的人物尺度、位置、裁切边界和背景透视"
    else:
        task = "人物演唱" if visual_type == "performance" else "人物氛围表演"
        if visual_type == "performance":
            sound = "人物仅在本段可辨识人声出现时同步演唱口型，停顿和呼吸跟随音频"
        else:
            sound = (f"疑似{section}；人物不张口演唱，只按本段音乐节奏行动"
                     if audio_role == "instrumental" else
                     "人物不张口演唱、不做口型，只按本段音乐节奏行动")
        opening = f"{_zh_framing(framing)}{_zh_angle(row.get('camera_start_angle', 'front'))}开场，依表演朝向留出空间"
        camera = _zh_camera_operation(row, framing, ending)
        ending_text = f"{_zh_framing(ending)}{_zh_angle(row.get('camera_end_angle', 'front'))}"
        exit_motion = _zh_motion(row, entry=False)
        ending_state = "静止结束" if exit_motion == "静止" else f"{exit_motion}至片段结束"
        if row.get("camera_move_family") in {"dolly in", "dolly out"}:
            ending_text = (f"最后一帧恰好到达{ending_text}，取景范围始终处于开场与终点景别之间")
        else:
            ending_text = f"结束于{ending_text}，{ending_state}"
        subject = (_zh_performance(row.get('performance_direction', 'natural controlled performance'), mode)
                   if visual_type == "performance" else
                   "人物以符合场景的自然动作回应音乐；用户指定的行走、转身、递物等剧情动作完整呈现，未指定时采用自然表情和身体动作，不表演歌词")
    return (
        f"画面任务：{task}\n"
        + f"声音关系：{sound}\n"
        + f"开场构图：{opening}\n"
        + f"主体动作：{subject}\n"
        + f"镜头运动：{camera}\n"
        + f"结束构图：{ending_text}\n"
    )


def preview_segment_brief(plan, index, visual_type):
    """Render one visual-type alternative without mutating the saved plan."""
    if visual_type not in {"performance", "atmosphere", "environment"}:
        raise ValueError("画面类型无效。")
    try:
        index = int(index)
    except (TypeError, ValueError) as exc:
        raise ValueError("分段编号无效。") from exc
    rows = plan.get("segments") or []
    if not 0 <= index < len(rows):
        raise ValueError("分段编号无效。")
    state = camera_sequence(plan["mode"], rows, director_preferences(plan))[index]
    row = copy.deepcopy(rows[index])
    row.update(state)
    row["visual_type"] = visual_type
    return segment_brief(plan, row, state["camera_start"], state["camera_end"],
                         state["camera_move"], state["previous_end_framing"])


def brief_text(row):
    """Compose the text handed to downstream prompt nodes for one segment."""
    body = str(row.get("prompt") or "").strip()
    note = str(row.get("shot_request", row.get("material_note")) or "").strip()
    if not note or "素材说明：" in body:
        return body
    return f"素材说明：{note}\n{body}"


H3LV_CAMERA_FIELDS = ("镜头方案", "表演节奏")
H3LV_DIRECTOR_FIELDS = ("画面任务", "声音关系", "开场构图", "主体动作", "镜头运动", "结束构图")
H3LV_CAMERA_LEGACY_FIELDS = (
    "生成时长", "开场构图", "段内运镜", "结束构图",
    "入口衔接", "出口运动状态", "表演节奏",
)


def validate_segment_brief(value):
    """Validate one segment brief.

    The brief is free-form: a structured camera brief, a hand-written material
    description or a complete Ref2VA prompt with <Picture N>/<Subject N> tags are
    all accepted. Structured briefs still get field checks so a half-edited brief
    is caught before it reaches the prompt assistant.
    """
    text = str(value or "").strip()
    if text.startswith("协议：H3LV_SEGMENT_V1"):
        return text
    fields = {}
    for line in text.splitlines():
        if "：" in line:
            name, content = line.split("：", 1)
            fields[name.strip()] = content.strip()
    if "协议" in fields and fields["协议"] != "H3LV_CAMERA_V1":
        raise ValueError("分段镜头简报协议版本无效。")
    if any(name in fields for name in ("画面任务", "声音关系", "主体动作", "镜头运动")):
        missing = [name for name in H3LV_DIRECTOR_FIELDS if not fields.get(name)]
        if missing:
            raise ValueError("分段镜头简报缺少字段：" + "、".join(missing))
        return text
    if "镜头方案" in fields:
        missing = [name for name in H3LV_CAMERA_FIELDS if not fields.get(name)]
        if missing:
            raise ValueError("分段镜头简报缺少字段：" + "、".join(missing))
        return text
    if any(name in fields for name in H3LV_CAMERA_LEGACY_FIELDS):
        missing = [name for name in H3LV_CAMERA_LEGACY_FIELDS if not fields.get(name)]
        if missing:
            raise ValueError("旧版分段镜头简报缺少字段：" + "、".join(missing))
        if "固定机位" in fields["段内运镜"] and fields["出口运动状态"] != "静止":
            raise ValueError("固定机位的出口运动状态必须为“静止”。")
        return text
    if "表演节奏" in fields:
        raise ValueError("分段镜头简报缺少字段：镜头方案")
    return text


H3_REF2VA_SECTIONS = (
    "subject_definitions", "summary", "retention_analysis", "detailed_description",
    "overall_soundscape", "non_diegetic_music",
)


def _english_angle(value):
    return {
        "front": "frontal",
        "front three-quarter left": "front three-quarter left",
        "front three-quarter right": "front three-quarter right",
    }.get(value, "frontal")


def _composer_subjects(manifest):
    if manifest.get("schema") == 3:
        return list(manifest.get("subjects") or [])
    performer = manifest["performers"][0]
    subjects = [{"subject": 1, "kind": "performer", "name": "visible performer",
                 "pictures": [performer["picture"]]}]
    if manifest.get("layout") != "single_composite" and manifest.get("environment"):
        environment = manifest["environment"]
        subjects.append({"subject": environment["subject"], "kind": "environment",
                         "name": "environment", "pictures": [environment["picture"]]})
    return subjects


def compose_h3_prompt(plan, row):
    """Render trusted shot state into Ref2VA English without another model call."""
    manifest = normalize_reference_manifest(plan)
    subjects = _composer_subjects(manifest)
    definitions, retention = [], []
    for subject in subjects:
        number = int(subject["subject"])
        pictures = list(dict.fromkeys(int(value) for value in subject.get("pictures") or []))
        sources = " and ".join(f"<Picture {value}>" for value in pictures)
        if subject["kind"] == "performer":
            visible_scope = ("identity, facial features, hairstyle, body proportions, clothing, "
                             "only the worn accessories or handheld items visibly present, and the complete visible setting"
                             if subject.get("includes_environment") else
                             "identity, facial features, hairstyle, body proportions, clothing, and only the worn accessories or handheld items visibly present")
            definitions.append(
                f"<Subject {number}> is the visible on-camera performer defined by {sources}, "
                f"preserving the referenced {visible_scope} in those references.")
            retention.append(
                f"<Subject {number}> (appears in [Shot 1]): fully_preserved - the referenced performer identity, "
                "appearance, clothing, and visible carried or worn items remain consistent.")
        elif subject["kind"] == "environment":
            definitions.append(
                f"<Subject {number}> is the visible environment defined by {sources}, preserving its spatial layout, "
                "landmarks, materials, lighting, and color relationships.")
            retention.append(
                f"<Subject {number}> (appears in [Shot 1]): fully_preserved - the referenced environment layout, "
                "landmarks, lighting, and color relationships remain consistent.")
        else:
            name = str(subject.get("name") or "visible reference item")
            definitions.append(
                f"<Subject {number}> is {name}, defined by {sources} and used only in that declared visible role.")
            retention.append(
                f"<Subject {number}> (appears in [Shot 1] only when visible in the reference composition): "
                f"fully_preserved - the declared {name} reference remains consistent.")
    action = "spoken delivery" if plan.get("mode") == "speaking" else "singing performance"
    definitions.append(f"<Audio 1> is the vocal-performance reference for <Subject 1> (S1), guiding visible mouth articulation, {action} timing, pauses, and breathing.")
    retention.append("<Audio 1>: reference - the current segment audio guides the visible vocal performance of <Subject 1> (S1) without being copied as the generated soundtrack.")

    duration = float(row["generation_frames"]) / 24.0
    environment = next((item for item in subjects if item["kind"] == "environment"), None)
    environment_phrase = f" within <Subject {environment['subject']}>" if environment else " within the referenced visible setting"
    summary = (f"[reference generation + audio reference] {duration:.3f} seconds, one continuous shot, "
               f"{action}, with <Subject 1> as the on-camera performer{environment_phrase}; "
               "<Audio 1> guides the visible vocal timing.")

    framing = str(row.get("camera_start") or "medium close-up")
    ending = str(row.get("camera_end") or framing)
    angle = _english_angle(row.get("camera_start_angle"))
    ending_angle = _english_angle(row.get("camera_end_angle"))
    camera = str(row.get("camera_move") or "a steady locked-off camera")
    anchor = str(row.get("composition_anchor") or "reference-consistent subject placement")
    performance = str(row.get("performance_direction") or (
        "restrained fixed-camera spoken delivery with compact natural gestures"
        if plan.get("mode") == "speaking" else
        "natural music-driven expression with controlled head, shoulder and free-hand motion"))
    vocal = "speaks" if plan.get("mode") == "speaking" else "sings"
    detailed = (
        f"[Shot 1] The shot opens in a {framing} from a {angle} view, with <Subject 1> (S1) {anchor}. "
        f"The camera performs {camera}. <Subject 1> {vocal} in visible synchronization with <Audio 1>, "
        f"using {performance}. The performance remains one continuous shot with natural mouth articulation, blinking, "
        f"breathing, and restrained body motion. The shot ends in a {ending} from a {ending_angle} view while preserving "
        "the declared reference identities, clothing, visible items, environment geometry, perspective, and lighting. "
        "No additional performer, worn accessory, handheld prop, or cut is introduced.")
    prompt = (
        "subject_definitions:\n" + "\n".join(definitions) + "\n\n"
        "summary:\n" + summary + "\n\n"
        "retention_analysis:\n" + "\n".join(retention) + "\n\n"
        "detailed_description:\n" + detailed + "\n\n"
        "overall_soundscape:\n<Audio 1> guides the visible vocal performance; no additional diegetic sound is specified.\n\n"
        "non_diegetic_music:\nN/A"
    )
    validate_h3_prompt(prompt, manifest)
    return prompt


def validate_h3_prompt(value, manifest=None):
    text = str(value or "").strip()
    positions = [text.find(section + ":") for section in H3_REF2VA_SECTIONS]
    if any(position < 0 for position in positions) or positions != sorted(positions):
        raise ValueError("最终H3提示词必须按顺序包含六个Ref2VA字段。")
    detailed = text[positions[3]:positions[4]]
    if detailed.count("[Shot 1]") != 1 or re.search(r"\[Shot\s+[2-9]\d*\]", detailed):
        raise ValueError("每个分段的最终H3提示词只能包含一个 [Shot 1]。")
    if manifest:
        count = int(manifest.get("picture_count", 0))
        referenced = {int(value) for value in re.findall(r"<Picture\s+(\d+)>", text)}
        invalid = sorted(number for number in referenced if number < 1 or number > count)
        if invalid:
            raise ValueError("最终H3提示词引用了未连接的参考图：" + "、".join(f"Picture {n}" for n in invalid))
    return text


def decorate(plan, regenerate_prompts=True):
    sr, rows = plan["sample_rate"], plan["segments"]
    if not rows or rows[0]["start_sample"] != 0 or rows[-1]["end_sample"] != plan["samples"]:
        raise ValueError("分段必须覆盖完整原曲。")
    last = 0
    prefs = director_preferences(plan)
    plan["director"] = prefs
    plan["shot_plan_version"] = 14
    plan["reference_default_count"] = normalize_default_reference_count(
        plan.get("reference_default_count"))
    plan.pop("ai_shot_plan", None)
    plan.pop("ai_motion_contract", None)
    for row in rows:
        context = segment_audio_context(plan, row)
        row.update(audio_role=context["role"], audio_section=context["section"],
                   audio_role_reason=context["reason"])
        if not row.get("visual_type"):
            row["visual_type"] = ("atmosphere"
                                  if plan["mode"] == "singing" and context["role"] == "instrumental"
                                  else "performance")
    camera_states = camera_sequence(plan["mode"], rows, prefs)
    for i, row in enumerate(rows):
        start, end = int(row["start_sample"]), int(row["end_sample"])
        duration = (end-start)/sr
        if start != last or end <= start or duration > plan["max_seconds"] + 1/sr:
            raise ValueError("切点必须连续、不重叠，且不超过最长时长。")
        last = end
        edit_start, edit_end = round(start/sr*24), round(end/sr*24)
        if edit_end <= edit_start:
            raise ValueError("分段过短，未达到一帧。")
        row.update(index=i, start=start/sr, end=end/sr, duration=duration,
                   edit_frames=edit_end-edit_start, generation_frames=frames_for(duration, edit_end-edit_start))
        needs_brief = regenerate_prompts or not row.get("prompt")
        if needs_brief:
            state = camera_states[i]
            row.update(state)
            framing, ending, move = state["camera_start"], state["camera_end"], state["camera_move"]
            row["camera"] = f"{framing}; {move}"
            row["prompt"] = segment_brief(plan, row, framing, ending, move, state["previous_end_framing"])
            row["brief_source"] = "automatic"
        row.pop("h3_prompt", None)
        row.pop("h3_prompt_mode", None)
        row.pop('environment_brief', None)
        if plan.get('materials_version'):
            from .materials import stamp
            row['material_signature'] = stamp(plan, row)
        row.setdefault("warnings", [])
        row["material_note"] = str(row.get("material_note") or "").strip()
        row["refs"] = normalize_reference_names(row.get("refs"))
    return plan


def segment_fingerprint(row):
    data = {k: row.get(k) for k in (
        "start_sample", "end_sample", "prompt", "generation_frames", "edit_frames")}
    # Only add the new keys when they carry content, so projects saved before
    # per-segment references existed keep their previous fingerprints and stay approved.
    if row.get("material_note"):
        data["material_note"] = row["material_note"]
    if row.get("refs"):
        data["refs"] = list(row["refs"])
    if row.get("final_prompt"):
        data["final_prompt"] = row["final_prompt"]
    if row.get("shot_intent"):
        data["shot_intent"] = row["shot_intent"]
    if "shot_request" in row:
        data["shot_request"] = row["shot_request"]
    if row.get("brief_source") == "user":
        data["brief_source"] = "user"
    for key in ('material_signature', 'expanded_prompt', 'expanded_key'):
        if key in row: data[key] = row[key]
    return hashlib.sha256(json.dumps(data, ensure_ascii=False).encode()).hexdigest()


def archive_take(row, job):
    """Keep one recoverable copy of a completed take without duplicating it."""
    if not job or job.get("status") != "completed" or not job.get("video"):
        return
    takes = row.setdefault("takes", [])
    identity = (job.get("video"), job.get("prompt_id"))
    if not any((item.get("video"), item.get("prompt_id")) == identity for item in takes):
        takes.append(copy.deepcopy(job))


def request_regeneration(row, reason):
    """Mark only this segment stale while retaining its currently usable take."""
    job = row.get("job")
    if job and job.get("backend") == "runninghub" and job.get("status") not in {"completed", "failed", "rejected"}:
        raise ValueError("此段仍有未解决的RH任务，请先继续查询或绑定任务ID；没有丢弃任务或重复提交。")
    row["regeneration_nonce"] = uuid.uuid4().hex
    if job and row.get('seed_overrides') and (job.get('backend') or job.get('prompt_id')):
        row.setdefault('seed_override_context', {'backend': job.get('backend', 'local')})
    if job and job.get("status") == "completed" and job.get("video"):
        row["needs_regeneration"] = True
        row["regeneration_reason"] = str(reason)
        return
    if job:
        row.pop("job", None)
    row.pop("needs_regeneration", None)
    row.pop("regeneration_reason", None)


def edit_plan(plan, submitted, directory=None, reference_default_count=UNSET, materials=UNSET, split_time=UNSET, remove_cut=UNSET, transcript=None):
    def refresh_timing(updated):
        if transcript is not None:
            sr = updated["sample_rate"]
            lines = [s for s in transcript.get("segments", []) if not s.get("suspicious")]
            for row in updated["segments"]:
                row["text"] = " / ".join(s["text"] for s in lines
                                        if row["start_sample"] <= sr * (s["start"] + s["end"]) / 2 < row["end_sample"])
        decorate(updated, regenerate_prompts=False)

    if remove_cut is not UNSET:
        if split_time is not UNSET:
            raise ValueError('不能同时新增和删除切点。')
        from .mv_rh import require_settled
        require_settled(plan)
        updated = edit_plan(copy.deepcopy(plan), submitted, directory, reference_default_count, materials, transcript=transcript)
        if type(remove_cut) is not int or not 0 <= remove_cut < len(updated['segments'])-1:
            raise ValueError('请选择两个片段之间的切点；不能删除音频端点。')
        index = remove_cut
        left, right = updated['segments'][index:index+2]
        duration = (right['end_sample']-left['start_sample']) / updated['sample_rate']
        maximum = min(15., float(updated['max_seconds']))
        if not 0 < duration <= maximum:
            raise ValueError(f'删除切点后合并段须大于0且不超过{maximum:g}秒；当前为{duration:.3f}秒。')
        # Preserve the removed segment's settings and old results for recovery.
        # The merged segment inherits the left segment's materials and shot type.
        updated.setdefault('removed_segments', []).append(copy.deepcopy(right))
        left['end_sample'] = right['end_sample']
        left.update(prompt='', reason='手动删除切点', boundary_kind='manual', boundary_confidence=None,
                    warnings=['已合并相邻片段，沿用前段素材；请重新试听并检查本段提示词'])
        for key in ('final_prompt', 'expanded_prompt', 'expanded_key', 'text', 'asr_suspicious_text'):
            left.pop(key, None)
        del updated['segments'][index+1]
        refresh_timing(updated)
        request_regeneration(left, '相邻片段已合并，需重新生成')
        changed = {i if i <= index else i-1 for i in updated.get('changed_segments', [])}
        updated['changed_segments'] = sorted(changed | {index})
        updated.pop('run_only_segment', None)
        if updated.get('final_video'):updated['final_stale'] = True
        return updated
    if split_time is not UNSET:
        # Apply the current draft and split as one transaction. Failure must not
        # partially update the caller's plan or discard its existing takes.
        from .mv_rh import require_settled
        require_settled(plan)
        updated = edit_plan(copy.deepcopy(plan), submitted, directory, reference_default_count, materials, transcript=transcript)
        try:
            seconds = float(split_time)
            if not math.isfinite(seconds):raise ValueError()
            cut = round(seconds * updated['sample_rate'])
        except (TypeError, ValueError, OverflowError):
            raise ValueError('切点时间必须是有效秒数。') from None
        index = next((i for i, row in enumerate(updated['segments'])
                      if row['start_sample'] < cut < row['end_sample']), None)
        if index is None:raise ValueError('请在片段内部选择新切点，不能与已有切点或音频端点重合。')
        left = updated['segments'][index]
        sr = updated['sample_rate']
        maximum = min(15., float(updated['max_seconds']))
        lengths = ((cut-left['start_sample'])/sr, (left['end_sample']-cut)/sr)
        if any(length <= 0 or length > maximum for length in lengths):
            raise ValueError(f'新增切点后两段都须大于0且不超过{maximum:g}秒；当前为{lengths[0]:.3f}秒和{lengths[1]:.3f}秒。')
        right = copy.deepcopy(left)
        for key in ('job', 'takes', 'replacement_previous_job', 'needs_regeneration',
                    'regeneration_reason', 'regeneration_nonce', 'video_preview', 'failed_attempts'):
            right.pop(key, None)
        left['end_sample'], right['start_sample'] = cut, cut
        for row in (left, right):
            row.update(prompt='', reason='手动增加切点', boundary_kind='manual', boundary_confidence=None,
                       warnings=['已拆分片段，请重新试听切点并检查本段提示词'])
            for key in ('final_prompt', 'expanded_prompt', 'expanded_key', 'text', 'asr_suspicious_text'):
                row.pop(key, None)
        updated['segments'].insert(index+1, right)
        refresh_timing(updated)
        request_regeneration(left, '原片段已拆分，需重新生成')
        request_regeneration(right, '新增片段')
        changed = {i if i <= index else i+1 for i in updated.get('changed_segments', [])}
        updated['changed_segments'] = sorted(changed | {index, index+1})
        updated.pop('run_only_segment', None)
        if updated.get('final_video'):updated['final_stale'] = True
        return updated
    if plan.get("run_status") in {"running", "pausing", "stopping", "merging"}:
        raise ValueError("请等当前任务停止后再修改分段。")
    if len(submitted) != len(plan["segments"]):
        raise ValueError("分段数量已变化，请刷新；新增分段请使用“增加切点”。")
    if reference_default_count is not UNSET:
        plan["reference_default_count"] = normalize_default_reference_count(
            reference_default_count)
    sr = plan["sample_rate"]
    old_signatures = [segment_fingerprint(row) for row in plan["segments"]]
    if materials is not UNSET:
        from .materials import effective
        plan['materials_version'] = 1
        plan['default_refs'] = normalize_reference_names(materials.get('refs', []), directory)
        plan['default_material_note'] = str(materials.get('note', '')).strip()
    previous = 0
    for i, (row, update) in enumerate(zip(plan["segments"], submitted)):
        end = plan["samples"] if i == len(submitted)-1 else round(float(update["end"]) * sr)
        changed = row["start_sample"] != previous or row["end_sample"] != end
        if changed and not 0 < (end-previous)/sr <= min(15., float(plan['max_seconds'])):
            raise ValueError(f'调整切点后第{i+1}段须大于0且不超过{min(15., float(plan["max_seconds"])):g}秒。')
        prompt = str(update["prompt"])
        if not changed:
            validate_segment_brief(prompt)
        if prompt != row.get("prompt", ""):
            row["brief_source"] = "automatic" if update.get("brief_source") == "automatic" else "user"
        row.update(start_sample=previous, end_sample=end, prompt=prompt)
        if "shot_intent" in update:
            row["shot_intent"] = str(update.get("shot_intent") or "").strip()
        if "shot_request" in update:
            row["shot_request"] = str(update.get("shot_request") or "").strip()
        if "final_prompt" in update:
            row["final_prompt"] = str(update.get("final_prompt") or "")
        if "material_note" in update:
            row["material_note"] = str(update.get("material_note") or "").strip()
        if "refs" in update:
            row["refs"] = normalize_reference_names(update.get("refs"), directory)
        if plan.get('materials_version'):
            from .materials import effective
            old_kind = row.get('visual_type', 'performance')
            row['reference_source'] = update.get('reference_source', row.get('reference_source', 'default'))
            row['visual_type'] = update.get('visual_type', old_kind)
            effective(plan, row, directory)
            if old_kind != row['visual_type'] and not update.get('brief_matches_visual_type'):
                row['prompt'] = ''
        if changed:
            row["reason"] = "手动调整切点"
            row["boundary_kind"] = "manual"
            row["boundary_confidence"] = None
            row["warnings"] = ["用户调整边界，歌词关联和节奏标注需重新检查"]
            row["prompt"] = ""
        previous = end
    plan.update(approved=False, run_status="draft", revision=plan.get("revision", 0)+1)
    refresh_timing(plan)
    changed = []
    for index, (row, old_signature) in enumerate(zip(plan["segments"], old_signatures)):
        if segment_fingerprint(row) != old_signature:
            changed.append(index)
            request_regeneration(row, "切点或提示词已修改")
    if changed and plan.get("final_video"):
        plan["final_stale"] = True
    plan["changed_segments"] = changed
    return plan


def fingerprint(plan):
    data = []
    for row in plan["segments"]:
        item = {k: row.get(k) for k in ("start_sample", "end_sample", "prompt")}
        if row.get("material_note"):
            item["material_note"] = row["material_note"]
        if row.get("refs"):
            item["refs"] = list(row["refs"])
        if row.get("final_prompt"):
            item["final_prompt"] = row["final_prompt"]
        if row.get("shot_intent"):
            item["shot_intent"] = row["shot_intent"]
        if "shot_request" in row:
            item["shot_request"] = row["shot_request"]
        if row.get("brief_source") == "user":
            item["brief_source"] = "user"
        for key in ('material_signature', 'expanded_prompt', 'expanded_key'):
            if key in row: item[key] = row[key]
        data.append(item)
    # Only present when the project overrides the canvas fallback, so projects
    # saved before this setting existed keep their previous fingerprint.
    if plan.get("reference_default_count") is not None:
        data.append({"reference_default_count": int(plan["reference_default_count"])})
    return hashlib.sha256(json.dumps(data, ensure_ascii=False).encode()).hexdigest()


def segment_cache_key(plan, segment_index):
    """Invalidate one segment's descendants without changing project approval."""
    index = int(segment_index)
    if not 0 <= index < len(plan["segments"]):
        raise ValueError("分段编号超出范围。")
    nonce = plan["segments"][index].get("regeneration_nonce", "")
    return f"{fingerprint(plan)}:{index}:{nonce}"
