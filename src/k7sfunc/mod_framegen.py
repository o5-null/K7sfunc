"""补帧 - 帧生成（vs-framegen：DLSS-G / XeSS-FG / VFG / FSR4 / ANR）

"""

import typing
import os
import re
import vapoursynth as vs
from ._internal import (
	core,
	_validate_input_clip,
	_validate_bool,
	_validate_literal,
	_validate_numeric,
	_check_plugin,
)

##################################################
## 帧生成补帧 # helper
## 五个引擎共用一套宿主：vdlssg / vxessfg / vvfg / vfsr4 / vanr（vs-framegen）
##################################################

## 每个命名空间支持的倍率由引擎决定：vfsr4 固定 2；vxessfg 在 sm86 上也只放行 2
## （3×/4× 会触发 0xe0d55001 引擎自杀，见 mod_memc 的 XESSFG_NV 说明）
FRAMEGEN_ENGINES = {
	# vdlssg 的 1 只能和 sr 同用：只超分、不插帧（插件侧 validateMulti）
	"vdlssg" : {"name" : "DLSS-G", "multi" : [1, 2, 3, 4, 5, 6]},
	"vxessfg" : {"name" : "XeSS-FG", "multi" : [2]},
	"vvfg" : {"name" : "VFG", "multi" : [2, 3, 4, 5, 6, 7, 8]},
	"vfsr4" : {"name" : "FSR4", "multi" : [2]},
	# ANR 的上限来自引擎包（nr_fg.ini 的 max_generated=5 → 6×）；
	# vs-framegen 的 release 带 vanr.dll 与 anr\ 引擎包（上游包无 LICENSE/NOTICE）
	"vanr" : {"name" : "ANR", "multi" : [2, 3, 4, 5, 6]},
	# 这里只登记倍率范围，给 mod_vpy 的参数解析用；aji 不走 FRAMEGEN_HUB
	# （插件函数是 vsaji.Rife，宿主由 mod_aji.RIFE_AJI 负责）
	# vsaji 的 factor 接受 2..16，比 vs-framegen 的引擎宽
	"vaji" : {"name" : "RIFE-AJI", "multi" : list(range(2, 17))},
}

## sr 的高度档（按源宽高比折算宽度）
_SR_HEIGHTS = {
	"720p" : 720, "1080p" : 1080, "1440p" : 1440,
	"2160p" : 2160, "4k" : 2160, "8k" : 4320,
}

def FRAMEGEN_SR_SIZE(spec : str, width : int, height : int, func_name : str = "sr") -> str :
	"""把 `sr` 的写法折算成插件需要的绝对 "WxH"；空串表示不超分。

	支持的写法：相对倍率 `2x` / `2`，高度档 `1080p` / `4k`，绝对尺寸
	`1920x1080` / `1920 1080`。插件只做 upscale，目标必须严格大于源。
	"""

	text = str(spec or "").strip().lower()
	if not text :
		return ""

	def even(value : float) -> int :
		# 取偶数：奇数列在 RGBS→YUV 4:2:0 的转换里会被裁掉
		value = int(round(value))
		return value if value % 2 == 0 else value + 1

	target_w = target_h = 0
	if text in _SR_HEIGHTS :
		target_h = _SR_HEIGHTS[text]
		target_w = even(width * target_h / height)
	elif re.fullmatch(r"\d+(?:\.\d+)?x", text) or re.fullmatch(r"\d+\.\d+", text) :
		factor = float(text.rstrip("x"))
		if factor <= 1.0 :
			raise vs.Error(f"模块 {func_name} 的 sr 倍率必须大于 1，收到 {spec!r}")
		target_w, target_h = even(width * factor), even(height * factor)
	elif text.isdigit() and int(text) <= 16 :
		factor = int(text)
		if factor <= 1 :
			raise vs.Error(f"模块 {func_name} 的 sr 倍率必须大于 1，收到 {spec!r}")
		target_w, target_h = even(width * factor), even(height * factor)
	elif text.isdigit() :
		target_h = int(text)
		if not 200 <= target_h <= 4320 :
			raise vs.Error(f"模块 {func_name} 的 sr 高度 {target_h} 不在 200..4320 之间")
		target_w = even(width * target_h / height)
	else :
		numbers = re.findall(r"\d+", text)
		if len(numbers) < 2 :
			raise vs.Error(f"模块 {func_name} 的 sr 需要 1.5x、1920x1080 或 1080p 这样的目标尺寸，收到 {spec!r}")
		target_w, target_h = int(numbers[0]), int(numbers[1])

	if target_w > 65535 or target_h > 65535 :
		raise vs.Error(f"模块 {func_name} 的 sr 目标 {target_w}x{target_h} 超出插件上限 65535")
	if target_w < width or target_h < height or (target_w == width and target_h == height) :
		raise vs.Error(f"模块 {func_name} 的 sr 目标 {target_w}x{target_h} 必须大于源 {width}x{height}（超分只放大）")
	return f"{target_w}x{target_h}"

