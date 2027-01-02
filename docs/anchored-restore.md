# Offline backup and restore for anchored SQL

Use these experimental tools with a local, single-writer
[`pg_anchored` store](hybrid-sql.md#indexed-sql-with-a-durable-commit-boundary)
or [`pg_grouped` store](hybrid-sql.md#explicit-grouped-publication).
They preserve the store ID, epoch
and recorded versions for the chosen prefix. The limits remain 4,096 live
keys and 65,536 committed records. Only c2 has mutable payload data.
Legacy `INDEXED.WAL`, CBJ2 and PAX files have no role in this backup.

An ordinary `CBIH0001` store can restore to any committed record.
A grouped `CBIG0002` store can restore to zero or to a marked commit
end. For example, two two-record batches permit targets 0, 2 and 4.
Restoring to 1 or 3 would split a statement, so the tool rejects those
targets before creating a stage directory. Restoring to zero retains
the grouped format. Both tools reject the old experimental `CBIG0001`
format because its WAL omits historical commit boundaries.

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

Replace 3 with a known commit end at or below the captured high
watermark. Use canonical unsigned decimal with an optional final LF.
Zero restores an empty initialized store. The highest captured LSN
reproduces the complete backup. A restore always creates a separate
`store/`. Keep the original unchanged. Start the same service as the
source in the drill directory, with the same loopback listener setup. Check
`SELECT crank_lsn()`, expected key versions and grouped results against
the history through that LSN. A retry of the latest matching mutation
must leave the watermark unchanged. An older restored store can diverge
from its source while retaining the same ID. Never merge those histories
or let both serve the same clients.

## Validation and failure handling

Backup validates the committed WAL and replays every record. It copies
only the committed bytes. An interrupted append of up to one ordinary
record or 32 grouped records remains untouched in the original. Restore requires a complete
two-file backup, `ANCHORED.WAL` and `ANCHORED.HEAD`, without extra entries
or trailing bytes. It verifies all committed records even when the target
precedes the damaged portion. It then builds the requested prefix and
recomputes its chained digest and commit marker. Checksums detect damaged
bytes. They cannot authenticate a backup or detect a coordinated rollback
of both files.

Both tools write and sync the pair inside a new `ANCHORED.STAGE`
directory, reopen it with the service recovery code, then rename it into
place and sync the working directory. Allow space for the source and a
second copy of up to 2,621,520 bytes for ordinary stores or 2,629,712
bytes for grouped stores plus filesystem overhead. Copying a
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

## Transfer a backup through immutable local objects

[anchored_objects.py](../tools/anchored_objects.py) is an offline Linux
developer tool. Its Python standard library provider uses a private
directory with hard links and directory sync. It writes plaintext.
Keep the directory private and separate from the backup. No network,
credentials, cloud service, or client database library is involved.

Use a completed, quiescent `backup/` from the drill above. Keep the
backup and its parent writable for local staging. Use the same trusted
native restore executable for both commands. The destination must be
absent and its parent must be an existing private directory.

```sh
objects=$(mktemp -d)
parent=$(mktemp -d)
digest=$(python3 tools/anchored_objects.py --objects "$objects" \
    --restore-tool "$bin/restore_anchored/program" publish "$source_root/backup")
printf '%s\n' "$digest"
python3 tools/anchored_objects.py --objects "$objects" \
    --restore-tool "$bin/restore_anchored/program" restore "$digest" 3 "$parent/drill"
```

Choose a valid commit end in place of 3. Preserve the manifest digest
in a trusted location independent of the objects. Retrieving the digest
from an untrusted listing would let a different backup pass verification.
A digest by itself provides neither authentication nor freshness.

Publication first runs native recovery to the high watermark and checks
that both restored files equal the input bytes. It stores each object as
`blob-<sha256>` with put-if-absent semantics and reads it back. The final
`manifest-<sha256>` object contains canonical JSON with the format name
and each file's size and SHA-256. A retry reuses matching objects. An
existing object with different bytes stops the transfer. Interruption
can leave unreferenced blobs or a complete manifest before the caller
receives its digest. Preserve objects referenced by other backups.

Recovery checks the trusted manifest digest, fixed filenames, byte limits
and both blob digests. Native recovery then validates the WAL and commit
boundary in a private temporary directory. On success the tool installs
the recovered `store/` by rename under a newly created destination and
syncs the directories. Failure during final publication can leave an empty
destination or a complete store with uncertain durability. Inspect it
before retrying in a fresh directory. Process death can leave temporary
files. Only use the named destination after a successful command.

The adapter holds a bounded pair of files in Python memory and uses
additional temporary disk space for the staged pair and native output.
The engine heap limit applies only to the native subprocess. Object
retention, remote replication and encryption remain separate work.
