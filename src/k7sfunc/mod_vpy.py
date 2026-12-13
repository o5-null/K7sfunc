"""mod_vpy —— vpy 脚本宿主层（本 fork 专属）

把 mpv 端 vpy 脚本里重复的东西全收进包里，脚本只留用户选项和一次调用：

- 读 user_data（OSD 下行参数）与环境变量覆盖，带类型转换和钳制
- 定位并加载 vs-framegen 插件（vs-plugins 已自动加载时直接复用）
- 帧生成的完整主流程：预缩、YUV 直通、帧率兜底
- 写上行报告 `<脚本名>.k7f.json`，mpv 侧 `k7f_bridge.lua` 轮询显示到 OSD

约定（与 k7f_vpypar.lua 的参数表一致，改键名要两边一起改）：
    优先级  字面量 < 环境变量 `<NS>_<KEY>` < user_data
    键名    multi / scene / camera / preset / sr / sr_order / sr_sharpness / sr_preset / pre_h / gpu / log / stats

本模块不抛"参数非法"以外的异常：上行报告写失败只影响 OSD，不能打断播放。
"""

import contextvars
import functools
import json
import os
import sys
import threading
import time
import traceback
import typing

import vapoursynth as vs

from ._internal import core, _framegen_matrix_s, _resize_rgbs, _strip_color
from . import _vpy_debug
from .mod_memc import FRAMEGEN_ENGINES
from .mod_framegen import FRAMEGEN_SR_SIZE

__all__ = [
	"VPY_PARSE_USER_DATA",
	"VPY_AS_BOOL",
	"VPY_GET",
	"VPY_SIDECAR_PATH",
	"VPY_STATS_PATH",
	"VPY_CLIP_INFO",
	"VPY_PLUGIN_INFO",
	"VPY_PUBLISH",
	"VPY_FAIL",
	"VPY_LOAD_PLUGIN",
	"GPU_SCENE",
	"GPU_CADENCE",
	"color_carrier",
	"VPY_DEBUG_OVERLAY",
	"VPY_GPU_CHAIN",
	"FRAMEGEN_VPY",
	"AJI_VPY",
	"AJI_VPY_OPTIONS",
	"AJI_STACK_PUBLISH",
]

# 报告格式版本：字段只增不改，mpv 侧按需取
SCHEMA_VERSION = 1

# 报告文件后缀：与 vpy 同目录、同名，例如 MEMC_DLSSG_NV.vpy.k7f.json
SIDECAR_SUFFIX = ".k7f.json"

# 耗时统计文件后缀（OSD 常驻行用）：只在 stats 打开时每秒刷新一次
STATS_SUFFIX = ".k7f-stats.json"

# 耗时文件的刷新间隔（秒）：OSD 上 0.5s 一跳已经足够跟手，又不至于频繁落盘
STATS_INTERVAL = 0.5

# 每个引擎在 vpy 里暴露哪些参数通道（决定 env / user_data 认哪些键、报告里有哪些字段）
FRAMEGEN_VPY_OPTIONS = {
	"vdlssg" : ("multi", "scene", "duplicate", "cadence", "force8bit", "preset", "sr", "sr_order", "sr_sharpness", "sr_preset", "pre_h", "gpu", "resident", "log", "stats"),
	"vxessfg" : ("multi", "scene", "duplicate", "force8bit", "pre_h", "gpu", "resident", "log", "stats"),
	"vvfg" : ("multi", "mode", "scene", "duplicate", "cadence", "force8bit", "pre_h", "gpu", "resident", "log", "stats"),
	"vfsr4" : ("scene", "duplicate", "force8bit", "camera", "pre_h", "gpu", "resident", "log", "stats"),
	# ANR：引擎包由用户自备，proxy_dir 可指向 nr_fg.ini 所在目录
	# （省略时插件按 <vanr.dll 目录>\anr 解析）
	"vanr" : ("multi", "scene", "duplicate", "force8bit", "proxy_dir", "pre_h", "gpu", "resident", "log", "stats"),
	# aji 的 RIFE：没有 duplicate/camera；模型与推理后端可以现场换（重建滤镜才生效）
	"vaji" : ("multi", "scene", "model", "ensemble", "backend", "pre_h", "gpu", "resident", "log", "stats"),
}

## 插件构造函数额外接受的参数（vdlssg 的模型档、vvfg 的模型档位、vfsr4 的相机运动）
_FRAMEGEN_PLUGIN_ARGS = {
	"vdlssg" : ("preset",),
	"vxessfg" : (),
	"vvfg" : ("mode",),
	"vfsr4" : ("camera",),
	# ANR：插件参数名就是 proxy_dir（vpy 的 user-data/env 键名也用这个名字）
	"vanr" : ("proxy_dir",),
	# aji 没有插件级附加参数：conf/模型/后端都由 mod_aji 拼
	"vaji" : (),
}

## vvfg 档位的显示名（0 低 / 1 中 / 2 高，对应引擎的 low/medium/high 模型）
_FRAMEGEN_MODE_LABELS = {0 : "low", 1 : "medium", 2 : "high"}

## 找不到 DLL 时的报错前缀，与旧脚本一致（用户照着报错找脚本）
_FRAMEGEN_SCRIPT_LABELS = {
	"vdlssg" : "MEMC_DLSSG",
	"vxessfg" : "MEMC_XESSFG",
	"vvfg" : "MEMC_VFG",
	"vfsr4" : "MEMC_FSR4",
	"vanr" : "MEMC_ANR",
	"vaji" : "MEMC_RIFE_AJI",
}

## OSD 上行报告的前缀（沿用旧脚本文案，mpv 侧直接显示）
_FRAMEGEN_TITLES = {
	"vdlssg" : "DLSS-G",
	"vxessfg" : "XeSS-FG",
	"vvfg" : "VFG",
	"vfsr4" : "FSR4",
	"vanr" : "ANR",
	"vaji" : "RIFE-AJI",
	"vaji_upscale" : "超分-AJI",
	"vaji_tfix" : "时序-AJI",
}

## 这几个键的取值 0 表示"关闭/不做"，属于默认状态，日志里不当作参数列出
_FRAMEGEN_NEUTRAL = {"pre_h" : 0, "sr_order" : 1, "camera" : 0, "resident" : 0}

## 各键的取值规则：cast(int/float/bool/str/"gpu") + 上下限（multi 的界由引擎决定）
_FRAMEGEN_VALUE_SPECS = {
	"multi" : (int, None, None),
	"mode" : (int, 0, 2),
	"scene" : (float, 0.0, 1.0),
	"duplicate" : (float, 0.0, 1.0),
	"cadence" : (float, 0.0, 1.0),
	"force8bit" : (bool, None, None),
	"camera" : (int, 0, None),
	"pre_h" : (int, 0, None),
	"log" : (bool, None, None),
	"stats" : (bool, None, None),
	"preset" : (str, None, None),
	# 超分目标：1080 / h:1080 / w:1920 / h:1080,w:1920 / 1920x1080 / 2x / dlaa，
	# 按源尺寸在构图时折算成绝对像素（上限语义，不拉伸）
	"sr" : ("text", None, None),
	# 0 = 先超分再插帧，1 = 先插帧再超分；multi=1（仅超分）时无效
	"sr_order" : (int, 1, 1),
	# DLSS 锐化：-1..1，0 为运行时默认；只在 sr 生效时可用
	"sr_sharpness" : (float, -1.0, 1.0),
	# 超分预设 K/M/L（大小写不敏感）：K = DLSS 4.5 原厂默认，M = INT8 精度档，L = INT8 性能档；
	# 会话级设置，不给 sr 也能先写，合法性交给插件报错（与 preset 同一处理）
	"sr_preset" : (str, None, None),
	"model" : ("text", None, None),
	"ensemble" : (bool, None, None),
	"backend" : ("text", None, None),
	"before_upscale" : (bool, None, None),
	"gpu" : ("gpu", 0, None),
	# GPU 驻留：0 旧行为 / 1 链头上传+链尾回读 / 2 链头上传、链尾不回读
	"resident" : (int, 0, 2),
	# 引擎包路径：保留大小写与反斜杠，只去首尾空白
	"proxy_dir" : ("text", None, None),
}

## 取值解析失败的哨兵：与合法的 None（gpu=auto）区分开
_INVALID = object()

_warned = set()


def _warn(message : str) -> None :
	"""同一个错误只提示一次，避免每次 seek 重跑脚本时刷屏。"""

	if message in _warned :
		return
	_warned.add(message)
	## mpv.exe 是 GUI 子系统进程：sys.stdout 存在但 flush 会抛 OSError(22)，
	## 写控制台只能尽力而为，不能反过来把构图打断
	stream = _console_stream()
	if stream is None :
		return
	try :
		print(f"[vpy] {message}", file = stream, flush = True)
	except OSError :
		pass


##################################################
## 失败上报：# 异常 → 控制台错误块 + ok=false 报告
##################################################

## 一次 vpy 调用的上下文（由 `_report_errors` 写入）：运行中记录走到哪个阶段，
## 失败时用来拼报告。用 contextvar 而不是全局量：多条 vpy 求值互不串台。
_CURRENT_CALL = contextvars.ContextVar("k7sfunc_vpy_call", default = None)

## traceback 只留最后几行：mpv 控制台里够定位到用户脚本与失败阶段
_TRACE_LINES = 8


class _CallStage :
	"""一次 FRAMEGEN_VPY / AJI_VPY 的运行上下文：标题、阶段、实际参数。"""

	def __init__(self, script_file, title, engine) :
		self.script_file = script_file
		self.title = title or engine or "vpy"
		self.engine = engine
		self.stage = "resolve"
		self.values = None

	def mark(self, stage : str) -> None :
		self.stage = stage


def _stage_mark(stage : str) -> None :
	"""记录当前阶段：只在受保护的调用里有效，脚本手工调用时静默。"""

	call = _CURRENT_CALL.get()
	if call is not None :
		call.stage = stage


def _user_multi_absent(user_data) -> bool :
	"""user_data 里有没有写 multi：没写才算"只给 sr"，写了（哪怕等于默认值）就照用户的值走。"""
	if not user_data :
		return True
	text = str(user_data)
	for part in text.replace(";", ",").replace("\n", ",").split(",") :
		key = part.split("=", 1)[0].strip().lower()
		if key == "multi" :
			return False
	return True


def _bind_values(values : dict) -> None :
	"""把解析后的参数挂到上下文：失败报告里要能看见用户到底选了什么。"""

	call = _CURRENT_CALL.get()
	if call is not None :
		call.values = values


def _exception_text(exc : BaseException) -> str :
	message = str(exc).strip()
	return message or type(exc).__name__


def _trace_tail(exc : BaseException) -> str :
	"""异常栈的最后几行：保留文件/行/函数与异常本身，省掉源码上下文。"""

	lines = [line.rstrip() for line in traceback.format_exception(
		type(exc), exc, exc.__traceback__) if line.strip()]
	return "\n".join(lines[-_TRACE_LINES :])


def _format_values(values : dict) -> str :
	"""一行参数摘要：跳过空值与关掉的开关，避免半屏 None/False。

	注意 `0 == False`：用身份判断，数值 0 是用户真给了 0（如 scene=0 关场景切换），
	必须照原样打出来，不能跟着 False 一起被吞掉。
	"""

	return " · ".join(
		f"{key}={value}" for key, value in values.items()
		if value is not None and value != "" and value is not False
	)


def _console_stream() :
	"""返回一条可写的控制台流，没有就返回 None。

	mpv.exe 是 GUI 子系统进程，嵌在里面的 Python 没有控制台时 `sys.stderr` 与
	`sys.stdout` 都是 None。`print(file=sys.stderr)` 会因此静默落到 stdout 再静默
	丢弃，但 `sys.stderr.flush()` 会直接抛 `AttributeError`，把真正的失败原因和
	sidecar 一起盖掉。出错路径只能尽力而为，不能反过来抛异常。
	"""

	for stream in (sys.stderr, sys.stdout) :
		if stream is not None :
			return stream
	return None


## 帧属性里的 H.273 数值 → 日志可读名：写 `bt709` 远比写 `1` 好认
## （Vs 的 `_Matrix`/`_Primaries`/`_Transfer`/`_ChromaLocation` 都是 H.273 码）。
_FRAME_MATRIX_LABELS = {
	0 : "rgb", 1 : "bt709", 2 : "unspec", 4 : "fcc", 5 : "bt470bg",
	6 : "smpte170m", 7 : "smpte240m", 8 : "ycgco", 9 : "bt2020nc", 10 : "bt2020c",
	11 : "smpte2085", 12 : "chroma-derived-nc", 13 : "chroma-derived-c", 14 : "ictcp",
}
_FRAME_PRIMARIES_LABELS = {
	1 : "bt709", 4 : "bt470m", 5 : "bt470bg", 6 : "smpte170m", 7 : "smpte240m",
	8 : "film", 9 : "bt2020", 10 : "smpte428", 11 : "smpte431", 12 : "smpte432",
	22 : "ebu3213",
}
_FRAME_TRANSFER_LABELS = {
	1 : "bt709", 2 : "unspec", 4 : "gamma22", 5 : "gamma28", 6 : "smpte170m",
	7 : "smpte240m", 8 : "linear", 9 : "log100", 10 : "log316",
	11 : "iec61966-2-4", 12 : "bt1361", 13 : "iec61966-2-1", 14 : "bt2020-10",
	15 : "bt2020-12", 16 : "smpte2084", 17 : "smpte428", 18 : "arib-std-b67",
}
_FRAME_CHROMA_LABELS = {
	0 : "left", 1 : "center", 2 : "topleft", 3 : "top", 4 : "bottomleft", 5 : "bottom",
}


def _label_of(table : dict, value) -> str :
	"""H.273 码 → 名称；缺失或非整数时给 `?`，绝不因为日志取值抛异常。"""

	if value is None :
		return "?"
	try :
		return table.get(int(value), str(int(value)))
	except Exception :
		return "?"


def _prop_number(props, key) :
	"""安全读取一个整数帧属性；没有就返回 None。"""

	try :
		value = props.get(key) if props is not None else None
		return int(value) if value is not None else None
	except Exception :
		return None


