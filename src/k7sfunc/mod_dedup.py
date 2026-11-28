"""补帧前处理 - 重复帧去重

为什么需要：光流/AI 补帧都靠"相邻两帧的位移"预测中间帧。一拍二（A A B B）
的源里 (A,A) 位移为 0、(A,B) 一次走完全部位移，补帧结果就是"停一半、冲一半"。
把重复帧删掉只剩 (A,B)，位移摊到整段上，节奏才平滑。

与 vs-framegen 插件内置 `duplicate_threshold` 的关系：插件命中重复帧后只把
整组输出复制成同一张，帧数不变（mpv 的 `vf=vapoursynth` 桥要求"输出帧号 =
请求帧号"，中途删帧做不到）。本模块是离线（vspipe）路径的删帧版：输出变短，
时间轴由 fps 或 `_Duration` 补回来。

测量口径与插件 `measureScene()` 的 blockMax 一致：亮度按 `sample_step` 取点，
判据是整张采样网格上的最大绝对差。所以 `threshold` 与 `duplicate_threshold`
可以直接照抄：

	0.005 默认，8-bit 上约 1.3 个码值
	0.001 近重复（编码噪声、轻微抖动）
	0.027 10-bit 两个码值，再低会把正常静止画面也判成重复
	1.0   全部判重复

RGB 源走 `resize.Point` 转 GRAY（BT.709 系数）取亮度，与插件在同一位置上按
0.2126/0.7152/0.0722 加权只差一个码值的舍入。

"""

import math
import sys
import typing

import vapoursynth as vs

from ._internal import (
	_validate_input_clip,
	_validate_literal,
	_validate_numeric,
	core,
)

__all__ = [
	"DEDUP",
]

## mpv 的 vf=vapoursynth 把输入节点报成 INT_MAX/16 帧（长度未知、可随机 seek）。
## 到这个量级一定是 streaming，删帧会让"输出帧号 = 请求帧号"的假设失效。
_STREAM_SENTINEL = 1_000_000


