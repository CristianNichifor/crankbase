# Offline backup and restore for anchored SQL

Use these experimental tools with a local, single-writer
[`pg_anchored` store](hybrid-sql.md#indexed-sql-with-a-durable-commit-boundary). They preserve the store ID, epoch
and recorded versions for the chosen prefix. The limits remain 4,096 live
keys and 65,536 committed records. Only c2 has mutable payload data.
Legacy `INDEXED.WAL`, CBJ2 and PAX files have no role in this backup.

Both tools require a single-statement `CBIH0001` commit marker.
Opening a store with `pg_grouped` upgrades it to `CBIG0001`. Its WAL
omits batch boundaries, so choosing a record LSN could split a committed
batch. Backup and restore reject every upgraded store, even at the
current watermark. Make any required single-statement backup before
opening the grouped service.

## Run an isolated restore drill

Build the two native programs from the repository root with the pinned
Crank compiler. Use a fresh build directory.

```sh
set -eu
bin=$(mktemp -d)
for tool in backup_anchored restore_anchored; do
    crank build "engine/hybrid/$tool.crk" --target native --release \
        --memory-limit 8MiB -o "$bin/$tool"
done
```

Set `source_root` to an absolute path containing the original `store/`.
Stop the service and keep both working directories private throughout
the drill. Use a local filesystem with atomic directory rename and
directory sync. Each destination must be absent or an empty directory.
The source must be writable for the exclusive `VERSIONS.WRITER` marker.

```sh
(cd "$source_root" && "$bin/backup_anchored/program")
drill=$(mktemp -d)
cp -R "$source_root/backup" "$drill/backup"
printf '%s\n' 3 > "$drill/RESTORE.LSN"
(cd "$drill" && "$bin/restore_anchored/program")
```

Replace 3 with a known committed LSN at or below the captured high
watermark. Use canonical unsigned decimal with an optional final LF.
Zero restores an empty initialized store. The highest captured LSN
reproduces the complete backup. A restore always creates a separate
`store/`. Keep the original unchanged. Start `pg_anchored` in the drill
directory using the same loopback listener setup as the source. Check
`SELECT crank_lsn()`, expected key versions and grouped results against
the history through that LSN. A retry of the latest matching mutation
must leave the watermark unchanged. An older restored store can diverge
from its source while retaining the same ID. Never merge those histories
or let both serve the same clients.

## Validation and failure handling

Backup validates the committed WAL and replays every record. It copies
only the committed bytes, leaving a possible interrupted append of at
most one record untouched in the original. Restore requires a complete
two-file backup, `ANCHORED.WAL` and `ANCHORED.HEAD`, without extra entries
or trailing bytes. It verifies all committed records even when the target
precedes the damaged portion. It then builds the requested prefix and
recomputes its chained digest and commit marker. Checksums detect damaged
bytes. They cannot authenticate a backup or detect a coordinated rollback
of both files.

Both tools write and sync the pair inside a new `ANCHORED.STAGE`
directory, reopen it with the service recovery code, then rename it into
place and sync the working directory. Allow space for the source and a
second copy of up to 2,621,520 bytes plus filesystem overhead. Copying a
backup to a separate drill directory needs additional space.

Exit zero means publication and parent sync succeeded. A nonzero exit
can leave a stage directory, a stale writer marker after process death,
or a complete visible destination if the final sync failed. Treat that
last outcome as uncertain. Keep the original, inspect the destination,
and repeat the drill in a new directory. Neither tool reuses a stage
directory or replaces a nonempty destination. Only clear a stale marker
after confirming that no process owns the source. Never start the
service from a stage directory.

The [native drill](../benchmarks/test_indexed_backup.py) exercises the
SQL service after restore, malformed inputs, publication failures and
capacity limits. Process death and injected system call failures do
not establish power-loss safety on a particular device.
