import json
import hashlib
import os
from pathlib import Path
import shutil
import subprocess
import sys
import threading
import time
from urllib.error import URLError
from urllib.request import Request, urlopen
import uuid

from . import director_rules
from .diagnostics import logged
from .storage import MV_PREFIX, output_path
from .core import (audio_file, audit_asr_transcript, decorate, project_path,
                   read_plan, segment_cache_key, segmentation, validate_segment_brief, write_plan)


HDEMUCS_MODEL_URL = "https://download.pytorch.org/torchaudio/models/hdemucs_high_trained.pt"
HDEMUCS_MODEL_SIZE = 334_697_255
HDEMUCS_MODEL_SHA256 = "a004b2790d73ffeaa535db458a1a79b539dfdbafbccc31f275d07e632ebd7816"
HDEMUCS_DOWNLOAD_LOCK = threading.Lock()
HDEMUCS_VERIFIED_SIGNATURE = None


def storage_root():
    from .storage import ensure_layout
    return ensure_layout(MV_PREFIX)


def data_root():
    return storage_root() / "projects"


def final_root():
    return storage_root() / "final_videos"


def user_data_root():
    import folder_paths
    get_user = getattr(folder_paths, "get_user_directory", None)
    root = Path(get_user()) if get_user else Path(folder_paths.base_path)/"user"/"default"
    return root/"H3LongVideo"


def rules_path():
    return user_data_root()/"rules"


def asr_model_root():
    import folder_paths
    root = Path(getattr(folder_paths, "models_dir", Path(folder_paths.base_path)/"models"))
    return root/"faster-whisper"


def hdemucs_model_path():
    import folder_paths
    root = Path(getattr(folder_paths, "models_dir", Path(folder_paths.base_path)/"models"))
    return root/"H3LongVideo"/"hdemucs_high_trained.pt"


def legacy_hdemucs_model_path():
    import torch
    return Path(torch.hub.get_dir())/"torchaudio/models/hdemucs_high_trained.pt"


def _sha256(path):
    digest = hashlib.sha256()
    with Path(path).open("rb") as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def _valid_hdemucs_model(path):
    global HDEMUCS_VERIFIED_SIGNATURE
    path = Path(path)
    if not path.is_file():
        return False
    stat = path.stat()
    if stat.st_size != HDEMUCS_MODEL_SIZE:
        return False
    signature = (str(path.resolve()), stat.st_size, stat.st_mtime_ns, HDEMUCS_MODEL_SHA256)
    if signature == HDEMUCS_VERIFIED_SIGNATURE:
        return True
    if _sha256(path) != HDEMUCS_MODEL_SHA256:
        return False
    HDEMUCS_VERIFIED_SIGNATURE = signature
    return True


def _download_notice(state, downloaded=0):
    try:
        server_module = sys.modules.get("server")
        if server_module is None:
            return
        PromptServer = server_module.PromptServer
        server = PromptServer.instance
        if callable(getattr(server, "send_sync", None)):
            server.send_sync("h3lv-model-download", {
                "state": state, "downloaded": int(downloaded),
                "total": HDEMUCS_MODEL_SIZE,
            })
    except (ImportError, AttributeError, RuntimeError):
        pass


def _copy_legacy_hdemucs(source, target, partial):
    if not _valid_hdemucs_model(source):
        return False
    shutil.copyfile(source, partial)
    os.replace(partial, target)
    _download_notice("completed", HDEMUCS_MODEL_SIZE)
    return True


