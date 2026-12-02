import asyncio
import copy
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import time
import uuid

from .core import (LOCK, REFERENCE_MIRROR_ROOT, archive_take, audio_file, fingerprint, inside,
                   output_preview, project_path, read_plan, reference_directory,
                   request_regeneration, segment_fingerprint, write_plan)
from .diagnostics import error_text, logged, record_error, record_history_error
from .workflow_errors import validation_failure, execution_failure, failure_report
from .segment_seeds import SEED_FIELDS, apply_seed_overrides
from .audio_preparation import require_mv_audio_mode

TASKS = {}
SEGMENT_NODE_TYPES = {"H3LVUnified"}
VIDEO_NODE_TYPES = {"VHS_VideoCombine", "SaveVideo"}
OUTPUT_CONTRACT_VERSION = 4
FPS_OUTPUT_INDEX = 12


def video_rate_input(prompt, video):
    node = prompt.get(str(video), {})
    if node.get("class_type") == "VHS_VideoCombine":
        return str(video), "frame_rate"
    if node.get("class_type") == "SaveVideo":
        source = node.get("inputs", {}).get("video")
        if isinstance(source, (list, tuple)) and len(source) == 2 \
                and prompt.get(str(source[0]), {}).get("class_type") == "CreateVideo":
            return str(source[0]), "fps"
        raise ValueError("原生保存视频需要连接“创建视频（CreateVideo）”节点。")
    raise ValueError("请选择 VHS Video Combine 或原生保存视频（SaveVideo）输出节点。")


def bind_video_output(prompt, loader, video):
    """Bind only the selected queue output, leaving canvas and codec settings intact."""
    rate_node, rate_key = video_rate_input(prompt, video)
    prompt[rate_node].setdefault("inputs", {})[rate_key] = [str(loader), FPS_OUTPUT_INDEX]
    inputs = prompt[str(video)].setdefault("inputs", {})
    inputs["filename_prefix"] = [str(loader), 3]
    if prompt[str(video)]["class_type"] == "VHS_VideoCombine":
        inputs["save_output"] = True


def restore_legacy_prompt_rules(snapshot, current_prompt):
    """Undo the old forced rule once, preserving the rest of the saved graph."""
    if snapshot.get("prompt_rule_source") == "workflow":
        return
    saved = {key: node for key, node in snapshot.get("prompt", {}).items()
             if node.get("class_type") == "PromptExpand"}
    current = {key: node for key, node in current_prompt.items()
               if node.get("class_type") == "PromptExpand"}
    if saved.keys() != current.keys():
        raise ValueError("旧项目的提示词小助手节点与当前画布不一致。请使用“重新生成本段”更新工作流快照，或重新分析创建项目。")
    fields = ("rule", "custom_rule", "custom_rule_content")
    for key in saved:
        source = current[key].get("inputs", {})
        if any(isinstance(source.get(field), list) for field in fields):
            raise ValueError("旧项目的扩写规则已改为连线输入。请使用“重新生成本段”更新完整工作流快照，或重新分析创建项目。")
        inputs = saved[key].setdefault("inputs", {})
        for field in fields:
            if field in source:
                inputs[field] = copy.deepcopy(source[field])
            else:
                inputs.pop(field, None)
    snapshot["prompt_rule_source"] = "workflow"


def refresh_expansion_settings(snapshot, current_prompt):
    """Use current expansion widgets for pending takes while preserving sampler snapshots."""
    saved = {key: node for key, node in snapshot.get('prompt', {}).items()
             if node.get('class_type') == 'H3LVPromptExpand'}
    current = {key: node for key, node in current_prompt.items()
               if node.get('class_type') == 'H3LVPromptExpand'}
    if saved.keys() != current.keys():
        raise ValueError('扩写节点已被替换，请通过重新生成本段更新工作流快照。')
    for key, node in saved.items():
        inputs, source = node['inputs'], current[key]['inputs']
        if inputs.get('material') != source.get('material'):
            raise ValueError('扩写素材连线已变化，请通过重新生成本段更新工作流快照。')
        for field in ('mode', 'model', 'rule', 'revision'):
            if isinstance(source.get(field), (list, tuple)):
                raise ValueError('扩写设置改成了连线输入，请通过重新生成本段更新工作流快照。')
            if field in source: inputs[field] = copy.deepcopy(source[field])


