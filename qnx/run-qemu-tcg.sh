#!/bin/sh
# Boot the QNX 8.0 x86_64 image on macOS. Serial console -> output/qemu.out
cd "$(dirname "$0")"
exec qemu-system-x86_64 -m 1G -smp 2 -cpu Skylake-Client-v4 -accel tcg,thread=multi \
  -kernel output/ifs.bin \
  -drive file=output/disk-qemu.vmdk,if=ide,id=drv0 \
  -netdev user,id=net0,hostfwd=tcp:127.0.0.1:2222-:22,hostfwd=tcp:127.0.0.1:7001-:7000 \
  -device virtio-net-pci,netdev=net0 \
  -object rng-random,filename=/dev/urandom,id=rng0 -device virtio-rng-pci,rng=rng0 \
  -display none -serial unix:output/ser.sock,server,nowait -monitor unix:output/mon.sock,server,nowait \
  -pidfile output/qemu.pid