def color_carrier(input : vs.VideoNode, *, gpu : typing.Optional[bool] = None) -> vs.VideoNode :
	"""把画面的色彩标识（primaries/transfer/matrix/range/chroma）钉在输出帧上。

	背景：mpv 侧输入帧的属性表本来就有 `_Primaries` / `_Transfer`（vf_vapoursynth
	用 libplacebo 的颜色参数写入），但 `_Matrix` 不写；GPU 驻留用的插件通道
	（vsxexport → mpv 导出）根本不带属性表。于是链尾的 GPU 帧到了 VO 手里没有任何
	色彩标识，libplacebo 按 SDR/sRGB 猜 —— 这就是"插帧开了、画面却发灰或没变化"。

	对策：**在链的最前面**（GPUUpload 之前，此时帧还在 CPU 上、属性可写）读一次源
	帧的标识，再用 `std.ModifyFrame` 把它们写进每一帧的可写属性表；GPU 链与
	vsxexport 导出时属性表会跟着走到 VO。`_Matrix` 缺失时按 BT.709 补（mpv 默认
	把未标记的 8bit SDR 当 709，GPU 潜伏链也只支持 4:2:0 8/10bit）。

	注意 VS 的 `_Range` 语义与 mpv 的 `_ColorRange` 相反：VS 里 `_Range` 是枚举，
	0=RANGE_LIMITED、1=RANGE_FULL；mpv 的 `_ColorRange` 是 0=full、1=limited。
	两个键都要按各自语义写，写反了整幅画面会变灰或过曝。
	"""

	if input.format is None :
		return input

	if gpu is None :
		try :
			gpu = bool(input.get_frame(0).gpu_resident)
		except Exception :
			gpu = False

	try :
		props = input.get_frame(0).props
	except Exception :
		return input

	values = {"_Transfer" : _prop_number(props, "_Transfer"),
			  "_Primaries" : _prop_number(props, "_Primaries"),
			  "_Matrix" : _prop_number(props, "_Matrix"),
			  "_ChromaLocation" : _prop_number(props, "_ChromaLocation")}
	if values["_Transfer"] is None :
		values["_Transfer"] = _prop_number(props, "_TransferCharacteristics")
	if values["_Primaries"] is None :
		values["_Primaries"] = _prop_number(props, "_ColorPrimaries")
	if values["_Matrix"] is None :
		values["_Matrix"] = _prop_number(props, "_ColorSpace")
	if values["_Matrix"] is None and values["_Primaries"] in (None, 1) :
		values["_Matrix"] = 1  # bt.709：未标记的 SDR 源，mpv 自己的默认也是它

	limited = _prop_number(props, "_Range")
	if limited is None :
		limited = _prop_number(props, "_ColorRange")
	# True = 限幅；None = 源没声明，什么都不写
	is_limited = None if limited is None else (int(limited) == 1)

	def _stamp(n, f) :
		try :
			for key in ("_Transfer", "_Primaries", "_Matrix", "_ChromaLocation") :
				if values.get(key) is not None :
					f.props[key] = int(values[key])
			if is_limited is not None :
				f.props["_Range"] = 0 if is_limited else 1   # VS 枚举 0=LIMITED
				f.props["_ColorRange"] = 1 if is_limited else 0  # mpv 语义 1=LIMITED
		except Exception :
			pass
		return f

	try :
		return core.std.ModifyFrame(input, input, _stamp)
	except vs.Error as exc :
		_warn(f"色彩标识补齐失败（{exc}），按原样输出")
		return input


def color_desc(props) -> str :
	"""range/matrix/prim/trc/chroma 的可读摘要，对齐原生滤镜的 `open desc` 字段。

	mpv 路径只写 `_ColorSpace`，没有 `_Matrix` 时退到它；还是没有说明源没声明
	（未标记的 SDR 常见），日志写 `?` 而不是硬报 709。
	"""

	if props is None :
		return "range=? matrix=? prim=? trc=? chroma=?"
	range_code = _prop_number(props, "_ColorRange")
	range_text = {0 : "limited", 1 : "full"}.get(range_code, "?")
	matrix_code = _prop_number(props, "_Matrix")
	if matrix_code is None :
		matrix_code = _prop_number(props, "_ColorSpace")
	return ("range=" + range_text
			+ " matrix=" + _label_of(_FRAME_MATRIX_LABELS, matrix_code)
			+ " prim=" + _label_of(_FRAME_PRIMARIES_LABELS, _prop_number(props, "_Primaries"))
			+ " trc=" + _label_of(_FRAME_TRANSFER_LABELS, _prop_number(props, "_Transfer"))
			+ " chroma=" + _label_of(_FRAME_CHROMA_LABELS, _prop_number(props, "_ChromaLocation")))


def _clip_desc(clip) -> str :
	"""一行描述交给引擎的画面，键名/顺序与原生滤镜的 `open desc` 对齐：

	`in=1920x816 fmt=yuv420p8 bits=8 sub=1/1`

	只读 clip 的静态信息（宽高/像素格式/位深/取样），不取帧：mpv 的
	vapoursynth 滤镜禁止在 init 阶段取帧（vf_vapoursynth.c:515），
	颜色属性要等首帧，由 `_color_probe()` 另行补一行 `range=/matrix=…`。
	"""

	try :
		size = f"{int(clip.width)}x{int(clip.height)}"
	except Exception :
		size = "?x?"
	fmt = getattr(clip, "format", None)
	name = str(getattr(fmt, "name", "") or "?")
	bits = getattr(fmt, "bits_per_sample", "?")
	head = f"in={size} fmt={name} bits={bits}"
	sub_w = getattr(fmt, "subsampling_w", None)
	sub_h = getattr(fmt, "subsampling_h", None)
	if sub_w is not None and sub_h is not None :
		head += f" sub={int(sub_w)}/{int(sub_h)}"
	return head


def _color_probe(clip) :
	"""把「首帧色彩属性」日志挂进链路：第一帧真正求值时才打。

	mpv 的 vapoursynth 滤镜在 init 里取帧会直接告警
	（`Frame requested during init! This is unsupported.`）并给一个黑色假帧，
	取到的属性也就不可信。这里用 `std.ModifyFrame` 脱一层：selector 在真实
	求帧时运行，原样返回同一帧，不复制画面；只在那一次打印颜色字段。
	挂失败就返回原 clip，日志绝不能挡住画面。
	"""

	done = []

	def _select(n, f) :
		if not done :
			done.append(n)
			try :
				stream = _console_stream()
				if stream is not None :
					print(_log_field("色彩", _color_desc(f.props)), file = stream, flush = True)
			except Exception :
				pass
		return f

	try :
		return core.std.ModifyFrame(clip = clip, clips = [clip], selector = _select)
	except Exception :
		return clip


def _log_field(label : str, text : str) -> str :
	"""明细行：按显示宽度对齐（中文占两列），前缀与加载行一致。"""

	width = sum(2 if ord(ch) > 0x2E7F else 1 for ch in label)
	return f"[k7sfunc]   {label}{' ' * max(2, 9 - width)}{text}"


## 本进程内已经构建过的 (脚本路径, 引擎)：第二次出现就是滤镜重载
## （seek 会重跑 vpy，前端改参则移除后重建，见 docs/mpv-osd-vpy-params.md:32）。
## 放在模块级而不是脚本里：k7sfunc 在 mpv 的 Python 解释器里只导入一次，
## 模块状态能跨多次 vpy 求值保留下来。
_built_scripts = set()

## 上一次构图的脚本路径：换成另一个脚本（前端换引擎/预设）时标成「切换」，
## 比只写「加载」更贴近用户做的操作。
_last_script = None


def _announce_build(script_file, title : str, engine : str) -> None :
	"""每次 vpy 构图打一行 info 日志，对齐原生滤镜的 create 日志。

	原生滤镜在 `fg_create.cpp` 的 create 里无条件打印一行（如
	`[vdlssg] core API 4.0, args: …`），seek / 换参重建时会再打一次；
	vpy 侧此前只有 `log=1` 才有输出，用户无法确认脚本到底加载了没有。
	这里不带开关，只在构图时出现。

	同一脚本同一引擎再次构建记「重载」，换成另一个脚本记「切换」，
	其余记「加载」——分别对应 seek/改参、前端换引擎、初次挂载。
	明细（dll / 输入格式 / 参数）由 `_announce_engine()` 在插件定位后补齐，
	和原生滤镜的 dll/proxy/desc 行对齐。

	与 `_vpy_debug` 一样走 stderr：`2> 文件` 能单独收走，也不和 mpv 自己的日志
	（stdout）搅在一起。没有控制台时静默跳过，日志绝不能反过来打断构图。
	"""

	global _last_script
	path = os.path.abspath(os.fspath(script_file)) if script_file else ""
	key = (path, engine)
	if _last_script and path and path != _last_script :
		kind = "切换"
	elif key in _built_scripts :
		kind = "重载"
	else :
		kind = "加载"
	_built_scripts.add(key)
	_last_script = path

	name = os.path.basename(path) if path else "vpy"
	stream = _console_stream()
	if stream is None :
		return
	try :
		print(f"[k7sfunc] {kind} {name} · {title}（{engine}）", file = stream, flush = True)
	except Exception :
		pass


def _announce_engine(engine : str, plugin_path, plugin_info, clip, source = None,
		values : dict = None) -> None :
	"""插件就位后的明细块：dll / 版本 / 代理 / 输入格式 / 实际参数。

	对应原生滤镜 create 期间的
	`playkit: dll …`、`proxy …`、`open desc in=…`、`bridge ABI …` 几行；
	vpy 侧只有 k7sfunc 知道这些事实，插件自身又把日志藏在 `log=1` 后面，
	所以在这里一次性打出，不再受 `log` 开关控制。

	`clip` 是真正喂给引擎的那一路（pre_h 之后），`source` 是源；两者尺寸不同
	时补一行缩放说明，免得用户以为 pre_h 没生效。
	"""

	stream = _console_stream()
	if stream is None :
		return
	values = values or {}
	lines = []

	if engine in ("vaji", "vaji_upscale", "vaji_tfix") :
		lines.append(("dll", "vsaji.dll (vs plugin)"))
	elif plugin_path :
		lines.append(("dll", f"{plugin_path} (vs plugin)"))
	else :
		lines.append(("dll", "已由宿主预加载（路径未知）"))

	if plugin_info :
		version = plugin_info.get("version")
		file_version = plugin_info.get("file_version")
		parts = []
		if version :
			parts.append(f"插件 {version}")
		if file_version :
			parts.append(f"文件 {file_version}")
		if parts :
			lines.append(("版本", " · ".join(parts)))

	proxy = values.get("proxy_dir")
	if proxy :
		lines.append(("代理", f"{proxy}（proxy_dir）"))
	elif engine in ("vdlssg", "vanr") :
		lines.append(("代理", "插件默认（未指定 proxy_dir）"))

	lines.append(("输入", _clip_desc(clip)))
	if values.get("pre_h") and source is not None :
		try :
			if (int(source.width), int(source.height)) != (int(clip.width), int(clip.height)) :
				lines.append(("缩放", f"pre_h={values['pre_h']} · "
							   f"{int(source.width)}x{int(source.height)} → "
							   f"{int(clip.width)}x{int(clip.height)}"))
		except Exception :
			pass

	gpu = values.get("gpu")
	lines.append(("适配器", "gpu=auto（跟随插件默认）" if gpu is None else f"gpu={gpu}（序号）"))

	# 只列这个引擎真正接收的键：values 里带着全部入口的默认值，
	# 直接整表打出去会把 vvfg 的 mode、aji 的 backend 挂到 vdlssg 头上。
	allowed = FRAMEGEN_VPY_OPTIONS.get(engine) or AJI_VPY_OPTIONS.get(engine) or ()
	params = {key : values[key] for key in allowed
			  if key in values and key != "proxy_dir"
			  # 这三个键的 0 就是"关"，不是用户给的门限值，别当成参数打出来
			  and values[key] != _FRAMEGEN_NEUTRAL.get(key)}
	if params :
		lines.append(("参数", _format_values(params)))

	try :
		for label, text in lines :
			print(_log_field(label, text), file = stream)
		stream.flush()
	except Exception :
		pass


def _announce_ready(clip, multi = None) -> None :
	"""构图完成后的就绪行：实际输出尺寸/帧率与倍数。

	原生滤镜的 `bridge ABI …` 用来确认引擎真的开了；vpy 侧对应的是插件调用
	返回后的输出规格，顺便验证 multi 有没有按预期乘上去。
	"""

	stream = _console_stream()
	if stream is None :
		return
	try :
		info = VPY_CLIP_INFO(clip) or {}
		text = f"out={info.get('w', '?')}x{info.get('h', '?')}"
		fps = info.get("fps")
		if fps :
			text += f" @ {fps:g} fps"
		if multi :
			text += f" · ×{int(multi)}"
		print(_log_field("就绪", text), file = stream, flush = True)
	except Exception :
		pass


def VPY_FAIL(script_file, *, title = None, engine = None, stage = None, exc = None,
		values = None) -> str :
	"""上报一次构图失败：stderr 错误块（控制台可见）+ `ok=false` 的 sidecar（OSD 可见）。

	同一个异常只打一次控制台（`_k7f_reported` 标记），sidecar 每次刷新成最新状态；
	返回错误文本，调用方可以原样再 raise。写侧车失败不影响异常继续传播。
	"""

	message = _exception_text(exc) if exc is not None else "未知错误"
	title = title or engine or "vpy"
	stage = stage or "构建"

	reported = bool(getattr(exc, "_k7f_reported", False))
	if not reported :
		if exc is not None :
			try :
				exc._k7f_reported = True
			except Exception :
				pass
		stream = _console_stream()
		if stream is not None :
			# 控制台只是方便人看，写失败不能盖掉原始异常：sidecar 仍要写，调用方仍要 raise
			try :
				print(f"[k7sfunc] ✗ {title}（{engine or '?'}）初始化失败：{message}", file=stream)
				print(f"[k7sfunc]   阶段：{stage}", file=stream)
				if values :
					print(f"[k7sfunc]   参数：{_format_values(values)}", file=stream)
				if exc is not None :
					for line in _trace_tail(exc).splitlines() :
						print(f"[k7sfunc]   {line}", file=stream)
				stream.flush()
			except Exception :
				pass

	if script_file :
		extra = {"stage" : stage, "error" : message}
		if exc is not None :
			extra["traceback"] = _trace_tail(exc)
		if values :
			# 放到 config 而不是 params：params 会被 VPY_PUBLISH 自动拼成 OSD 摘要，
			# 失败时 OSD 需要的是原因，不是一长串参数
			extra["config"] = dict(values)

		VPY_PUBLISH(
			script_file,
			title=title,
			engine=engine,
			ok=False,
			note=f"{stage} 阶段失败",
			**extra,
		)

	return message


