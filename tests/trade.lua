-- Trade capture: only a trade the client confirms is stored, with what was
-- in the window when both sides accepted.

local T = ...
local mock, F = T.mock, T.F
local Section, Check, Eq = T.Section, T.Check, T.Eq
local ns = T.Boot()
local Latest, Pending = ns._test.LatestInteraction, ns._test.TradeCapturePending

--------------------------------------------------------------------------
Section("trade capture (INT-1, T-E8)")

local GUID = F.STRANGER.guid
mock.SetUnit("NPC", F.STRANGER)
mock.trade = {
    given = { { name = "Tough Jerky", link = "|Hitem:117|h[Tough Jerky]|h", count = 3 } },
    received = { { name = "Linen Cloth", link = "|Hitem:2589|h[Linen Cloth]|h", count = 5 } },
    moneyGiven = 0,
    moneyReceived = 1234,
}

-- As a trade is stored, it is told (SD_TRADE_COMPLETED, Core/Events.lua):
-- who it was with, and what was received, as the row keeps it.
local told = {}
ns.On("SD_TRADE_COMPLETED", function(_, guid, received) told[#told + 1] = { guid = guid, received = received } end)

mock.fire("TRADE_SHOW")
Check(Pending(), "trade snapshot not opened")
mock.fire("TRADE_MONEY_CHANGED")

-- Nothing is stored until the client confirms the trade went through.
Eq(ns.Interactions.Count(GUID), 0, "trade stored before it completed")

mock.fire("TRADE_CLOSED")
mock.fire("UI_INFO_MESSAGE", 251)

local row = Latest(GUID, "trade")
Check(row, "completed trade not recorded")
Eq(row.context.given[1].count, 3, "items given")
Eq(row.context.given[1].link, "|Hitem:117|h[Tough Jerky]|h", "item link given")
Eq(row.context.received[1].link, "|Hitem:2589|h[Linen Cloth]|h", "item link received")
Eq(row.context.moneyReceived, 1234, "money received")
Eq(row.context.moneyGiven, nil, "zero money should not be stored")
Eq(row.theirLevel, 1, "partner level")
Eq(ns.Recent.Get("trade"), GUID, "last trade partner not remembered (DIA-3)")
Eq(Pending(), nil, "snapshot not cleared after committing")
Eq(#told, 1, "the completed trade was not told")
Eq(told[1] and told[1].guid, GUID, "who the trade told of was with")
Check(told[1] and told[1].received == row.context.received, "what the trade told of is not what its row received")

-- Completing a trade empties its slots, and those change events can arrive
-- before the confirmation: the contents as accepted are what is stored.
ns.db.interactions = {}
local tradeContents = mock.trade
mock.fire("TRADE_SHOW")
mock.fire("TRADE_ACCEPT_UPDATE", 1, 0)
mock.trade = { given = {}, received = {}, moneyGiven = 0, moneyReceived = 0 }
mock.fire("TRADE_PLAYER_ITEM_CHANGED", 1)
mock.fire("TRADE_TARGET_ITEM_CHANGED", 1)
mock.fire("TRADE_MONEY_CHANGED")
mock.fire("UI_INFO_MESSAGE", 251)
row = Latest(GUID, "trade")
Check(row.context.given and row.context.given[1].count == 3, "the emptied window overwrote what was given")
Eq(row.context.moneyReceived, 1234, "the emptied window overwrote the money")

-- A change after accepting resets the acceptance, and the next accept counts.
mock.trade = tradeContents
mock.fire("TRADE_SHOW")
mock.fire("TRADE_ACCEPT_UPDATE", 1, 0)
mock.trade = { given = {}, received = tradeContents.received, moneyGiven = 0, moneyReceived = 0 }
mock.fire("TRADE_PLAYER_ITEM_CHANGED", 1)
mock.fire("TRADE_ACCEPT_UPDATE", 0, 0)
mock.fire("TRADE_ACCEPT_UPDATE", 0, 1)
mock.fire("UI_INFO_MESSAGE", 251)
row = Latest(GUID, "trade")
Eq(row.context.given, nil, "an item taken back after accepting was stored")
Eq(row.context.received[1].count, 5, "the re-accepted contents")

-- Without any accept event, nothing read after the window closed counts.
mock.trade = tradeContents
mock.fire("TRADE_SHOW")
mock.fire("TRADE_CLOSED")
mock.trade = { given = {}, received = {}, moneyGiven = 0, moneyReceived = 0 }
mock.fire("TRADE_PLAYER_ITEM_CHANGED", 1)
mock.fire("UI_INFO_MESSAGE", 251)
row = Latest(GUID, "trade")
Check(row.context.given and row.context.given[1].count == 3, "a reading after the window closed was stored")
mock.trade = tradeContents
Eq(ns.Interactions.Count(GUID), 3, "trades stored")

-- A cancelled trade leaves nothing behind.
mock.fire("TRADE_SHOW")
mock.fire("UI_INFO_MESSAGE", 250)
Eq(Pending(), nil, "cancelled trade kept its snapshot")
Eq(ns.Interactions.Count(GUID), 3, "cancelled trade was stored")
Eq(#told, 4, "a cancelled trade was told as completed")

-- A window that closes with no verdict at all expires on the backstop timer.
mock.fire("TRADE_SHOW")
mock.fire("TRADE_CLOSED")
Check(Pending(), "snapshot dropped on TRADE_CLOSED, before the verdict")
mock.RunTimers()
Eq(Pending(), nil, "stale snapshot never expired")
Eq(ns.Interactions.Count(GUID), 3, "an abandoned trade was stored")

--------------------------------------------------------------------------
Section("forgetting a trade before its result (PRV-3)")

-- A closed window can still be waiting for its verdict. Forgetting the
-- partner must also forget what they handed over, even if the verdict lands.
mock.fire("TRADE_SHOW")
mock.fire("TRADE_ACCEPT_UPDATE", 1, 1)
mock.fire("TRADE_CLOSED")
local waiting = Pending()
Check(waiting and waiting.agreed, "setup: no accepted trade awaiting confirmation")
ns.Characters.Forget(GUID)
Eq(Pending(), nil, "forget left a pending trade")
Eq(next(waiting), nil, "the expiry timer still holds the forgotten trade")
mock.fire("UI_INFO_MESSAGE", 251)
Eq(ns.Interactions.Count(GUID), 0, "late confirmation restored a forgotten trade")
Eq(ns.Recent.Get("trade"), nil, "late confirmation restored the forgotten partner")
Eq(#told, 4, "a forgotten trade was reported as completed")

-- A fresh trade with the same person is independent of the old timer.
-- Neither forgetting somebody else nor clearing sightings cancels it.
mock.fire("TRADE_SHOW")
ns.Diary.Add(GUID, { source = "test" })
ns.Characters.Forget(F.PUG.guid)
ns.Sightings.DeleteAll()
mock.RunTimers()
mock.fire("UI_INFO_MESSAGE", 251)
mock.fire("UI_INFO_MESSAGE", 251)
Eq(ns.Interactions.Count(GUID), 1, "the next trade was lost or counted twice")
Eq(ns.Recent.Get("trade"), GUID, "the new trade partner was not remembered")
Eq(#told, 5, "the new trade was not reported exactly once")

-- A full wipe while the window is still open must also drop the snapshot.
mock.fire("TRADE_SHOW")
Check(Pending(), "setup: no open trade")
ns.WipeData()
Eq(Pending(), nil, "wipe left a pending trade")
mock.fire("TRADE_ACCEPT_UPDATE", 1, 1)
mock.fire("TRADE_CLOSED")
mock.fire("UI_INFO_MESSAGE", 251)
Eq(ns.Interactions.Count(GUID), 0, "late confirmation restored a wiped trade")
Eq(ns.Recent.Get("trade"), nil, "late confirmation restored a wiped partner")
Eq(#told, 5, "a wiped trade was reported as completed")

-- Confirmation can also come just before forgetting. When the bags catch
-- up, a gift stays a gift, but it must not bring its giver back.
mock.fire("PLAYER_ENTERING_WORLD")
mock.RunTimers()
local j = ns.Journey.Mine()
local link = "|cff0070dd|Hitem:6079::::::::10:::::|h[Traveller's Cape]|h|r"
mock.itemInfo[6079] = { classID = 4, subclassID = 1, equipLoc = "INVTYPE_CLOAK" }
mock.trade = { received = { { name = "Traveller's Cape", link = link, count = 1 } }, given = {} }
mock.fire("TRADE_SHOW")
mock.fire("UI_INFO_MESSAGE", 251)
Eq(ns.Interactions.Count(GUID), 1, "setup: gift trade not recorded")
ns.Characters.Forget(GUID)
mock.now = mock.now + 2
mock.bags[0][1] = { link = link, quality = 3 }
mock.fire("BAG_UPDATE_DELAYED")
local first, candidate = j.firsts.rare, ns.Upgrades.Candidate(j, "6079:0")
Eq(first and first.from, "trade", "the first rare item lost its origin")
Eq(candidate and candidate.from, "trade", "the possible upgrade lost its origin")
Eq(first.guid, nil, "the first rare item restored its forgotten giver")
Eq(candidate.guid, nil, "the possible upgrade restored its forgotten giver")