def normalize_output_contract(snapshot):
    """Upgrade frozen queue graphs for current loader outputs and node inputs."""
    if snapshot.get("backend") == "runninghub":
        return snapshot
    loader = str(snapshot.get("loader_id", ""))
    video = str(snapshot.get("video_id", ""))
    prompt = snapshot.get("prompt", {})
    inputs = prompt.get(video, {}).get("inputs", {})
    contract_version = int(snapshot.get("output_contract_version") or 0)
    filename = inputs.get("filename_prefix")
    if contract_version < 3 and isinstance(filename, (list, tuple)) \
            and str(filename[0]) == loader:
        inputs["filename_prefix"] = [loader, 4]
    frame_rate = inputs.get("frame_rate")
    if contract_version < OUTPUT_CONTRACT_VERSION \
            and isinstance(frame_rate, (list, tuple)) and str(frame_rate[0]) == loader:
        inputs["frame_rate"] = 24
    if contract_version < 3:
        for node in prompt.values():
            for key, source in list((node.get("inputs") or {}).items()):
                if not (isinstance(source, (list, tuple)) and len(source) >= 2
                        and str(source[0]) == loader and isinstance(source[1], int)):
                    continue
                if node.get("class_type") == "PromptExpand" and key == "source_text" \
                        and source[1] == 2:
                    node["inputs"].pop(key, None)
                elif source[1] >= 3:
                    node["inputs"][key] = [source[0], source[1]-1]
    for node in prompt.values():
        if node.get("class_type") != "H3LVUnified":
            continue
        node_inputs = node.setdefault("inputs", {})
        node_inputs.pop("camera_activity", None)
        node_inputs.pop("widest_framing", None)
    snapshot["output_contract_version"] = OUTPUT_CONTRACT_VERSION
    snapshot["node_control_contract_version"] = 1
    return snapshot


def display_input(kind, name):
    return (name in ("video-preview", "audioUI", "selflift_tiling_plan", "selflift_seam_diag")
            or kind == "Power Lora Loader (rgthree)" and name in ("PowerLoraLoaderHeaderWidget", "➕ Add Lora"))


def upstream_generation_graph(source, video, loader=None):
    prompt = {}
    pending = [video]
    while pending:
        key = pending.pop()
        if key in prompt or key not in source:
            continue
        node = source[key]
        kind = node.get("class_type")
        inputs = {name:value for name,value in node.get("inputs", {}).items()
                  if not display_input(kind, name)}
        if kind in SEED_FIELDS or kind == "RandomNoise":
            inputs.pop("seed", None)
            inputs.pop("noise_seed", None)
        if key == loader:
            for field in ("project_id", "segment_index", "backend", "rh_workflow_id", "rh_region", "rh_instance_type"):
                inputs.pop(field, None)
        prompt[key] = {"class_type": kind, "inputs": inputs}
        pending.extend(str(value[0]) for value in inputs.values()
                       if isinstance(value, (list, tuple)) and len(value) == 2
                       and isinstance(value[0], (str, int)) and type(value[1]) is int)
    return prompt


def generation_graph_fingerprint(snapshot):
    """Fingerprint the frozen generation graph without per-segment loader state."""
    if snapshot.get("backend") == "runninghub":
        from .mv_rh import graph_fingerprint
        return graph_fingerprint(snapshot)
    source = snapshot.get("prompt", {})
    loader = str(snapshot.get("loader_id", ""))
    video = str(snapshot.get("video_id", ""))
    prompt = upstream_generation_graph(source, video, loader)
    video_inputs = prompt.get(video, {}).get("inputs", {})
    if prompt.get(video, {}).get("class_type") == "SaveVideo":
        rate_node, rate_key = video_rate_input(prompt, video)
        video_inputs = prompt[rate_node].get("inputs", {})
    else:
        rate_key = "frame_rate"
    frame_rate = video_inputs.get(rate_key)
    if isinstance(frame_rate, (list, tuple)) and len(frame_rate) >= 2 \
            and str(frame_rate[0]) == loader and frame_rate[1] == FPS_OUTPUT_INDEX:
        video_inputs[rate_key] = 24.0
    encoded = json.dumps(prompt, ensure_ascii=False, sort_keys=True,
                         separators=(",", ":")).encode()
    encoded += b"\0" + video.encode()
    return hashlib.sha256(encoded).hexdigest()


def final_prompt_from_history(history):
    """Keep the actual formatter output beside each take for later diagnosis."""
    for output in history.get("outputs", {}).values():
        texts = output.get("text") if isinstance(output, dict) else None
        if not isinstance(texts, list):
            continue
        value = "\n".join(str(item) for item in texts).strip()
        if all(f"{heading}:" in value for heading in (
                "subject_definitions", "summary", "retention_analysis",
                "detailed_description", "overall_soundscape", "non_diegetic_music")):
            return value
    return ""


def halt_status(plan):
    if plan.get("stop_requested"):
        return "stopped"
    if plan.get("pause_requested"):
        return "paused"
    return None


def video_from_history(history, video_node, directory, output_root):
    if history.get("status", {}).get("status_str") != "success":
        raise execution_failure(history)
    output = history.get("outputs", {}).get(str(video_node), {})
    entries = list(output.get("gifs", [])) + list(output.get("images", []))
    for entry in reversed(entries):
        if entry.get("type") == "output" and Path(str(entry.get("filename", ""))).suffix.lower() \
                in {".mp4", ".webm", ".mkv"}:
            path = inside(directory, Path(output_root)/entry.get("subfolder", "")/entry["filename"])
            if path.is_file():
                return str(path)
    raise RuntimeError("所选输出节点未生成当前项目内的视频文件。请使用 VHS Video Combine 或"
                       "“创建视频 → 保存视频”，输出 MP4、WebM 或 MKV。")


