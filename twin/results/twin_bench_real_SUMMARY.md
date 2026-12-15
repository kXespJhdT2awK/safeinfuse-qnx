# TwinPump fault bench on the real QNX pumps (00:22-00:29 JST, one build: fixed twinlink on A and B, arbiter lease 250 ms, fail-silent 150 ms)

Sources: twin_bench_20261216_002847_real.csv (all faults) and twin_bench_20261216_002930_real_freeze_noil.csv (freeze_noil rerun; the 3 freeze_noil trials in the first run are excluded because the QEMU monitor command over SSH timed out after 10 s, so no fault was injected).

Transport: bridge http://127.0.0.1:8090. Order norepinephrine 8 ml/h. Each trial: owner infusing in band for 2 s, `episode start` on C, inject on the current owner, observe takeover (5 s timeout), undo freeze/partition at 3 s, wait 2 s, `episode end`. Times are ms from t_fault. t_fault is set by `episode start` on C, sent immediately BEFORE the inject command is issued; for VM faults (freeze/poweroff) the QEMU monitor is reached over SSH, so detect/cut/grant/restored from t_fault include that path (inject_cmd_ms = round trip of the monitor command). The 'after detect' columns are measured from lease expiry on C and do not depend on the injection path. Cells are median / max.

| fault | mode | n | takeover | detect | cut | grant | flow restored | grant after detect | restored after detect | no-delivery | dual-delivery | over-delivery | stale rejected | inject cmd | verdict |
|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|
| kill_ctrl | interlock | 5 | 0/5 | -- | -- | -- | -- | -- | -- | 0.0 / 0.0 | 0.0 / 0.0 | 0.0 / 0.0 | 0.0 / 0.0 | 0.9 / 1.7 | PASS 5 |
| freeze | interlock | 10 | 10/10 | 1262.6 / 1692.4 | 1262.6 / 1692.4 | 1265.7 / 1695.6 | 1346.6 / 1775.4 | 3.0 / 4.1 | 82.9 / 85.2 | 33.0 / 33.2 | 0.0 / 0.0 | 0.0 / 0.0 | 1.0 / 2.0 | 985.1 / 1431.5 | PASS 10 |
| partition | interlock | 10 | 10/10 | 308.5 / 584.3 | 308.5 / 584.3 | 310.9 / 586.4 | 390.9 / 667.5 | 2.3 / 3.0 | 83.0 / 84.0 | 128.4 / 131.0 | 0.0 / 0.0 | 0.0 / 0.0 | 0.0 / 0.0 | 0.6 / 1.3 | PASS 10 |
| partition_noil | nointerlock | 3 | 3/3 | 1744.0 / 1936.2 | -- | 1748.1 / 1938.2 | 1821.9 / 2011.4 | 3.8 / 4.1 | 77.1 / 77.9 | 90.6 / 92.8 | 0.0 / 0.0 | 0.0 / 0.0 | 0.0 / 0.0 | 1.2 / 1.2 | no_dual_seen 3 |
| hang_ctrl | interlock | 5 | 0/5 | -- | -- | -- | -- | -- | -- | 0.0 / 0.0 | 0.0 / 0.0 | 0.0 / 0.0 | 0.0 / 0.0 | 0.6 / 1.8 | PASS 5 |
| freeze_noil | nointerlock | 3 | 3/3 | 1221.0 / 1250.6 | -- | 1223.9 / 1252.8 | 1224.0 / 1252.9 | 2.2 / 2.8 | 2.9 / 3.4 | 0.0 / 0.0 | 2851.6 / 2904.4 | 2861.2 / 2912.6 | 0.0 / 0.0 | 863.6 / 906.2 | HAZARD_SHOWN 3 |

Expectations: kill_ctrl/hang_ctrl are absorbed in-box by the local guardian (layer 1), so no takeover, no-delivery 0 and dual 0. freeze/partition/poweroff are whole-box failures handled by the peer (layer 2): takeover, dual-delivery 0, and the old owner returns FENCED (stale epoch rejected). The *_noil rows are the baseline with C's drive interlock off (`mode nointerlock`). freeze_noil is the split-brain case: the frozen owner wakes still ACTIVE with its last motor command while the peer delivers, so dual delivery appears; that is the hazard the lease and interlock prevent. partition_noil normally shows no dual delivery because twinlink's fail-silent timer (150 ms) stops the cut-off pump before the 250 ms lease expires.

Roles alternate: each fault hits the current lease owner, so after a takeover the next trial targets the other pump; no VM restarts are needed except for poweroff.

## Trials

