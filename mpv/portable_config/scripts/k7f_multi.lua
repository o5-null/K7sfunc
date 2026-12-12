--[[
k7f_multi.lua —— 通用插帧倍数：一处设置，对所有补帧滤镜生效，自动落盘

菜单在 menu.conf 的 `VF 滤镜 (&F) > 倍数 (&M)`（由 manifests/config.yml 生成），
命令是 `script-message-to k7f_multi set N` / `clear`。

做的事：
1. 值存到 `~~/_cache/k7f_multi.json`（{"multi": N}），换片、重启 mpv 都沿用；
2. 选好之后立刻改写当前 vf 链：
   - `vapoursynth` 滤镜写进 user-data（`multi=N`，其它键原样保留），vpy 侧从
     `user_data` 里读得到；
   - `playkit` 原生滤镜改写 `multi` 参数；
3. 之后任何预设套用（vf 变化）都会被观察者补上同一个值，所以“先选倍数再换预设”
   和“先换预设再选倍数”结果一致；
4. 各引擎有自己的上限（XeSS-FG 4×、DLSS-G 6×、VFG 8×、FSR4 只内插一对的中点、ANR 6×），
   超上限时按上限钳制并在 OSD 里说明。

注意：改倍数 = 整条滤镜重建（引擎重新初始化），不是逐帧实时生效。

原生滤镜（vf_playkit）也用这里设定的倍数：菜单里只有一个条目，命令把 vf 规格发过来
（`script-message-to k7f_multi native playkit:dll=…:proxy_dir=…`），由本脚本在创建滤镜时
就把 multi 写进去——一次初始化，不会先建 6× 再改成目标值。没有设定过倍数时原生滤镜按
2×（vf_playkit 自己的默认是 6×，太激进）。

原生滤镜的引擎参数（切镜/去重阈值、VFG 模型档位）同样在这里落盘并注入 vf 链：
vf_playkit 只在滤镜创建时读取它们，所以这些改动和倍数一样会重建一次滤镜。菜单在
`VF 滤镜 (&F) > 原生滤镜` 下，每个原生条目各自带一个参数子菜单。

脚本消息：
  script-message-to k7f_multi set 4
  script-message-to k7f_multi clear
  script-message-to k7f_multi status
  script-message-to k7f_multi cut 0.2        （clear = 跟随滤镜默认 0.12）
  script-message-to k7f_multi dup 0.01       （clear = 跟随滤镜默认 0.005）
  script-message-to k7f_multi mode 2         （0 low / 1 medium / 2 high，clear = 默认 1）
  script-message-to k7f_multi sr 1080        （上限：裸数字/h:1080/w:1920/h:1080,w:1920/1920x1080/2x/dlaa）
  script-message-to k7f_multi sr 1080 only   （仅超分，不插帧；等价 multi=1）
  script-message-to k7f_multi sr dlaa        （不放大，只在源尺寸上超分+锐化）
  script-message-to k7f_multi sr clear       （关闭超分）
  script-message-to k7f_multi sro 0          （0 先超分再插帧 / 1 先插帧再超分 / clear 默认 1）
  script-message-to k7f_multi srsharp 0.4    （DLSS 锐化 -1..1 / clear 默认 0）
  script-message-to k7f_multi native playkit:dll=vs-plugins/vdlssg.dll:proxy_dir=vs-plugins/dlss45

超分只对 DLSS-G（MEMC_DLSSG_NV.vpy）生效；打开超分时如果链上没有 DLSS-G 预设，
会先套用一次 `~~/vs/MEMC_DLSSG_NV.vpy`，所以菜单里点一下就能开始。
]]

local mp = require 'mp'
local msg = require 'mp.msg'

