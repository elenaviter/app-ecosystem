-- Before going back to a Connection Hub from before the Card records of today (packed, in two parts): remove them, so that the older
-- version reads each Card from the durable store once and writes its own record again. It would otherwise take
-- them for damaged, and it cannot replace a record of the same revision.
--
--   redis-cli --eval clear_packed_card_records.lua '<tenant>:<project>:kdcube:delegated-access:card:*'
--
-- Start the older version first, then run this; running it again does no harm. It answers how many it removed.
-- It removes packed records of one part too, because a version from before them cannot read those either; a version
-- that can reads each once more from the durable store. Markers, tombstones and unpacked records stay. No Card, credential or durable record is touched.
if #KEYS ~= 1 or not string.find(KEYS[1], ':kdcube:delegated%-access:card:%*$') then
  return redis.error_reply('give the pattern of one tenant and project, ending in :kdcube:delegated-access:card:*')
end
local cursor, removed = '0', 0
repeat
  local page = redis.call('SCAN', cursor, 'MATCH', KEYS[1], 'COUNT', 500)
  cursor = page[1]
  for _, key in ipairs(page[2]) do
    local ok, record = pcall(cjson.decode, redis.call('GET', key) or '')
    if ok and type(record) == 'table' and record['kind'] == 'card'
        and (record['check'] ~= nil or record['rest'] ~= nil or record['packed'] ~= nil) then
      removed = removed + redis.call('DEL', key)
    end
  end
until cursor == '0'
return removed