def _download_hdemucs(target, partial):
    import comfy.model_management as mm
    try:
        from comfy.utils import ProgressBar
        progress = ProgressBar(HDEMUCS_MODEL_SIZE)
    except ImportError:
        progress = None

    downloaded = partial.stat().st_size if partial.is_file() else 0
    if downloaded >= HDEMUCS_MODEL_SIZE:
        partial.unlink(missing_ok=True)
        downloaded = 0
    headers = {"User-Agent": "ComfyUI-H3-LongVideo/1.0"}
    if downloaded:
        headers["Range"] = f"bytes={downloaded}-"
    request = Request(HDEMUCS_MODEL_URL, headers=headers)
    _download_notice("resuming" if downloaded else "started", downloaded)
    try:
        with urlopen(request, timeout=30) as response:
            status = int(getattr(response, "status", 200))
            if downloaded and status != 206:
                downloaded = 0
            mode = "ab" if downloaded and status == 206 else "wb"
            if progress:
                progress.update_absolute(downloaded)
            with partial.open(mode) as handle:
                while True:
                    mm.throw_exception_if_processing_interrupted()
                    block = response.read(1024 * 1024)
                    if not block:
                        break
                    handle.write(block)
                    downloaded += len(block)
                    if progress:
                        progress.update_absolute(downloaded)
    except (URLError, TimeoutError, OSError) as exc:
        raise RuntimeError(
            "人声分离模型下载失败，已保留临时文件供下次续传。"
            f"请检查网络和磁盘空间后重试。临时文件：{partial}；原因：{exc}") from exc

    actual_size = partial.stat().st_size if partial.is_file() else 0
    if actual_size != HDEMUCS_MODEL_SIZE:
        raise RuntimeError(
            f"人声分离模型下载不完整（{actual_size}/{HDEMUCS_MODEL_SIZE} 字节），"
            "已保留临时文件，下次运行会自动续传。")
    if _sha256(partial) != HDEMUCS_MODEL_SHA256:
        partial.unlink(missing_ok=True)
        raise RuntimeError("人声分离模型校验失败，损坏的临时文件已删除，请重新运行。")
    os.replace(partial, target)
    _download_notice("completed", HDEMUCS_MODEL_SIZE)


def ensure_hdemucs_model():
    target = hdemucs_model_path()
    with HDEMUCS_DOWNLOAD_LOCK:
        if _valid_hdemucs_model(target):
            return target
        target.parent.mkdir(parents=True, exist_ok=True)
        if target.exists():
            target.unlink()
        partial = target.with_name(target.name + ".part")
        if _copy_legacy_hdemucs(legacy_hdemucs_model_path(), target, partial):
            return target
        _download_hdemucs(target, partial)
        return target


def audio_array(audio):
    import numpy as np
    x = audio["waveform"].detach().cpu().float()
    if x.ndim != 3 or x.shape[0] != 1:
        raise ValueError("请一次输入一首音频，不支持 AUDIO batch。")
    x = x[0].T.numpy().copy()
    if not len(x) or not np.isfinite(x).all():
        raise ValueError("音频为空或无效。")
    return x, int(audio["sample_rate"])


def separate(audio, sr):
    import numpy as np
    import torch
    from torchaudio.models import hdemucs_high
    from torchaudio.functional import resample
    import comfy.model_management as mm
    checkpoint = ensure_hdemucs_model()
    device = mm.get_torch_device()
    x = torch.from_numpy(audio.T.copy())
    if x.shape[0] == 1:
        x = x.repeat(2, 1)
    if x.shape[0] != 2:
        raise ValueError("人声分离支持单声道或双声道。")
    if sr != 44100:
        x = resample(x, sr, 44100)
    if hasattr(mm, "unload_all_models"):
        mm.unload_all_models()
    if hasattr(mm, "soft_empty_cache"):
        mm.soft_empty_cache()
    model = hdemucs_high(sources=["drums", "bass", "other", "vocals"])
    model.load_state_dict(torch.load(checkpoint, weights_only=True, map_location="cpu"))
    model.eval()
    mean, std = x.mean(0).mean(), x.mean(0).std().clamp_min(1e-8)
    normalized = (x-mean)/std
    chunk, overlap = 8*44100, 44100

    def run_on(target_device):
        model.to(target_device)
        output, weights = torch.zeros_like(x), torch.zeros(x.shape[1])
        with torch.inference_mode():
            for start in range(0, x.shape[1], chunk-overlap):
                mm.throw_exception_if_processing_interrupted()
                end = min(start+chunk, x.shape[1])
                value = model(normalized[:, start:end].unsqueeze(0).to(target_device))[0, 3].cpu()
                w = torch.ones(end-start)
                fade = min(overlap, len(w))
                if start:
                    w[:fade] *= torch.linspace(1/(fade+1), 1, fade)
                if end < x.shape[1]:
                    w[-fade:] *= torch.linspace(1, 1/(fade+1), fade)
                output[:, start:end] += value*w
                weights[start:end] += w
                if end == x.shape[1]:
                    break
        return output/weights.clamp_min(1e-8)*std+mean

    try:
        try:
            output = run_on(device)
        except RuntimeError as exc:
            if getattr(device, "type", str(device)) != "cpu" and "out of memory" in str(exc).lower():
                model.to("cpu")
                if torch.cuda.is_available():
                    torch.cuda.empty_cache()
                output = run_on(torch.device("cpu"))
            else:
                raise
        if sr != 44100:
            output = resample(output, 44100, sr)
        output = output[:, :len(audio)]
        if output.shape[1] < len(audio):
            output = torch.nn.functional.pad(output, (0, len(audio)-output.shape[1]))
        return output.T.numpy().astype(np.float32)
    finally:
        del model
        if torch.cuda.is_available():
            torch.cuda.empty_cache()


