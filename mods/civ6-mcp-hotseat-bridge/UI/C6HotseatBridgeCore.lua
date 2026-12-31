-- ===========================================================================
-- civ6-mcp Hotseat Bridge: core
--
-- In a local hotseat game the FireTuner port is closed, so the civ6-mcp
-- server cannot reach the game the usual way. This file gives it another
-- way in: a few times a second it include()s a command file that the server
-- rewrites, runs a command it has not run before, and prints the reply to
-- Lua.log, where the server reads it.
--
-- HOTSEAT ONLY. C6HB_Start() checks the session with the game's own
-- GameConfiguration API and does nothing at all (no polling, no file reads)
-- unless the session is a local hotseat game. A missing or failing check
-- counts as "not hotseat".
--
-- Lines printed to Lua.log (the game prefixes each with "<Context>: "):
--
--   C6HB|0|S|<on|off>|<protocol>|<mode>|<seat>|<reason>   once, at start
--   C6HB|0|T|<seat>|<turn>                 a hotseat turn began for <seat>
--   C6HB|<id>|B|<protocol>                 command <id> picked up
--   C6HB|<id>|P|<n>|<text>                 chunk n: part of a line, more follows
--   C6HB|<id>|O|<n>|<text>                 chunk n: a line of output (or its end)
--   C6HB|<id>|E|<n>|<text>                 chunk n: the command failed, with why
--   C6HB|<id>|X|<chunks>|<ok|error>|<seat>|<turn>   end of the reply
--
-- <n> counts the P, O and E lines of one reply from 1. <chunks> in the X
-- line is how many there were, so a reader can tell a complete reply from
-- one that lost lines. <seat> is Game.GetLocalPlayer(): in hotseat it is
-- the player whose turn it is on this PC, and it changes at each hand-off.
-- ===========================================================================

C6HB_PROTOCOL = 1

-- ---------------------------------------------------------------------------
-- Command surface
--
-- true  (this prototype): a command of kind "lua" is compiled and run as
--        given. The civ6-mcp server works by sending Lua, so this is what
--        makes the existing tools work unchanged. It also makes the mod a
--        general "run this Lua" executor for anything that can write to the
--        mod's folder on this PC.
-- false (allow-list mode): kind "lua" is refused. Only kind "call" works: a
--        name from the COMMANDS table below plus plain arguments. Nothing
--        from the command file is ever compiled.
-- ---------------------------------------------------------------------------
local ALLOW_RAW_LUA = true
-- For a host offering read-only file access, configure the absolute path
-- to UI/c6hb_command.txt here. Never include the writable file in this mode.
local DATA_PATH = nil

local POLL_SECONDS = 0.2 -- how often the command file is re-read
local MAX_TEXT = 1200 -- most text bytes in one printed line (Lua.log cuts lines near 2000)
local COMMAND_FILE = "c6hb_command" -- include() name of UI/c6hb_command.lua
local SEEN_LIMIT = 256 -- command ids remembered, oldest forgotten first
local TAG = "C6HB"

local rawPrint = print -- the game's print, kept before any command can replace it

local m_started = false
local m_active = false
local m_elapsed = 0
local m_seen = {} -- id -> true
local m_seenOrder = {} -- ids, oldest first
local m_seenHead = 1

-- ---------------------------------------------------------------------------
-- Session and seat
-- ---------------------------------------------------------------------------

-- Calls GameConfiguration.<name>() and returns "yes", "no", "missing" or "error".
local function probe(name)
	local found, fn = pcall(function()
		return GameConfiguration[name]
	end)
	if not found or type(fn) ~= "function" then
		return "missing"
	end
	local ok, value = pcall(fn)
	if not ok then
		return "error"
	end
	if value == true then
		return "yes"
	elseif value == false then
		return "no"
	end
	return "error"
end

