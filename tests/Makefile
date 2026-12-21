CC       ?= gcc
CFLAGS   ?= -std=c11 -Wall -Wextra -Werror -O2 -D_POSIX_C_SOURCE=200809L -D_GNU_SOURCE
CPPFLAGS ?= -I../include
LDLIBS   ?= -lrt -pthread -lm

TEST_BINS := test_crc32c test_hist test_shm_ring test_recover test_crashsim
SAN_DIR   := ../build/san

.PHONY: all test sanitizers clean

all: $(TEST_BINS)

test_crc32c: test_crc32c.c ../src/crc32c.c ../include/crc32c.h ../include/bb_config.h
	$(CC) $(CFLAGS) $(CPPFLAGS) test_crc32c.c ../src/crc32c.c -o $@ $(LDLIBS)

test_hist: test_hist.c ../include/latency_hist.h
	$(CC) $(CFLAGS) $(CPPFLAGS) test_hist.c -o $@ $(LDLIBS)

test_shm_ring: test_shm_ring.c ../src/shm_ring.c ../src/crc32c.c ../include/shm_ring.h ../include/wal_format.h ../include/crc32c.h
	$(CC) $(CFLAGS) $(CPPFLAGS) test_shm_ring.c ../src/shm_ring.c ../src/crc32c.c -o $@ $(LDLIBS)

test_recover: test_recover.c ../src/recover_core.c ../src/wal_io.c ../src/crc32c.c ../src/shm_ring.c ../include/recover_core.h ../include/wal_io.h ../include/wal_format.h ../include/crc32c.h ../include/shm_ring.h
	$(CC) $(CFLAGS) $(CPPFLAGS) test_recover.c ../src/recover_core.c ../src/wal_io.c ../src/crc32c.c ../src/shm_ring.c -o $@ $(LDLIBS)

SIM_SRC := test_crashsim.c simfs.c ../src/recover_core.c ../src/wal_io.c ../src/crc32c.c
test_crashsim: $(SIM_SRC) simfs.h $(wildcard ../include/*.h)
	$(CC) $(CFLAGS) $(CPPFLAGS) $(SIM_SRC) -o $@ $(LDLIBS)

test: all
	./test_crc32c
	./test_hist
	./test_shm_ring --name /bb_test_ring
	./test_recover
	./test_crashsim

UBSAN_FLAGS := -fno-sanitize-recover=undefined
UBSAN_ENV   := UBSAN_OPTIONS=halt_on_error=1:print_stacktrace=1

sanitizers:
	mkdir -p $(SAN_DIR)
	$(CC) -std=c11 -Wall -Wextra -Werror -O1 -g -fsanitize=address,undefined $(UBSAN_FLAGS) -D_POSIX_C_SOURCE=200809L -D_GNU_SOURCE $(CPPFLAGS) \
		test_crc32c.c ../src/crc32c.c -o $(SAN_DIR)/test_crc32c_asan $(LDLIBS)
	$(CC) -std=c11 -Wall -Wextra -Werror -O1 -g -fsanitize=address,undefined $(UBSAN_FLAGS) -D_POSIX_C_SOURCE=200809L -D_GNU_SOURCE $(CPPFLAGS) \
		test_hist.c -o $(SAN_DIR)/test_hist_asan $(LDLIBS)
	$(CC) -std=c11 -Wall -Wextra -Werror -O1 -g -fsanitize=address,undefined $(UBSAN_FLAGS) -D_POSIX_C_SOURCE=200809L -D_GNU_SOURCE $(CPPFLAGS) \
		test_shm_ring.c ../src/shm_ring.c ../src/crc32c.c -o $(SAN_DIR)/test_shm_ring_asan $(LDLIBS)
	$(CC) -std=c11 -Wall -Wextra -Werror -O1 -g -fsanitize=address,undefined $(UBSAN_FLAGS) -D_POSIX_C_SOURCE=200809L -D_GNU_SOURCE $(CPPFLAGS) \
		test_recover.c ../src/recover_core.c ../src/wal_io.c ../src/crc32c.c ../src/shm_ring.c -o $(SAN_DIR)/test_recover_asan $(LDLIBS)
	$(CC) -std=c11 -Wall -Wextra -Werror -O1 -g -fsanitize=thread,undefined $(UBSAN_FLAGS) -D_POSIX_C_SOURCE=200809L -D_GNU_SOURCE $(CPPFLAGS) \
		test_shm_ring.c ../src/shm_ring.c ../src/crc32c.c -o $(SAN_DIR)/test_shm_ring_tsan $(LDLIBS)
	$(UBSAN_ENV) $(SAN_DIR)/test_crc32c_asan
	$(UBSAN_ENV) $(SAN_DIR)/test_hist_asan
	$(UBSAN_ENV) $(SAN_DIR)/test_shm_ring_asan --name /bb_asan_ring --count 500000
	$(UBSAN_ENV) $(SAN_DIR)/test_recover_asan
	$(CC) $(CFLAGS) -O1 -g -fsanitize=address,undefined $(UBSAN_FLAGS) $(CPPFLAGS) $(SIM_SRC) -o $(SAN_DIR)/test_crashsim_asan $(LDLIBS)
	$(UBSAN_ENV) $(SAN_DIR)/test_crashsim_asan
	$(UBSAN_ENV) $(SAN_DIR)/test_shm_ring_tsan --name /bb_tsan_ring --count 1000000

clean:
	rm -f $(TEST_BINS)
	rm -rf $(SAN_DIR)