-- k7f_bridge.lua 与本文件同目录；require 失败时按脚本目录、再按 ~~/scripts 回退
-- （与 k7f_vpypar.lua 的加载方式保持一致）
local function load_bridge()
	local ok, mod = pcall(require, 'k7f_bridge')
	if ok and type(mod) == 'table' then
		return mod
	end

	local source = debug.getinfo(1, 'S').source or ''
	local here = source:match('^@(.*[/\\])') or ''
	local candidates = {
		here .. 'k7f_bridge.lua',
		mp.command_native({ 'expand-path', '~~/scripts/k7f_bridge.lua' }),
	}
	for _, path in ipairs(candidates) do
		local chunk = path and loadfile(path)
		if chunk then
			local loaded = chunk()
			if type(loaded) == 'table' then
				return loaded
			end
		end
	end

	error('k7f_multi: 找不到 k7f_bridge.lua（与 k7f_multi.lua 放同一目录）')
end

local B = load_bridge()

-- 状态文件：与 k7f_vpypar 的 ~~/_cache/ 一致，不进仓库、不随包分发
local STATE_FILE = '~~/_cache/k7f_multi.json'

local MIN_MULTI, MAX_MULTI = 2, 8

-- 每个 vpy 能吃多少倍。表里没有的按 MAX_MULTI 处理：vpy 不认 multi 时只是多一个
-- 被忽略的 user-data 键，无害；以后哪个脚本开始认 multi，这里补一行上限即可。
local CAPS = {
	['MEMC_DLSSG_NV.vpy'] = 6,
	['MEMC_VFG_NV.vpy'] = 8,
	-- XeSS-FG 上限 4（engineMaxMulti(Xess)=4，MaxGeneratedFrames=3）；旧的 sm86 3×/4×
	-- 自救 0xe0d55001 已在 vs-framegen 新桥修复
	['MEMC_XESSFG_NV.vpy'] = 4,
	-- FSR4 引擎只内插一对相邻帧的中点
	['MEMC_FSR4.vpy'] = 2,
	-- aji 的 rife_factor 只吃整数倍（vpy 侧 FRAMEGEN_VPY 会按 multi 取整倍数）
	['MEMC_RIFE_AJI.vpy'] = 6,
	-- ANR（Apex Neural Rendering）引擎上限 6×（nr_fg.ini 的 max_generated=5）
	['MEMC_ANR.vpy'] = 6,
}

-- 原生 playkit 滤镜的 multi 上限（VFG 引擎 8×；DLSS 引擎 6×，由 vf_playkit 按 caps 下调）
local PLAYKIT_CAP = 8
-- 原生滤镜没有"不指定"这个状态（multi 是 vf_playkit 的必填参数，默认 6×）：
-- 没设过全局倍数时按 2×，避免"什么都没选却跑 6 倍"。
local NATIVE_DEFAULT = 2

-- 当前设定；nil = 不干预，各脚本用自己的默认值
local multi = nil
-- 原生滤镜的日志开关：nil = 不注入（用 vf_playkit 默认 1），0 = 静默，1 = 详细。
-- 只对 playkit 滤镜有意义；vpy 预设不读这个键。
local log = nil
-- 原生滤镜的引擎参数。nil = 不注入，沿用 vf_playkit 的默认值
-- （cut=0.12 切镜阈值、dup=0.005 去重阈值、mode=1 medium 档）。
-- 它们和 multi 一样只在滤镜创建时读取，改动会重建滤镜。
local EXTRAS = {
	cut = { min = 0, max = 1, format = '%.4g' },
	dup = { min = 0, max = 1, format = '%.4g' },
	mode = { min = 0, max = 2, format = '%d', integer = true },
}
local EXTRA_ORDER = { 'cut', 'dup', 'mode' }
local EXTRA_LABELS = { cut = '切镜阈值', dup = '去重阈值', mode = 'VFG 档位' }
local extras = {}
-- DLSS 超分：sr 是上限写法（1080=h:1080 限高 / w:1920 / h:1080,w:1920 两轴取先到的 /
-- 2x / dlaa 只锐化），nil = 关闭；由 vpy 侧 FRAMEGEN_SR_SIZE 按源比例折算，不拉伸。
-- sr_only = 只超分不插帧（注入 multi=1）；sro = 0 先超分再插帧 / 1 先插帧再超分（默认 1）。
-- sr_sharp = DLSS 锐化 -1..1（nil = 不注入，插件默认 0），只和 sr 一起有效。
-- 只注入 MEMC_DLSSG_NV.vpy；其它补帧脚本不认识这些键。
local sr = nil
local sr_only = false
local sro = nil
local sr_sharp = nil
-- 自己写进去的 sr/sr_order/sr_sharpness：关闭超分时只删除自己注入的键，不碰用户手写的值
local injected_sr = false
-- 哪些键是本脚本写进 vf 链的：只在"自己写过"时才在 clear 后删掉，
-- 用户手写 native 规格带来的 cut/dup/mode 不会被观察者误删。
local injected = {}
-- 我们自己正在写 vf：观察者要忽略这次变化，避免反复重建
local applying = false

