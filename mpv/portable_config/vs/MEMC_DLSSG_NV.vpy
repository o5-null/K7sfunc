### DLSS-G 补帧（DLSS 4.5 · sm86 解锁引擎）—— N 卡专用
### 依赖：vs-plugins\vdlssg.dll + vs-plugins\dlss45\（引擎包，没有它就只能到 4×）
### 用法：vf set vapoursynth="~~/vs/MEMC_DLSSG_NV.vpy"
### 特点：直接在相邻两帧之间插 Multi-1 张，输出帧率 = 源帧率 × Multi
### 注意：真实 6× 没有真值可比，只有观感；4K 上 6× 显存放不下，跑不动

import vapoursynth as vs
import k7sfunc as k7f

core = vs.core          # mpv 的 VS 上下文不注入 core

############
# 用户选项 #
############

Multi = 3            # <1|2|3|4|5|6> 整数，帧率倍数；每对相邻源帧插 Multi-1 张；1 = 只超分不插帧，必须同时给 Sr
Resident = 0         # <0|1|2> GPU 驻留：0 旧行为 / 1 链头上传+链尾回读 / 2 链头上传、链尾不回读（仅 interop 宿主）
Scene = 0.12         # 浮点，切镜阈值（两帧梯度方向直方图距离，与亮度无关），0 关闭；闪光/曝光跳变不会误判，快节奏可调 0.15~0.2
Dup = 0.005          # 浮点，节奏阈值（一拍二/三，32px 块内亮度最大差）；驻留时传给 GPU_CADENCE，非驻留时给插件内建检测；0 关闭
Sr = ""              # 字符串，目标分辨率上限（只放不拉伸）：1080（= h:1080，默认写法）/ 1080p / 4k / w:1920 / h:1080,w:1920（先到的轴停住）；1920x1080 旧写法 / 2x 倍率；空 = 无目标 → DLAA（只锐化）
Sr_Order = 1         # 整数，超分位置：1 = 先补帧再超分（默认，补帧在源尺寸、交付帧逐张放大）；0 = 先超分再补帧（补帧在目标尺寸、零拷贝）
Sr_Sharp = 0.0       # 浮点，DLSS 锐化 -1..1（0 = 默认不锐化），只在超分 / DLAA 时生效
Sr_Preset = "K"      # <K|M|L> 超分预设：K = DLSS 4.5 原厂默认；M = INT8 精度档（旧版固定选择）；L = INT8 性能档；
                     # 会话级（插件装载代理前写进引擎包 [SuperResolution] Mode = <预设>-INT8，用完回滚）；没开 Sr 也会记住，开超分 / DLAA 时才生效
Gpu = None           # 整数，显卡序号，0 为排序一号；None 跟随 sm86 代理安装时选中的卡（多显卡推荐）
Pre_H = 0            # >0 时先把源预缩到这个高度再补帧（4K 6× 显存吃紧时可填 1080）
Preset = "a"         # <a|c> DLSS-G 模型预设（进程内固定，重建滤镜才换档）：a = 默认模型（与旧版本逐位一致）；c = FG Lite，每生成帧省约 13% GPU 时间、静态画面与 a 逐像素相同、HUD/遮挡边缘略软；跑过 c 后引擎包里的 dlssg_sm86.ini 就停在 C
Log = False          # 每帧向 stderr 打一行 evaluate 耗时
Stats = False        # 往 <本脚本>.k7f-stats.json 写耗时统计（OSD 常驻行读它，约 0.5s 一次）
Debug = False        # 在帧右上角叠加 SRC/GEN/HOLD/DUP + CUT 累计/RUN1/2/3（调试专用，1080p GPU 约 +4 ms/帧）
DebugColors = None   # 调试叠加背景色：键 default/cut/run1/run2/run3，值 (R,G,B) 0..255；None 用内置颜色
#### OSD 参数通道 ####
# 前端脚本用 vf set 的 user-data 子参数传值，例如
#   vf set @VDLSSG:vapoursynth="~~/vs/MEMC_DLSSG_NV.vpy":user-data="multi=4;scene=0.12;duplicate=0.005"
# 优先级：字面量 < 环境变量（VDLSSG_*）< user_data；解析/插件定位/上行报告都在 k7f.FRAMEGEN_VPY 里

# 驻留链头：经 k7f 而不是裸 std.GPUUpload，才能在上传前把 Vulkan 选到代理那张卡
# （双卡机器上默认「最强大设备」和代理卡常不是同一张，插件会报 different GPUs）
_Gpu_Chain = k7f.VPY_GPU_CHAIN(Resident) if Resident else None
Resident = _Gpu_Chain.resident if _Gpu_Chain else Resident
clip = _Gpu_Chain.head(video_in, "vdlssg") if _Gpu_Chain else video_in
# 切镜检测：显式在这里跑，插件只读 _SceneChangeNext；失败会自动退回插件内建检测
clip = k7f.GPU_SCENE(clip, scene_threshold=Scene, script_file=__file__) if Resident else clip
# 节奏检测：一拍二 / 一拍三，插件据此跨组插值（帧数不变）
clip = k7f.GPU_CADENCE(clip, cadence_threshold=Dup, script_file=__file__) if Resident else clip

out = k7f.FRAMEGEN_VPY(
	clip, __file__, engine="vdlssg", fps_in=container_fps,
	user_data=globals().get("user_data"),
	multi=Multi, resident=Resident, scene=Scene, duplicate=0, cadence=Dup,
	preset=Preset, pre_h=Pre_H, gpu=Gpu, log=Log,
	# DLAA（目标分辨率为空、只给锐化）当前与插帧不共存：插件会禁用 SR 并打一条 warning。
	# 需要真正放大就写 Sr = "1080" 这样的目标分辨率；只想要 DLAA 就用 multi=1。
	sr=Sr, sr_order=Sr_Order, sr_sharpness=Sr_Sharp, sr_preset=Sr_Preset, stats=Stats,
	stack=bool(Resident),
)
out = core.std.GPUDownload(out) if Resident == 1 else out
# 调试叠加：右上角显示 SRC/GEN/HOLD/DUP + CUT/RUN；GPU 帧直接画，不打断驻留
out = k7f.VPY_DEBUG_OVERLAY(out, colors=DebugColors, gpu=bool(Resident == 2)) if Debug else out

out.set_output()