-- Whether the bridge may run in this session, and why (not).
local function sessionCheck()
	local hotseat = probe("IsHotseat")
	if hotseat ~= "yes" then
		if hotseat == "no" then
			return false, "not a hotseat session"
		end
		return false, "GameConfiguration.IsHotseat is " .. hotseat
	end
	local network = probe("IsNetworkMultiplayer")
	if network ~= "no" then
		if network == "yes" then
			return false, "network multiplayer session"
		end
		return false, "GameConfiguration.IsNetworkMultiplayer is " .. network
	end
	-- Further "this is not a local game" checks. Not every build has them
	-- all, so a missing one is skipped; "yes" or a failure keeps the bridge off.
	local others = { "IsInternetMultiplayer", "IsLanMultiplayer", "IsPlayByCloud" }
	for _, name in ipairs(others) do
		local answer = probe(name)
		if answer == "yes" or answer == "error" then
			return false, "GameConfiguration." .. name .. " is " .. answer
		end
	end
	return true, "local hotseat session"
end

local function localSeat()
	local ok, seat = pcall(function()
		return Game.GetLocalPlayer()
	end)
	if ok and type(seat) == "number" then
		return seat
	end
	return -1
end

local function gameTurn()
	local ok, turn = pcall(function()
		return Game.GetCurrentGameTurn()
	end)
	if ok and type(turn) == "number" then
		return turn
	end
	return -1
end

-- ---------------------------------------------------------------------------
-- Replies
-- ---------------------------------------------------------------------------

local function frame(id, kind, rest)
	rawPrint(TAG .. "|" .. id .. "|" .. kind .. "|" .. rest)
end

-- Where to cut a line that is too long: at most MAX_TEXT bytes, and not in
-- the middle of a UTF-8 character.
local function cutPoint(line)
	local cut = MAX_TEXT
	while cut > MAX_TEXT - 4 do
		local nextByte = string.byte(line, cut + 1)
		if nextByte ~= nil and nextByte >= 128 and nextByte < 192 then
			cut = cut - 1
		else
			break
		end
	end
	return cut
end

local function newReply(id)
	local reply = { chunks = 0 }

	local function chunk(kind, text)
		reply.chunks = reply.chunks + 1
		frame(id, kind, tostring(reply.chunks) .. "|" .. text)
	end

	-- One or more lines of output. A long line goes out as P chunks and a final O.
	function reply.write(text)
		text = string.gsub(tostring(text), "\r", "")
		for line in string.gmatch(text .. "\n", "([^\n]*)\n") do
			while #line > MAX_TEXT do
				local cut = cutPoint(line)
				chunk("P", string.sub(line, 1, cut))
				line = string.sub(line, cut + 1)
			end
			chunk("O", line)
		end
	end

	-- Why the command failed: one line, cut to fit.
	function reply.fail(message)
		message = string.gsub(tostring(message), "[\r\n]+", " / ")
		if #message > MAX_TEXT then
			message = string.sub(message, 1, cutPoint(message))
		end
		chunk("E", message)
	end

	function reply.finish(ok)
		local status = ok and "ok" or "error"
		frame(id, "X", table.concat({ tostring(reply.chunks), status, tostring(localSeat()), tostring(gameTurn()) }, "|"))
	end

	return reply
end

-- ---------------------------------------------------------------------------
-- Allow-list commands (kind "call")
--
-- Each entry takes the argument list from the command file and a function
-- that writes a line of output; it returns nothing on success, or raises
-- (error("...")) with a message for the caller. An entry must check every
-- argument it uses: type, range, and that it names something the seat at
-- the keyboard may see or do. Nothing here may compile text from the
-- command file. This table is the whole command surface when ALLOW_RAW_LUA
-- is false; the entries below are the start of it.
-- ---------------------------------------------------------------------------
local COMMANDS = {}

-- Is the bridge alive?
function COMMANDS.ping(args, write)
	write("pong")
end

