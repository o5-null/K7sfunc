
# 本 fork（o5-null/K7sfunc）在 1.8.1 基础上加入 mod_playkit，属预览分支：
# 版本号带 +pre 局部标识，安装时用源码树直接覆盖，不依赖 PyPI 包。
__version__ = "1.9.0+pre.14"

from ._internal import vs_t_dft, LooseVersion

from .mod_helper import *
from .mod_fmt import *
from .mod_scale import *
from .mod_dedup import *
from .mod_memc import *
from .mod_dbdn import *
from .mod_etc import *
from .mod_mix import *
from .mod_playkit import *
from .mod_vpy import *

from . import mod_helper, mod_fmt, mod_scale, mod_dedup, mod_memc, mod_dbdn, mod_mix, mod_etc, mod_playkit, mod_vpy

__all__ = (
	[
		"__version__",
		"vs_t_dft",
		"LooseVersion",
	] 
	+ mod_helper.__all__
	+ mod_fmt.__all__
	+ mod_scale.__all__
	+ mod_dedup.__all__
	+ mod_memc.__all__
	+ mod_dbdn.__all__
	+ mod_mix.__all__
	+ mod_etc.__all__
	+ mod_playkit.__all__
	+ mod_vpy.__all__
)