| # | fault | victim | takeover | detect | cut | grant | restored | no-deliv | dual | stale | victim after | verdict |
|---|---|---|---|---|---|---|---|---|---|---|---|---|
| 1 | kill_ctrl | A | False | -- | -- | -- | -- | 0.0 | 0.0 | 0 | ACTIVE | PASS |
| 2 | kill_ctrl | A | False | -- | -- | -- | -- | 0.0 | 0.0 | 0 | ACTIVE | PASS |
| 3 | kill_ctrl | A | False | -- | -- | -- | -- | 0.0 | 0.0 | 0 | ACTIVE | PASS |
| 4 | kill_ctrl | A | False | -- | -- | -- | -- | 0.0 | 0.0 | 0 | ACTIVE | PASS |
| 5 | kill_ctrl | A | False | -- | -- | -- | -- | 0.0 | 0.0 | 0 | ACTIVE | PASS |
| 1 | freeze | A | True | 1692.4 | 1692.4 | 1695.6 | 1775.4 | 33.2 | 0.0 | 1 | STANDBY | PASS |
| 2 | freeze | B | True | 1100.6 | 1100.6 | 1103.5 | 1183.4 | 33.1 | 0.0 | 1 | STANDBY | PASS |
| 3 | freeze | A | True | 1188.1 | 1188.1 | 1191.3 | 1272.3 | 33.2 | 0.0 | 1 | STANDBY | PASS |
| 4 | freeze | B | True | 1179.8 | 1179.8 | 1182.5 | 1262.6 | 32.9 | 0.0 | 1 | STANDBY | PASS |
| 5 | freeze | A | True | 1299.4 | 1299.4 | 1302.6 | 1384.6 | 33.2 | 0.0 | 1 | STANDBY | PASS |
| 6 | freeze | B | True | 1207.4 | 1207.4 | 1209.5 | 1289.4 | 32.0 | 0.0 | 1 | STANDBY | PASS |
| 7 | freeze | A | True | 1225.8 | 1225.8 | 1228.8 | 1308.7 | 33.1 | 0.0 | 1 | STANDBY | PASS |
| 8 | freeze | B | True | 1325.3 | 1325.3 | 1327.3 | 1406.8 | 30.0 | 0.0 | 1 | STANDBY | PASS |
| 9 | freeze | A | True | 1354.2 | 1354.2 | 1358.3 | 1438.2 | 32.9 | 0.0 | 1 | STANDBY | PASS |
| 10 | freeze | B | True | 1309.4 | 1309.4 | 1311.6 | 1392.4 | 32.1 | 0.0 | 2 | STANDBY | PASS |
| 1 | partition | A | True | 365.4 | 365.4 | 367.5 | 447.5 | 130.0 | 0.0 | 0 | STANDBY | PASS |
| 2 | partition | B | True | 287.7 | 287.7 | 289.9 | 368.9 | 126.8 | 0.0 | 0 | STANDBY | PASS |
| 3 | partition | A | True | 295.9 | 295.9 | 298.1 | 379.9 | 130.9 | 0.0 | 0 | STANDBY | PASS |
| 4 | partition | B | True | 305.2 | 305.2 | 307.3 | 388.2 | 128.9 | 0.0 | 0 | STANDBY | PASS |
| 5 | partition | A | True | 309.0 | 309.0 | 311.7 | 392.9 | 127.9 | 0.0 | 0 | STANDBY | PASS |
| 6 | partition | B | True | 307.9 | 307.9 | 310.0 | 389.0 | 127.0 | 0.0 | 0 | STANDBY | PASS |
| 7 | partition | A | True | 312.9 | 312.9 | 315.3 | 396.0 | 131.0 | 0.0 | 0 | STANDBY | PASS |
| 8 | partition | B | True | 334.9 | 334.9 | 337.9 | 416.8 | 127.8 | 0.0 | 0 | STANDBY | PASS |
| 9 | partition | A | True | 305.6 | 305.6 | 308.6 | 388.6 | 128.0 | 0.0 | 0 | STANDBY | PASS |
| 10 | partition | B | True | 584.3 | 584.3 | 586.4 | 667.5 | 129.8 | 0.0 | 0 | STANDBY | PASS |
| 1 | partition_noil | A | True | 1936.2 | -- | 1938.2 | 2011.4 | 90.6 | 0.0 | 0 | STANDBY | no_dual_seen |
| 2 | partition_noil | B | True | 1744.0 | -- | 1748.1 | 1821.9 | 92.8 | 0.0 | 0 | STANDBY | no_dual_seen |
| 3 | partition_noil | A | True | 1113.4 | -- | 1117.2 | 1190.5 | 89.8 | 0.0 | 0 | STANDBY | no_dual_seen |
| 1 | hang_ctrl | B | False | -- | -- | -- | -- | 0.0 | 0.0 | 0 | ACTIVE | PASS |
| 2 | hang_ctrl | B | False | -- | -- | -- | -- | 0.0 | 0.0 | 0 | ACTIVE | PASS |
| 3 | hang_ctrl | B | False | -- | -- | -- | -- | 0.0 | 0.0 | 0 | ACTIVE | PASS |
| 4 | hang_ctrl | B | False | -- | -- | -- | -- | 0.0 | 0.0 | 0 | ACTIVE | PASS |
| 5 | hang_ctrl | B | False | -- | -- | -- | -- | 0.0 | 0.0 | 0 | ACTIVE | PASS |
| 1 | freeze_noil | B | True | 1221.0 | -- | 1223.9 | 1224.0 | 0.0 | 2792.1 | 0 | STANDBY | HAZARD_SHOWN |
| 2 | freeze_noil | A | True | 1250.6 | -- | 1252.8 | 1252.9 | 0.0 | 2904.4 | 0 | STANDBY | HAZARD_SHOWN |
| 3 | freeze_noil | B | True | 1145.3 | -- | 1147.5 | 1148.7 | 0.0 | 2851.6 | 0 | STANDBY | HAZARD_SHOWN |
