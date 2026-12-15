# TwinPump fault bench (20261216_002930)

Transport: bridge http://127.0.0.1:8090. Order norepinephrine 8 ml/h. Each trial: owner infusing in band for 2 s, `episode start` on C, inject on the current owner, observe takeover (5 s timeout), undo freeze/partition at 3 s, wait 2 s, `episode end`. Times are ms from t_fault. t_fault is set by `episode start` on C, sent immediately BEFORE the inject command is issued; for VM faults (freeze/poweroff) the QEMU monitor is reached over SSH, so detect/cut/grant/restored from t_fault include that path (inject_cmd_ms = round trip of the monitor command). The 'after detect' columns are measured from lease expiry on C and do not depend on the injection path. Cells are median / max.

| fault | mode | n | takeover | detect | cut | grant | flow restored | grant after detect | restored after detect | no-delivery | dual-delivery | over-delivery | stale rejected | inject cmd | verdict |
|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|
| freeze_noil | nointerlock | 3 | 3/3 | 1221.0 / 1250.6 | -- | 1223.9 / 1252.8 | 1224.0 / 1252.9 | 2.2 / 2.8 | 2.9 / 3.4 | 0.0 / 0.0 | 2851.6 / 2904.4 | 2861.2 / 2912.6 | 0.0 / 0.0 | 863.6 / 906.2 | HAZARD_SHOWN 3 |

Expectations: kill_ctrl/hang_ctrl are absorbed in-box by the local guardian (layer 1), so no takeover, no-delivery 0 and dual 0. freeze/partition/poweroff are whole-box failures handled by the peer (layer 2): takeover, dual-delivery 0, and the old owner returns FENCED (stale epoch rejected). The *_noil rows are the baseline with C's drive interlock off (`mode nointerlock`). freeze_noil is the split-brain case: the frozen owner wakes still ACTIVE with its last motor command while the peer delivers, so dual delivery appears; that is the hazard the lease and interlock prevent. partition_noil normally shows no dual delivery because twinlink's fail-silent timer (150 ms) stops the cut-off pump before the 250 ms lease expires.

Roles alternate: each fault hits the current lease owner, so after a takeover the next trial targets the other pump; no VM restarts are needed except for poweroff.

## Trials

| # | fault | victim | takeover | detect | cut | grant | restored | no-deliv | dual | stale | victim after | verdict |
|---|---|---|---|---|---|---|---|---|---|---|---|---|
| 1 | freeze_noil | B | True | 1221.0 | -- | 1223.9 | 1224.0 | 0.0 | 2792.1 | 0 | STANDBY | HAZARD_SHOWN |
| 2 | freeze_noil | A | True | 1250.6 | -- | 1252.8 | 1252.9 | 0.0 | 2904.4 | 0 | STANDBY | HAZARD_SHOWN |
| 3 | freeze_noil | B | True | 1145.3 | -- | 1147.5 | 1148.7 | 0.0 | 2851.6 | 0 | STANDBY | HAZARD_SHOWN |