local function state_path()
	return B.expand(STATE_FILE)
end

local function clamp(value)
	return math.max(MIN_MULTI, math.min(MAX_MULTI, math.floor(value)))
end

-- 原生滤镜参数一律夹到合法区间；mode 取整（0/1/2），cut/dup 保留小数
local function clamp_extra(key, value)
	local spec = EXTRAS[key]
	if not spec or value == nil then
		return nil
	end
	value = math.max(spec.min, math.min(spec.max, value))
	if spec.integer then
		value = math.floor(value + 0.5)
	end
	return value
end

local function extra_text(key, value)
	return string.format(EXTRAS[key].format, value)
end

local function load_state()
	local path = state_path()
	local data, err = B.read_json(path)
	local value = data and tonumber(data.multi)
	if value then
		multi = clamp(value)
	elseif err == '解析失败' or err == '文件为空' then
		-- 文件在、但读不出来：别静默退回默认倍速，不然“设了 5 倍却是 3 倍”查不到原因
		msg.warn(('倍数设置文件无法读取，已按默认处理：%s（%s）'):format(tostring(path), tostring(err)))
	end
	local lv = data and tonumber(data.log)
	if lv == 0 or lv == 1 then
		log = lv
	end
	if data then
		for _, key in ipairs(EXTRA_ORDER) do
			extras[key] = clamp_extra(key, tonumber(data[key]))
		end
		if type(data.sr) == 'string' and data.sr ~= '' then
			sr = data.sr
		end
		sr_only = data.sr_only == true
		local sharp = tonumber(data.sr_sharpness)
		if sharp and sharp ~= 0 then
			sr_sharp = math.max(-1, math.min(1, sharp))
		end
		local order = tonumber(data.sro)
		if order == 0 or order == 1 then
			sro = order
		end
	end
end

local function save_state()
	local path = state_path()
	if not path then
		msg.warn('倍数设置存不下来：拿不到状态文件路径（本次仅内存生效）')
		return
	end

	-- 没有设定 = 删掉记录，下次启动回到各脚本默认
	local has_extra = false
	for _, key in ipairs(EXTRA_ORDER) do
		if extras[key] ~= nil then
			has_extra = true
		end
	end
	if not multi and log == nil and not has_extra and not sr and sr_sharp == nil then
		local fh = io.open(path, 'r')
		if not fh then
			return
		end
		fh:close()
		local ok, err = os.remove(path)
		if not ok then
			msg.warn(('删不掉旧倍数设置 %s: %s'):format(path, tostring(err)))
		end
		return
	end

	local payload = {}
	if multi then
		payload.multi = multi
	end
	if log ~= nil then
		payload.log = log
	end
	for _, key in ipairs(EXTRA_ORDER) do
		payload[key] = extras[key]
	end
	if sr then
		payload.sr = sr
		payload.sr_only = sr_only
		if sro ~= nil then
			payload.sro = sro
		end
	end
	if sr_sharp ~= nil then
		payload.sr_sharpness = sr_sharp
	end
	local ok, err = B.write_json(path, payload)
	if not ok then
		msg.warn('写不进状态文件 ' .. path .. ': ' .. tostring(err))
	end
