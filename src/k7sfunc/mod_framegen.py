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
	_resize_rgbs,
)

##################################################
## 帧生成补帧 # helper
## 五个引擎共用一套宿主：vdlssg / vxessfg / vvfg / vfsr4 / vanr（vs-framegen）
##################################################

## 每个命名空间支持的倍率由引擎决定：vfsr4 固定 2；vxessfg 上限 4
## （engineMaxMulti(Xess)=4，MaxGeneratedFrames=3；旧的 sm86 3×/4× 自杀 0xe0d55001
## 已在 vs-framegen 新桥修复，见 fg_types.h / fg_create.cpp validateMulti 注释）
FRAMEGEN_ENGINES = {
	# vdlssg 的 1 只能和 sr 同用：只超分、不插帧（插件侧 validateMulti）
	"vdlssg" : {"name" : "DLSS-G", "multi" : [1, 2, 3, 4, 5, 6]},
	"vxessfg" : {"name" : "XeSS-FG", "multi" : [2, 3, 4]},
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

## sr 写成"上限"时的轴标记：h = 只限高、w = 只限宽、两个都给则先到的那个轴停住。
_SR_CAP_MARKS = (
	("w", ("w:", "width:", "width=")),
	("h", ("h:", "h=", "height:", "height=")),
)

def _sr_cap_axes(text : str) -> set :
	"""`sr` 文本里出现的轴标记（h/w）；同一轴重复出现按一次算。"""

	axes = set()
	for axis, marks in _SR_CAP_MARKS :
		if any(mark in text for mark in marks) :
			axes.add(axis)
	return axes

def _even(value : float) -> int :
	# 取偶数：奇数列在 RGBS→YUV 4:2:0 的转换里会被裁掉
	value = int(round(value))
	return value if value % 2 == 0 else value + 1

def FRAMEGEN_SR_SIZE(spec : str, width : int, height : int, func_name : str = "sr") -> str :
	"""把 `sr` 的写法折算成插件需要的绝对 "WxH"；空串表示"不放大"（DLAA 或无事可做）。

	支持的写法（一律是**上限**语义，只缩不拉伸）：
	  * `1080` / `1080p` / `4k` —— 目标高度，宽度按源宽高比折算（默认写法）
	  * `h:1080` / `w:1920` / `h:1080,w:1920` —— 上限：只限一轴时另一轴跟随源比例，
	    两轴都给时先到达的那个轴停住
	  * `2x` / `2`（≤16 的整数或小数）—— 相对倍率
	  * `1920x1080` / `1920 1080` —— 绝对尺寸（旧写法，按给定尺寸送）

	插件只做 upscale：结果框两轴都不大于源时返回空串，调用方据此走 DLAA（只锐化）。
	"""

	text = str(spec or "").strip().lower()
	if not text :
		return ""
	if text == "dlaa" :
		# DLAA 由调用方用 sr 的空目标表达（sharpness 仍生效），这里不折算尺寸
		return ""
	base_w, base_h = width, height
	target_w, target_h = _sr_target_box(text, width, height, func_name)
	# 自动：结果框两轴都不大于源时超分无事可做。返回空串让调用方跳过这一步（插件侧同样会丢弃），
	# 而不是让一个过期的菜单值把整条链打断。
	if target_w <= base_w and target_h <= base_h :
		return ""
	return f"{target_w}x{target_h}"

def _sr_target_box(text : str, width : int, height : int, func_name : str) -> typing.Tuple[int, int] :
	"""`FRAMEGEN_SR_SIZE` 的尺寸折算部分（不含"没有增益就跳过"的判断）。

	单独拆出来给 DLAA 用：DLAA 要的就是"源尺寸的框"，而 `FRAMEGEN_SR_SIZE` 对同尺寸
	返回空串（表示不超分），调用方拿不到尺寸就分不清"没给目标"与"目标等于源"。
	"""

	target_w = target_h = 0
	if text in _SR_HEIGHTS :
		target_h = _SR_HEIGHTS[text]
		target_w = _even(width * target_h / height)
	elif re.fullmatch(r"\d+(?:\.\d+)?x", text) or re.fullmatch(r"\d+\.\d+", text) :
		factor = float(text.rstrip("x"))
		if factor <= 1.0 :
			raise vs.Error(f"模块 {func_name} 的 sr 倍率必须大于 1，收到 {text!r}")
		target_w, target_h = _even(width * factor), _even(height * factor)
	elif text.isdigit() and int(text) <= 16 :
		factor = int(text)
		if factor <= 1 :
			raise vs.Error(f"模块 {func_name} 的 sr 倍率必须大于 1，收到 {text!r}")
		target_w, target_h = _even(width * factor), _even(height * factor)
	elif text.isdigit() :
		# 裸数字 = 目标高度（用户：「直接（1080）就是 h=1080」）
		target_h = int(text)
		if not 200 <= target_h <= 4320 :
			raise vs.Error(f"模块 {func_name} 的 sr 高度 {target_h} 不在 200..4320 之间")
		target_w = _even(width * target_h / height)
	else :
		axes = _sr_cap_axes(text)
		numbers = re.findall(r"\d+", text)
		if axes and len(numbers) >= 2 :
			# 两轴都给上限：先到达的那个轴停住（取更小的缩放比），另一轴跟随源比例，不拉伸。
			# 轴标记本身不决定顺序，缺哪个都能用：没标的轴按"数字减去已命中的那个"归属。
			h_value = w_value = None
			if "h" in axes and "w" in axes :
				# h:1080,w:1920 或 w:1920,h:1080 两种顺序都按标记定位数字
				h_match = re.search(r"h(?:eight)?[:=][^0-9]*(\d+)", text)
				w_match = re.search(r"w(?:idth)?[:=][^0-9]*(\d+)", text)
				h_value = int(h_match.group(1)) if h_match else None
				w_value = int(w_match.group(1)) if w_match else None
			elif "h" in axes :
				h_value = int(numbers[0])
				w_value = int(numbers[1])
			else :
				w_value = int(numbers[0])
				h_value = int(numbers[1])
			if not h_value or not w_value :
				raise vs.Error(f"模块 {func_name} 的 sr 上限 {text!r} 读不出两个数字")
			scale = min(w_value / width, h_value / height)
			target_w, target_h = _even(width * scale), _even(height * scale)
		elif axes and len(numbers) == 1 :
			# 上限写法：一个标记 + 一个数字；另一轴由源比例补齐
			value = int(numbers[0])
			if "h" in axes and "w" not in axes :
				target_h = value
				target_w = _even(width * target_h / height)
			elif "w" in axes and "h" not in axes :
				target_w = value
				target_h = _even(height * target_w / width)
			else :
				raise vs.Error(f"模块 {func_name} 的 sr 上限 {text!r} 只给了一个数字，"
							   f"不能同时标记宽和高；要两轴上限定写 h:1080,w:1920")
			if not 200 <= max(target_w, target_h) <= 65535 :
				raise vs.Error(f"模块 {func_name} 的 sr 上限 {target_w}x{target_h} 超出范围")
		elif len(numbers) >= 2 :
			target_w, target_h = int(numbers[0]), int(numbers[1])
			# 同时标两个轴时按上限算：先到的轴停住，另一轴跟随源比例（不拉伸）
			if {"h", "w"} <= axes :
				scale = min(target_w / width, target_h / height)
				target_w, target_h = _even(width * scale), _even(height * scale)
		elif len(numbers) == 1 and axes :
			raise vs.Error(f"模块 {func_name} 的 sr 上限 {text!r} 缺少轴标记")
		else :
			raise vs.Error(f"模块 {func_name} 的 sr 需要 1080、h:1080、w:1920、1920x1080 这样的目标尺寸，收到 {text!r}")

	if target_w > 65535 or target_h > 65535 :
		raise vs.Error(f"模块 {func_name} 的 sr 目标 {target_w}x{target_h} 超出插件上限 65535")
	return target_w, target_h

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
	sr_order : int = 1,
	sr_sharpness : float = 0.0,
	sr_preset : typing.Literal["K", "M", "L"] = "K",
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
		_validate_numeric(func_name, "sr_sharpness", sr_sharpness, min_val=-1.0, max_val=1.0)
	elif sr_sharpness :
		raise vs.Error(f"模块 {func_name} 的 sr_sharpness 需要同时给 sr（sharpness 只在超分/DLAA 里生效）")
	# 超分预设：大小写不敏感（插件侧 srPresetLetter 统一转大写），这里收下后统一成大写下达；
	# 与 sr_sharpness 不同，它**不要求**同时给 sr —— 插件把值记住，等真正跑超分 / DLAA 时才用
	sr_preset = str(sr_preset or "K").strip().upper()
	if engine_ns != "vdlssg" and sr_preset != "K" :
		raise vs.Error(f"模块 {func_name} 的 sr_preset 只有 DLSS（vdlssg）支持")
	_validate_literal(func_name, "sr_preset", sr_preset, ["K", "M", "L"])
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
	## 所以开了 sr（含 DLAA）一律先转 RGBS，输出再统一转回源格式。
	if sr_target or sr :
		yuv_in = False
		if input.format.sample_type == vs.FLOAT and input.format.bits_per_sample == 32 :
			cut0 = input
		else :
			cut0 = _resize_rgbs(input)
	elif yuv_in :
		cut0 = input
	elif input.format.sample_type == vs.FLOAT and input.format.bits_per_sample == 32 :
		cut0 = input
	else :
		cut0 = _resize_rgbs(input)

	args = {"multi" : multi, "scene_threshold" : scene_threshold, "log" : 1 if log else 0}
	if engine_ns == "vvfg" :
		args["mode"] = mode
	if sr :
		# dlssg 的 sr 有两种：给了尺寸就是超分目标；dlaa / 空目标由插件按 DLAA 处理
		# （在源尺寸上跑 SR，只有锐化生效）。k7 侧折算后的绝对尺寸优先，折算不出（D L A A）
		# 时把原写法送下去。
		args["sr"] = sr_target or ("dlaa" if str(sr).strip().lower() == "dlaa" else sr)
		# multi=1 没有插帧，插件不接受 sr_order（readSuperResolution 会报错）
		if multi > 1 :
			args["sr_order"] = sr_order
		if sr_sharpness :
			args["sr_sharpness"] = float(sr_sharpness)
		# 预设跟着超分一起下发（会话级：插件在装载代理前就把它写进引擎包的 ini，用完回滚）
		args["sr_preset"] = sr_preset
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
	sr_order : typing.Literal[0, 1] = 1,
	sr_sharpness : float = 0.0,
	sr_preset : typing.Literal["K", "M", "L"] = "K",
	log : bool = False,
) -> vs.VideoNode :
	"""DLSS-G 补帧，可选叠加 DLSS 超分 / DLAA 锐化。

	`sr` 是超分目标，写成上限：`1080`（= `h:1080`，目标高度，宽度跟随源比例）、
	`h:1080`、`w:1920`、`h:1080,w:1920`（先到的轴停住，不拉伸）、`1920x1080` 或 `2x`。
	目标不大于源时自动跳过超分。`sr="dlaa"` 或 `sr=""`（配合 `multi=1`）是 DLAA：
	在源尺寸上跑 SR，只有 `sr_sharpness` 生效。`sr_order` 1（默认）= 先补帧再超分：补帧在源尺寸做、
	交付帧（含生成帧）逐张放大；0 = 先超分再补帧（补帧在目标尺寸，零拷贝）。`multi=1` 表示只超分、不插帧（必须同时给 `sr`，此时
	`sr_order` 无效）。

	`sr_preset` 是引擎包 `[SuperResolution]` 的预设：`K`（默认，DLSS 4.5 原厂预设）、
	`M`（INT8 精度档，即旧版固定选择）、`L`（INT8 性能档），大小写不敏感。它是会话级设置
	（插件装载代理前把字母写进引擎包 ini，用完回滚），不给 `sr` 也可以先写，真正跑超分 / DLAA 时才生效。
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
		sr_sharpness=sr_sharpness,
		sr_preset=sr_preset,
		log=log,
		func_name=func_name,
	)

##################################################
## 帧生成补帧 XeSS-FG (vs-framegen)
##################################################

def XESSFG_NV(
	input : vs.VideoNode,
	multi : typing.Literal[2, 3, 4] = 2,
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