-- The state of the hotseat hand-off screen (PlayerChange, a context of the
-- game's own InGame UI), read from outside it:
--   "none"     not showing
--   "handoff"  showing "<PLAYER> - Save Game / Start Turn" for the local player
--   "wait"     showing "please wait" (turns are being processed)
--   "unknown"  could not be read
-- Returns the state, the screen's context and its dialog box.
local function handoffScreen()
	local found, context = pcall(function()
		return ContextPtr:LookUpControl("/InGame/PlayerChange")
	end)
	if not found or context == nil then
		return "unknown"
	end
	local read, hidden = pcall(function()
		return context:IsHidden()
	end)
	if not read or type(hidden) ~= "boolean" then
		return "unknown"
	end
	if hidden then
		return "none", context
	end
	local foundBox, box = pcall(function()
		return ContextPtr:LookUpControl("/InGame/PlayerChange/PopupAlphaIn")
	end)
	if not foundBox or box == nil then
		return "unknown", context
	end
	local readBox, boxHidden = pcall(function()
		return box:IsHidden()
	end)
	if not readBox or type(boxHidden) ~= "boolean" then
		return "unknown", context
	end
	if boxHidden then
		return "wait", context, box
	end
	return "handoff", context, box
end

-- Whether the seat has a hotseat password: "yes", "no" or "unknown". The
-- password itself never leaves this function.
local function seatHasPassword(seat)
	local ok, password = pcall(function()
		return PlayerConfigurations[seat]:GetHotseatPassword()
	end)
	if not ok or type(password) ~= "string" then
		return "unknown"
	end
	if password == "" then
		return "no"
	end
	return "yes"
end

local function yesNo(fn)
	local ok, value = pcall(fn)
	if ok and type(value) == "boolean" then
		return value and "yes" or "no"
	end
	return "unknown"
end

-- Whose turn it is on this PC and what is on screen. One line of
-- key=value fields separated by "|":
--   seat      Game.GetLocalPlayer()
--   turn      the game turn
--   active    is that seat's turn active (yes/no/unknown)
--   screen    the hand-off screen: none/handoff/wait/unknown
--   password  does that seat have a hotseat password (yes/no/unknown)
--   paused    has that seat asked for a pause, as the hand-off screen does
--   humans    the living human seats, comma separated
--   leader    that seat's leader type
function COMMANDS.status(args, write)
	local seat = localSeat()
	local screen = handoffScreen()
	local humans = {}
	pcall(function()
		for _, player in ipairs(PlayerManager.GetAliveMajors()) do
			if player:IsHuman() then
				humans[#humans + 1] = tostring(player:GetID())
			end
		end
	end)
	local leader = "unknown"
	pcall(function()
		local name = PlayerConfigurations[seat]:GetLeaderTypeName()
		if type(name) == "string" then
			leader = string.gsub(name, "[^%w_]", "_")
		end
	end)
	write(table.concat({
		"seat=" .. seat,
		"turn=" .. gameTurn(),
		"active=" .. yesNo(function()
			return Players[seat]:IsTurnActive()
		end),
		"screen=" .. screen,
		"password=" .. seatHasPassword(seat),
		"paused=" .. yesNo(function()
			return PlayerConfigurations[seat]:GetWantsPause()
		end),
		"humans=" .. table.concat(humans, ","),
		"leader=" .. leader,
	}, "|"))
end

-- Start the local player's turn from the hand-off screen: the steps of the
-- screen's own Start Turn button (OnOk in the game's PlayerChange.lua),
-- done from outside its context. It never enters, reads out or skips a
-- hotseat password: if the seat has one, a person must type it. Replies:
--   STARTED|<seat>|<turn>
--   NOT_AT_HANDOFF|<screen state>     nothing to press
--   PASSWORD_REQUIRED|<seat>          a person must enter the password
function COMMANDS.begin_turn(args, write)
	local seat = localSeat()
	local screen, context, box = handoffScreen()
	if screen ~= "handoff" then
		write("NOT_AT_HANDOFF|" .. screen)
		return
	end
	local password = seatHasPassword(seat)
	if password == "yes" then
		write("PASSWORD_REQUIRED|" .. seat)
		return
	elseif password ~= "no" then
		error("cannot tell whether seat " .. seat .. " has a hotseat password; not starting the turn", 0)
	end
	pcall(function()
		EffectsManager:ResumeAllEffects()
	end)
	-- The screen pauses the game for the seat; Start Turn takes the pause back.
	local config = PlayerConfigurations[seat]
	if config:GetWantsPause() then
		config:SetWantsPause(false)
		Network.BroadcastPlayerInfo()
	end
	LuaEvents.PlayerChange_Close(seat)
	UIManager:DequeuePopup(context)
	box:SetHide(true)
	pcall(function()
		box:SetToBeginning()
	end)
	pcall(function()
		ContextPtr:LookUpControl("/InGame/PlayerChange/PopupSlideIn"):SetToBeginning()
	end)
	write("STARTED|" .. seat .. "|" .. gameTurn())
end

-- Returns its one string argument. Shows the argument checks a real command needs.
function COMMANDS.echo(args, write)
	local text = args[1]
	if type(text) ~= "string" or #text > 200 then
		error("echo takes one string of at most 200 characters", 0)
	end
	write(text)
end

local function runNamed(cmd, reply)
	if type(cmd.name) ~= "string" then
		return false, "call: missing command name"
	end
	local handler = COMMANDS[cmd.name]
	if type(handler) ~= "function" then
		return false, "call: unknown command '" .. cmd.name .. "'"
	end
	local args = cmd.args
	if args == nil then
		args = {}
	end
	if type(args) ~= "table" then
		return false, "call: args must be a list"
	end
	local ok, err = pcall(handler, args, reply.write)
	if not ok then
		return false, "call " .. cmd.name .. ": " .. tostring(err)
	end
	return true
end

-- ---------------------------------------------------------------------------
-- Raw Lua (kind "lua"), only when ALLOW_RAW_LUA is true
-- ---------------------------------------------------------------------------

local function runRawLua(cmd, reply)
	if not ALLOW_RAW_LUA then
		return false, "raw Lua is disabled in this build of the bridge (allow-list mode); use a named command"
	end
	if type(cmd.code) ~= "string" then
		return false, "lua: missing code"
	end
	local chunk, compileError = loadstring(cmd.code, "=c6hb")
	if chunk == nil then
		return false, "compile: " .. tostring(compileError)
	end
	-- The command's print() calls become the reply instead of raw log lines.
	local savedPrint = print
	print = function(...)
		local parts = {}
		for i = 1, select("#", ...) do
			parts[#parts + 1] = tostring((select(i, ...)))
		end
		reply.write(table.concat(parts, "\t"))
	end
	local ok, runError = pcall(chunk)
	print = savedPrint
	if not ok then
		return false, "runtime: " .. tostring(runError)
	end
	return true
end

-- ---------------------------------------------------------------------------
-- The executor: the one place a command is turned into an effect.
-- Returns true, or false and a message.
-- ---------------------------------------------------------------------------
local function execute(cmd, reply)
	if cmd.kind == "call" then
		return runNamed(cmd, reply)
	elseif cmd.kind == "lua" then
		return runRawLua(cmd, reply)
	end
	return false, "unknown command kind '" .. tostring(cmd.kind) .. "'"
end

-- ---------------------------------------------------------------------------
-- Command file
-- ---------------------------------------------------------------------------

local function remember(id)
	m_seen[id] = true
	m_seenOrder[#m_seenOrder + 1] = id
	if #m_seenOrder - m_seenHead + 1 > SEEN_LIMIT then
		m_seen[m_seenOrder[m_seenHead]] = nil
		m_seenOrder[m_seenHead] = false
		m_seenHead = m_seenHead + 1
	end
end

-- Re-reads the command file. Returns the command table, or nil when the file
-- holds no command or one that is not well formed.
local function readNamedRequest()
	local file = io.open(DATA_PATH, "rb")
	if not file then return nil end
	local text = file:read(512)
	file:close()
	if not text or #text >= 512 then return nil end
	local id, seat, name, hex = text:match("^C6HB|([%w_%-]+)|([%d%-]+)|([a-z_]+)|(%x*)$")
	if not id or #id > 64 or id == "0" or #name > 32 then return nil end
	if seat ~= "-" and not seat:match("^%d%d?$") then return nil end
	local args = {}
	if name == "echo" then
		if #hex > 400 or #hex % 2 ~= 0 then return nil end
		args[1] = hex:gsub("%x%x", function(pair) return string.char(tonumber(pair, 16)) end)
	elseif hex ~= "" then
		return nil
	end
	return { id = id, seat = tonumber(seat), kind = "call", name = name, args = args }
end

local function readCommand()
	if not ALLOW_RAW_LUA then
		local ok, cmd = pcall(readNamedRequest)
		if ok then return cmd end
		return nil
	end
	C6HB_COMMAND = nil
	local ok = pcall(include, COMMAND_FILE)
	local cmd = C6HB_COMMAND
	C6HB_COMMAND = nil
	if not ok or type(cmd) ~= "table" then
		return nil
	end
	local id = cmd.id
	if type(id) ~= "string" or #id == 0 or #id > 64 or string.find(id, "[^%w_%-]") ~= nil or id == "0" then
		return nil
	end
	return cmd
end

local function handle(cmd)
	local id = cmd.id
	if m_seen[id] then
		return
	end
	remember(id)
	-- The session type cannot change under a running game, but the rule is
	-- cheap to hold on every command.
	local allowed, reason = sessionCheck()
	if not allowed then
		m_active = false
		rawPrint(TAG .. "|0|S|off|" .. C6HB_PROTOCOL .. "|none|" .. localSeat() .. "|" .. reason)
		return
	end
	frame(id, "B", tostring(C6HB_PROTOCOL))
	local reply = newReply(id)
	local ok, message
	if cmd.seat ~= nil and cmd.seat ~= localSeat() then
		-- The server asked for one seat only and another player is at the keyboard.
		ok = false
		message = "seat: command is for seat " .. tostring(cmd.seat) .. " but the local player is seat " .. tostring(localSeat())
	else
		local ran, result, detail = pcall(execute, cmd, reply)
		if ran then
			ok = result
			message = detail
		else
			ok = false
			message = "bridge: " .. tostring(result)
		end
	end
	if not ok then
		reply.fail(message)
	end
	reply.finish(ok == true)
end

local function onUpdate(deltaSeconds)
	if not m_active then
		return
	end
	m_elapsed = m_elapsed + (tonumber(deltaSeconds) or 0)
	if m_elapsed < POLL_SECONDS then
		return
	end
	m_elapsed = 0
	local cmd = readCommand()
	if cmd ~= nil then
		handle(cmd)
	end
end

-- ---------------------------------------------------------------------------
-- Start
-- ---------------------------------------------------------------------------

function C6HB_Start()
	if m_started then
		return m_active
	end
	m_started = true
	local mode = ALLOW_RAW_LUA and "raw-lua" or "allow-list"
	local allowed, reason = sessionCheck()
	if not allowed then
		rawPrint(TAG .. "|0|S|off|" .. C6HB_PROTOCOL .. "|" .. mode .. "|" .. localSeat() .. "|" .. reason)
		return false
	end
	if not ALLOW_RAW_LUA and (not DATA_PATH or not io or type(io.open) ~= "function") then
		rawPrint(TAG .. "|0|S|off|" .. C6HB_PROTOCOL .. "|" .. mode .. "|" .. localSeat() .. "|named mode needs DATA_PATH and a data file reader")
		return false
	end
	-- A command left in the file from before this game was loaded is old news.
	local stale = readCommand()
	if stale ~= nil then
		remember(stale.id)
	end
	m_active = true
	rawPrint(TAG .. "|0|S|on|" .. C6HB_PROTOCOL .. "|" .. mode .. "|" .. localSeat() .. "|" .. reason)
	-- One line per hotseat hand-off, so the server can follow the seat
	-- without asking.
	pcall(function()
		Events.LocalPlayerTurnBegin.Add(function()
			if m_active then
				rawPrint(TAG .. "|0|T|" .. localSeat() .. "|" .. gameTurn())
			end
		end)
	end)
	-- A context added by a mod starts hidden, and a hidden context gets no
	-- update ticks. This one has nothing to draw, so showing it changes
	-- nothing on screen.
	ContextPtr:SetHide(false)
	ContextPtr:SetUpdate(onUpdate)
	return true
end