def _report_errors(fn) :
	"""包住 vpy 入口：异常时先上报（控制台 + sidecar），再原样抛给 VapourSynth。"""

	@functools.wraps(fn)
	def wrapper(*args, **kwargs) :
		script_file = kwargs.get("script_file") or (args[1] if len(args) > 1 else None)
		engine = kwargs.get("engine")
		call = _CallStage(script_file, _FRAMEGEN_TITLES.get(engine) or engine, engine)
		token = _CURRENT_CALL.set(call)
		try :
			return fn(*args, **kwargs)
		except (KeyboardInterrupt, SystemExit) :
			raise
		except Exception as exc :
			VPY_FAIL(script_file, title=call.title, engine=engine,
					 stage=call.stage, exc=exc, values=call.values)
			raise
		finally :
			_CURRENT_CALL.reset(token)

	return wrapper


##################################################
## 下行：# 读 user_data / 环境变量
##################################################

def VPY_PARSE_USER_DATA(text) -> dict :
	"""把 user-data 字符串解析成小写键的字典。

	兼容 mpv 的两种分隔符：`;` 与 `,`；键和值两端的空白会被去掉，
	但值内部不能有空白、逗号、分号、冒号——真需要时请改用环境变量。
	"""

	opts = {}
	if not text :
		return opts
	for part in str(text).replace(",", ";").split(";") :
		key, sep, val = part.partition("=")
		key = key.strip().lower()
		if sep and key :
			opts[key] = val.strip()
	return opts

def VPY_AS_BOOL(value) -> bool :
	"""OSD/环境变量里的布尔写法统一：0/false/off/no/空 为假，其余为真。"""

	return str(value).strip().lower() not in ("0", "false", "off", "no", "")

def VPY_GET(ud : dict, key : str, default, cast = None, lo = None, hi = None) :
	"""从 user-data 取一个值：带类型转换与上下限钳制，非法值保持默认。

	示例：
		Multi = VPY_GET(_ud, "multi", Multi, int, 2, 6)
		Scene = VPY_GET(_ud, "scene", Scene, float, 0.0, 1.0)
		Log   = VPY_GET(_ud, "log", Log, VPY_AS_BOOL)
	"""

	if not ud or key not in ud :
		return default

	value = _coerce(key, ud[key], cast)
	if value is _INVALID :
		return default

	if lo is not None and value < lo :
		value = lo
	if hi is not None and value > hi :
		value = hi

	return value

# user_data 的对外键名 → 内部键名：面板/报告用 device、rife_model…，插件参数仍叫 gpu、model…
_UD_ALIASES = {
	"device" : "gpu",
	"rife_model" : "model",
	"upscale_model" : "model_upscale",
	"tfix_model" : "model_tfix",
}

def _normalize_ud(ud : dict) -> dict :
	"""把面板的对外键名折回内部键名；新旧两种写法都能读。"""

	out = dict(ud)
	for external, internal in _UD_ALIASES.items() :
		if external in out and internal not in out :
			out[internal] = out[external]
	return out

def _coerce(key : str, raw, cast) :
	"""把字符串转成目标类型；解析失败提示一次并返回哨兵 `_INVALID`。"""

	try :
		if cast is bool :
			return VPY_AS_BOOL(raw)
		if cast is int :
			# 允许 "4" 和 "4.0"：OSD 菜单里两种写法都出现过
			return int(float(raw))
		if cast is float :
			return float(raw)
		if cast is str :
			return str(raw).strip().lower()
		if cast == "text" :
			# 保 case：模型号/后端名要原样交给 mod_aji 的白名单校验
			return str(raw).strip()
		if cast == "gpu" :
			# None / auto / 空 = 跟随默认卡；否则是显卡序号
			text = str(raw).strip().lower()
			return None if text in ("none", "auto", "") else int(float(text))
		return cast(raw)
	except (TypeError, ValueError) :
		_warn(f"忽略非法取值 {key}={raw!r}")
		return _INVALID

def _resolve_framegen_values(engine : str, user_data, literal : dict) -> dict :
	"""按 字面量 → 环境变量 → user_data 的优先级，得到一套钳制过的实际参数。"""

	spec = FRAMEGEN_ENGINES[engine]
	multi_lo, multi_hi = min(spec["multi"]), max(spec["multi"])

	# 引擎没暴露的键（如 vfsr4 的 multi）不读任何通道，保持字面量
	values = dict(literal)
	ud = _normalize_ud(VPY_PARSE_USER_DATA(user_data))

	for key in FRAMEGEN_VPY_OPTIONS[engine] :
		cast, lo, hi = _FRAMEGEN_VALUE_SPECS[key]
		if key == "multi" :
			lo, hi = multi_lo, multi_hi

		# 环境变量：调试用，正常播放不用管；log 只要非空就打开（与旧脚本一致）
		raw_env = os.environ.get(f"{engine.upper()}_{key.upper()}")
		if raw_env :
			if key == "log" :
				values[key] = True
			else :
				value = _coerce(key, raw_env, cast)
				if value is not _INVALID :
					values[key] = value

		# OSD 是用户当场的选择，优先级最高
		if key in ud :
			value = _coerce(key, ud[key], cast)
			if value is not _INVALID :
				values[key] = value

		# preset 只挡住空值；非法档位交给插件报错（错误文案只维护一份）
		if key == "preset" and not values[key] :
			values[key] = literal[key]

	# 统一再钳一次：字面量写超界也不让插件在求值阶段报错
	for key, value in values.items() :
		if value is None or key == "preset" :
			continue
		cast, lo, hi = _FRAMEGEN_VALUE_SPECS[key]
		if key == "multi" :
			lo, hi = multi_lo, multi_hi
		if lo is not None and value < lo :
			values[key] = lo
		if hi is not None and value > hi :
			values[key] = hi

	# DLSS-G 的模型档位：没指定就用插件的默认档（与旧脚本 Preset="a" 一致），
	# 免得摘要里出现 "预设 None"
	if engine == "vdlssg" and not values.get("preset") :
		values["preset"] = "a"

	return values

##################################################
## 上行：# 写 sidecar 报告（mpv 侧 k7f_bridge.lua 读）
##################################################

def VPY_SIDECAR_PATH(script_file) -> str :
	"""报告文件的绝对路径：与脚本同目录，避免传绝对路径时被 vf 的 `:` 截断。"""

	return os.path.abspath(os.fspath(script_file)) + SIDECAR_SUFFIX

def VPY_STATS_PATH(script_file) -> str :
	"""耗时统计文件路径（mpv 侧 k7f_vpypar.lua 轮询后画 OSD 常驻行）。"""

	return os.path.abspath(os.fspath(script_file)) + STATS_SUFFIX

def VPY_CLIP_INFO(clip, fps = None) :
	"""从 VS clip 取宽高与帧率；拿不到就返回 None（不抛异常）。

	video_in 的 clip.fps 往往是 0（容器帧率只在 mpv 的 container_fps 里），
	所以调用方可以把 fps_in 显式传进来。
	"""

	try :
		info = {"w" : int(clip.width), "h" : int(clip.height)}
	except Exception :
		return None

	if fps is None :
		try :
			fps = clip.fps
		except Exception :
			fps = None

	try :
		if fps and float(fps) > 0 :
			info["fps"] = round(float(fps), 3)
	except Exception :
		pass

	return info

def VPY_PUBLISH(
	script_file,
	*,
	title = None,
	engine = None,
	params = None,
	summary = None,
	in_info = None,
	out_info = None,
	ok = True,
	note = None,
	**extra,
) -> bool :
	"""把实际生效的参数写到 `<script_file>.k7f.json`（原子替换）。

	参数：
		title    OSD 前缀，如 "DLSS-G"
		engine   实际使用的引擎，如 "vdlssg"
		params   实际生效的参数字典（JSON 可序列化）
		summary  一行摘要；省略时用 `k=v · k=v` 自动拼
		in_info/out_info  `VPY_CLIP_INFO()` 的结果
		ok       初始化是否成功；失败时 OSD 会带 ⚠
		note     额外提示，如 "已预缩到 1080p"
		extra    其它要一起带给 mpv 的字段
	"""

	payload = {
		"v" : SCHEMA_VERSION,
		"ts" : round(time.time(), 3),
		"pid" : os.getpid(),
		"script" : os.path.basename(os.fspath(script_file)),
		"ok" : bool(ok),
	}

	if title :
		payload["title"] = str(title)
	if engine :
		payload["engine"] = str(engine)
	if params :
		payload["params"] = params
	if summary :
		payload["summary"] = str(summary)
	elif params :
		payload["summary"] = " · ".join(f"{k}={v}" for k, v in params.items())
	if in_info :
		payload["input"] = in_info
	if out_info :
		payload["output"] = out_info
	if note :
		payload["note"] = str(note)
	payload.update(extra)

	try :
		text = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
	except Exception as exc :
		_warn(f"报告序列化失败：{exc}")
		return False

	return _write_atomic(VPY_SIDECAR_PATH(script_file), text)

def _write_atomic(path : str, text : str) -> bool :
	"""先写临时文件再 os.replace；mpv 恰好在读时重试几次。

	Windows 上读取方没开 FILE_SHARE_DELETE 时 replace 会失败，所以最多退 3 次，
	再不行就直接覆盖写：报告延迟/错一帧都能接受，丢报告才是问题。
	"""

	tmp = f"{path}.{os.getpid()}.tmp"

	try :
		with open(tmp, "w", encoding="utf-8", newline="\n") as fh :
			fh.write(text)
	except Exception as exc :
		_warn(f"报告临时文件写入失败：{exc}")
		return False

	for _ in range(3) :
		try :
			os.replace(tmp, path)
			return True
		except OSError :
			time.sleep(0.01)

	try :
		os.remove(tmp)
	except OSError :
		pass

	try :
		with open(path, "w", encoding="utf-8", newline="\n") as fh :
			fh.write(text)
		return True
	except Exception as exc :
		_warn(f"报告写入失败：{exc}")
		return False

##################################################
## 插件定位：# 包里没自动加载时，按候选路径 LoadPlugin
##################################################

def _pack_root() -> str :
	"""播放器包根：k7sfunc 装在 <包根>\\Lib\\site-packages\\k7sfunc 下。"""

	return os.path.abspath(os.path.join(os.path.dirname(__file__), os.pardir, os.pardir, os.pardir))

def VPY_LOAD_PLUGIN(plugin_ns : str, script_file, label : str = None) -> None :
	"""确保 `core.<plugin_ns>` 可用；加载不到就抛 vs.Error。

	候选顺序（先包内、再脚本旁、最后开发树）：
		1. <包根>/vs-plugins/<ns>.dll          mpv-playkit 发行包（不进 plugins 自动加载）
		2. <脚本>/../../vs-plugins/<ns>.dll     vpy 在 portable_config/vs 下
		3. <脚本>/../vs-plugins/<ns>.dll        mpv-lazy 旧布局
		4. <脚本>/<ns>.dll                      脚本与 DLL 放一起
		5. <脚本>/../../vs-dlssg/bin/<ns>.dll   开发树：vs-dlssg/mpv/
		6. 更上一层再试 vs-dlssg/bin            测试环境 放在仓库里时
	"""

	if hasattr(core, plugin_ns) :
		return

	here = os.path.dirname(os.path.abspath(os.fspath(script_file)))
	dll = plugin_ns + ".dll"

	for cand in (
		os.path.join(_pack_root(), "vs-plugins", dll),
		os.path.join(here, os.pardir, os.pardir, "vs-plugins", dll),
		os.path.join(here, os.pardir, "vs-plugins", dll),
		os.path.join(here, dll),
		os.path.join(here, os.pardir, os.pardir, "vs-dlssg", "bin", dll),
		os.path.join(here, os.pardir, os.pardir, os.pardir, os.pardir, "vs-dlssg", "bin", dll),
	) :
		if os.path.isfile(cand) :
			core.std.LoadPlugin(os.path.abspath(cand))
			return os.path.abspath(cand)

	if not hasattr(core, plugin_ns) :
		raise vs.Error(f"{label or 'MEMC'}: 找不到 {dll}")
	return None

##################################################
## 场景检测：# GPU 驻留的切镜检测（公用，vpy 显式调用）
##################################################

def GPU_SCENE(input : vs.VideoNode, *, scene_threshold : float = 0.12,
			  script_file = None) -> vs.VideoNode :
	"""在显存上给每帧打切镜标记，供帧生成插件读取。

	输入必须是 GPU 驻留帧（`Resident` 打开后的链头输出）。返回的帧直接共享输入帧的
	平面，只多带 `_SceneChangeNext`；检测用的 scene_measure 核在同一个显存分配里跑，
	主机只回读几十字节，像素不出显存。与插件原先的内建 HOG 检测同口径，但放在
	k7 这一层，由 .vpy 显式调用，vvfg / vdlssg 共用。
	"""
	if script_file is not None :
		try :
			VPY_LOAD_PLUGIN("vsgpucopy", script_file, "场景检测")
		except vs.Error as exc :
			_warn(f"GPU 切镜检测不可用（{exc}），保留插件内建检测")
			return input
	return core.vsgpucopy.Scene(input, scene_threshold=float(scene_threshold))

##################################################
## 节奏检测：# GPU 驻留的一拍二 / 一拍三检测（公用，vpy 显式调用）
##################################################

