# GPU 驻留（Resident）

MEMC / MIX 脚本的 `Resident` 开关把整条 vpy 链的 GPU 上下载收敛到链头与链尾各一次，
中间各段（补帧、超分、时序）全部在显存里串起来。开关默认 0，行为与旧版完全一致。

## 开关语义

| 值 | 链头 | 链尾 | 适用宿主 |
|---|---|---|---|
| 0（默认） | 不插节点 | 不插节点 | 所有宿主，逐帧与旧版一致 |
| 1 | `GPUUpload` 一次 | `std.GPUDownload` 一次 | PlayKit 主线 mpv 等只吃 CPU 帧的宿主 |
| 2 | `GPUUpload` 一次 | 不下载，直接交 GPU 帧 | interop mpv + vsxexport 这类能接 GPU 帧的宿主 |

- 头尾与层数无关：超分 + 补帧 + 时序叠三层也只有一次上传、一次回读。
- 单层脚本（`MEMC_*`）直接 `resident=Resident`；叠层脚本（`MIX_AJI`）用
  `k7f.VPY_GPU_CHAIN(Resident)` 建链，链头 `head()`、链尾 `tail()`，每层传
  `stack=True` 与同一个 `resident`。
- 中间段不下载：每层按能力把 `resident=2` 传给插件（插件看到 GPU 帧就不回读）。

## 退化规则

| 情况 | 行为 |
|---|---|
| 核心没有 GPU 上传函数（R74 / API 4.2） | 整链折回 0，`[vpy]` warning 一次 |
| 插件签名没有 `resident`（旧 DLL） | 该段回读一次、按 CPU 跑，warning 一次；后续层不再上传 |
| 插件声明了 `resident` 但没有 GPU 路径（如 `vvfg_cpu.dll`） | 运行时识别错误，回读该段后退回 CPU，warning 一次 |
| `Resident=2` 但宿主只吃 CPU 帧 | `[vpy]` warning 说明宿主必须能接 GPU 帧；普通 `vf_vapoursynth` 会在边界隐式回读或报错 |

## 支持矩阵

| 引擎 / 插件 | resident 参数 | GPU 路径 | 说明 |
|---|---|---|---|
| vvfg / vdlssg / vxessfg（vs-dlssg） | 有 | 有（需 4.3 头文件 + CUDA 的构建） | GPU 帧进、GPU 帧出 |
| vsaji Rife / Upscale / TemporalFix | 有 | 有 | `resident=2` 要求输入已是 GPU 帧；`1` 强制 CPU |
| vfsr4 / vanr | 有 | 无 | 声明了参数但没有 GPU 路径，按退化处理 |
| 旧 DLL（无 resident） | 无 | 无 | 签名探测后回读该段，warning 一次 |
| R74 核心 | — | 无 | 整链回退 0 |

## 叠加用例（验收）

`MIX_AJI.vpy`，`stages=fut`（vvfg 补帧 → aji 超分 → aji 时序），R82 核：

- `Resident=1`：三层中间节点全部 `gpu_resident=true`（`utils/gpu_resident_check.py compare stack`），
  输出 CPU 帧；`Resident=2` 输出 GPU 帧；`Resident=0` 与改动前基线逐帧 sha256 一致。
- 单引擎 vvfg / vdlssg / vaji：`Resident=0` sha256 与基线一致，`1` 回读、`2` GPU，
  亮度差 0。

## 已知限制

- PlayKit 主线 mpv 的 `vf_vapoursynth` 末端一定回读，`Resident=1` 是它能用的上限；
  `Resident=2` 只对 interop 构建 + vsxexport 有意义。
- interop 链尾可以免下载，但 NGX 系代理在该宿主上受限（sm86 包 `arch 190 > 170`），
  与驻留开关无关。
- vsaji 的 GPU 路径与 CPU 路径不是逐位一致：`sc_mode=0`（aji 内建镜头检测）在显存帧上
  不可用，首帧/切镜处可能复制而不是插值；超分层的首帧与 CPU 有约 6 级亮度差。
  这是插件侧行为，k7 只负责把帧留在显存里。
- 同一进程里先建 CPU 链再建 GPU 链（或反向）时，vsaji 偶尔会给出未初始化帧；
  切换 `Resident` 后请重启 mpv，不要在同一进程里来回切。
- `Resident=2` 时 `_color_probe` 不再挂 `ModifyFrame`（它会对显存帧做 CPU 拷贝，
  实测会让首帧错乱），所以 `range=/matrix=` 那行日志在 1/2 下不出现。

## 验收命令（R82）

```bat
set PYTHONPATH=E:\code\dlssg-vfi\k7sfunc\src
set AJI_PLUGIN=E:\code\dlssg-vfi\vsaji\bin\vsaji.dll
set AJI_DIR=E:\code\dlssg-vfi\vsaji\dist\aji
python utils\gpu_resident_check.py baseline vvfg|vdlssg|vaji|stack
python utils\gpu_resident_check.py compare  vvfg|vdlssg|vaji|stack
python utils\gpu_resident_check.py fallback
```