def _dedup_grid(input : vs.VideoNode, sample_step : int) -> vs.VideoNode :
	"""亮度按 sample_step 点采样后的灰减小图。

	点采样缩到 1/step 大小，与插件按 x·step 读同一批像素。先缩小再判重，
	numpy 侧的开销与分辨率无关（1080p 缩到 480×270）。
	"""

	clip = input
	if clip.format.color_family == vs.RGB :
		clip = clip.resize.Point(format=vs.GRAY8 if clip.format.bits_per_sample == 8 else vs.GRAY16,
								 matrix_s="709")
	elif clip.format.color_family != vs.GRAY :
		clip = clip.std.ShufflePlanes(planes=0, colorfamily=vs.GRAY)

	width = max(1, clip.width // sample_step)
	height = max(1, clip.height // sample_step)
	if (width, height) != (clip.width, clip.height) :
		clip = clip.resize.Point(width=width, height=height)
	return clip


def _luma01(plane, bits : int, full : bool) :
	"""亮度归一化到 0~1，口径与插件一致：full 用峰值，limited 用 16~235 这段。"""

	import numpy as np

	data = np.asarray(plane, dtype=np.float32)
	peak = 1 << bits
	if full :
		return data / float(peak - 1)
	black = 16 * peak // 256
	white = 219 * peak // 256
	return (data - black) / float(white)


def _scan_duplicates(
	input : vs.VideoNode,
	threshold : float,
	sample_step : int,
	log : bool,
) -> typing.List[bool] :
	"""返回长度 num_frames-1 的布尔表，第 i 项表示"第 i+1 帧是第 i 帧的重复"。

	上游标了 `_SceneChangeNext` 的边界一律不算重复：那里本来就有真实位移。
	属性用整数 0/1 表达，`props.get` 拿到的可能是 int 也可能是 float。
	"""

	import numpy as np

	clip = _dedup_grid(input, sample_step)
	bits = clip.format.bits_per_sample

	flags = []
	prev = None
	cut_after_prev = False
	for index in range(clip.num_frames) :
		frame = clip.get_frame(index)
		props = frame.props
		data = _luma01(frame[0], bits, props.get("_Range", 0) == 1)
		if prev is not None :
			diff = float(np.abs(data - prev).max())
			dup = diff < threshold and not cut_after_prev
			flags.append(dup)
			if log and dup :
				print(f"[k7sfunc] DEDUP: {index} 帧判为重复 (diff={diff:.5f})", file=sys.stderr)
		prev = data
		cut_after_prev = bool(props.get("_SceneChangeNext", 0))

	return flags


def _dedup_runs(flags : typing.List[bool]) -> typing.List[int] :
	"""把"哪些帧重复"折成"每张保留帧覆盖多少个源帧"，长度即输出帧数。

	flags = [True, False, True]（4 帧，1 和 3 重复）→ runs = [2, 2]
	"""

	runs = [1]
	for dup in flags :
		if dup :
			runs[-1] += 1
		else :
			runs.append(1)
	return runs


def DEDUP(
	input : vs.VideoNode,
	threshold : float = 0.005,
	mode : typing.Literal[1, 2] = 1,
	sample_step : int = 4,
	log : bool = False,
) -> vs.VideoNode :
	"""
	删除重复帧，用于补帧前的预处理（一拍二 / 一拍三 / 混切源）

	mode :
		1 按输出帧数缩放帧率（CFR）：总时长与原片一致，接补帧插件用这个
		2 保留原帧率，用逐帧 `_Duration` 表达真实时长（VFR）：只有读 `_Duration`
		  的下游才准，`vspipe` 按 fps 打时间戳时不准
	threshold : 判重阈值，0~1 亮度尺度，默认 0.005（与插件 duplicate_threshold 同口径）
	sample_step : 亮度采样步长，默认 4（与插件同口径；调大更快、更抗噪）
	log : 往 stderr 打每帧判重结果与汇总

	代价：判重要先跑一遍完整解码（单线程顺序请求），输出时再解码一遍，离线
	转码的源解码时间约翻倍。判重本身只在小图上做 numpy 减法，可忽略。

	输出帧数少于输入，所以不能在 mpv 的 `vf=vapoursynth` 链路里用：那里输入
	长度未知、按绝对帧号请求，删帧会让后续请求错位；本函数对此直接报错。
	"""

	func_name = "DEDUP"
	_validate_input_clip(func_name, input)
	_validate_numeric(func_name, "threshold", threshold, min_val=0.0, max_val=1.0)
	_validate_literal(func_name, "mode", mode, [1, 2])
	_validate_numeric(func_name, "sample_step", sample_step, min_val=1, int_only=True)

	if input.num_frames < 2 :
		raise vs.Error(f"模块 {func_name} 的输入至少要有 2 帧")
	if input.num_frames > _STREAM_SENTINEL :
		raise vs.Error(
			f"模块 {func_name} 不能用在 mpv 的 vf=vapoursynth 链路里：输入节点长度未知"
			f"（{input.num_frames} 帧），删帧会让请求帧号错位。"
			"播放时请用 vs-framegen 的 duplicate_threshold，或用 vspipe 离线处理。"
		)
	if not (input.fps_num and input.fps_den) :
		raise vs.Error(f"模块 {func_name} 需要已知帧率，输入 clip 没有 fps")

	flags = _scan_duplicates(input, threshold, sample_step, log)
	runs = _dedup_runs(flags)
	kept = len(runs)

	if kept == input.num_frames :
		if log :
			print(f"[k7sfunc] {func_name}: 没有检测到重复帧，原样返回", file=sys.stderr)
		return input
	if kept < 2 :
		# 整片静止（黑场、静图、或者 threshold 调到 1.0）：删到一帧没有意义，原样返回
		if log :
			print(
				f"[k7sfunc] {func_name}: {input.num_frames} 帧几乎完全相同，"
				f"不删帧（threshold={threshold}）",
				file=sys.stderr,
			)
		return input

	# 保留第 0 帧与每个"非重复"帧；被吸收的帧在时间上并入前一张保留帧
	removed = []
	cursor = 0
	for run in runs :
		removed.extend(range(cursor + 1, cursor + run))
		cursor += run
	output = core.std.DeleteFrames(clip=input, frames=removed)

	in_num = input.num_frames
	in_fps_num = input.fps_num
	in_fps_den = input.fps_den

	if mode == 1 :
		# 总时长不变：输出帧率 = 输入帧率 × 保留帧数 / 输入帧数
		factor = math.gcd(in_fps_num * kept, in_fps_den * in_num)
		output = core.std.AssumeFPS(
			output,
			fpsnum=(in_fps_num * kept) // factor,
			fpsden=(in_fps_den * in_num) // factor,
		)
	else :
		# VFR：帧率不动，每张保留帧扛起它覆盖的源帧时长
		durations = [(in_fps_den * run, in_fps_num) for run in runs]

		def _set_duration(n, f) :
			# clips 只有一项时 ModifyFrame 给的是单个 VideoFrame，不是列表
			fout = (f[0] if isinstance(f, (list, tuple)) else f).copy()
			num, den = durations[n]
			fout.props["_DurationNum"] = num
			fout.props["_DurationDen"] = den
			return fout

		output = core.std.ModifyFrame(clip=output, clips=[output], selector=_set_duration)

	if log :
		print(
			f"[k7sfunc] {func_name}: {in_num} -> {kept} 帧（删掉 {len(removed)}，mode={mode}）",
			file=sys.stderr,
		)

	return output