def GPU_CADENCE(input : vs.VideoNode, *, cadence_threshold : float = 0.005,
				script_file = None) -> vs.VideoNode :
	"""在显存上标出每个重复组（一拍二 / 一拍三），供帧生成插件跨组插值。

	输入必须是 GPU 驻留帧。返回的帧共享输入平面，只多带 `_CadenceStart`（组首帧号）
	与 `_CadenceRun`（组长度 1..3）；单位与阈值跟 `duplicate_threshold` 同口径，
	但表达的是"这一组有几帧"而不是"这一对要不要丢"。插件据此用组首与组后第一张
	做整组插值，帧数不变。
	"""
	if script_file is not None :
		try :
			VPY_LOAD_PLUGIN("vsgpucopy", script_file, "节奏检测")
		except vs.Error as exc :
			_warn(f"GPU 节奏检测不可用（{exc}），按每帧独立处理")
			return input
	try :
		return core.vsgpucopy.Cadence(input, cadence_threshold=float(cadence_threshold))
	except vs.Error as exc :
		_warn(f"GPU 节奏检测不可用（{exc}），按每帧独立处理")
		return input

##################################################
## 调试叠加：# 右上角显示帧类型 / 切镜 / 节奏状态（GPU 驻留可用）
##################################################

## std.Text 的内置字体只有 Latin-1：中文会被按 UTF-8 字节逐字节画成乱码，
## 所以标签固定用 ASCII（SRC/GEN/HOLD/DUP/CUT/RUN）。
_DEBUG_MISSING = "???"
## `_DLSSGFallback` = 4 是插件的 FB_DUPLICATE（重复帧 hold）；驻留时去重已并入
## 节奏组，这个值只会出现在非驻留的旧内建去重路径。
_DEBUG_FB_DUPLICATE = 4
## 调试叠加上下文颜色（RGB 0..255）：可按状态覆盖，每个键只影响自己的背景。
_DEBUG_COLORS = {
	"default": (0, 255, 0),
	"cut": (255, 255, 0),
	"run1": (0, 255, 0),
	"run2": (255, 255, 0),
	"run3": (255, 165, 0),
}


def _debug_flag(props, key) :
	"""帧属性 → 0/1/None；缺属性或类型不对时返回 None（显示 ?）。"""

	value = props.get(key) if props is not None else None
	if value is None :
		return None
	try :
		return 1 if int(value) else 0
	except (TypeError, ValueError) :
		return None


def _debug_int(props, key) :
	"""帧属性 → int/None；缺属性或类型不对时返回 None（显示 ?）。"""

	value = props.get(key) if props is not None else None
	if value is None :
		return None
	try :
		return int(value)
	except (TypeError, ValueError) :
		return None


def _debug_label(kind : str, cut : int, run : int) -> str :
	"""一帧的调试文字：两行，第一行帧类型，第二行切镜/节奏组长度。"""

	return f"{kind}\nCUT{cut} RUN{run}"


def _debug_kind(generated, fallback) :
	"""`_DLSSGGenerated` + `_DLSSGFallback` → SRC / GEN / HOLD / DUP / None。

	插件把"这一格不是源帧"都写成 generated=1，包括切镜/重复/末帧的 hold；
	fallback=0 才是真正插出来的帧，`FB_DUPLICATE`（4）单独标 `DUP`。
	驻留时去重已并入 `GPU_CADENCE` 的节奏组，`DUP` 只会在非驻留的旧路径出现。
	"""

	if generated is None :
		return None
	if not generated :
		return "SRC"
	if fallback in (None, 0) :
		return "GEN"
	if fallback == _DEBUG_FB_DUPLICATE :
		return "DUP"
	return "HOLD"


def _debug_rgb_to_yuv(rgb, bits : int) :
	"""RGB 0..255 → YUV 有限范围（BT.709），按位深缩放。"""

	r, g, b = [max(0.0, min(255.0, float(v))) / 255.0 for v in rgb]
	y = 0.2126 * r + 0.7152 * g + 0.0722 * b
	u = (b - y) / 1.8556
	v = (r - y) / 1.5748
	scale = float(1 << (bits - 8)) if bits > 8 else 1.0 / (1 << (8 - bits))
	return (int(round((16.0 + 219.0 * y) * scale)),
			int(round((128.0 + 224.0 * u) * scale)),
			int(round((128.0 + 224.0 * v) * scale)))


def _debug_color_planes(rgb, fmt, bits : int) :
	"""RGB 0..255 → 当前格式每平面的值；GRAY 只取亮度。"""

	maxv = (1 << bits) - 1
	if fmt.color_family == vs.RGB :
		values = list(rgb)
	elif fmt.color_family == vs.GRAY :
		r, g, b = [max(0.0, min(255.0, float(v))) for v in rgb]
		values = [round((0.2126 * r + 0.7152 * g + 0.0722 * b) * maxv / 255.0)]
	else :
		values = list(_debug_rgb_to_yuv(rgb, bits))
	return [max(0, min(maxv, int(value))) for value in values]


class _DebugCounter :
	"""按输出帧号累计切镜数；帧号不连续视为 seek/跳帧，计数清零。

	同一帧号被重复请求时返回上一次的节点，不重复累加。FrameEval 可能乱序求值，
	这时只能当 seek 处理；调试用足够。
	"""

	def __init__(self) :
		self.lock = threading.Lock()
		self.last_n = -1
		self.count = 0
		self.last_cut = 0
		self.last_node = None

	def update(self, n : int, cut_now : int) :
		"""→ (累计切镜数, 复用的节点或 None, 是否复用)。"""

		with self.lock :
			if n == self.last_n and self.last_node is not None :
				return self.count, self.last_node, True
			if n != self.last_n + 1 :
				self.count = 0
				self.last_cut = 0
			if cut_now and not self.last_cut :
				self.count += 1
			self.last_cut = cut_now
			self.last_n = n
			return self.count, None, False

	def remember(self, node) :
		with self.lock :
			self.last_node = node


def _debug_plain_overlay(input : vs.VideoNode, scale : int,
						 alignment : int) -> vs.VideoNode :
	"""颜色不可用时的回退：只画文字（不做背景色）。"""

	counter = _DebugCounter()
	cache = {}
	lock = threading.Lock()

	def _pick(n, f) :
		props = f.props if f is not None else None
		kind = _debug_kind(_debug_flag(props, "_DLSSGGenerated"),
						   _debug_int(props, "_DLSSGFallback"))
		cut_now = 1 if _debug_flag(props, "_DLSSGSceneCut") == 1 else 0
		run = _debug_int(props, "_CadenceRun")
		if run not in (1, 2, 3) :
			run = None
		count, cached, reuse = counter.update(n, cut_now)
		if reuse :
			return cached
		label = _debug_label(kind if kind is not None else _DEBUG_MISSING,
							 count, run if run is not None else "?")
		with lock :
			node = cache.get(label)
		if node is None :
			node = core.text.Text(input, label, alignment=alignment, scale=scale)
			with lock :
				cache[label] = node
		counter.remember(node)
		return node

	return core.std.FrameEval(input, _pick, prop_src = [input])


def VPY_DEBUG_OVERLAY(input : vs.VideoNode, *, scale : typing.Optional[int] = None,
					  alignment : int = 9,
					  colors : typing.Optional[typing.Mapping[str, typing.Sequence[int]]] = None,
					  gpu : typing.Optional[bool] = None) -> vs.VideoNode :
	"""在帧右上角叠加调试文字：帧类型 / 切镜累计 / 节奏组，并给背景上色。

	读插件写在输出帧上的属性（`fg::markFrame` + `GPU_CADENCE`）：

	    `_DLSSGGenerated`  0 = 源帧，1 = 非源帧（插帧或 hold）
	    `_DLSSGFallback`   0 = 无回退（真正插帧），1 切镜 / 2 抑制 / 3 末帧 / 4 重复
	    `_DLSSGSceneCut`   该对是否被判为切镜
	    `_CadenceRun`      节奏组长度：1 = 不在组内，2/3 = 一拍二/一拍三

	第一行显示 `SRC` / `GEN` / `HOLD` / `DUP`：`GEN` 只给 fallback=0 的插帧，
	切镜/末帧/抑制的复制标 `HOLD`，旧内建去重的复制标 `DUP`。第二行显示
	`CUT{n}` 与 `RUN1/2/3`；`n` 是**上次 seek 后**切镜点的累计数量，正常逐帧播放
	时递增，输出帧号不连续（seek/跳帧）或后退时清零。缺属性时显示 `???` /
	`CUT?` / `RUN?`，不会抛错。

	`colors` 是可选 dict，键 `default` / `cut` / `run1` / `run2` / `run3`，
	值 RGB 0..255（每个键只影响自己的背景色，文字始终白色）：

	    default  绿色 (0, 255, 0)
	    cut      黄色 (255, 255, 0)   只在切镜点那一帧
	    run1     绿色 (0, 255, 0)
	    run2     黄色 (255, 255, 0)
	    run3     橙色 (255, 165, 0)

	同一帧多个状态时优先级 cut > run3 > run2 > run1 > default。例如：
	    VPY_DEBUG_OVERLAY(out, colors={"run3": (255, 0, 0)})

	`gpu` 可选：None 时取输入第一帧的 `gpu_resident` 自动判断；vpy 里已知驻留
	状态时显式传 `gpu=bool(Resident == 2)`，可以避免在构图阶段先求值第一帧。

	颜色实现：在黑色/GRAY 参考帧上画 `text.Text`，用 `Lut` 生成背景/文字 mask，
	再用 `MaskedMerge` 把彩色背景和白色文字合到输入上；GRAY mask 会让 YUV 的
	U/V 也按同一形状合并，避免只染 Y。GPU 上这些 filter 都支持 vnode，实测
	640x360 约 1.2 ms/帧；不下载帧，`Resident=2` 不打断驻留。

	状态节点按 `(类型, CUT 计数, RUN)` 缓存；每出现一个新的切镜计数会新建一组
	节点（调试专用）。`std.Text` 的内置字体只有 Latin-1，中文会画成乱码，所以
	标签用 ASCII。`scale=None` 按帧高自动选（1080p → 3，2160p → 6）；
	`alignment=9` 是右上角（VapourSynth 的 1..9 九宫格）。
	"""

	if not hasattr(core, "text") or not hasattr(core.text, "Text") :
		_warn("当前核心没有 text.Text，调试叠加已跳过")
		return input
	if input.height <= 0 :
		return input
	if scale is None :
		scale = max(2, min(6, int(round(input.height / 360.0))))
	scale = max(1, int(scale))

	fmt = input.format
	if fmt is None or fmt.sample_type != vs.INTEGER :
		_warn("调试叠加：非整数格式不支持背景色，只画文字")
		return _debug_plain_overlay(input, scale, alignment)
	bits = fmt.bits_per_sample
	gray_fmt = getattr(vs, "GRAY%d" % bits, None)
	if bits < 8 or gray_fmt is None :
		_warn("调试叠加：当前位深不支持背景色，只画文字")
		return _debug_plain_overlay(input, scale, alignment)
	nframes = input.num_frames
	if nframes <= 0 :
		_warn("调试叠加：帧数未知，背景色需要固定参考帧，只画文字")
		return _debug_plain_overlay(input, scale, alignment)

	if gpu is None :
		try :
			gpu = bool(input.get_frame(0).gpu_resident)
		except Exception :
			gpu = False
	else :
		gpu = bool(gpu)
	if gpu and not hasattr(core.std, "GPUUpload") :
		_warn("调试叠加：GPUUpload 不可用，只画文字")
		return _debug_plain_overlay(input, scale, alignment)

	maxv = (1 << bits) - 1
	neutral = 1 << (bits - 1)
	box_y = (16 * maxv) // 255
	text_y = (235 * maxv) // 255
	mid = (box_y + text_y) // 2

	if fmt.color_family == vs.YUV :
		black_color = [0, neutral, neutral]
	else :
		black_color = [0] * fmt.num_planes
	black_cpu = core.std.BlankClip(
		width=input.width, height=input.height, format=fmt,
		length=nframes, color=black_color)
	gray_cpu = core.std.BlankClip(
		width=input.width, height=input.height, format=gray_fmt,
		length=nframes, color=0)
	if gpu :
		black = core.std.GPUUpload(black_cpu)
		gray_black = core.std.GPUUpload(gray_cpu)
	else :
		black = black_cpu
		gray_black = gray_cpu

	cmap = dict(_DEBUG_COLORS)
	if colors is not None :
		if not hasattr(colors, "items") :
			_warn("调试叠加 colors 需要 dict：键 default/cut/run1/run2/run3，值 (R,G,B)")
		else :
			for key, value in colors.items() :
				if key not in cmap :
					_warn(f"调试叠加 colors 未知键 {key!r}，已忽略；可用：{', '.join(cmap)}")
					continue
				try :
					rgb = [int(item) for item in value]
				except (TypeError, ValueError) :
					_warn(f"调试叠加 colors[{key!r}] 需要 3 个 0..255 整数，已忽略")
					continue
				if len(rgb) != 3 :
					_warn(f"调试叠加 colors[{key!r}] 需要 3 个 0..255 整数，已忽略")
					continue
				cmap[key] = tuple(max(0, min(255, item)) for item in rgb)
	color_planes = {key: _debug_color_planes(value, fmt, bits)
					for key, value in cmap.items()}

	full = 1 << bits
	lut_box = [0] * full
	lut_box[1:mid + 1] = [maxv] * mid
	lut_text = [0] * full
	lut_text[mid + 1:] = [maxv] * (full - mid - 1)

	def _build(kind : str, count : int, run, color_key : str) -> vs.VideoNode :
		label = _debug_label(kind, count, run if run is not None else "?")
		text = core.text.Text(black, label, alignment=alignment, scale=scale)
		text_gray = core.text.Text(gray_black, label, alignment=alignment, scale=scale)
		box_mask = core.std.Lut(text_gray, lut=lut_box, planes=[0])
		text_mask = core.std.Lut(text_gray, lut=lut_text, planes=[0])

		c = color_planes[color_key]
		lut_y = list(range(full))
		for i in range(mid + 1) :
			lut_y[i] = c[0]
		colored = core.std.Lut(text, lut=lut_y, planes=[0])
		if fmt.color_family == vs.YUV :
			lut_u = list(range(full)); lut_u[neutral] = c[1]
			lut_v = list(range(full)); lut_v[neutral] = c[2]
			colored = core.std.Lut(colored, lut=lut_u, planes=[1])
			colored = core.std.Lut(colored, lut=lut_v, planes=[2])
		elif fmt.color_family == vs.RGB :
			lut_g = list(range(full))
			lut_b = list(range(full))
			for i in range(mid + 1) :
				lut_g[i] = c[1]
				lut_b[i] = c[2]
			colored = core.std.Lut(colored, lut=lut_g, planes=[1])
			colored = core.std.Lut(colored, lut=lut_b, planes=[2])

		out = core.std.MaskedMerge(input, colored, box_mask)
		out = core.std.MaskedMerge(out, text, text_mask)
		return out

	counter = _DebugCounter()
	cache = {}
	lock = threading.Lock()

	def _pick(n, f) :
		props = f.props if f is not None else None
		kind = _debug_kind(_debug_flag(props, "_DLSSGGenerated"),
						   _debug_int(props, "_DLSSGFallback"))
		cut_now = 1 if _debug_flag(props, "_DLSSGSceneCut") == 1 else 0
		run = _debug_int(props, "_CadenceRun")
		if run not in (1, 2, 3) :
			run = None
		count, cached, reuse = counter.update(n, cut_now)
		if reuse :
			return cached

		if cut_now :
			color_key = "cut"
		elif run == 3 :
			color_key = "run3"
		elif run == 2 :
			color_key = "run2"
		elif run == 1 :
			color_key = "run1"
		else :
			color_key = "default"

		kind_name = kind if kind is not None else _DEBUG_MISSING
		key = (kind_name, count, run, color_key)
		with lock :
			node = cache.get(key)
		if node is None :
			node = _build(kind_name, count, run, color_key)
			with lock :
				existing = cache.get(key)
				if existing is not None :
					node = existing
				else :
					cache[key] = node
		counter.remember(node)
		return node

	return core.std.FrameEval(input, _pick, prop_src = [input])

