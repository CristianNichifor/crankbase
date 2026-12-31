#!/usr/bin/env bash
# SPDX-License-Identifier: Apache-2.0
# Benchmark-only Linux x86-64 tools. Do not install anything on PATH.
set -euo pipefail
mkdir "$1"
cd "$1"
download() {
    curl --fail --location --silent --show-error --retry 3 --proto '=https' -o "$1" "$2"
    printf '%s  %s\n' "$3" "$1" | sha256sum --check
}
download duckdb.tar.gz \
    https://github.com/duckdb/duckdb/releases/download/v2.0.1/duckdb-cli-linux-amd64.tar.gz \
    b676268be4d39e4e41a904442c9796c9914e645cc085c7505f048f2c992b5eca
download clickhouse.tgz \
    https://github.com/ClickHouse/ClickHouse/releases/download/v26.8.82.12-lts/clickhouse-common-static-26.8.82.12-amd64.tgz \
    c5e58f5db71f76fbcf08d62e1307a94e8bbeaf34e2ea19bc495b7e31bd4f2319
tar -xzf duckdb.tar.gz duckdb
tar -xzf clickhouse.tgz --strip-components=3 clickhouse-common-static-26.8.82.12/usr/bin/clickhouse
