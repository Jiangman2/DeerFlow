package router

import (
	"errors"
	"fmt"
	"testing"
	"time"

	"github.com/Tencent/WeKnora/internal/types"
	"github.com/hibiken/asynq"
	"github.com/jackc/pgx/v5/pgconn"
	"github.com/stretchr/testify/require"
)

func TestPoolWaitUsesBoundedAsynqBackoff(t *testing.T) {
	t.Setenv("WEKNORA_PG_POOL_DELAYED_RETRY", "true")
	cause := &pgconn.PgError{Code: "08P01", Message: "query_wait_timeout"}
	for _, kind := range []string{types.TypeDocumentProcess, types.TypeKnowledgePostProcess} {
		task := asynq.NewTask(kind, []byte(`{"knowledge_id":"synthetic"}`))
		for n, base := range []time.Duration{30 * time.Second, time.Minute, 2 * time.Minute} {
			actual := asynqRetryDelayFunc(n, fmt.Errorf("repository: %w", cause), task)
			require.GreaterOrEqual(t, actual, base)
			require.Less(t, actual, base+15*time.Second)
		}
	}
}

func TestPoolWaitBackoffPreservesOtherOutcomes(t *testing.T) {
	t.Setenv("WEKNORA_PG_POOL_DELAYED_RETRY", "true")
	cause := &pgconn.PgError{Code: "08P01", Message: "query_wait_timeout"}
	task := asynq.NewTask(types.TypeDocumentProcess, nil)
	for _, err := range []error{
		errors.New("query_wait_timeout"),
		&pgconn.PgError{Code: "57014", Message: "query_wait_timeout"},
		&pgconn.PgError{Code: "08P01", Message: "other protocol error"},
		errors.Join(cause, errors.New("commit outcome unknown")),
		errors.Join(cause, asynq.SkipRetry),
	} {
		_, ok := poolWaitRetryDelay(0, err, task)
		require.False(t, ok)
	}
	_, ok := poolWaitRetryDelay(0, cause, asynq.NewTask(types.TypeKnowledgeListDelete, nil))
	require.False(t, ok)
	t.Setenv("WEKNORA_PG_POOL_DELAYED_RETRY", "false")
	_, ok = poolWaitRetryDelay(0, cause, task)
	require.False(t, ok)
}