##################################################
## Vulkan 选卡：# 驻留链必须和补帧引擎落在同一张卡上（R82 / API 4.3）
##################################################

## sm86 代理把内核钩子只打进一张卡，并把选择记在自身日志的 selected_luid 里；
## 帧生成会话（D3D12/NGX）也跟着那张卡。Vulkan 默认「最强大设备」在两张同型号
## 卡之间按枚举顺序取，和代理卡（常是有显示器输出的那张）不一致时，驻留链的
## GPUUpload 会把帧放到另一张卡，插件随即报 different GPUs。所以这里按 LUID 对齐。

_VULKAN_LUID_KEY = "VS_VULKAN_LUID"
_vulkan_checked = False


def _vulkan_follow_host() -> bool:
	"""VS_VULKAN_FOLLOW_HOST=0 时退回旧的「最强大设备」选卡。

	默认开启：Vulkan 选到 mpv VO 正在用的那张卡（没给就不做任何事，仍是核心默认）。
	双卡机器上默认「最强大设备」与 VO/补帧卡不一致，GPUUpload 会把帧放错卡。
	"""

	return os.environ.get("VS_VULKAN_FOLLOW_HOST", "1") not in ("0", "false", "False", "")


def _host_vulkan_device():
	"""mpv 当前实际在用的卡：优先 `k7f_vpu`（mpv 侧 set_env 写的 VS_D3D11_DEVICE_*）。

	返回 ("uuid", 32 位十六进制小写) 或 ("luid", int) 或 None：
	  - mpv 侧调 apply 重建滤镜前把 VO 的卡写进环境（VS_D3D11_DEVICE_UUID / _LUID）；
	  - 没有 k7f_vpu 或没写（如 --no-config）时退回 MPV_VULKAN_DEVICE（手动给值）。
	"""

	try :
		from . import k7f_vpu
	except ImportError :
		## 打包脚本目录不在包的 python path 里时，按文件位置直接加载（容错，不打断构图）
		k7f_vpu = _load_script_module("k7f_vpu")
	parsed = k7f_vpu._host_vulkan_device() if k7f_vpu is not None else None
	if parsed is not None :
		return parsed
	raw = os.environ.get("MPV_VULKAN_DEVICE")
	if not raw:
		return None
	raw = raw.strip()
	try:
		if raw.startswith("0x") or raw.startswith("0X") or len(raw) <= 16:
			value = int(raw, 16)
			# 短值按 LUID 解析，交给下面的 CUDA 映射
			return ("luid", value) if len(raw.lstrip("0x0X")) <= 16 else ("uuid", "%032x" % value)
		return ("uuid", raw.lower())
	except ValueError:
		return None


def _load_script_module(name : str) :
	"""按文件名加载 k7sfunc 自带的辅助模块（`k7sfunc/scripts/`）。

	k7f_vpu 随 k7sfunc 包一起发布，mpv 侧只需 set_env、不需要它；vpy 侧在这里
	按包内相对路径加载，所以 k7sfunc 被装配到任意布局都能用。找不到返回 None。
	"""

	for root in (os.path.dirname(os.path.abspath(__file__)),
				 os.path.join(os.path.dirname(os.path.abspath(__file__)), "scripts")):
		path = os.path.join(root, name + ".py")
		if not os.path.isfile(path) :
			path = os.path.join(root, name.replace(".", "_") + ".py")
		if not os.path.isfile(path) :
			continue
		try :
			import importlib.util
			spec = importlib.util.spec_from_file_location("k7sfunc_" + name, path)
			if spec is None or spec.loader is None :
				continue
			module = importlib.util.module_from_spec(spec)
			spec.loader.exec_module(module)
			return module
		except Exception :
			continue
	return None


def _framegen_proxy_dir(engine : str, proxy_dir : str) -> str :
	"""引擎包目录（内含 dlssg_sm86 与 logs）：
	显式 proxy_dir 优先，否则按插件目录的常见布局往上找。"""

	if proxy_dir :
		return proxy_dir
	plugin_dir = os.environ.get("VDLSSG_PLUGIN_DIR") or ""
	candidates = []
	if plugin_dir :
		candidates.append(os.path.join(plugin_dir, engine))
	# 自动加载的包布局：插件在 Lib/site-packages/vapoursynth/plugins，
	# 引擎包在包根的 vs-plugins/<engine>（插件按相对路径找引擎，k7 这里照样能定位）
	if plugin_dir :
		root = os.path.abspath(os.path.join(plugin_dir, "..", "..", "..", ".."))
		candidates.append(os.path.join(root, "vs-plugins", engine))
	for candidate in candidates :
		try :
			if os.path.isdir(candidate) :
				return candidate
		except OSError :
			pass
	return ""


def _proxy_selected_luid(proxy_dir : str):
	"""读代理日志里最新的 install 记录，返回 selected_luid（int），没有就 None。

	日志只在进程退出时落盘，所以这里读到的是之前会话的记录；代理路由的卡在
	同一套适配器下是固定的，最新一条就是答案。读失败一律当作「没有」。
	"""

	if not proxy_dir :
		return None
	log_path = os.path.join(proxy_dir, "dlssg_sm86", "logs", "dlssg_sm86.log")
	try :
		size = os.path.getsize(log_path)
		with open(log_path, "rb") as handle :
			# 只扫尾部：新的 install 记录总在文件末尾
			handle.seek(max(0, size - 256 * 1024))
			text = handle.read().decode("utf-8", "ignore")
	except OSError :
		return None
	key = '"selected_luid":"0x'
	pos = text.rfind('"event":"install"')
	if pos < 0 :
		return None
	line_start = text.rfind("\n", 0, pos) + 1
	line_end = text.find("\n", pos)
	line = text[line_start : line_end if line_end >= 0 else len(text)]
	value = line.find(key)
	if value < 0 :
		return None
	digits = line[value + len(key) :]
	end = 0
	while end < len(digits) and digits[end] in "0123456789abcdefABCDEF" :
		end += 1
	try :
		return int(digits[:end], 16)
	except ValueError :
		return None


def _cuda_luid_to_uuid(luid : int):
	"""用 CUDA 运行时把 LUID 映射成设备 UUID（VS 的 vulkan_devices 只给 UUID）。

	CUDA 或显卡缺失时返回 None，调用方静默退回默认选卡。
	"""

	try :
		import ctypes
		cuda = ctypes.WinDLL("nvcuda.dll")
		cuda.cuInit(0)
		count = ctypes.c_int()
		if cuda.cuDeviceGetCount(ctypes.byref(count)) != 0 :
			return None
		for index in range(count.value) :
			dev = ctypes.c_int()
			if cuda.cuDeviceGet(ctypes.byref(dev), index) != 0 :
				continue
			raw = (ctypes.c_char * 8)()
			node = ctypes.c_uint()
			if cuda.cuDeviceGetLuid(raw, ctypes.byref(node), dev) != 0 :
				continue
			if int.from_bytes(raw.raw, "little") != luid :
				continue
			uuid = (ctypes.c_char * 16)()
			if cuda.cuDeviceGetUuid(uuid, dev) != 0 :
				return None
			return uuid.raw.hex()
	except Exception :
		return None
	return None


def _pin_vulkan_by_uuid(want_uuid : str, reason : str) -> bool :
	"""把核心的 Vulkan 设备定到 UUID 对应的那张卡；成功返回 True。"""

	try :
		devices = core.vulkan_devices
	except Exception as exc :
		_warn(f"Vulkan 选卡：列举设备失败：{exc}")
		return False
	for device in devices :
		if device.get("uuid", "").lower() == want_uuid.lower() :
			try :
				core.set_vulkan_device(int(device["index"]))
				_warn(f"Vulkan 选卡：{reason} → idx {device['index']}（{device.get('name', '?')}）")
				return True
			except Exception as exc :
				_warn(f"Vulkan 选卡失败（idx {device.get('index')}）：{exc}")
				return False
	_warn(f"Vulkan 选卡：枚举里没有 UUID {want_uuid} 对应的设备（{reason}），保持核心默认")
	return False


def _pin_vulkan_card(engine : str, proxy_dir : str) -> None :
	"""第一次 GPU 构图的设备定型点上，把 Vulkan 选到与宿主/补帧引擎同一张卡。

	选卡优先级（都是「跟随宿主」，只是宿主是谁不同）：
	  1. k7f_vpu / MPV_VULKAN_DEVICE：mpv 当前 VO 实际在用的卡（最贴合「跟随 mpv」）；
	  3. 代理日志的 selected_luid（mpv 侧通常没有 1/2 时才轮到它）；
	  4. 都没有就保持核心默认（单卡机器上本来就没有歧义）。

	只生效一次：核心的 Vulkan 设备一旦创建就不能再换，后续构图直接跳过。
	"""

	global _vulkan_checked
	if _vulkan_checked :
		return
	if not hasattr(core, "vulkan_devices") or not hasattr(core, "set_vulkan_device") :
		_vulkan_checked = True
		return
	_vulkan_checked = True
	if not _vulkan_follow_host() :
		return

	# 1) 宿主 VO 的卡
	host = _host_vulkan_device()
	if host is not None :
		kind, value = host
		if kind == "uuid" :
			if _pin_vulkan_by_uuid(value, "跟随 mpv VO（VS_D3D11_DEVICE_UUID）") :
				return
		else :
			want_uuid = _cuda_luid_to_uuid(value)
			if want_uuid is not None :
				if _pin_vulkan_by_uuid(want_uuid, f"跟随 mpv VO（VS_D3D11_DEVICE_LUID {hex(value)}）") :
					return

	# 2) 手工/代理记录（LUID）
	target = None
	explicit = os.environ.get(_VULKAN_LUID_KEY)
	if explicit :
		try :
			target = int(explicit, 0)
		except ValueError :
			_warn(f"{_VULKAN_LUID_KEY}={explicit!r} 不是合法 LUID，改读代理日志")
	if target is None :
		target = _proxy_selected_luid(proxy_dir)
	if target is None :
		index_text = os.environ.get("VS_VULKAN_DEVICE")
		if index_text is not None :
			try :
				core.set_vulkan_device(int(index_text))
				_warn(f"Vulkan 设备按序号 {index_text} 选定（宿主/代理都没给卡）")
			except Exception as exc :
				_warn(f"按序号选 Vulkan 设备失败：{exc}")
		return

	want_uuid = _cuda_luid_to_uuid(target)
	if want_uuid is None :
		# 旧记录（例如重启前写入的）里的 LUID 可能已经对不上当前适配器集合：
		# 换设备/改启动配置都会重新分配 LUID。别盲目按陈旧记录选卡，交给核心默认。
		_warn(f"Vulkan 选卡：CUDA 里找不到 LUID {hex(target)}（代理日志可能是旧记录），"
			  "保持核心默认；可设 VS_VULKAN_LUID 指定正确的那张卡")
		return
	_pin_vulkan_by_uuid(want_uuid, f"跟随补帧引擎（代理 LUID {hex(target)}）")


##################################################
## GPU 驻留：# 链头一次上传、链尾按需回读（R82 / API 4.3）
##################################################

## R82 的 GPU 上传函数名（小写 l；拼成 GPUUpLoad 会 hasattr 失败）
_GPU_UPLOAD = "GPU" + "Upload"
_GPU_DOWNLOAD = "GPUDownload"


