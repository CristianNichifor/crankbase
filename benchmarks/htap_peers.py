# SPDX-License-Identifier: Apache-2.0
"""Disposable loopback peers for hosted HTAP comparisons. One writer per key."""

from contextlib import contextmanager, closing
from http.client import HTTPConnection
import os
from pathlib import Path
import socket
import subprocess
import tempfile
from threading import Lock
import time

from oracle import COLUMNS

HOST = "127.0.0.1"


def metadata(engine):
    if engine == "postgres":
        import psycopg
        version = subprocess.check_output(["postgres", "--version"], text=True).strip()
        return dict(version=version, driver=f"psycopg {psycopg.__version__}, loopback TCP",
                    schema="c0..2 bigint, c3..1499 integer default 0, c0 primary key",
                    updates="conditional UPDATE RETURNING, autocommit",
                    durability="fsync=on, synchronous_commit=on, local WAL")
    if engine == "clickhouse":
        version = subprocess.check_output(["clickhouse", "server", "--version"], text=True).strip()
        return dict(version=version, driver="persistent HTTP over loopback",
                    schema="1500 UInt64 columns, c3..1499 default 0, MergeTree ORDER BY c0",
                    updates="serialized adapter writes, single writer per key, precheck, ALTER UPDATE mutations_sync=1, postcheck",
                    durability="local mutation completion, default MergeTree buffering, no forced fsync")
    raise ValueError(engine)


class Session:
    def read(self, key):
        # Same two point projections as the CrankBase client.
        [(version,)] = self.query(f"SELECT c1 FROM data WHERE c0={key}")
        [(group,)] = self.query(f"SELECT c2 FROM data WHERE c0={key}")
        return version, group

    def groups(self):
        return self.query("SELECT c2,sum(c1) FROM data GROUP BY c2")


class Postgres(Session):
    def __init__(self, conn):
        self.conn = conn

    def query(self, sql):
        cursor = self.conn.execute(sql)
        return cursor.fetchall() if cursor.description else []

    def update(self, key, version, group):
        result = self.query(f"UPDATE data SET c1=c1+1,c2={group} "
                            f"WHERE c0={key} AND c1={version} RETURNING c1,c2")
        if result != [(version + 1, group)]:
            raise ValueError(f"unexpected UPDATE result {result}")


class ClickHouse(Session):
    def __init__(self, conn, mutation_lock=None):
        self.conn = conn
        self.mutation_lock = mutation_lock or Lock()

    def query(self, sql):
        self.conn.request("POST", "/?wait_end_of_query=1", sql)
        response = self.conn.getresponse()
        body = response.read()
        if response.status != 200:
            raise RuntimeError(f"ClickHouse HTTP {response.status}: {body[:1000]!r}")
        return [tuple(map(int, row.split(b"\t"))) for row in body.splitlines()]

    def update(self, key, version, group):
        with self.mutation_lock:
            self.mutate(key, version, group)

    def mutate(self, key, version, group):
        # ALTER has no affected-row count. Check both sides in the single-writer workload.
        observed = self.query(f"SELECT c1 FROM data WHERE c0={key}")
        expected = [(version,)]
        if observed != expected:
            raise ValueError(f"ClickHouse before mutation key={key} expected={expected} observed={observed}")
        self.query(f"ALTER TABLE data UPDATE c1=c1+1,c2={group} "
                   f"WHERE c0={key} AND c1={version} SETTINGS mutations_sync=1")
        observed = self.query(f"SELECT c1,c2 FROM data WHERE c0={key}")
        expected = [(version + 1, group)]
        if observed != expected:
            raise ValueError(f"ClickHouse after mutation key={key} expected={expected} observed={observed}")