@logged("speech_recognition")
def run_asr(project):
    import importlib.util
    import comfy.model_management as mm
    if importlib.util.find_spec("faster_whisper") is None:
        raise ValueError(
            "当前 ComfyUI Python 缺少 faster-whisper。请通过 ComfyUI Manager 重新安装本插件依赖，"
            "或在当前 ComfyUI Python 中安装 requirements.txt 后重启。")
    model_root = asr_model_root()
    model_root.mkdir(parents=True, exist_ok=True)
    command = [sys.executable, "-B", str(Path(__file__).with_name("worker.py")),
               "--model", "large-v3-turbo", "--download-root", str(model_root),
               "--audio", str(audio_file(project, "vocals.wav")),
               "--output", str(project/"state"/"transcript.json"), "--device", "auto"]
    env = dict(os.environ, PYTHONDONTWRITEBYTECODE="1", PYTHONIOENCODING="utf-8")
    with (project/"state"/"asr.log").open("w", encoding="utf-8") as log:
        child = subprocess.Popen(command, stdout=log, stderr=log, env=env,
            creationflags=subprocess.CREATE_NO_WINDOW if os.name=="nt" else 0)
        try:
            deadline = time.monotonic()+3600
            while child.poll() is None:
                mm.throw_exception_if_processing_interrupted()
                if time.monotonic() > deadline:
                    raise TimeoutError("语音识别超过一小时，已停止本次分析进程。")
                time.sleep(.2)
        except BaseException:
            child.terminate()
            try:
                child.wait(timeout=5)
            except subprocess.TimeoutExpired:
                child.kill()
                child.wait(timeout=5)
            raise
    if child.returncode:
        from .diagnostics import asr_failure
        raise asr_failure(project, child.returncode)
    return json.loads((project/"state"/"transcript.json").read_text(encoding="utf-8"))