def queued_ids(server):
    running, waiting = server.prompt_queue.get_current_queue()
    return {item[1] for item in running+waiting}


REFERENCE_SLOT = re.compile(r"^ref_images\.ref_image_(\d+)$")


def reference_node(prompt):
    """Locate the MiniMax H3 reference node inside a frozen prompt graph."""
    for node_id, node in prompt.items():
        if node.get("class_type") == "MiniMaxH3ReferenceToVideo":
            return str(node_id), node
    return None, None


def reference_slots(prompt):
    """Return connected ref_image slots as (index, input key, source node id)."""
    _node_id, node = reference_node(prompt)
    if node is None:
        return []
    slots = []
    for key, link in (node.get("inputs") or {}).items():
        match = REFERENCE_SLOT.match(str(key))
        if match and isinstance(link, (list, tuple)) and link:
            slots.append((int(match.group(1)), str(key), str(link[0])))
    return sorted(slots)


def mirror_reference_images(directory, project_id, names):
    """Copy the project's canonical pictures into ComfyUI's input directory."""
    import folder_paths
    source_root = reference_directory(directory)
    target_root = Path(folder_paths.get_input_directory())/REFERENCE_MIRROR_ROOT/project_id
    target_root.mkdir(parents=True, exist_ok=True)
    relative = []
    for name in names:
        source = inside(source_root, source_root/name)
        if not source.is_file():
            raise ValueError(f"参考图文件已丢失：{name}。请在分段审核界面重新上传。")
        target = target_root/source.name
        if not target.is_file() or target.stat().st_size != source.stat().st_size:
            temporary = target.with_name(f".{target.name}.{uuid.uuid4().hex}.tmp")
            shutil.copyfile(source, temporary)
            os.replace(temporary, target)
        relative.append(f"{REFERENCE_MIRROR_ROOT}/{project_id}/{source.name}")
    return relative


def drop_orphan_loaders(prompt, candidates):
    """Remove detached LoadImage nodes that no remaining input consumes."""
    for source_id in candidates:
        node = prompt.get(source_id)
        if not node or node.get("class_type") != "LoadImage":
            continue
        still_used = any(
            isinstance(value, (list, tuple)) and value and str(value[0]) == source_id
            for other in prompt.values() for value in (other.get("inputs") or {}).values())
        if not still_used:
            prompt.pop(source_id, None)


def detach_reference_slots(prompt, node, slots):
    """Drop reference slots from this submission and clean the freed loaders."""
    for key, _source_id in slots:
        (node.get("inputs") or {}).pop(key, None)
    drop_orphan_loaders(prompt, [source_id for _key, source_id in slots])


def apply_segment_references(prompt, plan, row, directory):
    """Rewrite one segment's reference pictures into the frozen workflow graph.

    Only the slots the user connected on the canvas exist in the graph, so a
    segment may never use more pictures than that. The slots a segment does not
    use are removed from this submission instead of receiving a placeholder image.

    A segment without its own list follows the project default: the first
    ``reference_default_count`` canvas references, where 0 feeds no picture at
    all. Without that setting the canvas wiring is submitted untouched.
    """
    if plan.get('materials_version'):
        from .materials import effective
        value = effective(plan, row, directory, require=True)
        loaders = [key for key, item in prompt.items() if item.get('class_type') == 'H3LVUnified']
        _, node = reference_node(prompt)
        if len(loaders) != 1 or node is None:
            raise ValueError('内置素材需要一个长视频节点和一个 H3 参考条件节点。')
        inputs = node.setdefault('inputs', {})
        for key in list(inputs):
            if key.startswith('ref_images.ref_image_'):
                inputs.pop(key)
        for i in range(len(value['refs'])):
            inputs[f'ref_images.ref_image_{i}'] = [loaders[0], 5+i]
        for key in list(inputs):
            if key.startswith('ref_audios.ref_audio_'): inputs.pop(key)
        if value['visual_type'] == 'performance':
            inputs['ref_audios.ref_audio_0'] = [loaders[0], 1]
        return
    names = list(row.get("refs") or [])
    limit = plan.get("reference_default_count")
    if not names and limit is None:
        return
    _node_id, node = reference_node(prompt)
    if node is None:
        if not names:
            return
        raise ValueError("当前工作流没有 MiniMax H3 视频参考节点，无法使用分段参考图。")
    slots = reference_slots(prompt)
    position_label = int(row.get("index", 0))+1
    if not names:
        if len(slots) <= limit:
            return
        if not limit:
            detach_reference_slots(prompt, node, [(key, source_id)
                                                 for _index, key, source_id in slots])
            return
        detach_reference_slots(prompt, node, [(key, source_id)
                                              for _index, key, source_id in slots[limit:]])
        return
    if not slots:
        raise ValueError(
            "MiniMax H3 视频参考节点还没有接出 ref_image 槽位。请先在画布上用“加载图像”节点"
            "依次接到 ref_image_0、ref_image_1……再开始生成。")
    if len(names) > len(slots):
        raise ValueError(
            f"第 {position_label} 段配置了 {len(names)} 张参考图，但工作流只接出了 {len(slots)} 个 "
            "ref_image 槽位。请在画布上继续接“加载图像”节点补足后重试。")
    paths = mirror_reference_images(directory, plan["id"], names)
    detached = []
    for position, (_index, key, source_id) in enumerate(slots):
        if position < len(paths):
            source = prompt.get(source_id)
            if not source or source.get("class_type") != "LoadImage":
                raise ValueError(
                    f"第 {position_label} 段有一个 ref_image 槽位没有连接到“加载图像”节点，"
                    "请把该槽位改接到加载图像节点。")
            source.setdefault("inputs", {})["image"] = paths[position]
        else:
            detached.append((key, source_id))
    detach_reference_slots(prompt, node, detached)