end

-- vpy 的能力上限：按 vf 参数里 file 的文件名查表。
-- 叠加脚本（MIX_AJI.vpy）按它 user-data 里的补帧引擎取上限。
local function vpy_cap(script, ud_text)
	local name = tostring(script or ''):gsub('\\', '/'):match('([^/]+)$') or ''
	if name == 'MIX_AJI.vpy' then
		local fg = B.parse_user_data(ud_text or '').framegen
		if fg == 'vxessfg' then return 4 end
		if fg == 'vfsr4' then return 2 end
		return CAPS['MEMC_RIFE_AJI.vpy']
	end
	return CAPS[name] or MAX_MULTI
end

-- 当前滤镜链能吃多少倍：取链上所有滤镜里最小的上限。
-- 没挂滤镜时按全局上限；这样 set 8 在 ANR 上会直接存成 6，菜单/状态与 vpy 实际一致。
local function chain_cap()
	local chain = mp.get_property_native('vf')
	if type(chain) ~= 'table' then
		return MAX_MULTI
	end
	local cap = MAX_MULTI
	for _, filter in ipairs(chain) do
		if type(filter.params) == 'table' then
			if filter.name == 'vapoursynth' then
				cap = math.min(cap, vpy_cap(filter.params.file, filter.params['user-data']))
			elseif filter.name == 'playkit' then
				-- 原生滤镜的真实上限由引擎在桥里按 caps 再下调，这里只管注入上限
				cap = math.min(cap, PLAYKIT_CAP)
			end
		end
	end
	return cap
end

-- vpy 脚本名（只留文件名，兼容反斜杠路径）
local function script_name(file)
	return tostring(file or ''):gsub('\\', '/'):match('([^/]+)$') or ''
end