def FRAMEGEN_HUB(
	input : vs.VideoNode,
	engine_ns : str,
	multi : int,
	scene_threshold : float,
	camera : int,
	fps_in : float,
	gpu,
	proxy_dir,
	log : bool,
	func_name : str,
	mode : int = 1,
	sr : typing.Optional[str] = None,
	sr_order : int = 0,
) -> vs.VideoNode :

	_validate_input_clip(func_name, input)
	_validate_literal(func_name, "multi", multi, FRAMEGEN_ENGINES[engine_ns]["multi"])
	# 模型档位只有 VFG 有（low/medium/high）；其余引擎收到 mode 也不会往下传
	if engine_ns == "vvfg" :
		_validate_literal(func_name, "mode", mode, [0, 1, 2])
	if sr :
		if engine_ns != "vdlssg" :
			raise vs.Error(f"模块 {func_name} 的 sr 只有 DLSS（vdlssg）支持")
		_validate_literal(func_name, "sr_order", sr_order, [0, 1])
	# multi=1 = 只超分不插帧；插件要求必须同时给 sr
	if multi == 1 and not sr :
		raise vs.Error(f"模块 {func_name} 的 multi=1 表示只超分不插帧，需要同时给 sr")
	_validate_numeric(func_name, "scene_threshold", scene_threshold, min_val=0.0, max_val=1.0)
	_validate_numeric(func_name, "camera", camera, min_val=0, int_only=True)
	_validate_numeric(func_name, "fps_in", fps_in, min_val=0.0, exclusive_min=True)
	if gpu is not None :
		_validate_numeric(func_name, "gpu", gpu, min_val=0, int_only=True)
	if proxy_dir is not None :
		if not isinstance(proxy_dir, str) :
			raise vs.Error(f"模块 {func_name} 的子参数 proxy_dir 的值无效")
		if not os.path.isdir(proxy_dir) :
			raise vs.Error(f"模块 {func_name} 所请求的引擎包目录不存在")
	_validate_bool(func_name, "log", log)

	_check_plugin(func_name, engine_ns)

	yuv_in = input.format.color_family != vs.RGB
	fmt_in = input.format.id
	sr_target = FRAMEGEN_SR_SIZE(sr, input.width, input.height, func_name) if sr else ""

	## 插件两种布局都吃：RGBS（float32 三平面）或平面 YUV 8..16bit。YUV 源直接进，
	## 省掉进出两趟全分辨率转换（1080p 约 12 ms/源帧）；只有 RGB 源才提到 RGBS。
	## SR 例外：DLSS 超分只收 RGBS（sr_session.cpp 的 "only RGBS sources are supported"），
	## 所以开了 sr 一律先转 RGBS，输出再统一转回源格式。
	if sr_target :
		yuv_in = False
		if input.format.sample_type == vs.FLOAT and input.format.bits_per_sample == 32 :
			cut0 = input
		else :
			cut0 = core.resize.Bilinear(clip=input, format=vs.RGBS)
	elif yuv_in :
		cut0 = input
	elif input.format.sample_type == vs.FLOAT and input.format.bits_per_sample == 32 :
		cut0 = input
	else :
		cut0 = core.resize.Bilinear(clip=input, format=vs.RGBS)

	args = {"multi" : multi, "scene_threshold" : scene_threshold, "log" : 1 if log else 0}
	if engine_ns == "vvfg" :
		args["mode"] = mode
	if sr_target :
		args["sr"] = sr_target
		# multi=1 没有插帧，插件不接受 sr_order（readSuperResolution 会报错）
		if multi > 1 :
			args["sr_order"] = sr_order
	if camera :
		args["camera"] = camera
	if gpu is not None :
		args["gpu"] = gpu
	if proxy_dir is not None :
		args["proxy_dir"] = proxy_dir
	fin = getattr(core, engine_ns).FrameGen(cut0, **args)

	## 插件按输入布局回写：YUV 进 YUV 出（位深/子采样保持），RGBS 进 RGBS 出
	if yuv_in :
		output = fin
	else :
		output = core.resize.Bilinear(clip=fin, format=fmt_in)
	## 插件保持输入 fps、帧数乘 multi，必须改回真实输出帧率，否则播放成慢动作
	output = core.std.AssumeFPS(clip=output, fpsnum=int(round(fps_in * multi * 1e6)), fpsden=1000000)

	return output

##################################################
## 帧生成补帧 DLSS-G (vs-framegen)
##################################################

