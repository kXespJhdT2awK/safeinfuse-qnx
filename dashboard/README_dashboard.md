# SafeInfuse dashboard (host side)

Python 3 stdlib only. No pip, no CDN, no build step.

| File | Role |
|---|---|
| `bridge.py` | TCP client to QNX `telemd` (auto-reconnect every 1 s) + HTTP server on 127.0.0.1:8080. `GET /events` = Server-Sent Events (one JSON line per message), `POST /cmd` = forward one command line to QNX, `GET /status` = link status. |
| `index.html` | Single-screen monitor (designed for 1920x1080 screen recording). |
| `mock_qnx.py` | Fake `telemd` on 127.0.0.1:7001 for UI work without QEMU. |

## Run against QNX (QEMU forwards host 127.0.0.1:7001 to guest :7000)

    python3 bridge.py            # defaults: --qnx-host 127.0.0.1 --qnx-port 7001
    # then browse to http://127.0.0.1:8080

## Run with the mock

    python3 mock_qnx.py --speed 50     # --speed accelerates volume so VTBI completion is visible
    python3 bridge.py
    # then browse to http://127.0.0.1:8080

Commands by hand: `curl -X POST --data 'fault occlusion' http://127.0.0.1:8080/cmd`
(allowed verbs: start, stop, ack, fault, load).

## macOS gotcha: port 7000

macOS AirPlay Receiver (ControlCenter) listens on `*:7000`, so the host side uses 7001
(`hostfwd=tcp:127.0.0.1:7001-:7000`). The bridge only reports "connected" once data
flows, and drops a link that is silent for 3 s, so a wrong service on the port shows
up as "reconnecting" instead of a silent "connected".

## Controller-failure policy (per drug)

| Drug | soft / hard ml/h | On controller failure |
|---|---|---|
| heparin | 25 / 40 | STOP (fail-safe) |
| insulin | 10 / 15 | STOP |
| norepinephrine | 30 / 60 | CONTINUE: GUARDIAN_HOLD (fail-operational) |
| propofol | 40 / 60 | CONTINUE: GUARDIAN_HOLD |
| saline | 250 / 500 | STOP |

GUARDIAN_HOLD (amber banner): the controller died or hung during a fail-operational
drug; the guardian keeps the last verified rate. `ack` hands control back to the
restarted controller (state RUNNING). The controller card shows "Delivery
interruption" (`interrupted_ms`, motor watchdog), green at 0 ms after a crash.

## Screen

Banner: green RUNNING / grey STOPPED / amber GUARDIAN HOLD / red flashing SAFE STOP with alarm name and the
detection latency of the last alarm. Readouts: rate set (soft-limit warning), measured
flow (clamp state), line pressure, volume vs VTBI. Charts: last 30 s of flow (with set
rate) and pressure (with the 500 mmHg occlusion limit). Real-time panel: loop Hz, cycles,
jitter max/p99/mean, 20-bin period-error histogram (log scale). Controller card: pid,
alive, restarts. Event log newest first, alarms red with "detected in X ms".
Controls: drug library dropdown (soft/hard limits shown; the UI warns above soft and
above hard, QNX enforces), Start/Stop/Ack, fault injection buttons, CPU load on/off.