def validate_generation_materials(plan, directory, indices=None):
    """Validate only the segments that are about to be submitted for generation."""
    if not plan.get("materials_version"):
        return
    from .materials import effective
    from .expansion import model_material_note
    targets = [index for index,row in enumerate(plan['segments'])
               if row.get('job',{}).get('status')!='completed' or row.get('needs_regeneration')] if indices is None else indices
    missing = []
    for index in targets:
        try:
            row = plan['segments'][index]
            value = effective(plan, row, directory, require=True)
            model_material_note(value['material_note'],len(value['refs']))
            if 'shot_request' not in row:
                model_material_note(row.get('shot_intent',''),len(value['refs']))
        except ValueError as exc:
            if "没有有效参考图" not in str(exc):
                raise ValueError(f"第 {index + 1} 段：{exc}") from exc
            missing.append(index + 1)
    if missing:
        labels = "、".join(str(index) for index in missing)
        raise ValueError(
            f"第 {labels} 段没有有效参考图。请上传项目默认图，或为这些分段选择"
            "“本段自定义”并上传图片后再开始生成。")


def restore_unsubmitted_take(row):
    previous = row.get("replacement_previous_job")
    if previous and not row.get("job"):
        row["job"] = row.pop("replacement_previous_job")
        row["needs_regeneration"] = True


def _write_snapshot(path, snapshot):
    path = Path(path)
    temporary = path.with_name(f".{path.name}-{uuid.uuid4().hex}.tmp")
    try:
        temporary.write_text(json.dumps(snapshot, ensure_ascii=False), encoding="utf-8")
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


