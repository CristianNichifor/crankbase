// SPDX-License-Identifier: Apache-2.0
// Driver-only integration fixture. The engine has no Go runtime dependency.
package main

import (
	"context"
	"errors"
	"fmt"
	"os"
	"strconv"
	"time"

	"github.com/jackc/pgx/v5"
	"github.com/jackc/pgx/v5/pgconn"
)

func check(ctx context.Context, conn *pgx.Conn, expected int64) error {
	// Exercise Parse, Describe, Sync and a separate binary Bind/Execute.
	const count = "SELECT COUNT(*) FROM data WHERE c0 >= $1"
	if _, err := conn.Prepare(ctx, "count_rows", count); err != nil {
		return err
	}
	for _, sample := range []struct {
		input any
		want  int64
	}{{int64(0), expected}, {nil, 0}, {int64(0), expected}} {
		var got int64
		if err := conn.QueryRow(ctx, "count_rows", sample.input).Scan(&got); err != nil {
			return err
		}
		if got != sample.want {
			return fmt.Errorf("count %d, want %d", got, sample.want)
		}
	}
	if err := conn.Deallocate(ctx, "count_rows"); err != nil {
		return err
	}
	var sum *int64
	if err := conn.QueryRow(ctx, "SELECT SUM(c1) FROM data WHERE c0 = $1", nil).Scan(&sum); err != nil {
		return err
	}
	if sum != nil {
		return fmt.Errorf("expected NULL sum")
	}
	var result int64
	err := conn.QueryRow(ctx, "SELECT COUNT(*) FROM data WHERE c0 >= $1", int64(-1)).Scan(&result)
	var rejected *pgconn.PgError
	if !errors.As(err, &rejected) || rejected.Code != "22003" {
		return fmt.Errorf("expected out-of-range parameter, got %v", err)
	}
	if err := conn.QueryRow(ctx, count, int64(0)).Scan(&result); err != nil {
		return err
	}
	if result != expected {
		return fmt.Errorf("wrong recovery count %d", result)
	}
	return nil
}

func run() error {
	port, err := strconv.ParseUint(os.Args[1], 10, 16)
	if err != nil {
		return err
	}
	expected, err := strconv.ParseInt(os.Args[2], 10, 64)
	if err != nil {
		return err
	}
	ctx, cancel := context.WithTimeout(context.Background(), 20*time.Second)
	defer cancel()
	config, err := pgx.ParseConfig(fmt.Sprintf("postgres://crankbase@127.0.0.1:%d/crankbase?sslmode=disable", port))
	if err != nil {
		return err
	}
	config.DefaultQueryExecMode = pgx.QueryExecModeDescribeExec
	conn, err := pgx.ConnectConfig(ctx, config)
	if err != nil {
		return err
	}
	defer conn.Close(ctx)
	return check(ctx, conn, expected)
}

func main() {
	if len(os.Args) != 3 {
		fmt.Fprintln(os.Stderr, "usage: pgxcheck PORT ROWS")
		os.Exit(2)
	}
	if err := run(); err != nil {
		fmt.Fprintln(os.Stderr, err)
		os.Exit(1)
	}
}
