# -*- coding: utf-8 -*-
"""k7f_vpu.py —— vpy 选卡跟随 mpv

两张同型号卡时，mpv 的 VO 与 VS 的 Vulkan 默认「最强大设备」可能不是同一张；
补帧会话跟着 mpv 的卡时，驻留链的 GPUUpload 必须也落在同一张，否则插件报
`different GPUs`。mpv 侧 k7f_vpypar.lua 在重建滤镜前把 VO 的卡写进环境变量
（VS_D3D11_DEVICE_LUID / VS_D3D11_DEVICE_UUID），mod_vpy 通过本模块读取。

本文件随 k7sfunc 包发布（src/k7sfunc/scripts/），装配时整包进 site-packages，
所以 mpv 侧不再需要单独拷贝一份。
"""
import os

CANDIDATES = (
	("uuid", "VS_D3D11_DEVICE_UUID"),
	("luid", "VS_D3D11_DEVICE_LUID"),
	("uuid", "MPV_VULKAN_DEVICE"),   # 兼容旧名：直接给 UUID
	("luid", "VS_VULKAN_LUID"),
)


def _parse(value):
	text = (value or "").strip()
	if not text:
		return None
	try:
		if len(text) == 32:
			return ("uuid", text.lower())
		return ("luid", int(text, 0))
	except ValueError:
		return None


def _host_vulkan_device():
	"""当前 mpv 实际渲染用的设备身份（kind, value）；都没有就 None。

	vpy 与 mpv 同进程，mpv 侧的 set_env 直接生效，所以这份值就是「跟着 mpv 的卡」。
	"""
	for kind, name in CANDIDATES:
		parsed = _parse(os.environ.get(name))
		if parsed is not None:
			return parsed
	return None