@contextmanager
def postgres(work, port):
    import psycopg

    @contextmanager
    def connect():
        with psycopg.connect(host=HOST, port=port, dbname="postgres", user="bench",
                             autocommit=True, prepare_threshold=None, sslmode="disable") as conn:
            yield Postgres(conn)

    subprocess.run(["initdb", "-D", work, "-U", "bench", "-A", "trust", "--no-locale"], check=True,
                   stdout=subprocess.DEVNULL)
    options = (f"-h {HOST} -p {port} -k {work} -c fsync=on -c synchronous_commit=on")
    ctl = ["pg_ctl", "-D", work, "-w"]
    subprocess.run([*ctl, "-l", work / "postgres.log", "-o", options, "start"],
                   check=True, stdout=subprocess.DEVNULL)
    try:
        yield connect, int((work / "postmaster.pid").read_text().splitlines()[0])
    finally:
        subprocess.run([*ctl, "-m", "fast", "stop"], check=True, stdout=subprocess.DEVNULL)


@contextmanager
def clickhouse(work, port):
    mutation_lock = Lock()

    @contextmanager
    def connect():
        with closing(HTTPConnection(HOST, port, timeout=60)) as conn:
            yield ClickHouse(conn, mutation_lock)

    (work / "config.xml").write_text(f"""<clickhouse>
        <logger><level>warning</level><console>1</console></logger>
        <listen_host>{HOST}</listen_host><http_port>{port}</http_port>
        <path>{work}/</path><tmp_path>{work}/tmp/</tmp_path>
        <user_files_path>{work}/user_files/</user_files_path>
        <users_config>users.xml</users_config>
    </clickhouse>""")
    (work / "users.xml").write_text(f"""<clickhouse>
        <profiles><default/></profiles>
        <users><default><password/><networks><ip>{HOST}</ip></networks>
        <profile>default</profile><quota>default</quota></default></users>
        <quotas><default/></quotas>
    </clickhouse>""")
    with subprocess.Popen(["clickhouse", "server", "--config-file=config.xml"], cwd=work,
                          env=dict(os.environ, CLICKHOUSE_WATCHDOG_ENABLE="0"),
                          stdout=subprocess.DEVNULL) as server:
        try:
            deadline = time.monotonic() + 45
            while server.poll() is None and time.monotonic() < deadline:
                try:
                    with connect() as db:
                        if db.query("SELECT 1") == [(1,)]:
                            break
                except ConnectionRefusedError:
                    time.sleep(.1)
            else:
                raise RuntimeError("ClickHouse failed to start")
            yield connect, server.pid
        finally:
            server.terminate()
            try:
                server.wait(timeout=15)
            except subprocess.TimeoutExpired:
                server.kill()


def schema(engine):
    if engine == "postgres":
        # 1500 bigint fields exceed the PostgreSQL heap tuple size limit.
        fields = ["c0 bigint PRIMARY KEY", "c1 bigint", "c2 bigint"]
        fields.extend(f"c{i} integer DEFAULT 0" for i in range(3, COLUMNS))
        return f"CREATE TABLE data ({','.join(fields)})"
    fields = ",".join(f"c{i} UInt64" for i in range(COLUMNS))
    return f"CREATE TABLE data ({fields}) ENGINE=MergeTree ORDER BY c0"


@contextmanager
def serve(engine, rows, footprint=None):
    launch = {"postgres": postgres, "clickhouse": clickhouse}[engine]
    with socket.socket() as sock:
        sock.bind((HOST, 0))
        port = sock.getsockname()[1]
    with tempfile.TemporaryDirectory() as work, launch(Path(work), port) as (connect, pid):
        if footprint:
            footprint.empty(Path(work), pid)
        with connect() as db:
            db.query(schema(engine))
            values = ",".join(f"({k},{v},{g})" for k, v, g in rows)
            db.query(f"INSERT INTO data (c0,c1,c2) VALUES {values}")
            if db.query("SELECT count(*) FROM data") != [(len(rows),)]:
                raise ValueError("incomplete peer seed")
            if footprint:
                footprint.snapshot("before", db)
        yield connect
        if footprint:
            with connect() as db:
                footprint.snapshot("after", db)
