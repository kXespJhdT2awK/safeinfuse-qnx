#!/bin/sh
cd ~/qnxvm
exec sudo -n qemu-system-x86_64 -enable-kvm -cpu host -m 1G -smp 2 \
  -kernel output/ifs.bin -drive file=output/disk-qemu,format=raw,if=ide,id=drv0 \
  -netdev user,id=net0,hostfwd=tcp:127.0.0.1:7001-:7000 -device virtio-net-pci,netdev=net0 \
  -object rng-random,filename=/dev/urandom,id=rng0 -device virtio-rng-pci,rng=rng0 \
  -display none -serial unix:output/ser.sock,server,nowait -pidfile output/qemu.pid