async def execute_project(root, project_id, server):
    import execution
    import folder_paths
    from .progress import report
    stage, index, prompt_id = "workflow_snapshot", None, None
    try:
        directory = project_path(root, project_id)
        snapshot_file = directory/"state"/"queue_snapshot.json"
        snapshot = normalize_output_contract(json.loads(snapshot_file.read_text(encoding="utf-8")))
        _write_snapshot(snapshot_file, snapshot)
        initial_plan = read_plan(root, project_id)
        remote = snapshot.get("backend") == "runninghub"
        if remote:
            from . import mv_rh
            remote_client = mv_rh.Client(snapshot["remote"])
            stage = "rh_workflow_prepare"
            report(root, project_id, 'workflow')
            await mv_rh.prepare(root, project_id, snapshot, remote_client)
            initial_plan = read_plan(root, project_id)
        only_segment = initial_plan.get("run_only_segment")
        indices = ([int(only_segment)] if only_segment is not None
                   else range(len(initial_plan["segments"])))
        for index in indices:
            stage, prompt_id = "segment_prepare", None
            plan = read_plan(root, project_id)
            halted = halt_status(plan)
            if halted:
                plan["run_status"] = halted
                write_plan(root, plan)
                return
            row = plan["segments"][index]
            if row.get("job", {}).get("status") == "completed" and not row.get("needs_regeneration"):
                continue
            report(root, project_id, 'prepare', index)
            plan = read_plan(root, project_id)
            row = plan['segments'][index]
            if not plan.get("approved") or plan.get("approved_fingerprint") != fingerprint(plan):
                raise ValueError("方案已变化，请重新审核确认。")
            if row.get("needs_regeneration") and row.get("job", {}).get("status") == "completed":
                previous_job = copy.deepcopy(row["job"])
                archive_take(row, previous_job)
                row["replacement_previous_job"] = previous_job
                row.pop("job", None)
                write_plan(root, plan)
            job = row.get("job")
            if job and job.get("status") == "failed":
                raise ValueError(f"第 {index+1} 段已失败，请先点击该段重试。")
            if not job and not remote:
                prompt_id = str(uuid.uuid4())
                prompt = copy.deepcopy(snapshot["prompt"])
                prompt[snapshot["loader_id"]]["inputs"].update(project_id=project_id, segment_index=index)
                apply_segment_references(prompt, plan, row, directory)
                bind_video_output(prompt, snapshot["loader_id"], snapshot["video_id"])
                seeds = apply_seed_overrides(prompt, row)
                write_plan(root, plan)
                stage = "workflow_validation"
                valid = await execution.validate_prompt(prompt_id, prompt, [snapshot["video_id"]])
                if not valid[0]:
                    raise validation_failure(valid, prompt)
                plan = read_plan(root, project_id)
                row = plan["segments"][index]
                halted = halt_status(plan)
                if halted:
                    restore_unsubmitted_take(row)
                    plan["run_status"] = halted
                    write_plan(root, plan)
                    return
                # Save intent before enqueue; uncertain interrupted jobs are never blindly resubmitted.
                row["job"] = job = {"prompt_id": prompt_id, "status": "queued", "created": time.time(), 'seeds':seeds}
                write_plan(root, plan)
                extra = {
                    "extra_pnginfo": {"workflow": snapshot.get("workflow", {})},
                    # Match ComfyUI's /prompt metadata contract. The modern task
                    # queue UI uses this timestamp to register and order jobs.
                    "create_time": int(time.time() * 1000),
                }
                client_id = str(snapshot.get("client_id") or "").strip()
                if client_id:
                    extra["client_id"] = client_id
                number = server.number
                server.number += 1
                stage = "queue_submit"
                server.prompt_queue.put((number, prompt_id, prompt, extra, valid[2], {}))
                report(root, project_id, 'local_queued', index)
            if not remote:
                prompt_id = job["prompt_id"]
                stage = "segment_generation"
                while True:
                    history = server.prompt_queue.get_history(prompt_id=prompt_id).get(prompt_id)
                    if history:
                        break
                    running, _ = server.prompt_queue.get_current_queue()
                    if any(item[1] == prompt_id for item in running):
                        report(root, project_id, 'local_running', index)
                    if prompt_id not in queued_ids(server):
                        history = server.prompt_queue.get_history(prompt_id=prompt_id).get(prompt_id)
                        if history:
                            break
                        raise RuntimeError(f"第 {index+1} 段任务记录不在队列/历史中，可能曾中断。不会自动重复提交；请确认后点该段重试。")
                    await asyncio.sleep(.5)
            try:
                if remote:
                    stage = "rh_segment_generation"
                    video, final_prompt = await mv_rh.segment(root, project_id, index, snapshot, remote_client)
                    if video is None:
                        plan = read_plan(root, project_id)
                        restore_unsubmitted_take(plan["segments"][index])
                        plan["run_status"] = halt_status(plan) or "paused"
                        write_plan(root, plan)
                        return
                else:
                    record_history_error(history, project_id=project_id, segment_index=index, prompt_id=prompt_id)
                    video = video_from_history(history, snapshot["video_id"], directory, folder_paths.get_output_directory())
                    final_prompt = final_prompt_from_history(history)
                plan = read_plan(root, project_id)
                row = plan["segments"][index]
                row["job"].update(status="completed", video=video,
                                  input_fingerprint=segment_fingerprint(row))
                if final_prompt:
                    row["job"]["final_prompt"] = final_prompt
                row.pop("needs_regeneration", None)
                row.pop("regeneration_reason", None)
                row.pop("replacement_previous_job", None)
            except Exception as exc:
                plan = read_plan(root, project_id)
                row = plan["segments"][index]
                if not remote:
                    row["job"].update(status="failed", error=error_text(exc))
                # Unknown or still-running cloud tasks retain their IDs and old
                # accepted take; only a definite failed replacement is restored.
                previous_job = (row.pop("replacement_previous_job", None)
                                if row.get("job", {}).get("status") == "failed" else None)
                if previous_job:
                    row.setdefault("failed_attempts", []).append(copy.deepcopy(row["job"]))
                    row["job"] = previous_job
                    row["needs_regeneration"] = True
                write_plan(root, plan)
                raise
            write_plan(root, plan)
            report(root, project_id, 'segment_completed', index)
            preview = output_preview(folder_paths.get_output_directory(), row["job"].get("preview_video") or video)
            if preview and callable(getattr(server, "send_sync", None)):
                server.send_sync("h3lv-segment", {
                    "project_id": project_id, "segment_index": index, "preview": preview,
                    "video_id": snapshot["video_id"]})
        plan = read_plan(root, project_id)
        if only_segment is not None:
            plan.pop("run_only_segment", None)
            plan["run_status"] = halt_status(plan) or "paused"
            write_plan(root, plan)
            report(root, project_id, 'paused', only_segment)
            return
        halted = halt_status(plan)
        if halted:
            plan["run_status"] = halted
        else:
            stage, index, prompt_id = "video_assembly", None, None
            plan["run_status"] = "merging"
            write_plan(root, plan)
            report(root, project_id, 'merge')
            final = await asyncio.to_thread(assemble, root, project_id)
            plan = read_plan(root, project_id)
            previous_final = plan.get("final_video")
            if previous_final and previous_final != final:
                versions = plan.setdefault("final_versions", [])
                if previous_final not in versions:
                    versions.append(previous_final)
            plan.update(run_status="completed", final_video=final, final_stale=False)
        write_plan(root, plan)
        report(root, project_id, plan['run_status'])
        preview = output_preview(folder_paths.get_output_directory(), plan.get("final_video"))
        if preview and callable(getattr(server, "send_sync", None)):
            server.send_sync("h3lv-final", {"project_id": project_id, "preview": preview,
                                           "video_id": snapshot["video_id"]})
    except Exception as exc:
        record_error(stage, exc, project_id=project_id, segment_index=index, prompt_id=prompt_id)
        plan = read_plan(root, project_id)
        if index is not None:
            restore_unsubmitted_take(plan["segments"][index])
        from .mv_rh import pending
        if not any(pending(row.get("job")) for row in plan["segments"]):
            plan.pop("run_only_segment", None)
        diagnostic = failure_report(exc, stage, index, plan)
        from .diagnostics import record_event
        record_event(stage, json.dumps(diagnostic, ensure_ascii=False), project_id=project_id,
                     segment_index=index, prompt_id=prompt_id)
        plan.update(run_status="failed", error=error_text(exc), error_info=diagnostic)
        write_plan(root, plan)
        report(root, project_id, 'failed', index)
    finally:
        TASKS.pop(project_id, None)