class VPY_GPU_CHAIN :
	"""一条 vpy 链的驻留控制器：`head()` 上传一次，`tail()` 按开关回读一次。

	Resident 语义（MEMC/MIX 脚本的 `Resident` 选项）：
	    0 = 旧行为，不插任何节点
	    1 = 链头 GPU 上传函数 + 链尾 `std.GPUDownload`
	    2 = 链头 GPU 上传函数，链尾不回读（输出 GPU 帧，给 interop mpv /
	        vsxexport 这类能接 GPU 帧的宿主）

	叠层（超分 + 插帧 + aji）只在整条链的头尾各做一次；中间各段由
	`FRAMEGEN_VPY(..., stack=True)` / `AJI_VPY(..., stack=True)` 只把
	`resident=2` 传给插件，绝不逐段上下载。

	核心没有 GPU 上传函数（R74 / API 4.2）时整链退回旧行为（resident=0），
	只提示一次，不让用户拿到半残的链路。
	"""

	def __init__(self, resident : int = 0) :
		self.resident = int(resident or 0)
		if self.resident not in (0, 1, 2) :
			raise vs.Error(f"Resident 只接受 0/1/2，收到 {resident!r}")
		if self.resident and not hasattr(core.std, _GPU_UPLOAD) :
			_warn("当前核心没有 GPU 上传函数（需要 R82 / API 4.3），Resident 已退回旧行为（0）")
			self.resident = 0
		if self.resident == 2 :
			_warn("Resident=2 保留 GPU 帧输出：宿主必须能接收 GPU 帧（interop mpv + vsxexport）；"
				  "普通 vf_vapoursynth 会在边界隐式回读或报错")

	def head(self, clip, engine : str = "", proxy_dir : str = "") :
		"""链头：一次上传。已是 GPU 帧时核心按原样透传（重复上传是 no-op）。

		第一次上传前把 Vulkan 选到补帧引擎那张卡（见 `_pin_vulkan_card`）；
		多卡机器上不这样做，GPUUpload 会把帧放到核心默认的「最强大设备」，
		而补帧会话在代理卡上，插件随即以 different GPUs 拒绝。
		"""

		if not self.resident :
			return clip
		_pin_vulkan_card(engine, proxy_dir)
		return getattr(core.std, _GPU_UPLOAD)(clip)

	def tail(self, clip) :
		"""链尾：Resident=1 时回读成 CPU 帧；Resident=2 原样交给宿主。"""

		if self.resident != 1 :
			return clip
		if not hasattr(core.std, _GPU_DOWNLOAD) :
			_warn("当前核心没有 std.GPUDownload，Resident=1 无法回读，已按 Resident=2 输出 GPU 帧")
			return clip
		return getattr(core.std, _GPU_DOWNLOAD)(clip)

	def disable(self, clip, reason) :
		"""插件不支持 GPU 驻留时整链退回旧行为：回读当前段并关掉后续层的 resident。"""

		if self.resident :
			_warn(reason)
		self.resident = 0
		if hasattr(core.std, _GPU_DOWNLOAD) and _gpu_frame(clip) :
			return getattr(core.std, _GPU_DOWNLOAD)(clip)
		return clip


def _gpu_frame(clip) :
	"""剪辑当前是否 GPU 帧；取帧失败时按 CPU 处理（只在退化路径上调用）。"""

	try :
		return bool(getattr(clip.get_frame(0), "gpu_resident", False))
	except Exception :
		return False


def _plugin_params(core, plugin_info) :
	"""从已加载滤镜的 signature 读参数名，用来判断旧 DLL 有没有 resident。"""

	namespace = (plugin_info or {}).get("namespace")
	func = (plugin_info or {}).get("func")
	if not namespace or not func :
		return set()
	try :
		signature = getattr(getattr(core, namespace), func).signature
	except Exception :
		return set()
	return {part.split(":")[0] for part in signature.split(";") if part}


##################################################
## 帧生成 vpy 宿主
##################################################

## H.273 矩阵值 → resize 的 matrix_s 名。RGB 源转回 YUV 时按源声明走：
## HDR10 是 BT.2020，硬套 709 会让颜色整体偏掉（色度矩阵不一致，不是简单的亮度偏移）。
## 实现已移到 _internal（YUV→RGBS 也要用）；本模块从那里导入同名函数。



def _dll_version(path) :
	"""读 DLL 的 VERSIONINFO（优先 ProductVersion），取不到返回 None。

	VS 插件跑起来后只能拿到注册时写的 `PluginVersion`（vdlssg 一直写 0.1），
	真正和发行包对得上的是文件版本资源，所以顺手读一下。
	"""

	if not path or not os.path.isfile(path) :
		return None
	try :
		import ctypes
		from ctypes import wintypes
	except Exception :
		return None

	class _Fixed(ctypes.Structure) :
		_fields_ = [(name, ctypes.c_uint32) for name in (
			"dwSignature", "dwStrucVersion", "dwFileVersionMS", "dwFileVersionLS",
			"dwProductVersionMS", "dwProductVersionLS", "dwFileFlagsMask", "dwFileFlags",
			"dwFileOS", "dwFileType", "dwFileSubtype", "dwFileDateMS", "dwFileDateLS",
		)]

	version = ctypes.windll.version
	size = version.GetFileVersionInfoSizeW(str(path), None)
	if not size :
		return None
	buf = ctypes.create_string_buffer(size)
	if not version.GetFileVersionInfoW(str(path), 0, size, buf) :
		return None
	ptr = ctypes.c_void_p()
	length = wintypes.UINT()
	if not version.VerQueryValueW(buf, "\\", ctypes.byref(ptr), ctypes.byref(length)) :
		return None
	if not ptr.value :
		return None
	fixed = _Fixed.from_address(ptr.value)
	ms = fixed.dwProductVersionMS or fixed.dwFileVersionMS
	ls = fixed.dwProductVersionLS or fixed.dwFileVersionLS
	return "%d.%d.%d.%d" % (ms >> 16, ms & 0xFFFF, ls >> 16, ls & 0xFFFF)


def VPY_PLUGIN_INFO(core, engine : str, func : str = "FrameGen", path = None) -> dict :
	"""读插件的标识、版本与函数签名里的参数名。

	同一个插件名的不同构建接受的参数并不一样（`duplicate_threshold` 是后加的），
	按签名过滤参数比按版本号猜可靠；版本号写进报告，方便用户报问题时对上号。
	"""
	info = {"namespace" : engine, "func" : func}
	try :
		plugin = getattr(core, engine)
		declared = getattr(plugin, func)
	except Exception :
		return info
	identifier = getattr(plugin, "identifier", None)
	if identifier :
		info["identifier"] = str(identifier)
	version = getattr(plugin, "version", None)
	if version is not None :
		try :
			info["version"] = "%d.%d" % (int(version.major), int(version.minor))
		except Exception :
			info["version"] = str(version)
	file_version = _dll_version(path)
	if file_version and file_version != info.get("version") :
		info["file_version"] = file_version
	params = []
	for part in str(getattr(declared, "signature", "") or "").split(";") :
		name = part.split(":", 1)[0].strip()
		if name and name not in ("clip", "vnode") :
			params.append(name)
	if params :
		info["params"] = params
	return info


def _framegen_call(core, engine : str, src : vs.VideoNode, args : dict) :
	"""建 vs-framegen 的 FrameGen 节点。

	`duplicate_threshold` 与 `resident` 都是插件后加的参数（旧 DLL 没有），
	而 vpy 侧没法按版本号判断。插件不认这些参数时会在构建期直接抛错，
	去掉它重试一次即可让新旧插件都能跑；其它错误照原样抛。
	"""
	fn = getattr(core, engine).FrameGen
	rest = dict(args)
	for _ in range(3) :
		try :
			return fn(src, **rest)
		except vs.Error as exc :
			text = str(exc)
			# 只处理“参数不认识”，别把插件的运行期报错（如 needs a GPU resident clip）也吞掉
			dropped = next((key for key in ("duplicate_threshold", "resident")
							if key in rest and "unknown" in text.lower() and key in text), None)
			if not dropped :
				raise
			if dropped == "resident" :
				_warn(f"{engine} 插件不认 resident，已去掉该参数重建（GPU 驻留不生效，这一段退回 CPU 路径）")
			else :
				_warn(f"{engine} 插件不认 duplicate_threshold，已去掉该参数重建（重复帧阈值不生效）")
			del rest[dropped]
	raise AssertionError("unreachable")


_FRAMEGEN_WARNED = set()

def _warn_unsupported(engine : str, plugin_info : dict, dropped : list) -> None :
	"""提示一次"插件不支持这个参数"：否则面板上的设置会被静默忽略。"""

	tag = (engine, tuple(dropped))
	if tag in _FRAMEGEN_WARNED :
		return
	_FRAMEGEN_WARNED.add(tag)
	version = plugin_info.get("version") or "?"
	print(f"[k7sfunc] {engine} 插件 {version} 不支持参数 {', '.join(dropped)}，已忽略",
		  file=sys.stderr)


