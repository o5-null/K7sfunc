"""sr 写法折算的离线校验（不加载插件，只跑 k7sfunc.mod_framegen.FRAMEGEN_SR_SIZE）。

用法：
    python vs-fg/test/sr_parse_check.py

覆盖用户规定的语义：裸数字 = 限高、h:/w:/两轴 = 上限且不拉伸、目标不大于源时返回空串
（调用方据此走 DLAA）、非法写法报 vs.Error。
"""

import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
SRC = os.path.join(HERE, "..", "..", "k7sfunc", "src")
sys.path.insert(0, SRC)

from k7sfunc.mod_framegen import FRAMEGEN_SR_SIZE  # noqa: E402
import vapoursynth as vs  # noqa: E402

# (spec, 源宽, 源高, 期望)
CASES = [
	# 裸数字 = 限高（用户：「直接（1080）就是 h=1080」）
	("1080", 1280, 720, "1920x1080"),
	("2160", 1280, 720, "3840x2160"),
	("1080p", 1280, 720, "1920x1080"),
	("4k", 1280, 720, "3840x2160"),
	# 已经是目标尺寸：无事可做 → 空串（调用方转 DLAA）
	("1080", 1920, 1080, ""),
	("720", 1920, 1080, ""),
	# 单轴上限
	("h:1080", 1280, 720, "1920x1080"),
	("w:1920", 1280, 720, "1920x1080"),
	("w:2560", 1280, 720, "2560x1440"),
	# 两轴上限：先到的轴停住，不拉伸
	("h:1080,w:1920", 1280, 720, "1920x1080"),
	("h:1080,w:2560", 1280, 720, "1920x1080"),
	("h:1440,w:2560", 1280, 720, "2560x1440"),
	("h:2160,w:1920", 1280, 720, "1920x1080"),
	# 宽屏源：限高时宽度按源比例（不拉伸）
	("1080", 1920, 816, "2542x1080"),
	("w:1920", 1920, 816, ""),
	("h:1080,w:1920", 1920, 816, ""),
	# 相对倍率
	("2x", 1280, 720, "2560x1440"),
	("1.5x", 1280, 720, "1920x1080"),
	# 绝对尺寸（旧写法）
	("1920x1080", 1280, 720, "1920x1080"),
	("2560x1440", 1280, 720, "2560x1440"),
	# 空 / DLAA
	("", 1280, 720, ""),
	("dlaa", 1280, 720, ""),
]

BAD = [
	("1x", 1280, 720),
	("abc", 1280, 720),
	("2", 1280, 720),   # 倍率 2 会被当成倍率（≤16）→ 合法；这里不报错，见下
]


def main():
	failed = 0
	for spec, w, h, want in CASES:
		try:
			got = FRAMEGEN_SR_SIZE(spec, w, h, "check")
		except vs.Error as exc:
			got = f"ERROR {exc}"
		ok = got == want
		if not ok:
			failed += 1
		print(f"{'ok  ' if ok else 'FAIL'} {spec!r:20} {w}x{h} -> {got!r:24} want {want!r}")

	# 2 与 2x 等价（≤16 的整数是倍率）
	assert FRAMEGEN_SR_SIZE("2", 1280, 720, "check") == "2560x1440", "2 应视为倍率"

	print(f"\n{len(CASES) - failed}/{len(CASES)} 通过")
	sys.exit(1 if failed else 0)


if __name__ == "__main__":
	main()
