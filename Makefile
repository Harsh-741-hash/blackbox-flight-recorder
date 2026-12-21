# Top-level Makefile for blackbox-flight-recorder
# Target / Pi build stays gcc-only (C11, strict warnings).
CC       ?= gcc
CFLAGS   ?= -std=c11 -Wall -Wextra -Werror -O2 -D_POSIX_C_SOURCE=200809L -D_GNU_SOURCE
CPPFLAGS ?= -Iinclude
LDLIBS   ?= -lrt -pthread -lm

BUILD_DIR := build
CORE_OBJS := $(BUILD_DIR)/crc32c.o $(BUILD_DIR)/shm_ring.o $(BUILD_DIR)/wal_io.o $(BUILD_DIR)/recover_core.o
BINS      := $(BUILD_DIR)/bb_producer $(BUILD_DIR)/bb_writer $(BUILD_DIR)/bb_naive_writer $(BUILD_DIR)/bb_recover $(BUILD_DIR)/bench_crc32c

.PHONY: all test sanitizers clean chaos-smoke chaos-check fuzz-smoke

all: $(BUILD_DIR) $(CORE_OBJS) $(BINS)
	$(MAKE) -C tests all

$(BUILD_DIR):
	mkdir -p $(BUILD_DIR)

$(BUILD_DIR)/crc32c.o: src/crc32c.c include/crc32c.h include/bb_config.h | $(BUILD_DIR)
	$(CC) $(CFLAGS) $(CPPFLAGS) -c $< -o $@

$(BUILD_DIR)/shm_ring.o: src/shm_ring.c include/shm_ring.h include/wal_format.h | $(BUILD_DIR)
	$(CC) $(CFLAGS) $(CPPFLAGS) -c $< -o $@

$(BUILD_DIR)/wal_io.o: src/wal_io.c include/wal_io.h include/recover_core.h include/wal_format.h include/crc32c.h include/latency_hist.h include/bb_config.h | $(BUILD_DIR)
	$(CC) $(CFLAGS) $(CPPFLAGS) -c $< -o $@

$(BUILD_DIR)/recover_core.o: src/recover_core.c include/recover_core.h include/wal_io.h include/wal_format.h include/crc32c.h include/bb_config.h | $(BUILD_DIR)
	$(CC) $(CFLAGS) $(CPPFLAGS) -c $< -o $@

$(BUILD_DIR)/bb_writer: src/bb_writer.c $(CORE_OBJS) | $(BUILD_DIR)
	$(CC) $(CFLAGS) $(CPPFLAGS) src/bb_writer.c $(CORE_OBJS) -o $@ $(LDLIBS)

$(BUILD_DIR)/bb_naive_writer: src/bb_naive_writer.c $(CORE_OBJS) include/latency_hist.h include/bb_parse.h | $(BUILD_DIR)
	$(CC) $(CFLAGS) $(CPPFLAGS) src/bb_naive_writer.c $(CORE_OBJS) -o $@ $(LDLIBS)

$(BUILD_DIR)/bb_producer: src/bb_producer.c $(BUILD_DIR)/crc32c.o $(BUILD_DIR)/shm_ring.o include/latency_hist.h include/bb_parse.h | $(BUILD_DIR)
	$(CC) $(CFLAGS) $(CPPFLAGS) src/bb_producer.c $(BUILD_DIR)/crc32c.o $(BUILD_DIR)/shm_ring.o -o $@ $(LDLIBS)

$(BUILD_DIR)/bb_recover: src/bb_recover.c $(BUILD_DIR)/crc32c.o $(BUILD_DIR)/wal_io.o $(BUILD_DIR)/recover_core.o include/bb_parse.h | $(BUILD_DIR)
	$(CC) $(CFLAGS) $(CPPFLAGS) src/bb_recover.c $(BUILD_DIR)/crc32c.o $(BUILD_DIR)/wal_io.o $(BUILD_DIR)/recover_core.o -o $@ $(LDLIBS)

$(BUILD_DIR)/bench_crc32c: src/bench_crc32c.c $(BUILD_DIR)/crc32c.o include/crc32c.h include/bb_parse.h | $(BUILD_DIR)
	$(CC) $(CFLAGS) $(CPPFLAGS) src/bench_crc32c.c $(BUILD_DIR)/crc32c.o -o $@ $(LDLIBS)

test: all
	$(MAKE) -C tests test

sanitizers: all
	$(MAKE) -C tests sanitizers

clean:
	rm -rf $(BUILD_DIR)
	$(MAKE) -C tests clean

chaos-smoke: all
	python3 chaos/fault_inject.py

chaos-check: all
	bash -n chaos/f6_dm_flakey.sh
	bash chaos/f6_dm_flakey.sh --check
	python3 -m pytest -q tests/test_chaos.py

# x86_64 recovery scanner correctness smoke test (clang + libFuzzer). Pi builds stay gcc-only.
FUZZ_CC ?= clang
FUZZ_TIME ?= 60
fuzz-smoke: $(BUILD_DIR)
	$(FUZZ_CC) -std=c11 -O1 -g -D_POSIX_C_SOURCE=200809L -D_GNU_SOURCE -fsanitize=fuzzer,address,undefined -fno-sanitize-recover=undefined -Iinclude \
		fuzz/fuzz_recover.c src/recover_core.c src/wal_io.c src/crc32c.c -o $(BUILD_DIR)/fuzz_recover -lrt -pthread -lm
	mkdir -p $(BUILD_DIR)/fuzz-generated
	UBSAN_OPTIONS=halt_on_error=1:print_stacktrace=1 ./$(BUILD_DIR)/fuzz_recover $(BUILD_DIR)/fuzz-generated fuzz/corpus -max_total_time=$(FUZZ_TIME)