@_report_errors
def FRAMEGEN_VPY(
	input : vs.VideoNode,
	script_file,
	*,
	engine : str,
	fps_in,
	user_data = None,
	multi : int = 2,
	mode : int = 1,
	scene : float = 0.12,
	# 0–1；1.0 = 全部判重复（跳过测量与引擎，只做帧率扩展），0 = 关闭检测
	duplicate : float = 0.005,
	# 0–1；一拍二/三的判重阈值，>0 时启用组调度（会关闭 duplicate 的整组复制）
	cadence : float = 0.005,
	force8bit : bool = False,
	camera : int = 0,
	preset : typing.Optional[str] = None,
	# DLSS 超分上限：1080（= h:1080）/ h:1080 / w:1920 / h:1080,w:1920 / 2x / dlaa；multi=1 表示只超分不插帧
	sr : typing.Optional[str] = None,
	# 1（默认）= 先补帧再超分；0 = 先超分再补帧（补帧在目标尺寸）
	sr_order : int = 1,
	# DLSS 锐化（-1..1），只在 sr 生效时可用：有目标时叠加在超分结果上，无目标时就是 DLAA
	sr_sharpness : float = 0.0,
	# 超分预设：K（默认，DLSS 4.5 原厂）/ M（INT8 精度档）/ L（INT8 性能档）；
	# 大小写不敏感。会话级设置，不给 sr 也能先写，等真正超分 / DLAA 时才生效
	sr_preset : str = "K",
	model : typing.Optional[str] = None,
	ensemble : bool = False,
	backend : str = "auto",
	pre_h : int = 0,
	gpu : typing.Optional[int] = None,
	# GPU 驻留：0 旧行为 / 1 链头 GPU 上传 + 链尾 GPUDownload / 2 链头 GPU 上传、链尾不回读
	resident : int = 0,
	# 叠层内部使用：True = 链头/链尾已由脚本的 VPY_GPU_CHAIN 处理，这一段只传插件参数
	stack : bool = False,
	proxy_dir : str = "",
	log : bool = False,
	stats : bool = False,
	publish : bool = True,
) -> vs.VideoNode :
	"""vs-framegen 系列的 vpy 主流程：参数解析 + 插件定位 + 补帧 + 上行报告。

	`publish=False` 时不写 sidecar（供 `MIX_AJI` 这类多阶段脚本最后统一上报）。

	`resident` 是链级开关（见 `VPY_GPU_CHAIN`）：单引擎脚本直接用 0/1/2；
	叠层脚本先用 `VPY_GPU_CHAIN` 做一次链头，再对每一层传 `stack=True`，
	这样头尾各一次、与层数无关。

	vpy 里只需要写用户选项，然后：

		out = k7f.FRAMEGEN_VPY(
			video_in, __file__, engine="vdlssg", fps_in=container_fps,
			user_data=globals().get("user_data"),
			multi=Multi, scene=Scene, preset=Preset, pre_h=Pre_H, gpu=Gpu,
			resident=Resident,
		)

	与 `DLSSG_NV` 等模块算子的区别：这里面向 mpv，YUV 源直接交给插件
	（矩阵/范围/色度位置从帧属性读），只有 RGB 源才转回 mpv 能收的 10bit YUV。
	"""

	if engine not in FRAMEGEN_VPY_OPTIONS :
		raise vs.Error(f"FRAMEGEN_VPY: 不认识的引擎 {engine!r}")

	# aji 的宿主与插件加载都在 mod_aji；lazy 导入避免模块环
	if engine == "vaji" :
		from .mod_aji import RIFE_AJI as _RIFE_AJI, _aji_load_plugin

	values = _resolve_framegen_values(engine, user_data, {
		"multi" : multi, "mode" : mode, "scene" : scene, "duplicate" : duplicate, "cadence" : cadence,
		"force8bit" : bool(force8bit),
		"camera" : camera,
		"preset" : preset, "sr" : sr, "sr_order" : sr_order, "sr_sharpness" : sr_sharpness,
		"sr_preset" : sr_preset,
		"model" : model, "ensemble" : bool(ensemble),
		"backend" : backend,
		"pre_h" : pre_h, "gpu" : gpu, "log" : bool(log),
		"resident" : resident,
		"stats" : bool(stats),
		"proxy_dir" : proxy_dir,
	})
	# aji 的缺省档：没写就用 4.14，与旧脚本一致
	if engine == "vaji" and not values.get("model") :
		values["model"] = "4.14"
	# 超分只有 DLSS 支持；multi=1 是"只超分不插帧"，必须配合 sr（与插件侧校验一致）
	if values.get("sr") :
		if engine != "vdlssg" :
			raise vs.Error(f"FRAMEGEN_VPY: sr 只有 DLSS（vdlssg）支持，{engine} 没有超分")
	else :
		values["sr"] = ""
	if values.get("sr_sharpness") :
		if not values.get("sr") :
			raise vs.Error("FRAMEGEN_VPY: sr_sharpness 需要同时给 sr（sharpness 只在超分/DLAA 里生效）")
		values["sr_sharpness"] = float(values["sr_sharpness"])
	if engine == "vdlssg" and values["multi"] == 1 and not values["sr"] :
		raise vs.Error("FRAMEGEN_VPY: multi=1 是“只超分不插帧”，需要同时给 sr（如 sr=1080、sr=dlaa）")
	# 只给 sr、没给 multi 时按只超分处理（与插件 applySrOnlyDefault 一致）；
	# 快照 user_data 里有没有写 multi，用户显式写的值优先。
	if engine == "vdlssg" and values.get("sr") and _user_multi_absent(user_data) :
		values["multi"] = 1
	_bind_values(values)
	# 链级驻留：核心不支持时这里会把 resident 折回 0 并提示一次
	chain = VPY_GPU_CHAIN(values["resident"])
	values["resident"] = chain.resident
	_stage_mark("resolve")
	# 加载/重载日志：与原生滤镜的 create 日志对齐，不受 log 开关控制
	_announce_build(script_file, _FRAMEGEN_TITLES.get(engine, engine), engine)

	# 埋点：log 往 stderr 打、stats 往 JSON 写（OSD 常驻行用）；两者都关时什么都不建
	debug = bool(values["log"])
	stats_on = bool(values["stats"])
	stages = _vpy_debug.Stages() if (debug or stats_on) else None
	if stages :
		stages.mark("resolve")

	# 容器帧率缺失时退回 clip.fps；两者都没有才会走 AssumeFPS 的 0 帧率
	fps = float(fps_in) if fps_in and float(fps_in) > 1.0 else input.fps

	clip = input
	# 链头一次上传：pre_h/超分/插件全部在显存里跑；叠层时由脚本的 chain.head 负责
	if not stack :
		clip = chain.head(clip, engine, _framegen_proxy_dir(engine, values.get("proxy_dir") or ""))
	if values["pre_h"] and clip.height > values["pre_h"] :
		_width = int(round(clip.width * values["pre_h"] / clip.height / 2.0)) * 2
		clip = core.resize.Bicubic(clip, width=_width, height=values["pre_h"])
	# 超分目标按预缩后的尺寸折算：2x 指最终交付尺寸相对实际送进插帧的源。
	# 目标不大于源（或写了 dlaa）时 sr_dlaa=True：只在源尺寸上跑 SR，只有锐化生效。
	#   - 显式 `dlaa`：用户要的就是 DLAA，照常下发，由插件按 multi 决定能否真的跑
	#     （当前构建 multi>1 时插件会禁用并打 warning）；
	#   - `sr` 写了目标但折算不出放大（源已经是 1080p、写了 1080）：自动退回 DLAA，
	#     只保留锐化，而不是让一个过期的菜单值把整条链打断。
	# sr_target 始终送折算后的绝对尺寸，插件不做二次推测。
	sr_target = ""
	sr_dlaa = False
	if values.get("sr") :
		sr_target = FRAMEGEN_SR_SIZE(values["sr"], clip.width, clip.height, "FRAMEGEN_VPY")
		sr_dlaa = not sr_target
		values["sr"] = sr_target or "dlaa"
	if stages :
		stages.mark("resize")

	_stage_mark("load")
	plugin_path = None
	if engine != "vaji" :
		plugin_path = VPY_LOAD_PLUGIN(engine, script_file, _FRAMEGEN_SCRIPT_LABELS[engine])
	else :
		_aji_load_plugin()
	if stages :
		stages.mark("load")

	_stage_mark("prep")
	## 插件直接吃平面 YUV，省掉进出两趟全分辨率转换；RGB 只把 8/16bit 提到 RGBS。
	## SR 例外：DLSS 超分只收 RGBS（sr_session.cpp），开了 sr 就必须先把 YUV 转过去，
	## 输出在下面统一转回 10bit YUV。
	yuv_in = clip.format.color_family != vs.RGB
	if sr_dlaa or sr_target :
		yuv_in = False
		if clip.format.sample_type == vs.FLOAT and clip.format.bits_per_sample == 32 :
			src = clip
		else :
			src = _resize_rgbs(clip)
	elif yuv_in :
		src = clip
	elif clip.format.sample_type == vs.FLOAT and clip.format.bits_per_sample == 32 :
		src = clip
	else :
		src = _resize_rgbs(clip)
	if stages :
		stages.mark("prep")

	args = {"multi" : values["multi"], "scene_threshold" : values["scene"],
			"duplicate_threshold" : values["duplicate"],
			"cadence_threshold" : values["cadence"],
			"log" : 1 if values["log"] else 0}
	for key in _FRAMEGEN_PLUGIN_ARGS[engine] :
		# camera/mode 的 0 是合法取值，不能按真假丢；其余键是"有值才传"
		if key in ("camera", "mode") or values[key] :
			args[key] = values[key]
	if values["gpu"] is not None :
		args["gpu"] = values["gpu"]
	if values["force8bit"] :
		args["force8bit"] = 1
	# 驻留时切镜/节奏检测由 k7 的 GPU 公用函数完成，插件只读帧属性：
	# 阈值传过去也只会触发插件 warning，直接不发。
	if chain.resident :
		for key in ("scene_threshold", "duplicate_threshold", "cadence_threshold") :
			args.pop(key, None)
	if values.get("sr") :
		if sr_target :
			args["sr"] = sr_target
		elif sr_dlaa :
			args["sr"] = "dlaa"
		# multi=1 没有插帧，插件不接受 sr_order（readSuperResolution 会报错）
		if values["multi"] > 1 :
			args["sr_order"] = int(values["sr_order"])
		if values.get("sr_sharpness") :
			args["sr_sharpness"] = float(values["sr_sharpness"])
		# 预设跟着 sr 一起下发：插件在装载代理前把它写进引擎包 ini，用完回滚。
		# 缺省/空值不发：插件自己的缺省就是 K，少一个参数少一次会话参数比对
		if str(values.get("sr_preset") or "").strip().lower() not in ("", "k") :
			args["sr_preset"] = values["sr_preset"]

	# 只传插件签名里真有的参数：老构建没有 duplicate_threshold / force8bit，新构建才有
	plugin_info = VPY_PLUGIN_INFO(core, engine, path=plugin_path) if engine != "vaji" else None
	declared = _plugin_params(core, plugin_info) if plugin_info else set()
	if declared :
		# 默认值不算"用户要求"：duplicate 保持 0.005、force8bit 关时静默丢弃
		asked = [key for key in args if key not in declared and
				 ((key == "duplicate_threshold" and values["duplicate"] != 0.005) or
				  (key == "force8bit" and values["force8bit"]) or
				  key in ("sr", "sr_order", "sr_sharpness", "sr_preset"))]
		if asked :
			_warn_unsupported(engine, plugin_info, asked)
		args = {key : value for key, value in args.items() if key in declared}

	# 链头已在显存上：这一段要求插件也走 GPU（resident=2），段间不再上下载。
	# 旧 DLL 没有 resident 时按签名挡住，回读这一段并提示一次“退回 CPU”。
	if chain.resident :
		if declared and "resident" not in declared :
			src = chain.disable(
				src, "插件 %s 没有 resident 参数（旧 DLL），这一段退回 CPU 路径（GPU 驻留不生效）" % engine)
		else :
			args["resident"] = 2

	# 明细块：dll/代理/输入格式/实际参数，等插件与参数都确定后再打，避免半途信息
	# 首帧色彩在真实求帧时才补一行（_color_probe），init 阶段取帧会被 mpv 拒绝。
	# GPU 驻留段不能套 ModifyFrame：它对显存帧会做 CPU 拷贝，实测会让首帧错乱。
	if not chain.resident :
		src = _color_probe(src)
	_announce_engine(engine, plugin_path, plugin_info, src, input, values)

	# 建节点包含引擎/代理初始化与首帧预热，是构图耗时的大头
	_stage_mark("framegen")
	if engine == "vaji" :
		# aji 不走 vs-framegen 的 FrameGen：conf/模型/后端都在 mod_aji 里拼。
		# 切镜走 aji 自己的阈值检测（sc_mode=0）；阈值 0 视为关闭，给 1.0。
		_threshold = values["scene"] if values["scene"] > 0 else 1.0
		fg = _RIFE_AJI(
			input=src,
			model=values["model"],
			ensemble=bool(values["ensemble"]),
			fps_in=fps,
			fps_num=values["multi"],
			fps_den=1,
			sc_mode=0,
			scene_threshold=_threshold,
			gpu=values["gpu"] if values["gpu"] is not None else 0,
			backend=values["backend"],
			resident=2 if chain.resident else 0,
		)
	else :
		try :
			fg = _framegen_call(core, engine, src, args)
		except vs.Error as exc :
			# 声明了 resident 但构建时没编 GPU 路径（如 vvfg_cpu.dll）：回读这一段后退回 CPU
			text = str(exc)
			if chain.resident and ("GPU-resident" in text or "resident=2" in text) :
				src = chain.disable(
					src, "插件 %s 声明了 resident 但没有 GPU 路径（旧/CPU 构建），这一段退回 CPU 路径" % engine)
				args.pop("resident", None)
				fg = _framegen_call(core, engine, src, args)
			else :
				raise
	if stages :
		stages.mark("framegen")

	## 输出格式与输入相同：YUV 源原样交给 mpv；只有 RGB 源才转回 10bit YUV。
	## RGB 帧上残留 _Matrix（插件复制来的源属性）会让 Bilinear 报 1026，先剥掉。
	out = fg if yuv_in else core.resize.Bilinear(
		_strip_color(fg), format=vs.YUV420P10, matrix_s=_framegen_matrix_s(input))

	## 插件已把输出帧率乘以 multi，并逐帧写好 _Duration/_AbsoluteTime；只有源没有帧率时才兜底
	if not out.fps_num or not out.fps_den :
		out = core.std.AssumeFPS(
			out,
			fpsnum=int(round(fps * values["multi"] * 1e6)),
			fpsden=1000000,
		)
	# 链尾一次回读：Resident=1 转回 CPU；Resident=2 原样交给能接 GPU 的宿主
	if not stack :
		out = chain.tail(out)
	if stages :
		stages.mark("fps")

	# 引擎已建好：确认真实的输出规格与倍数（相当于原生滤镜的 bridge ABI 行）
	_announce_ready(out, values["multi"])

	_stage_mark("publish")
	if publish :
		_publish_framegen(script_file, engine, values, fps, input, out, plugin_info=plugin_info)
	if stages :
		stages.mark("publish")

	if stages :
		_stage_mark("probe")
		if debug :
			_vpy_debug.dbg(_debug_config(engine, values, fps, input, out, plugin_info))
		# 逐帧探针：请求/就绪时间、单帧延迟、在飞帧数、线程号（见 _vpy_debug）
		writer = None
		if stats_on :
			writer = _make_stats_writer(script_file, engine, values, fps, input, out, stages)
		out = _vpy_debug.attach_frame_probe(core, out, tag = engine, on_ready = writer)
		stages.mark("probe")
		if debug :
			_vpy_debug.dbg(f"stage {stages.report()}")
		if writer :
			writer(None)      # 构图完成后先写一份，OSD 打开不必等第一帧

	return out


def _debug_config(engine : str, values : dict, fps, video_in, out,
		plugin_info = None) -> str :
	"""调试模式下的一行构图摘要：实际参数 + 进出尺寸/帧率，方便和跑分表对齐。"""

	params = " ".join(
		f"{key}={values[key]}" for key in FRAMEGEN_VPY_OPTIONS[engine]
		if key not in ("log", "stats")
	)
	in_info = VPY_CLIP_INFO(video_in, fps = fps) or {}
	out_info = VPY_CLIP_INFO(out) or {}
	line = (f"config {params} in={in_info.get('w')}x{in_info.get('h')}"
		f"@{in_info.get('fps')} out={out_info.get('w')}x{out_info.get('h')}"
		f"@{out_info.get('fps')}")
	if plugin_info and plugin_info.get("version") :
		line += f" plugin={plugin_info['version']}"
	return line

def _publish_framegen(script_file, engine : str, values : dict, fps, video_in, out,
		plugin_info = None) -> None :
	"""按引擎拼 OSD 摘要与参数字段，写 sidecar；失败不影响播放。"""

	keys = FRAMEGEN_VPY_OPTIONS[engine]
	# FSR4 固定 2×，摘要里写死（与旧脚本文案一致）；multi=1 是只超分不插帧
	if engine == "vfsr4" :
		label = "2×（固定）"
	elif values["multi"] == 1 :
		label = "仅超分"
	else :
		label = "%d×" % values["multi"]
	# VFG 的模型档位直接写进摘要：换档是用户当场改的，OSD 上要能看见
	if "mode" in keys :
		label += " · 档位 %s" % _FRAMEGEN_MODE_LABELS.get(values["mode"], values["mode"])
	# aji 的模型号与推理后端也写进摘要（换模型要重建滤镜，OSD 上必须能确认）
	if "model" in keys :
		label += " · %s" % values["model"]
	if "ensemble" in keys and values["ensemble"] :
		label += " · ensemble"
	if "backend" in keys and values.get("backend") not in (None, "", "auto") :
		label += " · %s" % values["backend"]

	if "preset" in keys :
		summary = "%s · 预设 %s · 切镜 %g" % (label, values["preset"], values["scene"])
	else :
		summary = "%s · 切镜 %g" % (label, values["scene"])
	if "camera" in keys and values["camera"] :
		summary += " · 相机 %d" % values["camera"]
	if values["pre_h"] :
		summary += " · 预缩 %dp" % values["pre_h"]
	if values.get("sr") :
		summary += " · 超分 %s" % values["sr"]
		if values["multi"] > 1 and values.get("sr_order") :
			summary += ("（先超分后插帧）" if not values["sr_order"] else "（先插帧后超分）")
		if values.get("sr_sharpness") :
			summary += " · 锐化 %g" % values["sr_sharpness"]
		# 预设 K 是缺省档，只有换到 M/L 才写进摘要（OSD 一行放不下，默认值不必占位）
		preset_letter = str(values.get("sr_preset") or "K").upper()
		if preset_letter != "K" :
			summary += " · 预设 %s" % preset_letter

	params = {"multi" : values["multi"], "scene" : values["scene"]}
	if "mode" in keys :
		params["mode"] = values["mode"]
	if "preset" in keys :
		params["preset"] = values["preset"]
	if "sr" in keys and values.get("sr") :
		params["sr"] = values["sr"]
		params["sr_order"] = values["sr_order"]
		if values.get("sr_sharpness") :
			params["sr_sharpness"] = values["sr_sharpness"]
		preset_letter = str(values.get("sr_preset") or "K").upper()
		if preset_letter != "K" :
			params["sr_preset"] = preset_letter
	if "camera" in keys :
		params["camera"] = values["camera"]
	if "force8bit" in keys :
		params["force8bit"] = values["force8bit"]
	if "model" in keys :
		# sidecar 用对外键名，面板直接把它当 user_data 的键
		params["rife_model"] = values["model"]
	if "ensemble" in keys :
		params["ensemble"] = values["ensemble"]
	if "backend" in keys :
		params["backend"] = values["backend"]
	params["device"] = "auto" if values["gpu"] is None else values["gpu"]
	params["pre_h"] = values["pre_h"]
	params["log"] = values["log"]
	params["stats"] = values["stats"]

	VPY_PUBLISH(
		script_file,
		title=_FRAMEGEN_TITLES[engine],
		engine=engine,
		params=params,
		summary=summary,
		in_info=VPY_CLIP_INFO(video_in, fps=fps),
		out_info=VPY_CLIP_INFO(out),
		**({"plugin" : plugin_info} if plugin_info else {}),
	)