def read_idle_plan(root, pid):
    """A persisted MV merge without a live owner was interrupted by a restart."""
    with LOCK:
        plan = read_plan(root, pid)
        if plan.get("run_status") == "merging" and pid not in TASKS:
            plan["run_status"] = "paused"
            write_plan(root, plan)
        return plan


def check_audio_processing(plan, prompt):
    loaders = [n for n in prompt.values() if n.get("class_type") == "H3LVUnified"]
    if len(loaders) == 1:
        mode = loaders[0].get("inputs", {}).get("audio_processing", "提取人声")
        require_mv_audio_mode(plan, mode)


@logged("generation_start")
def start(root, project_id, payload, server):
    from . import mv_rh
    loaders = [n for n in payload.get("prompt", {}).values() if n.get("class_type") == "H3LVUnified"]
    backend = loaders[0].get("inputs", {}).get("backend", "本地") if len(loaders) == 1 else "本地"
    if backend == "RunningHub":
        return mv_rh.start(root, project_id, payload, server)
    if backend != "本地":
        raise ValueError("请选择本地或RunningHub生成后端。")
    with LOCK:
        if project_id in TASKS:
            raise ValueError("该项目已经在生成中。")
        plan = read_idle_plan(root, project_id)
        check_audio_processing(plan, payload.get("prompt", {}))
        from .nodes import require_mv_mode
        require_mv_mode(plan.get("mode"))
        mv_rh.require_settled(plan)
        if plan.get("run_status") == "merging":
            raise ValueError("正在合并最终视频，请等待合并完成。")
        if not plan.get("approved") or plan.get("approved_fingerprint") != fingerprint(plan):
            raise ValueError("请先保存并确认分段方案。")
        directory = project_path(root, project_id)
        only_segment = payload.get("only_segment_index")
        if only_segment is not None:
            only_segment = int(only_segment)
            if not 0 <= only_segment < len(plan["segments"]):
                raise ValueError("要重新生成的片段编号无效。")
        snapshot_file = directory/"state"/"queue_snapshot.json"
        replace_snapshot = bool(payload.get("replace_snapshot"))
        current_snapshot = None
        if snapshot_file.is_file():
            previous_snapshot = normalize_output_contract(
                json.loads(snapshot_file.read_text(encoding="utf-8")))
            if previous_snapshot.get("backend") == "runninghub":
                replace_snapshot = True
            loader = str(payload.get("loader_id") or previous_snapshot.get("loader_id") or "")
            video = str(payload.get("video_id") or previous_snapshot.get("video_id") or "")
            current_prompt = copy.deepcopy(payload.get("prompt", {}))
            if (current_prompt.get(loader, {}).get("class_type") in SEGMENT_NODE_TYPES
                    and current_prompt.get(video, {}).get("class_type") in VIDEO_NODE_TYPES):
                video_rate_input(current_prompt, video)
                current_snapshot = normalize_output_contract({
                    "prompt": current_prompt, "loader_id": loader, "video_id": video,
                    "workflow": payload.get("workflow", {}),
                    "client_id": str(payload.get("client_id") or "").strip(),
                    "output_contract_version": OUTPUT_CONTRACT_VERSION,
                    "prompt_rule_source": "workflow",
                })
                previous_fingerprint = generation_graph_fingerprint(previous_snapshot)
                current_fingerprint = generation_graph_fingerprint(current_snapshot)
                current_snapshot["generation_graph_fingerprint"] = current_fingerprint
                if current_fingerprint != previous_fingerprint:
                    replace_snapshot = True
        if only_segment is None:
            generation_indices = [index for index, row in enumerate(plan["segments"])
                                  if row.get("job", {}).get("status") != "completed"
                                  or row.get("needs_regeneration")]
        else:
            generation_indices = [only_segment]
        if (not generation_indices and plan.get("final_video") and not plan.get("final_stale")
                and Path(plan["final_video"]).is_file()):
            return
        validate_generation_materials(plan, directory, generation_indices)
        queued = any(row.get("job", {}).get("status") == "queued" for row in plan["segments"])
        if current_snapshot is not None and generation_indices and not queued:
            replace_snapshot = True
        if queued:
            replace_snapshot = False
        if not any(row.get("job") for row in plan["segments"]) or replace_snapshot:
            if current_snapshot is None:
                prompt = copy.deepcopy(payload.get("prompt", {}))
                loader = str(payload.get("loader_id", ""))
                video = str(payload.get("video_id", ""))
                if prompt.get(loader, {}).get("class_type") not in SEGMENT_NODE_TYPES:
                    raise ValueError("请打开含 H3 分段读取节点或一体化节点的视频工作流。")
                video_rate_input(prompt, video)
                current_snapshot = normalize_output_contract({
                    "prompt": prompt, "loader_id": loader, "video_id": video,
                    "workflow": payload.get("workflow", {}),
                    "client_id": str(payload.get("client_id") or "").strip(),
                    "output_contract_version": OUTPUT_CONTRACT_VERSION,
                    "prompt_rule_source": "workflow",
                })
                current_snapshot["generation_graph_fingerprint"] = \
                    generation_graph_fingerprint(current_snapshot)
            snapshot = current_snapshot
            _write_snapshot(snapshot_file, snapshot)
        elif not snapshot_file.is_file():
            raise ValueError("缺少原工作流快照，无法安全继续。")
        else:
            snapshot = json.loads(snapshot_file.read_text(encoding="utf-8"))
            restore_legacy_prompt_rules(snapshot, payload.get("prompt", {}))
            if plan.get("materials_version"):
                refresh_expansion_settings(snapshot, payload.get("prompt", {}))
            client_id = str(payload.get("client_id") or "").strip()
            if client_id and snapshot.get("client_id") != client_id:
                snapshot["client_id"] = client_id
            _write_snapshot(snapshot_file, snapshot)
        if only_segment is None:
            plan.pop("run_only_segment", None)
        else:
            plan["run_only_segment"] = only_segment
        plan.update(run_status="running", pause_requested=False, stop_requested=False, error="",
                    video_output_id=snapshot["video_id"], generation_backend="local")
        write_plan(root, plan)
        TASKS[project_id] = asyncio.create_task(execute_project(root, project_id, server))


