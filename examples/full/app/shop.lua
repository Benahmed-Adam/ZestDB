-- ZestShop: the rules that live in the database, loaded by the app with `script load shop "<this file>"`.
--
-- Keys: product:<id> (JSON), price:<id> (cents), stock:<id>, sale:<id> (a discount in %, with a TTL),
-- cart:<user>:<id> (a quantity), order:<user>:<n> (JSON) and status:<user>:<n>.

-- A price is a whole number of cents, never negative: guards s, setnx and cas on price:*
zest.register_trigger{
    name = "price_is_cents", phase = "before", event = "set", mode = "sw", pattern = "price:",
    fn = function(key, value)
        local n = math.tointeger(tonumber(value))
        if n == nil or n < 0 then
            error(key .. " must be a whole number of cents >= 0")
        end
        return tostring(n)
    end,
}

-- A discount is between 1 and 90 %
zest.register_trigger{
    name = "sale_in_range", phase = "before", event = "set", mode = "sw", pattern = "sale:",
    fn = function(key, value)
        local n = math.tointeger(tonumber(value))
        if n == nil or n < 1 or n > 90 then
            error(key .. " must be a discount from 1 to 90")
        end
        return tostring(n)
    end,
}

-- Deleting a product deletes its price, stock and sale
zest.register_trigger{
    name = "product_cascade", phase = "after", event = "del", mode = "sw", pattern = "product:",
    fn = function(key)
        local id = string.sub(key, #"product:" + 1)
        zest.del("price:" .. id)
        zest.del("stock:" .. id)
        zest.del("sale:" .. id)
    end,
}

-- Every order is logged with who placed it (zest.caller) and kept for a day
zest.register_trigger{
    name = "order_audit", phase = "after", event = "set", mode = "sw", pattern = "order:",
    fn = function(key)
        local caller = zest.caller()
        zest.set("audit:" .. key, caller and caller.user or "server", 86400)
        zest.log("new order " .. key, "info")
    end,
}

local function unit_price(id)
    local price = math.tointeger(tonumber(zest.get("price:" .. id) or ""))
    if price == nil then
        error("product " .. id .. " is no longer sold")
    end
    local sale = math.tointeger(tonumber(zest.get("sale:" .. id) or "0")) or 0
    return price - price * sale // 100
end

-- call checkout "<user>": takes the stock of every cart line, or none of it, then writes the order
-- and empties the cart. Returns the order number.
zest.register_function("checkout", function(user)
    local prefix = "cart:" .. user .. ":"
    local keys = zest.keys("sw", prefix)
    local taken, lines, total = {}, {}, 0
    local function give_back()
        for _, t in ipairs(taken) do
            zest.incr("stock:" .. t.id, t.qty)
        end
    end
    for _, key in ipairs(keys) do
        local id = string.sub(key, #prefix + 1)
        local qty = math.tointeger(tonumber(zest.get(key) or "0")) or 0
        if qty > 0 then
            local ok, unit = pcall(unit_price, id)
            if not ok then
                give_back()
                error(unit, 0)
            end
            if zest.incr("stock:" .. id, -qty) < 0 then
                zest.incr("stock:" .. id, qty)
                give_back()
                error("not enough stock for " .. id, 0)
            end
            taken[#taken + 1] = { id = id, qty = qty }
            total = total + unit * qty
            lines[#lines + 1] = string.format('{"product":"%s","qty":%d,"unit":%d}', id, qty, unit)
        end
    end
    if #taken == 0 then
        error("the cart is empty", 0)
    end
    local n = zest.incr("seq:order") -- not under order:, which order_audit watches (incr runs after triggers)
    local suffix = string.format("%s:%06d", user, n)
    zest.set("order:" .. suffix, string.format('{"n":%d,"total":%d,"lines":[%s]}', n, total, table.concat(lines, ",")))
    zest.set("status:" .. suffix, "paid")
    for _, key in ipairs(keys) do
        zest.del(key)
    end
    return n
end)

-- call cart_total "<user>": the cart's total in cents, with the current prices and discounts
zest.register_function("cart_total", function(user)
    local prefix = "cart:" .. user .. ":"
    local total = 0
    for _, key in ipairs(zest.keys("sw", prefix)) do
        local id = string.sub(key, #prefix + 1)
        local ok, unit = pcall(unit_price, id)
        if ok then
            total = total + unit * (math.tointeger(tonumber(zest.get(key) or "0")) or 0)
        end
    end
    return total
end)
