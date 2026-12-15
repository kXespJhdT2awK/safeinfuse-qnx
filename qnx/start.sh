#!/bin/sh
# Start SafeInfuse on the QNX target.
#   ./start.sh                      isolated architecture (guardian supervises infusiond)
#   ./start.sh mono                 monolithic baseline (safety checks inside infusiond)
#   ./start.sh twin A ACTIVE [host] [port]
#                                   TwinPump: guardian (layer 1) + twinlink peer failover (layer 2)
D=$(dirname "$0")
cd "$D" || exit 1
./pumphw &
sleep 1
if [ "$1" = "mono" ]; then
  ./infusiond -m &
elif [ "$1" = "twin" ]; then
  ./guardian &            # layer 1: in-box faults (process crash/hang) are absorbed locally; layer 2 (peer) covers whole-box failure
else
  ./guardian &        # guardian spawns and supervises ./infusiond
fi
sleep 1
./telemd 7000 &
if [ "$1" = "twin" ]; then
  sleep 1
  ./twinlink "${2:-A}" "${3:-ACTIVE}" $4 $5 &
fi
echo "SafeInfuse running. Try:  echo 'start heparin 12 50' > /dev/infusion ; cat /dev/infusion"
