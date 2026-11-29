-- API endpoints built from the other examples with zest.call: they need
-- sessions.lua, rate_limit.lua, locks.lua and bank.lua loaded too.
--
-- zest.call runs a function registered by any script, as `call` from a client
-- does: the arguments are converted with tostring, and the result is a string
-- ("" for nil). A failure in the called function raises a Lua error, which
-- pcall can catch. Calls nested more than 16 levels deep stop with code 604.
--
--   call session_open "tok-1" "alice" "1800"
--   call deposit "alice" "10000"
--   call api_transfer "tok-1" "bob" "2500"   -> "7500", alice's balance after the transfer
--   call api_transfer "bad" "bob" "2500"     -> 600, not logged in
--   call api_balance "tok-1"                 -> "7500"

local REQUESTS_PER_MINUTE = 10

-- The user of a session, whose expiration slides with each request
local function current_user(token)
    local user = zest.call("session_user", token)
    if user == "" then
        error("not logged in", 0)
    end
    zest.call("session_touch", token, 1800)
    return user
end

local function check_rate(user)
    local verdict = zest.call("allow", "api:" .. user, REQUESTS_PER_MINUTE, 60)
    if verdict ~= "allowed" then
        error("too many requests, retry in " .. verdict:sub(#"blocked:" + 1) .. " s", 0)
    end
end

zest.register_function("api_transfer", function(token, to, amount)
    local user = current_user(token)
    check_rate(user)

    -- Two server threads can run transfers of one account at once: the lock
    -- makes them take turns, and is released even when the transfer fails
    local lock = "account:" .. user
    if zest.call("lock_acquire", lock, token, 10) ~= "acquired" then
        error("another transfer from this account is in progress", 0)
    end
    local ok, err = pcall(zest.call, "transfer", user, to, amount)
    zest.call("lock_release", lock, token)
    if not ok then
        error(err, 0)
    end
    return zest.call("balance", user)
end)

zest.register_function("api_balance", function(token)
    return zest.call("balance", current_user(token))
end)