def _make_stats_writer(script_file, engine : str, values : dict, fps, video_in, out, stages) :
	"""构造耗时写入器：`live` 为 None 时只落构图阶段，否则带上逐帧统计。

	mpv 侧 k7f_vpypar.lua 以 1s 间隔读这个文件，画在 OSC 上方；
	写失败只影响那一行显示，不影响播放（`_write_atomic` 会提示一次）。
	"""

	path = VPY_STATS_PATH(script_file)
	meta = {
		"v" : SCHEMA_VERSION,
		"script" : os.path.basename(os.fspath(script_file)),
		"engine" : engine,
		"title" : _FRAMEGEN_TITLES.get(engine, engine),
		"pid" : os.getpid(),
		"multi" : values.get("multi"),
		"input" : VPY_CLIP_INFO(video_in, fps = fps),
		"output" : VPY_CLIP_INFO(out),
	}
	# 帧回调在 VS 的工作线程上，节流状态用普通闭包变量即可（同一进程内单写者）
	last = [0.0]

	def write(live) :
		now = time.perf_counter()
		if live is not None and now - last[0] < STATS_INTERVAL :
			return
		last[0] = now

		payload = dict(meta)
		payload["ts"] = round(time.time(), 3)
		if stages is not None :
			payload["stages"] = stages.snapshot()
		if live is not None :
			payload["live"] = live

		try :
			text = json.dumps(payload, ensure_ascii = False, separators = (",", ":"))
		except Exception :
			return              # 统计文件丢了无所谓，绝不能影响播放
		_write_atomic(path, text)

	return write


##################################################
## 超分 / 时序（aji）vpy 宿主
##################################################

## 这两层都是 1 帧进 1 帧出：超分只改尺寸，时序只改像素
## （时序链内部会自己向前后要多帧，vpy 侧不用管）
AJI_VPY_OPTIONS = {
	"vaji_upscale" : ("model", "backend", "gpu", "resident", "log", "stats"),
	"vaji_tfix" : ("model", "scene", "before_upscale", "backend", "gpu", "resident", "log", "stats"),
}

## 面板没写模型时的缺省档位（短名表见 mod_aji._AJI_UPSCALE_MODELS / _AJI_TEMPORAL_MODELS）
_AJI_VPY_DEFAULTS = {
	"vaji_upscale" : {"model" : "hd_perf"},
	"vaji_tfix" : {"model" : "s1"},
}

def _resolve_aji_values(engine : str, user_data, literal : dict) -> dict :
	"""与 `_resolve_framegen_values` 同一套优先级（字面量 < 环境变量 < user_data）。

	区别只是没有 multi，所以不需要按引擎取倍率上下界。
	"""

	values = dict(literal)
	ud = _normalize_ud(VPY_PARSE_USER_DATA(user_data))

	# 叠加脚本（MIX_AJI.vpy）用带层前缀的键，单层脚本用短键
	if engine == "vaji_upscale" and "model_upscale" in ud :
		ud["model"] = ud["model_upscale"]
	if engine == "vaji_tfix" :
		if "model_tfix" in ud :
			ud["model"] = ud["model_tfix"]
		if "tfix_scene" in ud :
			ud["scene"] = ud["tfix_scene"]

	for key in AJI_VPY_OPTIONS[engine] :
		cast, lo, hi = _FRAMEGEN_VALUE_SPECS[key]

		raw_env = os.environ.get(f"{engine.upper()}_{key.upper()}")
		if raw_env :
			if key == "log" :
				values[key] = True
			else :
				value = _coerce(key, raw_env, cast)
				if value is not _INVALID :
					values[key] = value

		# OSD 是用户当场的选择，优先级最高
		if key in ud :
			value = _coerce(key, ud[key], cast)
			if value is not _INVALID :
				values[key] = value

	# 数值键统一钳一次：超界只收窄，不让插件在求值阶段报错
	for key in AJI_VPY_OPTIONS[engine] :
		value = values.get(key)
		if not isinstance(value, (int, float)) or isinstance(value, bool) :
			continue
		cast, lo, hi = _FRAMEGEN_VALUE_SPECS[key]
		if lo is not None and value < lo :
			values[key] = lo
		if hi is not None and value > hi :
			values[key] = hi

	# 模型号没给（面板留空/旧 user-data）时回到缺省档，免得摘要里出现 "None"
	if not values.get("model") :
		values["model"] = _AJI_VPY_DEFAULTS[engine]["model"]

	return values

@_report_errors
def AJI_VPY(
	input : vs.VideoNode,
	script_file,
	*,
	engine : str,
	user_data = None,
	model : typing.Optional[str] = None,
	scene : float = 0.150,
	before_upscale : bool = False,
	backend : str = "auto",
	gpu : typing.Optional[int] = 0,
	# GPU 驻留：0 旧行为 / 1 链头 GPU 上传 + 链尾 GPUDownload / 2 链头 GPU 上传、链尾不回读
	resident : int = 0,
	# 叠层内部使用：True = 链头/链尾已由脚本的 VPY_GPU_CHAIN 处理
	stack : bool = False,
	log : bool = False,
	stats : bool = False,
	publish : bool = True,
) -> vs.VideoNode :
	"""aji 的超分 / 时序阶段：1 帧进 1 帧出，参数解析 + 插件定位 + 上行报告。

	`publish=False` 时不写 sidecar（供 `MIX_AJI` 这类多阶段脚本最后统一上报）。

	`resident` 与 `FRAMEGEN_VPY` 同义；叠层时由脚本统一做链头/链尾，
	这里传 `stack=True`，本段只把 `resident=2` 交给 vsaji。

	vpy 里：

		out = k7f.AJI_VPY(
			video_in, __file__, engine="vaji_upscale",
			user_data=globals().get("user_data"),
			model=Model, gpu=Gpu, backend=Backend, resident=Resident,
			log=Log, stats=Stats,
		)

	engine 取 `vaji_upscale`（超分）或 `vaji_tfix`（时序）。叠在补帧之后，
	顺序固定为 插帧 → 超分 → 时序（见 mpv 侧菜单里的组合预设）。
	"""

	if engine not in AJI_VPY_OPTIONS :
		raise vs.Error(f"AJI_VPY: 不认识的阶段 {engine!r}")

	# 插件加载与 conf 拼装都在 mod_aji；lazy 导入避免模块环
	from .mod_aji import UPSCALE_AJI, TEMPORAL_FIX_AJI, _aji_load_plugin

	values = _resolve_aji_values(engine, user_data, {
		"model" : model if model else _AJI_VPY_DEFAULTS[engine]["model"],
		"scene" : scene,
		"before_upscale" : bool(before_upscale),
		"backend" : backend,
		"gpu" : gpu,
		"resident" : resident,
		"log" : bool(log),
		"stats" : bool(stats),
	})

	debug = bool(values["log"])
	stats_on = bool(values["stats"])
	_bind_values(values)
	# 链级驻留：核心不支持时折回 0 并提示一次（叠层时通常已是 0）
	chain = VPY_GPU_CHAIN(values["resident"])
	values["resident"] = chain.resident
	_stage_mark("resolve")
	# 加载/重载日志：与 FRAMEGEN_VPY 同一套（超分/时序层各自算一次）
	_announce_build(script_file, _FRAMEGEN_TITLES.get(engine, engine), engine)
	stages = _vpy_debug.Stages() if (debug or stats_on) else None
	if stages :
		stages.mark("resolve")

	_stage_mark("load")
	_aji_load_plugin()
	if stages :
		stages.mark("load")

	# aji 的三个阶段各是一个函数，签名同样能读出来（模型/后端之类都由 k7 解析，不传插件）
	plugin_info = VPY_PLUGIN_INFO(
		core, "vsaji",
		{"vaji_upscale" : "Upscale", "vaji_tfix" : "TemporalFix"}.get(engine, "Rife"))
	# 与补帧侧同一套明细块：MIX 脚本里每层引擎各打一块，切层时一眼能对上
	# 链头一次上传；叠层时由脚本的 chain.head 完成
	if not stack :
		# aji 走的是自己的引擎，没有代理日志，选卡按环境变量或保持核心默认
		input = chain.head(input, engine, "")
	# GPU 驻留段不能套 ModifyFrame：它对显存帧会做 CPU 拷贝，实测会让首帧错乱
	if not chain.resident :
		input = _color_probe(input)
	_announce_engine(engine, None, plugin_info, input, input, values)

	# 显卡序号：面板的 auto 交给插件默认卡
	device = values["gpu"] if values["gpu"] is not None else 0

	_stage_mark("aji")
	if engine == "vaji_upscale" :
		out = UPSCALE_AJI(
			input=input,
			model=values["model"],
			gpu=device,
			backend=values["backend"],
			resident=2 if chain.resident else 0,
		)
	else :
		out = TEMPORAL_FIX_AJI(
			input=input,
			model=values["model"],
			scene_threshold=float(values["scene"]),
			before_upscale=bool(values["before_upscale"]),
			gpu=device,
			backend=values["backend"],
			resident=2 if chain.resident else 0,
		)
	# 链尾一次回读：Resident=1 转回 CPU；Resident=2 原样交给宿主
	if not stack :
		out = chain.tail(out)
	if stages :
		stages.mark("aji")

	_stage_mark("publish")
	if publish :
		_publish_aji(script_file, engine, values, input, out, plugin_info=plugin_info)
	if stages :
		stages.mark("publish")

	if stages :
		_stage_mark("probe")
		if debug :
			in_info = VPY_CLIP_INFO(input) or {}
			out_info = VPY_CLIP_INFO(out) or {}
			_vpy_debug.dbg(
				f"{engine} model={values['model']} backend={values['backend']}"
				f" in={in_info.get('w')}x{in_info.get('h')}"
				f" out={out_info.get('w')}x{out_info.get('h')}")
		# 逐帧探针：与补帧侧同一套写手，mpv 侧 OSD 常驻行不分阶段
		writer = None
		if stats_on :
			writer = _make_stats_writer(script_file, engine, values, input.fps, input, out, stages)
		out = _vpy_debug.attach_frame_probe(core, out, tag=engine, on_ready=writer)
		stages.mark("probe")
		if debug :
			_vpy_debug.dbg(f"stage {stages.report()}")
		if writer :
			writer(None)      # 构图后先写一份，OSD 打开不必等第一帧

	return out

def _publish_aji(script_file, engine : str, values : dict, video_in, out,
		plugin_info = None) -> None :
	"""写 sidecar：超分标倍数与模型，时序标模型与阈值（OSD 上要能一眼看出叠了哪层）。"""

	backend = values.get("backend")
	tail = "" if not backend or backend == "auto" else " · %s" % backend

	if engine == "vaji_upscale" :
		summary = "2× · %s%s" % (values["model"], tail)
	else :
		summary = "%s · 阈 %.3f%s" % (values["model"], float(values["scene"]), tail)
		if values["before_upscale"] :
			summary += " · 缩前"

	# sidecar 的 params 用对外键名（面板把它直接当 user_data 的键）
	model_key = "upscale_model" if engine == "vaji_upscale" else "tfix_model"
	params = {model_key : values["model"], "backend" : backend}
	if "scene" in AJI_VPY_OPTIONS[engine] :
		params["tfix_scene"] = values["scene"]
	if "before_upscale" in AJI_VPY_OPTIONS[engine] :
		params["before_upscale"] = values["before_upscale"]
	params["device"] = "auto" if values["gpu"] is None else values["gpu"]
	params["log"] = values["log"]
	params["stats"] = values["stats"]

	VPY_PUBLISH(
		script_file,
		title=_FRAMEGEN_TITLES[engine],
		engine=engine,
		params=params,
		summary=summary,
		in_info=VPY_CLIP_INFO(video_in),
		out_info=VPY_CLIP_INFO(out),
		**({"plugin" : plugin_info} if plugin_info else {}),
	)

def AJI_STACK_PUBLISH(
	script_file,
	*,
	stages : str,
	values : dict,
	user_data = None,
	video_in,
	out,
) -> None :
	"""多阶段脚本（`MIX_AJI.vpy`）的统一上报：一条 sidecar 说明整条链。

	`stages` 是启用层的短字符组合，顺序固定 `f` → `u` → `t`；`values` 里带
	各层的模型/阈值。单层脚本不走这里（它们自己上报更细）。
	"""

	# 面板写进 user_data 的值优先于脚本里的字面量，摘要要反映实际生效的设置
	ud = _normalize_ud(VPY_PARSE_USER_DATA(user_data))
	values = dict(values)
	for key in ("multi", "scene", "model", "ensemble", "model_upscale",
			"model_tfix", "tfix_scene", "before_upscale", "backend", "gpu",
			"log", "stats") :
		if key not in ud :
			continue
		cast, lo, hi = _FRAMEGEN_VALUE_SPECS[key]
		value = _coerce(key, ud[key], cast)
		if value is not _INVALID :
			values[key] = value

	parts = []
	labels = []
	framegen = str(values.get("framegen") or "vaji").strip()
	if "f" in stages :
		labels.append("补帧")
		if framegen == "vaji" :
			parts.append("%d× · %s" % (int(values["multi"]), values["model"]))
		else :
			# vsfg 系没有模型号，摘要里报引擎名；FSR4 固定 2×
			parts.append("%d× · %s" % (2 if framegen == "vfsr4" else int(values["multi"]),
				_FRAMEGEN_TITLES.get(framegen, framegen)))
		if values["ensemble"] and framegen == "vaji" :
			parts.append("ensemble")
	if "u" in stages :
		labels.append("超分")
		parts.append("2× · %s" % values["model_upscale"])
	if "t" in stages :
		labels.append("时序")
		parts.append("%s · 阈 %.3f" % (values["model_tfix"], float(values["tfix_scene"])))

	backend = values.get("backend")
	if backend and backend != "auto" :
		parts.append(str(backend))

	params = {"stages" : stages, "backend" : backend}
	params["device"] = "auto" if values.get("gpu") is None else values["gpu"]
	params["log"] = values["log"]
	params["stats"] = values["stats"]
	if "f" in stages :
		params.update({"framegen" : framegen, "multi" : values["multi"], "scene" : values["scene"],
			"rife_model" : values["model"], "ensemble" : values["ensemble"]})
	if "u" in stages :
		params["upscale_model"] = values["model_upscale"]
	if "t" in stages :
		params.update({"tfix_model" : values["model_tfix"], "tfix_scene" : values["tfix_scene"],
			"before_upscale" : values["before_upscale"]})

	VPY_PUBLISH(
		script_file,
		title="叠加-AJI（%s）" % "+".join(labels),
		engine="vaji_stack",
		params=params,
		summary=" / ".join(parts),
		in_info=VPY_CLIP_INFO(video_in),
		out_info=VPY_CLIP_INFO(out),
	)