def DLSSG_NV(
	input : vs.VideoNode,
	multi : typing.Literal[1, 2, 3, 4, 5, 6] = 2,
	scene_threshold : float = 0.12,
	camera : typing.Literal[0, 1, 2, 3] = 0,
	fps_in : float = 23.976,
	gpu : typing.Optional[int] = None,
	proxy_dir : typing.Optional[str] = None,
	sr : typing.Optional[str] = None,
	sr_order : typing.Literal[0, 1] = 0,
	log : bool = False,
) -> vs.VideoNode :
	"""DLSS-G 补帧，可选叠加 DLSS 超分。

	`sr` 是超分目标：`2x` / `1080p` / `1920x1080`；`sr_order` 0 = 先超分再插帧，
	1 = 先插帧再超分。`multi=1` 表示只超分、不插帧（必须同时给 `sr`，此时
	`sr_order` 无效）。
	"""

	func_name = "DLSSG_NV"
	_validate_literal(func_name, "camera", camera, [0, 1, 2, 3])

	return FRAMEGEN_HUB(
		input=input,
		engine_ns="vdlssg",
		multi=multi,
		scene_threshold=scene_threshold,
		camera=camera,
		fps_in=fps_in,
		gpu=gpu,
		proxy_dir=proxy_dir,
		sr=sr,
		sr_order=sr_order,
		log=log,
		func_name=func_name,
	)

##################################################
## 帧生成补帧 XeSS-FG (vs-framegen)
##################################################

def XESSFG_NV(
	input : vs.VideoNode,
	multi : typing.Literal[2] = 2,
	scene_threshold : float = 0.12,
	camera : typing.Literal[0, 1, 2, 3] = 0,
	fps_in : float = 23.976,
	gpu : typing.Optional[int] = None,
	proxy_dir : typing.Optional[str] = None,
	log : bool = False,
) -> vs.VideoNode :

	func_name = "XESSFG_NV"
	_validate_literal(func_name, "camera", camera, [0, 1, 2, 3])

	return FRAMEGEN_HUB(
		input=input,
		engine_ns="vxessfg",
		multi=multi,
		scene_threshold=scene_threshold,
		camera=camera,
		fps_in=fps_in,
		gpu=gpu,
		proxy_dir=proxy_dir,
		log=log,
		func_name=func_name,
	)

##################################################
## 帧生成补帧 NVIDIA VFG (vs-framegen)
##################################################

def VFG_NV(
	input : vs.VideoNode,
	multi : typing.Literal[2, 3, 4, 5, 6, 7, 8] = 2,
	scene_threshold : float = 0.12,
	mode : typing.Literal[0, 1, 2] = 1,
	camera : typing.Literal[0, 1, 2, 3] = 0,
	fps_in : float = 23.976,
	gpu : typing.Optional[int] = None,
	proxy_dir : typing.Optional[str] = None,
	log : bool = False,
) -> vs.VideoNode :

	func_name = "VFG_NV"
	_validate_literal(func_name, "camera", camera, [0, 1, 2, 3])
	# 0 低 / 1 中 / 2 高；medium 与 high 只差 0.4 dB PSNR-Y，速度差 2 倍多
	_validate_literal(func_name, "mode", mode, [0, 1, 2])

	return FRAMEGEN_HUB(
		input=input,
		engine_ns="vvfg",
		multi=multi,
		scene_threshold=scene_threshold,
		camera=camera,
		fps_in=fps_in,
		gpu=gpu,
		proxy_dir=proxy_dir,
		log=log,
		func_name=func_name,
		mode=mode,
	)

##################################################
## 帧生成补帧 AMD FSR 4 (vs-framegen)
##################################################

def FSR4(
	input : vs.VideoNode,
	multi : typing.Literal[2] = 2,
	scene_threshold : float = 0.12,
	camera : int = 0,
	fps_in : float = 23.976,
	gpu : typing.Optional[int] = None,
	proxy_dir : typing.Optional[str] = None,
	log : bool = False,
) -> vs.VideoNode :

	func_name = "FSR4"

	return FRAMEGEN_HUB(
		input=input,
		engine_ns="vfsr4",
		multi=multi,
		scene_threshold=scene_threshold,
		camera=camera,
		fps_in=fps_in,
		gpu=gpu,
		proxy_dir=proxy_dir,
		log=log,
		func_name=func_name,
	)

##################################################
## 帧生成补帧 ANR (Apex Neural Rendering，引擎包随 release，上游无 LICENSE/NOTICE)
##################################################

def ANR(
	input : vs.VideoNode,
	multi : typing.Literal[2, 3, 4, 5, 6] = 2,
	scene_threshold : float = 0.12,
	camera : int = 0,
	fps_in : float = 23.976,
	gpu : typing.Optional[int] = None,
	proxy_dir : typing.Optional[str] = None,
	log : bool = False,
) -> vs.VideoNode :
	"""ANR 补帧：vanr.dll 由 vs-framegen 构建发行（0.2.2 尚未包含），引擎包按许可由用户自备。

	proxy_dir 指向含 nr_fg.ini 的 ANR 安装目录；省略时插件按
	<vanr.dll 所在目录>\\anr 找。
	"""

	func_name = "ANR"
	_validate_literal(func_name, "camera", camera, [0, 1, 2, 3])

	return FRAMEGEN_HUB(
		input=input,
		engine_ns="vanr",
		multi=multi,
		scene_threshold=scene_threshold,
		camera=camera,
		fps_in=fps_in,
		gpu=gpu,
		proxy_dir=proxy_dir,
		log=log,
		func_name=func_name,
	)