class Analyze:
    @classmethod
    def INPUT_TYPES(cls):
        # Keep the serialized slot for existing singing workflows; hidden in UI.
        return {"required": {"audio": ("AUDIO",), "mode": (["singing"],),
            "max_seconds": ("FLOAT", {"default": 15, "min": 5, "max": 15, "step": .1}),
            "target_seconds": ("FLOAT", {"default": 11, "min": 5, "max": 15, "step": .1}),
            "asr_python": ("STRING", {"default": ""}), "asr_model": ("STRING", {"default": ""}),
            "asr_device": (["auto", "cuda", "cpu"],),
            # Hidden and ignored compatibility slot retained for saved projects.
            "director_mode": ("STRING", {"default": "本地规则"}),
            }, "optional": {"vocals": ("AUDIO",),
                "audio_processing": (["直接使用","提取人声"], {"default":"提取人声"})}}
    RETURN_TYPES = ("STRING", "INT")
    RETURN_NAMES = ("project_id", "segment_count")
    FUNCTION = "analyze"
    CATEGORY = "MiniMax H3"
    OUTPUT_NODE = True

    @classmethod
    def IS_CHANGED(cls, **kwargs):
        return float("nan")

    @logged("audio_analysis")
    def analyze(self, audio, mode, max_seconds, target_seconds, asr_python, asr_model,
                asr_device="auto", director_mode="本地规则", vocals=None, audio_processing="提取人声"):
        require_mv_mode(mode)
        import soundfile as sf
        import numpy as np
        mix, sr = audio_array(audio)
        audio_seed = hashlib.sha256(np.ascontiguousarray(mix).tobytes()).hexdigest()[:16]
        rules = director_rules.read_rules(rules_path())
        from .audio_preparation import cache_reference,validate_mode
        validate_mode(audio_processing)
        project_id = uuid.uuid4().hex
        root = data_root()
        directory = project_path(root, project_id)
        for name in ("state", "audio", "takes", "cache", "work"):
            (directory/name).mkdir(parents=True, exist_ok=True)
        sf.write(audio_file(directory, "source.wav"), mix, sr, subtype="FLOAT")
        prepared=cache_reference(directory,audio_processing,external=audio_array(vocals) if vocals is not None else None)
        voice=sf.read(audio_file(directory,"vocals.wav"),dtype='float32',always_2d=True)[0]
        transcript = audit_asr_transcript(run_asr(directory), len(voice)/sr)
        transcript_temp = directory/"state"/f".transcript-{uuid.uuid4().hex}.tmp"
        transcript_temp.write_text(
            json.dumps(transcript, ensure_ascii=False, indent=2), encoding="utf-8")
        transcript_temp.replace(directory/"state"/"transcript.json")
        rows, analysis = segmentation(voice, sr, transcript, mode, float(max_seconds),
                                      float(target_seconds), mix_audio=mix, return_analysis=True)
        analysis_temp = directory/"state"/f".analysis-{uuid.uuid4().hex}.tmp"
        analysis_temp.write_text(json.dumps(analysis, ensure_ascii=False, indent=2), encoding="utf-8")
        analysis_temp.replace(directory/"state"/"analysis.json")
        rhythm = analysis.get("rhythm") or {}
        audio_structure = {
            "tempo_bpm": rhythm.get("tempo_bpm"),
            "tempo_confidence": rhythm.get("confidence"),
            "sections": list(analysis.get("sections") or [])[:32],
        }
        plan = {"id": project_id, "schema": 4, "analysis_schema": 2,
            "revision": 1, "created": time.time(),
            "mode": mode, "max_seconds": float(max_seconds), "target_seconds": float(target_seconds),
            "sample_rate": sr, "samples": len(mix), "duration": len(mix)/sr,
            "audio_processing":audio_processing,"audio_preparation":prepared,
            "materials_version": 1, "default_refs": [], "default_material_note": "",
            "director": {"mode": "rule", "performance_intensity": "auto",
                         "note": "", "rule_config": rules["config"],
                         "schedule_seed": audio_seed, "rule_revision": rules["revision"]},
            "audio_structure": audio_structure,
            "segments": [dict(row, reference_source="default") for row in rows], "approved": False,
            "run_status": "draft", "warnings": ["ASR 文字和时间戳未经校对；请试听风险切点。",
            "气口、拖音和无人声段是声学估计；无文字不代表无人声。"]
            + ([f"检测到 {len(transcript.get('suspicious_segments') or [])} 条疑似 ASR 识别幻觉，"
                "已保留原文但不参与切点和人声判断。"]
               if transcript.get("suspicious_segments") else [])}
        plan = decorate(plan)
        reconstructed = np.concatenate([mix[r["start_sample"]:r["end_sample"]] for r in plan["segments"]])
        if not np.array_equal(reconstructed, mix):
            raise AssertionError("音频覆盖检查失败。")
        plan["sample_coverage_verified"] = True
        write_plan(root, plan)
        return {"ui": {"h3lv_project": [project_id], "text": [f"分析完成：{len(rows)} 段。点击分段预览检查后生成。"]},
                "result": (project_id, len(rows))}


