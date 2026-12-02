# ComfyUI H3 Long Video

MiniMax H3 长音频分段生成插件，包含两个独立控制节点：**MiniMax H3 · MV Generator** 和 **MiniMax H3 · Talking Avatar**。两者均支持本地 / RunningHub、分段审核、生成、单段重做、预览与合并。

**仓库和安装包附带两份完整示例工作流**：[MV](examples/MiniMaxH3MV数字人工作流%20By%20像素幻想Lab.json)、[口播](examples/MiniMaxH3口播数字人工作流%20By%20像素幻想Lab.json)。两份都支持在节点选择本地 / RunningHub；RH 单段计算工作流需另行导入自己的 RH 工作台并填写新 ID。请分别导入对应的 MV 或口播工作流。

## 安装

1. 将插件放入 `ComfyUI/custom_nodes/ComfyUI-H3-LongVideo`，避免重复安装或多套一层目录。
2. 使用 ComfyUI 的 Python 安装 `requirements.txt`，准备 `ffmpeg`、`ffprobe`。
3. 根据自己工作流中的节点安装外部依赖，选择实际存在的模型、LoRA、CLIP、VAE 等文件。
4. 重启 ComfyUI 并刷新页面，导入 examples 中需要的一份工作流，上传自己的音频/图片。更新插件不会删除用户工作流或 output 中的项目。

RH 模式需要本地工作流涉及的节点定义，但不在本地加载 H3 生成权重。模型和采样参数以实际运行的本地画布或 RH 工作流为准。

需要 Git 安装时，在 `ComfyUI/custom_nodes` 下执行：

```bash
git clone https://github.com/Zzz1phyrf/ComfyUI-H3-LongVideo.git
```

示例模型名是参考，必须选择自己环境已有的权重。MV 使用 SelfLift-Avatar、ComfyUI-KJNodes 和 ComfyUI-YCNodes-MiniMax-H3 等画布节点；口播使用 ComfyUI 原生 H3、标准 K 条件链及 ComfyUI-KJNodes 低显存节点。两份示例工作流中的大标题标签（以及若替换使用 Power Lora Loader）需要安装 `rgthree-comfy`。MV Prompt Expander 默认使用视觉扩写，需配置自己的扩写 API。提取人声还需要与 PyTorch 版本匹配的 `torchaudio`；首次运行可能下载人声分离和语音识别模型。旧版自动人物遮罩项目如需恢复，再额外安装可选依赖 `mediapipe>=0.10.31,<0.11`。

## 使用

上传完整音频；口播同时提供一张人物连场景的参考图。选择本地或 RunningHub，先准备并审核分段，保存确认后从分段面板开始生成。MV 可逐段使用不同参考图、编辑分镜与提示词；口播每段共用原始参考图。

口播各段使用同一张参考图作为首尾约束。可在控制节点中编辑共用提示词，最终视频以 24fps 和完整原声合成。

MV 支持手动增加、移动和删除切点，单段最长 15 秒（或项目设置的更小上限）。切点可调整范围以界面提示为准。

分段失败后先查看错误；继续会复用已知任务和完成片段。单段重做先点击“将本段加入重做”，再点击顶部“开始 / 继续生成”执行；旧成功结果保留，合并成功后才更新成片。修改音频边界会影响相邻片段。口播换图可保留已保存切点，生成前自动核对；已有生成记录时确认后创建新版本，旧项目与视频保留。本地口播模型、LoRA、强度及步数可运行画布同步，保留已审核切点；更换音频、尺寸等项目设置需重新分析。详细说明见[口播使用](README_TALKING_RH.md)、[RH 执行与恢复](MV_RUNNINGHUB.md)。

已完成片段重做时自动更换该段种子，实际种子随任务保存并显示在分段面板中；失败重试、暂停后继续及结果下载恢复沿用本次种子。MV 更换画布或 RH 模板参数后，已完成的段仍然保留，新参数用于待生成和已选重做的段。MV 和口播均可在项目下拉栏或项目管理中重命名。首尾锚定口播和 MV 只重做选中段；旧版前段续接口播仍会重建依赖的后续片段，但只更换选中段种子。

## API 配置

两个控制节点的 **RH API 设置** 按国内/海外站保存本机 Key，两类节点共用设置；MV Prompt Expander 的扩写 API 单独配置。Key 保存在 ComfyUI 用户目录，不写入工作流。保存后可点击 **检查 RH 配置（不生成）**。

MV 默认提取人声。口播的原图首尾锚定使用完整原声进行切分和音频引导，本地和 RunningHub 采用相同策略。旧续接工作流仍可选择直接使用或提取人声。提取结果按项目缓存，最终成片仍使用完整原声。

## 输出与报错日志

`ComfyUI/output/H3LongVideo/MV` 和 `ComfyUI/output/H3LongVideo/口播` 均为三类目录：

- `projects`：项目、素材和内部任务记录；口播本地记录位于 `_local_tasks`。
- `final_videos`：完整成片。
- `logs`：错误日志。

点击任一节点的 **下载错误日志**，发送 `H3LongVideo-errors.log` 即可协助排查。文件汇总 MV/口播的错误阶段、项目、分段、任务、出错节点、堆栈和运行环境/插件指纹。密钥、令牌和 URL 脱敏，不打包素材或执行图。每类日志最多约 6 MB；无错误时明确提示。

ASR 语音识别失败时，错误面板直接显示子进程返回的具体原因及退出码，并可直接下载日志。子进程日志末尾详情自动写入汇总文件，无需另找 `asr.log`；旧失败记录也会补带最近最多 5 个项目中仍存在的 ASR 日志末尾详情。

## 更新

在插件目录执行 `git pull`，然后重启 ComfyUI 并刷新页面。已有工作流和保存的项目继续兼容；保留用户配置及 `output` 中的项目文件。
