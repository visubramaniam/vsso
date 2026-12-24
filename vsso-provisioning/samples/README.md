# VSP 360 Analytics samples
Real replies, captured read-only from two arrays. Serial numbers, pool names and port WWNs are replaced with examples, rows are
trimmed and whitespace is collapsed. Structure and other values are unedited.

Common parameters: action=query, dataset=defaultDs, processSync=true, startTime 20261222_162000, endTime 20261222_163000, utcOffset UTC-05:00.

Each query is `raidStorage[=serialNumber rx 50001|50002]/` followed by:
- raidPG.json: `raidPG[=name rx .*][=driveType rx .*][=displayDriveType rx .*][@utilization rx b .*]`
- raidMPB.json: `raidMPB[=name rx .*][@utilization rx b .*]`
- raidPort.json: `raidPort[=name rx .*][=portType rx .*][=wwn rx .*][@transferRate rx b .*]`
- raidPool.json: `raidPool[=name rx .*][=poolID rx .*][=poolName rx .*][=usedCapacityInPercent rx .*][=emulationType rx .*]`
- raidLdev.json: `raidLdev[=volumeAttribute rx POOL][=parentPoolId rx .*][=parityGroup rx .*]`

Behavior seen live:
- With utcOffset omitted, the server reads times as UTC-06:00. Always send utcOffset. A wrong zone returns HTTP 200 with the metric key missing.
- Entities that fail an attribute filter still come back: non-pool LDEVs as a bare signature, and MPUs not matching a name filter with utilization but no name. Filter client-side; never rely on related[0].
- No samples means the metric key is absent. Treat it as unknown, not zero.
- Scalar data is always a string. A metric is a list of series, each with its own start and interval (seconds).
- Array and entity order varies between calls.
- Newest samples lag (about 3 to 6 minutes for raidMPB). End windows at least 10 minutes ago.
- LDEV signatures use ^ for a colon. raidLdev parityGroup is "01-02"; raidPG name is "50002-01-02".
- 50002 pool 1 is mainframe (3390-V-CVS); exclude it for open-systems volumes.
