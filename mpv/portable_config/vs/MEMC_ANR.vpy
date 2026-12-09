### ANR 补帧（Apex Neural Rendering）
### 依赖：vs-plugins\vanr.dll + ANR 引擎包（含 nr_fg.ini 的目录）
### 引擎包随 vs-framegen 的 release 放在 vs-plugins\anr\（nr_fg.ini 直接在该目录下），
###   或用 VANR_PROXY_DIR 指定路径；上游包无 LICENSE/NOTICE，再分发请自行确认授权
### 用法：vf set vapoursynth="~~/vs/MEMC_ANR.vpy"
### 特点：直接在相邻两帧之间插 Multi-1 张，输出帧率 = 源帧率 × Multi（2..6×）

import k7sfunc as k7f

############
# 用户选项 #
############

Multi = 2
Resident = 0     # <0|1|2> GPU 驻留：0 旧行为 / 1 链头上传+链尾回读 / 2 链头上传、链尾不回读（仅 interop 宿主）
Scene = 0.12
Dup = 0.005
Gpu = None
Pre_H = 0
Proxy = ""
Log = False
Stats = False
## <2|3|4|5|6> 整数，帧率倍数；每对相邻源帧插 Multi-1 张
## 浮点，切镜阈值（两帧梯度方向直方图距离，与亮度无关），0 关闭
## 浮点，重复帧阈值（32px 块内亮度最大差），低于它就复制前一帧、跳过引擎；0 关闭
## 整数，使用的显卡序号，0 为排序一号；None 跟随引擎包默认
## 整数，>0 时先把源预缩到这个高度再补帧（4K 6× 显存吃紧时可填 1080）
## 字符串，ANR 引擎包目录（含 nr_fg.ini）；留空按 vs-plugins\anr 找
## <True|False> 每帧向 stderr 打一行耗时
## <True|False> 往 <本脚本>.k7f-stats.json 写耗时统计（OSD 常驻行读它，约 0.5s 一次）

#### OSD 参数通道 ####
# 前端脚本用 vf set 的 user-data 子参数传值，例如
#   vf set vapoursynth="~~/vs/MEMC_ANR.vpy":user-data="multi=3;scene=0.12"
# 优先级：字面量 < 环境变量（VANR_*）< user_data；解析/插件定位/上行报告都在 k7f.FRAMEGEN_VPY 里

out = k7f.FRAMEGEN_VPY(
	video_in, __file__, engine="vanr", fps_in=container_fps,
	user_data=globals().get("user_data"),
	multi=Multi, resident=Resident, scene=Scene, duplicate=Dup, pre_h=Pre_H, gpu=Gpu,
	proxy_dir=Proxy, log=Log, stats=Stats,
)

out.set_output()