-- 在 user-data 里写入/去掉 multi（以及 DLSS-G 的 sr/sr_order），其它键保留；
-- 固定顺序 multi → sr → sr_order → sr_sharpness → 其余按字母，结果稳定，重复套用不会反复重建滤镜。
-- manage_sr 只有 DLSS-G 脚本才为真：别的 vpy 即使写了 sr 也不归这里管。
local function with_multi(text, value, sr_value, sr_order_value, manage_sr)
	local opts = B.parse_user_data(text)
	opts.multi = value and tostring(value) or nil
	if manage_sr then
		if sr_value ~= nil then
			opts.sr = sr_value
			opts.sr_order = sr_order_value and tostring(sr_order_value) or nil
			opts.sr_sharpness = sr_sharp and tostring(sr_sharp) or nil
			injected_sr = true
		elseif injected_sr then
			-- 只清理自己注入的键：用户手写在 vf 命令里的 sr 不碰
			opts.sr = nil
			opts.sr_order = nil
			opts.sr_sharpness = nil
		end
	end

	local order = {}
	if opts.multi then
		order[#order + 1] = 'multi'
	end
	if opts.sr then
		order[#order + 1] = 'sr'
	end
	if opts.sr_order then
		order[#order + 1] = 'sr_order'
	end
	if opts.sr_sharpness then
		order[#order + 1] = 'sr_sharpness'
	end
	local rest = {}
	for key in pairs(opts) do
		if key ~= 'multi' and key ~= 'sr' and key ~= 'sr_order' and key ~= 'sr_sharpness' then
			rest[#rest + 1] = key
		end
	end
	table.sort(rest)
	for _, key in ipairs(rest) do
		order[#order + 1] = key
	end

	return B.build_user_data(opts, order)
end

-- 就地改写一条 vf 链；返回是否真的改了什么（没改动就不用重设，避免白重建）
local function rewrite(chain)
	local changed = false

	for _, filter in ipairs(chain) do
		local params = filter.params
		if type(params) == 'table' then
			if filter.name == 'vapoursynth' then
				local is_dlssg = script_name(params.file) == 'MEMC_DLSSG_NV.vpy'
				local value = multi
				local sr_value, sr_order_value
				if is_dlssg and sr then
					sr_value = sr
					if sr_only then
						-- 仅超分 = 插件侧的 multi=1（用 DLSS 超分代替插帧）
						value = 1
					elseif value and value > 1 then
						-- 顺序显式下发：插件缺省是 1（先补帧再超分），0 必须写出来
						sr_order_value = sro or 1
					end
				end
				local old = params['user-data'] or ''
				if value then
					value = math.min(value, vpy_cap(params.file, old))
				end
				local new = with_multi(old, value, sr_value, sr_order_value, is_dlssg)
				if new ~= old then
					params['user-data'] = (new ~= '' and new or nil)
					changed = true
				end
			elseif filter.name == 'playkit' then
				-- 原生滤镜不认"不指定"：multi 是必填参数，缺省时 vf_playkit 自己会给 6×。
				-- 所以这里始终写一个值，没设过全局倍数就按 NATIVE_DEFAULT（2×）。
				-- 值必须是字符串：mpv 的 set_obj_settings_list 只收
				-- MPV_FORMAT_STRING（m_option.c），写数字会让整次 vf 写入失败，
				-- 表现就是"菜单改了倍数、滤镜没重建"。
				local value = math.min(multi or NATIVE_DEFAULT, PLAYKIT_CAP)
				if tonumber(params.multi) ~= value then
					params.multi = tostring(value)
					changed = true
				end
				-- log 是可选键：没设过就保持滤镜自己的默认（1），设过才写/删。
				if log == nil then
					if params.log ~= nil then
						params.log = nil
						changed = true
					end
				elseif tonumber(params.log) ~= log then
					params.log = tostring(log)
					changed = true
				end
				-- 切镜/去重阈值、VFG 档位同样是可选键：没设过就删掉注入的键，
				-- 让 vf_playkit 回到自己的默认值（0.12 / 0.005 / 1）。
				for _, key in ipairs(EXTRA_ORDER) do
					local value = extras[key]
					if value == nil then
						if injected[key] and params[key] ~= nil then
							params[key] = nil
							changed = true
						end
					else
						local text = extra_text(key, value)
						if tostring(params[key]) ~= text then
							params[key] = text
							changed = true
						end
						injected[key] = true
					end
				end
			end
		end
	end

	return changed
end

local function push(chain)
	applying = true
	local ok, err = pcall(mp.set_property_native, 'vf', chain)
	applying = false
	if not ok then
		msg.warn('改写 vf 失败: ' .. tostring(err))
		return false
	end

	-- 复核要等一拍：mpv 的属性写入是排到播放循环里生效的，立刻读回来可能还是旧链。
	-- 只判断“链上根本没有 multi 这个键”，不比对具体值：另一个脚本紧接着重建链表是常事，
	-- 值不同不代表这次没写成（值域/写入顺序由各脚本自己的观者兜）
	mp.add_timeout(0.5, function()
		if not multi then return end
		local after = mp.get_property_native('vf')
		if type(after) ~= 'table' then return end
		local missing = false
		for _, f in ipairs(after) do
			if f.name == 'vapoursynth' and type(f.params) == 'table'
				and B.parse_user_data(f.params['user-data'] or '').multi == nil then
				missing = true
			end
		end
		if missing then
			msg.warn('倍数没能在滤镜链里生效（脚本冲突或链被反复重建），当前可能仍是脚本默认值')
		end
	end)
	return true
end

-- 把当前设定套到正在跑的滤镜上（clear 时即去掉注入的键）
local function apply_now()
	local chain = mp.get_property_native('vf')
	if type(chain) ~= 'table' then
		return false
	end
	if not rewrite(chain) then
		return false
	end
	return push(chain)
end

-- vpy 报回来的实际倍数（上行 sidecar）用来在 OSD 里显示“实际”值
local function describe()
	local text
	if not multi then
		text = ('倍数：不指定（vpy 用各自默认，原生滤镜 %d×）'):format(NATIVE_DEFAULT)
	else
		text = ('倍数：%d×（已保存）'):format(multi)
	end
	if log == 0 then
		text = text .. '，原生日志：静默'
	elseif log == 1 then
		text = text .. '，原生日志：详细'
	end
	if sr then
		text = text .. '，超分：' .. sr
		if sr_only then
			text = text .. '（仅超分）'
		elseif sro == 0 then
			text = text .. '（先超分后插帧）'
		end
		if sr_sharp then
			text = text .. ('，锐化 %g'):format(sr_sharp)
		end
	end
	local parts = {}
	for _, key in ipairs(EXTRA_ORDER) do
		if extras[key] ~= nil then
			parts[#parts + 1] = ('%s %s'):format(EXTRA_LABELS[key], extra_text(key, extras[key]))
		end
	end
	if #parts > 0 then
		text = text .. '，' .. table.concat(parts, '，')
	end
	return text
end

-- 链上有没有 DLSS-G 预设：超分只注入 MEMC_DLSSG_NV.vpy
local function has_dlssg()
	local chain = mp.get_property_native('vf')
	if type(chain) ~= 'table' then
		return false
	end
	for _, filter in ipairs(chain) do
		if filter.name == 'vapoursynth' and type(filter.params) == 'table'
			and script_name(filter.params.file) == 'MEMC_DLSSG_NV.vpy' then
			return true
		end
	end
	return false
end

-- 链上 DLSS 预设当前的 sr（没有超分 / 没有预设都返回 nil）。
-- SR 会话是进程级单例，播放中换目标或开关超分只有重启 mpv 才可靠，用来提示。
local function chain_sr()
	local chain = mp.get_property_native('vf')
	if type(chain) ~= 'table' then
		return nil
	end
	for _, filter in ipairs(chain) do
		if filter.name == 'vapoursynth' and type(filter.params) == 'table'
			and script_name(filter.params.file) == 'MEMC_DLSSG_NV.vpy' then
			local opts = B.parse_user_data(filter.params['user-data'] or '')
			return opts.sr
		end
	end
	return nil
end

mp.register_script_message('set', function(text)
	local value = tonumber(text)
	if not value then
		mp.osd_message('倍数：无效参数 ' .. tostring(text), 2)
		return
	end

	multi = math.max(MIN_MULTI, math.min(chain_cap(), clamp(value)))
	-- 选了插帧倍数 = 恢复插帧；仅超分模式让位
	sr_only = false
	save_state()
	apply_now()
	mp.osd_message(describe(), 2)
end)

mp.register_script_message('clear', function()
	multi = nil
	save_state()
	apply_now()
	mp.osd_message(describe(), 2)
end)

mp.register_script_message('status', function()
	mp.osd_message(describe(), 3)
end)

-- 原生滤镜的日志开关：0 = 静默（引擎完全不打印），1 = 详细，clear = 跟随滤镜默认。
-- 与倍数一样落盘，并对当前滤镜链立即生效（会重建一次 playkit 滤镜）。
mp.register_script_message('log', function(text)
	if text == 'clear' or text == '' then
		log = nil
	else
		local value = tonumber(text)
		if value ~= 0 and value ~= 1 then
			mp.osd_message('原生日志：无效参数 ' .. tostring(text), 2)
			return
		end
		log = value
	end
	save_state()
	apply_now()
	mp.osd_message(describe(), 2)
end)

-- 原生滤镜的引擎参数：cut（切镜）/ dup（去重）/ mode（VFG 档位）。
-- clear = 回到滤镜默认（0.12 / 0.005 / 1），会重建一次滤镜。
local function set_extra(key, text)
	if text == 'clear' or text == '' then
		extras[key] = nil
	else
		local value = tonumber(text)
		if not value then
			mp.osd_message(('%s：无效参数 %s'):format(EXTRA_LABELS[key], tostring(text)), 2)
			return
		end
		extras[key] = clamp_extra(key, value)
	end
	save_state()
	apply_now()
	mp.osd_message(describe(), 2)
end

for _, key in ipairs(EXTRA_ORDER) do
	mp.register_script_message(key, function(text)
		set_extra(key, text)
	end)
end

-- 超分目标写法（与 vpy 侧 FRAMEGEN_SR_SIZE 同一套）：
--   1080 / 1080p      裸数字 = 限高
--   h:1080 / w:1920   单轴上限
--   h:1080,w:1920     两轴上限，先到的那条轴停住（逗号在 user-data 里是合法的）
--   1920x1080         两轴尺寸（等比源就是该尺寸，否则按上限收）
--   2x / 1.5x / 2倍   相对倍率
--   dlaa             不放大，只在源尺寸超分 + 锐化
-- 这里只做形状校验；「目标不大于源、自动跳过」由 vpy 按源尺寸判。
local function is_sr_target(body)
	local text = body:lower():gsub('%s+', '')
	if text == 'dlaa' then
		return true
	end
	if text:match('^%d+%.?%d*x$') or text:match('^%d+%.?%d+倍$') then
		return true
	end
	if text:match('^%d+x%d+$') or text:match('^%d+ %d+$') then
		return true
	end
	if text:match('^%d+p?$') then
		return true
	end
	local parts = 0
	for part in text:gmatch('[^,]+') do
		local axis, value = part:match('^([hw]):(%d+p?$)')
		if not axis or not value then
			return false
		end
		parts = parts + 1
	end
	return parts > 0
end

-- DLSS 超分：`sr 2x` / `sr 1.5x` / `sr 1080p` / `sr clear`，后缀 only = 仅超分。
-- 目标写法由 vpy 侧（FRAMEGEN_SR_SIZE）按源尺寸折算成绝对像素；这里只负责落盘与注入。
mp.register_script_message('sr', function(text)
	local body = tostring(text or ''):gsub('^%s+', ''):gsub('%s+$', '')
	local before = chain_sr()
	local only = false
	if body:match('%s+only$') then
		only = true
		body = body:gsub('%s+only$', '')
	end
	if body == '' or body == 'clear' or body == 'off' then
		sr = nil
		sr_only = false
	else
		if not is_sr_target(body) then
			mp.osd_message('超分：无效目标 ' .. body, 2)
			return
		end
		sr = body
		sr_only = only
	end
	if sr and not has_dlssg() then
		-- 一键启用：链上没有 DLSS 预设时先套用默认脚本，观察者随后注入 sr
		mp.command('set hwdec auto-copy')
		local ok, result = pcall(mp.command, 'vf set vapoursynth="~~/vs/MEMC_DLSSG_NV.vpy"')
		if not ok or result == false then
			msg.warn('套用 DLSS 预设失败: ' .. tostring(result or 'vf 写入被拒绝'))
			mp.osd_message('超分：找不到 DLSS 预设脚本', 2)
			return
		end
	end
	save_state()
	apply_now()
	local text = describe()
	-- SR 会话是进程级单例：播放中换目标/开关超分要重启才稳妥
	if before ~= sr and (before or sr) then
		text = text .. '；超分改动需重启 mpv 生效'
	end
	mp.osd_message(text, 3)
end)

-- 超分锐化：`srsharp 0.4` / `srsharp -0.3` / `srsharp clear`（-1..1，0 = 运行时默认）。
-- 走插件的 sr_sharpness；没有 sr 时先记下，等开超分/DLAA 再生效。
mp.register_script_message('srsharp', function(text)
	local body = tostring(text or ''):gsub('^%s+', ''):gsub('%s+$', '')
	if body == '' or body == 'clear' or body == 'off' then
		sr_sharp = nil
	else
		local value = tonumber(body)
		if not value or value < -1 or value > 1 then
			mp.osd_message('超分锐化：无效参数 ' .. body, 2)
			return
		end
		sr_sharp = (value == 0) and nil or value
	end
	save_state()
	apply_now()
	local text = describe()
	if sr_sharp ~= nil and not sr then
		text = text .. '；开超分后才生效'
	end
	mp.osd_message(text, 3)
end)

-- 超分顺序：0 = 先超分再插帧（零拷贝），1 = 先插帧再超分；clear = 默认 1
mp.register_script_message('sro', function(text)
	if text == 'clear' or text == '' then
		sro = nil
	else
		local value = tonumber(text)
		if value ~= 0 and value ~= 1 then
			mp.osd_message('超分顺序：无效参数 ' .. tostring(text), 2)
			return
		end
		sro = value
	end
	save_state()
	apply_now()
	local text = describe()
	if sr and has_dlssg() then
		text = text .. '；超分改动需重启 mpv 生效'
	end
	mp.osd_message(text, 3)
end)

-- 原生滤镜的套用：菜单命令把 vf 规格（playkit:param=value:…）发过来，这里连同当前
-- 倍数一次写进 `vf set`，所以引擎只初始化一次。规格里不带 multi（带了也以这里为准）。
mp.register_script_message('native', function(spec)
	if type(spec) ~= 'string' or spec == '' then
		mp.osd_message('原生滤镜：缺少 vf 规格', 2)
		return
	end

	local value = math.min(multi or NATIVE_DEFAULT, PLAYKIT_CAP)
	-- 切镜/去重/档位也在第一次建滤镜时就带上，避免"先建默认档、再重建到目标档"
	local extra = ''
	for _, key in ipairs(EXTRA_ORDER) do
		if extras[key] ~= nil then
			extra = extra .. (':%s=%s'):format(key, extra_text(key, extras[key]))
			injected[key] = true
		end
	end
	local suffix = (log ~= nil and (':log=%d'):format(log) or '') .. extra
	local name, rest = spec:match('^([^:]+):(.+)$')
	local with_multi
	if name then
		with_multi = ('%s:multi=%d%s:%s'):format(name, value, suffix, rest)
	else
		-- 只有一个滤镜名，没有参数
		with_multi = ('%s:multi=%d%s'):format(spec, value, suffix)
	end

	-- 与 push() 同样的守卫：观察者不要把我们这次的写入再套一遍
	applying = true
	local ok, err = pcall(mp.command, 'vf set ' .. with_multi)
	applying = false
	if not ok then
		msg.warn('原生滤镜套用失败: ' .. tostring(err))
		mp.osd_message('原生滤镜：套用失败（见日志）', 2)
		return
	end
	mp.osd_message(('原生滤镜：%d×'):format(value), 2)
end)

-- 预设套用时补上同一个值：menu.conf / 键位都是 `vf set vapoursynth=…`，
-- 命令本身不带倍数，由这里统一注入
mp.observe_property('vf', 'native', function(_, chain)
	if applying or not (multi or log ~= nil or sr or sr_sharp ~= nil or extras.cut or extras.dup or extras.mode)
		or type(chain) ~= 'table' then
		return
	end
	if rewrite(chain) then
		push(chain)
	end
end)

load_state()
if multi then
	msg.info(('启动时恢复倍数设定 %d×'):format(multi))
end
if log ~= nil then
	msg.info(('启动时恢复原生日志设定 log=%d'):format(log))
end
for _, key in ipairs(EXTRA_ORDER) do
	if extras[key] ~= nil then
		msg.info(('启动时恢复%s设定 %s'):format(EXTRA_LABELS[key], extra_text(key, extras[key])))
	end
end
if sr then
	msg.info(('启动时恢复超分设定 %s%s'):format(sr, sr_only and '（仅超分）' or ''))
end
