# K7sfunc

个人的 vapoursynth (for mpv) 工具集

## GPU 驻留（Resident）

`MEMC_*` / `MIX_AJI` 脚本支持 `Resident` 开关，把 GPU 上下载收敛到整条链的头尾各一次：

- `0`（默认）旧行为，不插任何节点；
- `1` 链头上传一次、链尾回读一次（PlayKit 主线 mpv 用这个）；
- `2` 链头上传、链尾不回读（仅 interop mpv + vsxexport 这类能接 GPU 帧的宿主）。

叠层（超分 + 补帧 + 时序）只在整条链的头尾各做一次，中间各段按插件能力传 `resident=2`，
不出现中间回读；旧 DLL / 旧核心会明确 warning 后退回旧行为。

完整语义、支持矩阵、叠加验收与已知限制见 [doc/GPU-Resident.md](doc/GPU-Resident.md)。
验收脚本：`utils/gpu_resident_check.py`（R82 核）。