class LoadSegment:
    @classmethod
    def INPUT_TYPES(cls):
        return {"required": {"project_id": ("STRING", {"default": ""}),
                             "segment_index": ("INT", {"default": 0, "min": 0, "max": 10000})}}
    RETURN_TYPES = (("AUDIO", "AUDIO", "INT", "STRING", "H3LV_MATERIAL")
                    + ("IMAGE",)*6 + ("STRING", "FLOAT"))
    RETURN_NAMES = ("original_audio_padded", "vocals_padded", "generation_frames",
                    "filename_prefix", "segment_material") + tuple(f"image_{i+1}" for i in range(6)) \
                   + ("segment_prompt", "fps")
    FUNCTION = "load"
    CATEGORY = "MiniMax H3"

    @classmethod
    def IS_CHANGED(cls, project_id, segment_index):
        try:
            plan = read_plan(data_root(), project_id)
            return segment_cache_key(plan, segment_index)+str(plan.get("approved", False))
        except (ValueError, FileNotFoundError):
            return float("nan")

    @logged("segment_load")
    def load(self, project_id, segment_index):
        import numpy as np
        import soundfile as sf
        import torch
        if not str(project_id).strip():
            raise ValueError("尚未分析音频。请先运行 H3 音频分析节点并确认分段。")
        plan = read_plan(data_root(), project_id)
        require_mv_mode(plan.get("mode"))
        if plan.get('audio_preparation'):
            from .audio_preparation import verify_reference
            verify_reference(project_path(data_root(),project_id),plan['audio_preparation'])
        if not plan.get("approved"):
            raise ValueError("音频已经分析，但分段尚未确认。请先在分段审核界面点击“保存并确认”。")
        if not 0 <= segment_index < len(plan["segments"]):
            raise ValueError("分段编号超出范围。")
        row = plan["segments"][segment_index]
        validate_segment_brief(row.get("prompt", ""))
        directory = project_path(data_root(), project_id)
        outputs = []
        for name in ("source.wav", "vocals.wav"):
            audio, sr = sf.read(audio_file(directory, name), start=row["start_sample"], stop=row["end_sample"], dtype="float32", always_2d=True)
            if (plan.get('materials_version') and row.get('visual_type') in {'atmosphere', 'environment'}
                    and name == 'vocals.wav'):
                audio = np.zeros_like(audio)
            target = math_ceil_samples(row["generation_frames"], sr)
            audio = np.pad(audio, ((0, max(0, target-len(audio))), (0, 0)))
            outputs.append({"waveform": torch.from_numpy(audio.T.copy()).unsqueeze(0), "sample_rate": sr})
        from .materials import packet, images
        material = packet(plan, row, directory) if plan.get('materials_version') else {}
        pictures = images(material) if material else (None,)*6
        from .storage import comfy_output
        try:
            rel_project = directory.resolve().relative_to(comfy_output(data_root()).resolve()).as_posix()
        except ValueError:
            rel_project = f"{MV_PREFIX}/projects/{project_id}"
        return (*outputs, row["generation_frames"],
                f"{rel_project}/takes/seg_{segment_index:04d}", material,
                *pictures, str(row.get("final_prompt") or ""), 24.0)


class Unified:
    """Analyze on native partial execution; load one approved segment during controller runs."""
    DESCRIPTION = "歌曲MV的分段审核、人工微调、逐段预览和合并。默认执行本地画布，可选RunningHub已有工作流；RH采样配置在云端调整，提示词仍使用本地MV Prompt Expander或segment_prompt。"
    @classmethod
    def INPUT_TYPES(cls):
        analyze = Analyze.INPUT_TYPES()
        required = dict(analyze["required"])
        required.update(project_id=("STRING", {"default": ""}),
                        segment_index=("INT", {"default": 0, "min": 0, "max": 10000}))
        return {"required": required, "optional": {
            "backend": (["本地", "RunningHub"],),
            "rh_workflow_id": ("STRING", {"default": "", "tooltip": "RunningHub工作流ID；本地模式留空。RH采样、seed和分辨率以云端工作流为准。"}),
            "rh_region": (["海外版", "国内版"],),
            "rh_instance_type": (["ultra", "plus", "default"],),
            "audio_processing": (["直接使用","提取人声"], {"default":"提取人声"})}}

    RETURN_TYPES = LoadSegment.RETURN_TYPES
    RETURN_NAMES = LoadSegment.RETURN_NAMES
    FUNCTION = "process"
    CATEGORY = "MiniMax H3"
    OUTPUT_NODE = True

    @classmethod
    def IS_CHANGED(cls, project_id="", segment_index=0, **kwargs):
        if str(project_id).strip():
            try:
                plan = read_plan(data_root(), project_id)
                if plan.get("approved"):
                    return segment_cache_key(plan, segment_index)
            except (ValueError, FileNotFoundError):
                pass
        return float("nan")

    @logged("long_video_node")
    def process(self, audio, mode, max_seconds, target_seconds, asr_python, asr_model,
                asr_device="auto", director_mode="本地规则", project_id="", segment_index=0,
                vocals=None, backend="本地", rh_workflow_id="", rh_region="海外版", rh_instance_type="ultra", audio_processing="提取人声"):
        require_mv_mode(mode)
        if str(project_id).strip():
            try:
                plan = read_plan(data_root(), project_id)
                if plan.get("approved"):
                    from .audio_preparation import require_mv_audio_mode
                    require_mv_audio_mode(plan, audio_processing)
                    return LoadSegment().load(project_id, int(segment_index))
            except FileNotFoundError:
                pass
        analyzed = Analyze().analyze(audio, mode, max_seconds, target_seconds,
                                     asr_python, asr_model, asr_device, director_mode,
                                     audio_processing=audio_processing)
        # Native Run targets only this node. These placeholders are not sent downstream;
        # the approved controller run replaces them with the selected segment outputs.
        return {"ui": analyzed["ui"],
                "result": (audio, audio, 0, "", {}, *((None,)*6), "", 24.0)}