class InvalidMediaError(RuntimeError):
    """ffprobe could read the downloaded file but could not parse its container."""


class MissingMediaTool(FileNotFoundError):
    def __init__(self, tool):
        super().__init__(f"未找到 {tool}，请配置已有 FFmpeg 到 PATH。")


def command(args, timeout=1800):
    tool = Path(args[0]).stem.lower()
    try:
        result = subprocess.run(args, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=timeout,
            creationflags=subprocess.CREATE_NO_WINDOW if __import__("os").name=="nt" else 0)
    except FileNotFoundError as exc:
        if tool in {"ffmpeg", "ffprobe"}:
            raise MissingMediaTool(tool) from exc
        raise
    if result.returncode:
        detail = result.stderr[-2000:]
        if tool == "ffprobe" and any(text in detail.lower() for text in
                ("invalid data", "moov atom not found", "invalid atom", "error reading header", "end of file")):
            raise InvalidMediaError("视频容器损坏，无法读取原片：" + detail)
        raise RuntimeError("视频合并工具失败："+detail)
    return result.stdout


def reveal_command(path, os_name=None, platform=None):
    if (os_name or os.name) == "nt":
        return ["explorer.exe", "/separate,", "/select,", str(path)]
    if (platform or sys.platform) == "darwin":
        return ["open", "-R", str(path)]
    return ["xdg-open", str(Path(path).parent)]


def explorer_windows():
    if os.name != "nt":
        return set()
    import ctypes
    from ctypes import wintypes
    user32 = ctypes.windll.user32
    handles = set()
    callback_type = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

    @callback_type
    def collect(hwnd, _):
        name = ctypes.create_unicode_buffer(64)
        user32.GetClassNameW(hwnd, name, len(name))
        if name.value in {"CabinetWClass", "ExploreWClass"}:
            handles.add(int(hwnd))
        return True

    user32.EnumWindows(collect, 0)
    return handles


def activate_explorer_window(hwnd):
    import ctypes
    user32 = ctypes.windll.user32
    user32.ShowWindow(hwnd, 9)
    user32.BringWindowToTop(hwnd)
    if not user32.SetForegroundWindow(hwnd):
        user32.keybd_event(0x12, 0, 0, 0)
        user32.keybd_event(0x12, 0, 0x0002, 0)
        user32.SetForegroundWindow(hwnd)


