# Questions about the recorder

Navigation: [README](../README.md) · [Architecture](architecture.md) · [Design Decisions](design-decisions.md) · [WAL Format](format.md) · [Benchmark CSV](../results/eval_summary.csv)

## 1. How does the lock-free SHM ring avoid data races and false sharing?

The producer writes a slot before publishing the head with a release store. The writer acquires the head before reading. The same handoff runs in reverse on the tail before a slot can be reused. Padding keeps the two frequently written counters on separate cache lines.

## 2. Why did you choose CRC-32C over IEEE CRC-32 or a cryptographic hash?

The Pi can calculate Castagnoli CRCs in hardware. A table implementation covers machines without those instructions. The threat here is accidental damage. Authenticating a log would require a different design.

## 3. How do `fdatasync-batch`, `fsync-every`, and `O_DIRECT` compare on the Pi 5?

At a target of 50,000 events/s, 100 ms batching kept up. Direct I/O managed about 15,075 events/s. Syncing each batch of 64 also pushed p99 beyond the histogram range. The [E1 table](../README.md#measured-results) shows the drops alongside the rates.

## 4. Why use `PAD` records in `O_DIRECT` mode instead of rewriting partial blocks?

Reopening a partially filled block would put previously synchronized records at risk during the next write. Padding lets the writer move forward after every flush.

## 5. What is the difference between a torn tail and a zero hole?

A torn tail is an incomplete final append. A hole can contain all zeros even when later slots look valid. Skipping ahead would hide a gap, so tolerant recovery keeps only the valid prefix of the last segment.

## 6. What does `dm-flakey` actually prove, and what are its limitations?

The CI test makes the block layer silently drop writes. It compares what survived with a separate record of earlier acknowledgements. It says nothing about how a particular microSD controller behaves when its supply disappears.

## 7. Why can block-layer write amplification differ from NAND wear and TBW?

Linux counts bytes sent to the block device. The card may copy other pages during garbage collection or wear levelling. Those internal writes never appear in the Linux counter, so it cannot give a NAND lifetime estimate.

## 8. How does epoch handoff handle producer restarts without a reliable RTC?

The writer asks whether the epoch changed, not which epoch is larger. It resets the sequence link on a change and orders files by segment ID. A wall clock correction cannot reorder the log.

## 9. When does SHM `tail` advance, and how are duplicates handled?

Consider a kill just after a successful sync. If the tail has yet to advance, the restarted writer sees those records again. Recovery counts repeated `(epoch, seq)` pairs in `dup_seqs`. Buffered modes can release slots earlier, before a later periodic sync.

## 10. How is `bb_recover` fuzz-tested, and what invariants are checked?

The libFuzzer harness runs the segment scanner twice, compares counters, checks that record counts fit the input, and checks strict acceptance against a separate bitwise CRC implementation. ASan and UBSan run alongside it. [One CI run](https://github.com/Harsh-741-hash/blackbox-flight-recorder/actions/runs/50771562235) completed 5,801,564 executions in 61 seconds. Directory repair gets separate tests.

## 11. How does the in-memory crash simulator (`simfs`) complement `dm-flakey`?

With `simfs` the test can fail a particular sync or tear a particular sector and repeat that exact sequence. The Linux test adds a real ext4 filesystem and device mapper. Together they cover different parts of the write path.

## 12. What would you improve in a next version?

First I would widen the histogram. Two E1 modes ran past its ceiling, so the current data cannot tell us how far apart their p99 latencies were. A separate power-cut rig with disposable storage would answer the hardware question.