def math_ceil_samples(frames, sr):
    return (frames*sr+23)//24


from .expansion import PromptExpand


def require_mv_mode(mode):
    if mode != "singing":
        raise ValueError("MV Generator 仅用于歌曲视频。口播请使用 MiniMax H3 · Talking Avatar；旧口播项目和文件保留。")


NODE_CLASS_MAPPINGS = {"H3LVUnified": Unified, "H3LVPromptExpand": PromptExpand}
NODE_DISPLAY_NAME_MAPPINGS = {"H3LVUnified": "MiniMax H3 · MV Generator", "H3LVPromptExpand": "MiniMax H3 · MV Prompt Expander"}

from .talking_rh import TalkingRH, TalkingAvatar
from .talking_rh.references import ReferenceCapture
NODE_CLASS_MAPPINGS["H3LVTalkingReferenceCapture"] = ReferenceCapture
NODE_CLASS_MAPPINGS["H3LVTalkingRH"] = TalkingRH
NODE_DISPLAY_NAME_MAPPINGS["H3LVTalkingRH"] = "MiniMax H3 · Talking Avatar (Legacy)"
NODE_CLASS_MAPPINGS["H3LVTalkingAvatar"] = TalkingAvatar
NODE_DISPLAY_NAME_MAPPINGS["H3LVTalkingAvatar"] = "MiniMax H3 · Talking Avatar"
from .talking_rh.local import StaticVideoMask
NODE_CLASS_MAPPINGS["H3LVTalkingVideoMask"] = StaticVideoMask
NODE_DISPLAY_NAME_MAPPINGS["H3LVTalkingVideoMask"] = "H3口播内部静态遮罩"
from .talking_rh.local_weights import OwnedClipLoader
NODE_CLASS_MAPPINGS["H3LVTalkingClipLoader"] = OwnedClipLoader
NODE_DISPLAY_NAME_MAPPINGS["H3LVTalkingClipLoader"] = "H3口播内部CLIP读取"
from .talking_rh.canvas import SegmentState, TalkingMerge, FrozenPrefix
NODE_CLASS_MAPPINGS["H3LVTalkingSegmentState"] = SegmentState
NODE_CLASS_MAPPINGS["H3LVTalkingMerge"] = TalkingMerge
NODE_DISPLAY_NAME_MAPPINGS["H3LVTalkingSegmentState"] = "H3口播分段状态"
NODE_DISPLAY_NAME_MAPPINGS["H3LVTalkingMerge"] = "MiniMax H3 · Talking Merge"
NODE_CLASS_MAPPINGS["H3LVTalkingFrozenPrefix"] = FrozenPrefix
NODE_DISPLAY_NAME_MAPPINGS["H3LVTalkingFrozenPrefix"] = "H3口播 · 冻结前缀校验恢复"
