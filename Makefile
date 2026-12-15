# SafeInfuse - build with the QNX SDP 8.0 toolchain:
#   source ~/qnx800/qnxsdp-env.sh
#   make            # x86_64 (QEMU x86_64 target)
#   make ARCH=aarch64le
ARCH    ?= x86_64
CC      := qcc -Vgcc_nto$(ARCH)
CFLAGS  := -O2 -Wall -Wextra -std=gnu11 -Isrc
LDLIBS  := -lm
OUT     := build/$(ARCH)
BINS    := pumphw infusiond guardian telemd loadgen pumpstat twinlink

all: $(addprefix $(OUT)/,$(BINS))

$(OUT)/telemd: src/telemd.c src/common.c src/safeinfuse.h
	@mkdir -p $(OUT)
	$(CC) $(CFLAGS) -o $@ $< src/common.c $(LDLIBS) -lsocket

$(OUT)/twinlink: src/twinlink.c src/common.c src/safeinfuse.h
	@mkdir -p $(OUT)
	$(CC) $(CFLAGS) -o $@ $< src/common.c $(LDLIBS) -lsocket

$(OUT)/%: src/%.c src/common.c src/safeinfuse.h
	@mkdir -p $(OUT)
	$(CC) $(CFLAGS) -o $@ $< src/common.c $(LDLIBS)

.PHONY: all