def reveal_file(path):
    """Open the platform file manager and reveal one completed output file."""
    path = Path(path).resolve()
    if not path.is_file():
        raise FileNotFoundError(path)
    before = explorer_windows()
    subprocess.Popen(reveal_command(path), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    if os.name == "nt":
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline:
            created = explorer_windows() - before
            if created:
                activate_explorer_window(next(iter(created)))
                break
            time.sleep(.05)
    return str(path)


def probe_video(path):
    ffprobe = shutil.which("ffprobe")
    if not ffprobe:
        raise MissingMediaTool("ffprobe")
    data = json.loads(command([ffprobe, "-v", "error", "-count_frames", "-select_streams", "v:0",
        "-show_entries", "stream=width,height,nb_read_frames,r_frame_rate,avg_frame_rate,duration", "-of", "json", str(path)]))
    if not data.get("streams"):
        raise ValueError("文件没有视频轨道。")
    return data["streams"][0]


@logged("video_assembly")
def assemble(root, project_id):
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        raise ValueError("未找到 FFmpeg，请配置已有 FFmpeg 到 PATH。")
    plan = read_plan(root, project_id)
    if any(row.get("needs_regeneration") or row.get("job", {}).get("status") != "completed"
           for row in plan["segments"]):
        raise ValueError("仍有片段需要生成，暂不能合并。")
    directory = project_path(root, project_id)
    work_root = directory / "work"
    work_root.mkdir(exist_ok=True)
    work = work_root / ("assembly_"+uuid.uuid4().hex[:8])
    work.mkdir()
    cache = directory / "cache"
    cache.mkdir(exist_ok=True)
    size, clips = None, []
    try:
        for row in plan["segments"]:
            job = row.get("job", {})
            if job.get("status") != "completed":
                raise ValueError("仍有片段未完成，暂不能合并。")
            path = inside(directory, job["video"])
            info = probe_video(path)
            dimensions = (info["width"], info["height"])
            if size and dimensions != size:
                raise ValueError("片段分辨率不一致，请检查工作流。")
            size = dimensions
            rate = info["r_frame_rate"].split("/")
            fps = float(rate[0])/float(rate[1])
            edit_start = int(job.get("edit_start_frame", 0))
            if edit_start < 0 or abs(fps-24) > .001 or int(info["nb_read_frames"]) < row["edit_frames"] + edit_start:
                raise ValueError("片段必须为 24fps 且有足够帧数，不能靠补帧掩盖缺失内容。")
            stat = path.stat()
            cache_key = hashlib.sha256(json.dumps({
                "path": str(path), "size": stat.st_size, "mtime_ns": stat.st_mtime_ns,
                "edit_frames": row["edit_frames"], **({"edit_start_frame": edit_start} if edit_start else {}),
                "width": dimensions[0], "height": dimensions[1],
                "fps": 24, "codec": "libx264-crf18-yuv420p-v1",
            }, sort_keys=True).encode()).hexdigest()[:16]
            normalized = cache/f"{row['index']:04d}_{cache_key}.mp4"
            if not normalized.is_file():
                temporary = cache/f".{normalized.stem}-{uuid.uuid4().hex}.tmp.mp4"
                try:
                    # Normalize timestamps, packet duration and frame count once per take.
                    # Later assemblies reuse this clip without re-encoding it.
                    command([ffmpeg, "-v", "error", "-n", "-i", str(path), "-an", "-vf",
                             (f"trim=start_frame={edit_start}:end_frame={edit_start+row['edit_frames']},setpts=N/(24*TB)" if edit_start
                              else f"trim=end_frame={row['edit_frames']},setpts=N/(24*TB)"), "-r", "24", "-fps_mode", "cfr",
                             "-c:v", "libx264", "-crf", "18", "-pix_fmt", "yuv420p",
                             "-video_track_timescale", "24000", "-movie_timescale", "24000", str(temporary)])
                    temporary.replace(normalized)
                finally:
                    temporary.unlink(missing_ok=True)
            linked = work/f"{row['index']:04d}.mp4"
            try:
                os.link(normalized, linked)
            except OSError:
                shutil.copyfile(normalized, linked)
            clips.append(linked)
        listing = work/"concat.txt"
        # Use safe relative generated names, never user-supplied concat directives.
        listing.write_text("\n".join(f"file '{p.name}'" for p in clips), encoding="utf-8")
        temporary_final = work/"final.mp4"
        command([ffmpeg, "-v", "error", "-n", "-f", "concat", "-safe", "1", "-i", str(listing),
                 "-i", str(audio_file(directory, "source.wav")), "-map", "0:v:0", "-map", "1:a:0", "-c:v", "copy",
                 "-c:a", "aac", "-b:a", "320k", "-t", f"{plan['duration']:.9f}",
                 "-video_track_timescale", "24000", "-movie_timescale", "24000", "-movflags", "+faststart", str(temporary_final)])
        created = time.localtime(float(plan.get("created") or time.time()))
        stamp = time.strftime("%Y%m%d_%H%M%S", created)
        mode = "speaking" if plan.get("mode") == "speaking" else "singing"
        final_directory = Path(root).resolve().parent / "final_videos"
        final_directory.mkdir(parents=True, exist_ok=True)
        stem = f"{stamp}_{mode}_{project_id[:8]}"
        final = final_directory/f"{stem}.mp4"
        version = 2
        while final.exists():
            final = final_directory/f"{stem}_v{version}.mp4"
            version += 1
        os.replace(temporary_final, final)
        return str(final)
    finally:
        shutil.rmtree(work, ignore_errors=True)
