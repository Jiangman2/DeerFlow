package workloadpool

import (
	"os"

	"github.com/jackc/pgx/v5/pgconn"
)

// DelayedQueryWaitRetryEnabled controls the document worker rollout.
func DelayedQueryWaitRetryEnabled() bool {
	return os.Getenv("WEKNORA_PG_POOL_DELAYED_RETRY") == "true"
}

// IsQueryWaitTimeout recognizes PgBouncer's typed pre-assignment error.
// A multi-error can also contain an unrelated or commit-uncertain failure.
func IsQueryWaitTimeout(err error) bool {
	for depth := 0; depth < 16 && err != nil; depth++ {
		switch current := err.(type) {
		case *pgconn.PgError:
			return current != nil && current.Code == "08P01" && current.Message == "query_wait_timeout"
		case interface{ Unwrap() []error }:
			causes := current.Unwrap()
			if len(causes) != 1 {
				return false
			}
			err = causes[0]
		case interface{ Unwrap() error }:
			err = current.Unwrap()
		default:
			return false
		}
	}
	return false
}
