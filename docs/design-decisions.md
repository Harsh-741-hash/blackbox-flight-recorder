# Why the recorder works this way

[README](../README.md) · [Architecture](architecture.md) · [WAL format](format.md) · [Measurements](../results/eval_summary.csv)

## Keep the producer running during a storage stall

A slow card can tie up the writer for seconds. Putting the producer in another process lets it keep sampling until the POSIX shared-memory ring fills. With 65,536 slots at 50,000 events/s, an empty ring buys about 1.31 seconds if the writer stops completely. After that the producer counts drops.

C11 atomics let the two processes hand off slots without a mutex. Only the producer publishes the head and only the writer advances the tail. A second producer would break that ownership rule.

## Make damage easy to locate

The header and each record occupy 64 bytes. A scanner can find the next slot by adding 64, even if a damaged record contains nonsense. CRC-32C checks each slot independently. The ARMv8 instruction and the portable lookup table produce the same checksum. Neither protects against someone deliberately editing the data and recomputing the CRC.

## Decide when a slot can be reused

Waiting for every sync keeps unsynchronized batches in the ring longer. Releasing slots after a buffered write keeps the producer moving, but a power loss can erase data the ring has already given up. The CLI calls the per-batch policy `fsync-every`. It uses `fdatasync()`, as does the timer in `fdatasync-batch`. A timer cannot bound latency while the writer is blocked in the kernel.

Direct I/O adds an alignment constraint. If a flush comes due with just one record in an empty 4 KiB data block, the writer fills the other 63 slots with checksummed `PAD` records. This costs space and bandwidth, but a later append never has to overwrite that block.

## Close one segment before opening the next

The writer synchronizes the old file before rotation, even in `none` mode. It also synchronizes the directory after creating the next file. A file sync alone cannot guarantee that the name survives. The cost is visible in the [E1 seal timings](../README.md#measured-results).

The retention limit counts segments. Padding and a partly filled newest segment both affect how much telemetry fits. Use the oldest recovered sequence to see where the retained history starts.

## Recover without guessing the order

Segment IDs establish order. A changed epoch starts a new sequence space, so a low sequence after a producer restart is valid. If the writer dies after a sync but before releasing the corresponding slots, replay can produce the same `(epoch, sequence)` twice.

Use strict recovery first. After an interrupted append, `--crash-tolerant` can stop at the first invalid slot in the last segment. It cannot tell a torn write from later damage at that position. Earlier segments still have to pass strict checks. Inspect the report before using `--repair`, which saves the removed suffix in a `.wal.discarded` file. At startup the writer refuses this repair when valid records follow a damaged nonzero slot, unless you pass `--accept-discard`.

## Bound the measurement cost

The latency histogram has a fixed memory footprint. Beyond 2³² ns (about 4.295 seconds) it can count overflows but cannot place a percentile precisely. A maximum tells you how slow the worst sample was, not where p99 fell.

The Pi campaign had separate limits of 2 GB of logical writes and 5 GB of block writes. A single-record sync trial hit the 60-second timeout. Repeating it would have spent more of the card budget without producing a comparable steady-state result.
