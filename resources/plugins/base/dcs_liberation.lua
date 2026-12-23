-- the state.json file will be updated according to this schedule, and also on each destruction or capture event
local WRITESTATE_SCHEDULE_IN_SECONDS = 60

logger = mist.Logger:new("DCSLiberation", "info")
logger:info("Check that json.lua is loaded : json = "..tostring(json))

last_write_simulation_time_seconds = 0
simulation_time_seconds = 0
crash_events = {} -- killed aircraft will be added via S_EVENT_CRASH event
dead_events = {} -- killed units will be added via S_EVENT_DEAD event
unit_lost_events = {} -- killed units will be added via S_EVENT_UNIT_LOST
kill_events = {} -- killed units will be added via S_EVENT_KILL 
base_capture_events = {}
destroyed_objects_positions = {} -- will be added via S_EVENT_DEAD event
killed_ground_units = {} -- keep track of static ground object deaths
unit_hit_point_updates = {} -- stores updates to unit hit points, triggered by S_EVENT_HIT
local aircraft_base_events = {} -- aircraft departures and landings for carrier losses
local unit_loss_times = {} -- first destruction time for each ship
local known_ships = {}
local last_aircraft_base_event = {}
mission_ended = false

local function ends_with(str, ending)
   return ending == "" or str:sub(-#ending) == ending
end

local function messageAll(message)
    local msg = {}
    msg.text = message
    msg.displayTime = 25
    msg.msgFor = {coa = {'all'}}
    mist.message.add(msg)
end

function write_state()
    if not mission_ended and simulation_time_seconds - last_write_simulation_time_seconds < WRITESTATE_SCHEDULE_IN_SECONDS then
        return nil
    end

    local _debriefing_file_location = debriefing_file_location
    if not debriefing_file_location then 
        _debriefing_file_location = "[nil]"
    end

    local fp = io.open(_debriefing_file_location, 'w')
    local game_state = {
        ["crash_events"] = crash_events,
        ["dead_events"] = dead_events,
        ["base_capture_events"] = base_capture_events,
		["unit_lost_events"] = unit_lost_events,
		["kill_events"] = kill_events,
        ["mission_ended"] = mission_ended,
        ["aircraft_base_events"] = aircraft_base_events,
        ["unit_loss_times"] = unit_loss_times,
        ["destroyed_objects_positions"] = destroyed_objects_positions,
		["killed_ground_units"] = killed_ground_units,
		["unit_hit_point_updates"] = unit_hit_point_updates,
		["simulation_time_seconds"] = simulation_time_seconds
    }
    if not json then
        local message = string.format("Unable to save DCS Liberation state to %s, JSON library is not loaded !", _debriefing_file_location)
        logger:error(message)
        messageAll(message)
    end
    fp:write(json:encode(game_state))
    fp:close()
    last_write_simulation_time_seconds = simulation_time_seconds
end

local function canWrite(name)
    local f = io.open(name, "w")
    if f then
        f:close()
        return true
    end
    return false
end

local function testDebriefingFilePath(folderPath, folderName, useCurrentStamping)
    if folderPath then
        local filePath = nil
        if not ends_with(folderPath, "\\") then
            folderPath = folderPath .. "\\"
        end
        if useCurrentStamping then
            filePath = string.format("%sstate-%s.json",folderPath, tostring(os.time()))
        else 
            filePath = string.format("%sstate.json",folderPath)
        end
        local isOk = canWrite(filePath)
        if isOk then 
            logger:info(string.format("The state.json file will be created in %s : (%s)",folderName, filePath))
            return filePath
        end
    end
    return nil
end

local function discoverDebriefingFilePath()   
    -- establish a search pattern into the following modes
    -- 1. Environment variable LIBERATION_EXPORT_DIR, to support dedicated server hosting
    -- 2. Embedded DCS Liberation dcsLiberation.installPath (set by the app to its install path), to support locally hosted single player
    -- 3. System temporary folder, as set in the TEMP environment variable
    -- 4. Working directory.
    
    local useCurrentStamping = nil
    if os then  
        useCurrentStamping = os.getenv("LIBERATION_EXPORT_STAMPED_STATE")
    end

    local installPath = nil
    if dcsLiberation then 
        installPath = dcsLiberation.installPath 
    end
    
    if os then
        local result = nil
        -- try using the LIBERATION_EXPORT_DIR environment variable
        result = testDebriefingFilePath(os.getenv("LIBERATION_EXPORT_DIR"), "LIBERATION_EXPORT_DIR", useCurrentStamping)
        if result then
            return result
        end
        -- no joy ? maybe there is a valid path in the mission ?
        result = testDebriefingFilePath(installPath, "the DCS Liberation install folder", useCurrentStamping)
        if result then
            return result
        end
        -- there's always the possibility of using the system temporary folder
        result = testDebriefingFilePath(os.getenv("TEMP"), "TEMP", useCurrentStamping)
        if result then
            return result
        end
    end

    -- nothing worked, let's try the last resort folder : current directory.
    if lfs then
        return testDebriefingFilePath(lfs.writedir().."Missions\\", "the working directory", useCurrentStamping)
    end
    
    return nil
end

debriefing_file_location = discoverDebriefingFilePath()

write_state_error_handling = function()
    local _debriefing_file_location = debriefing_file_location
    if not debriefing_file_location then 
        _debriefing_file_location = "[nil]"
        logger:error("Unable to find where to write DCS Liberation state")
    end
    write_success, return_value = pcall(write_state)
    if write_success then
    else
	    messageAll("Unable to write DCS Liberation state to ".._debriefing_file_location..
                "\nYou can abort the mission in DCS Liberation.\n"..
                "\n\nPlease fix your setup in DCS Liberation, make sure you are pointing to the right installation directory from the File/Preferences menu. Then after fixing the path restart DCS Liberation, and then restart DCS."..
                "\n\nYou can also try to fix the issue manually by replacing the file <dcs_installation_directory>/Scripts/MissionScripting.lua by the one provided there : <dcs_liberation_folder>/resources/scripts/MissionScripting.lua. And then restart DCS. (This will also have to be done again after each DCS update)"..
                "\n\nIt's not worth playing, the state of the mission will not be recorded.")
    end

    -- reschedule
    mist.scheduleFunction(write_state_error_handling, {}, timer.getTime() + WRITESTATE_SCHEDULE_IN_SECONDS)
end

function update_hit_points(event)
	local update = {}
	update.name = event.target:getName()
	get_life_success, update.hit_points = pcall(event.target.getLife, event.target)
	if get_life_success then
		unit_hit_point_updates[#unit_hit_point_updates + 1] = update
		write_state()
	end
end 

activeWeapons = {}
local snapshotAirborne
local function recordLossTime(unit, time)
    local ok, name = pcall(unit.getName, unit)
    if not ok or not name then return end
    if not known_ships[name] then
        local desc_ok, desc = pcall(unit.getDesc, unit)
        if not desc_ok or not desc or desc.category ~= Unit.Category.SHIP then return end
        known_ships[name] = true
    end
    if not unit_loss_times[name] or time < unit_loss_times[name] then
        local first_loss = unit_loss_times[name] == nil
        unit_loss_times[name] = time
        -- Observe aircraft still in the air at the destruction of a known deck,
        -- even when a takeoff event was missed. Do not poll on every ground loss.
        if first_loss and dcsLiberation and dcsLiberation.Carriers then
            for _, carrier in pairs(dcsLiberation.Carriers) do
                if carrier.unit_name == name then snapshotAirborne(time); break end
            end
        end
    end
end

local function recordAircraftBaseEvent(unit, kind, place, time)
    if not unit then return end
    local ok, desc = pcall(unit.getDesc, unit)
    if not ok or not desc or (desc.category ~= Unit.Category.AIRPLANE and
        desc.category ~= Unit.Category.HELICOPTER) then return end
    local name_ok, name = pcall(unit.getName, unit)
    if not name_ok or not name then return end
    local place_name = nil
    if place then
        local place_ok, result = pcall(place.getName, place)
        if place_ok then place_name = result end
    end
    local previous = last_aircraft_base_event[name]
    -- RUNWAY_TOUCH/LAND and RUNWAY_TAKEOFF/TAKEOFF may describe the same transition.
    if previous and previous.kind == kind and
        (previous.place == place_name or place_name == nil) then return end
    local observation = {name = name, kind = kind, place = place_name, time = time}
    aircraft_base_events[#aircraft_base_events + 1] = observation
    last_aircraft_base_event[name] = observation
end

local function recordInitialState(unit, time)
    local active_ok, active = pcall(unit.isActive, unit)
    if active_ok and not active then return end
    local desc_ok, desc = pcall(unit.getDesc, unit)
    if not desc_ok or not desc then return end
    if desc.category == Unit.Category.SHIP then
        local ok, name = pcall(unit.getName, unit)
        if ok and name then known_ships[name] = true end
    elseif desc.category == Unit.Category.AIRPLANE or desc.category == Unit.Category.HELICOPTER then
        local ok, airborne = pcall(unit.inAir, unit)
        if ok then
            recordAircraftBaseEvent(unit, airborne and "airborne" or "grounded", nil, time)
        end
    end
end

snapshotAirborne = function(time)
    for _, side in ipairs({coalition.side.BLUE, coalition.side.RED}) do
        for _, category in ipairs({Group.Category.AIRPLANE, Group.Category.HELICOPTER}) do
            for _, group in ipairs(coalition.getGroups(side, category) or {}) do
                for _, unit in ipairs(group:getUnits() or {}) do
                    local ok, airborne = pcall(unit.inAir, unit)
                    if ok and airborne then recordAircraftBaseEvent(unit, "airborne", nil, time) end
                end
            end
        end
    end
end

local function onEvent(event)

	simulation_time_seconds = event.time

    if event.id == world.event.S_EVENT_TAKEOFF or event.id == world.event.S_EVENT_RUNWAY_TAKEOFF then
        recordAircraftBaseEvent(event.initiator, "airborne", event.place, event.time)
    elseif event.id == world.event.S_EVENT_LAND or event.id == world.event.S_EVENT_RUNWAY_TOUCH then
        recordAircraftBaseEvent(event.initiator, "landed", event.place, event.time)
    elseif event.id == world.event.S_EVENT_BIRTH and event.initiator then
        -- Includes air-start flights that never emit a takeoff event.
        recordInitialState(event.initiator, event.time)
    end

    if (event.id == world.event.S_EVENT_CRASH or event.id == world.event.S_EVENT_UNIT_LOST or
        event.id == world.event.S_EVENT_DEAD) and event.initiator then
        recordLossTime(event.initiator, event.time)
    elseif event.id == world.event.S_EVENT_KILL and event.target then
        recordLossTime(event.target, event.time)
    end

    if event.id == world.event.S_EVENT_CRASH and event.initiator then
        crash_events[#crash_events + 1] = event.initiator.getName(event.initiator)
        write_state()
    end
   
    if event.id == world.event.S_EVENT_UNIT_LOST and event.initiator then
        unit_lost_events[#unit_lost_events + 1] = event.initiator.getName(event.initiator)
        write_state()
    end
	
	if event.id == world.event.S_EVENT_KILL and event.target then
        kill_events[#kill_events + 1] = event.target.getName(event.target)
        write_state()
    end

    if event.id == world.event.S_EVENT_DEAD and event.initiator then
	    get_initiator_name_success, initiator_name = pcall(event.initiator.getName, event.initiator)
		if get_initiator_name_success then
			dead_events[#dead_events + 1] = event.initiator.getName(event.initiator)
			local position = event.initiator.getPosition(event.initiator)
			local destruction = {}
			destruction.x = position.p.x
			destruction.y = position.p.y
			destruction.z = position.p.z
			destruction.type = event.initiator:getTypeName()
			destruction.orientation = mist.getHeading(event.initiator) * 57.3
			destroyed_objects_positions[#destroyed_objects_positions + 1] = destruction
			write_state()
		end
    end
	
	if event.id == world.event.S_EVENT_HIT then
        target_category = event.target:getCategory()
		if target_category == Object.Category.UNIT then
			-- check on the health of the target 1 second after as the life value is sometimes not updated
			-- at the time of the event
			timer.scheduleFunction(update_hit_points, event, timer.getTime() + 1)
		end
	end

    if event.id == world.event.S_EVENT_MISSION_END then
        mission_ended = true
        write_state()
    end

end

mist.addEventHandler(onEvent)

-- Active groups may already exist when the handler is installed.
for _, side in ipairs({coalition.side.BLUE, coalition.side.RED}) do
    for _, category in ipairs({Group.Category.AIRPLANE, Group.Category.HELICOPTER, Group.Category.SHIP}) do
        for _, group in ipairs(coalition.getGroups(side, category) or {}) do
            for _, unit in ipairs(group:getUnits() or {}) do
                recordInitialState(unit, timer.getTime())
            end
        end
    end
end

-- create the state.json file and start the scheduling
write_state_error_handling()