package router

import (
	"testing"

	"github.com/Tencent/WeKnora/internal/types"
	"github.com/hibiken/asynq"
	"github.com/jackc/pgx/v5/pgconn"
	"github.com/stretchr/testify/require"
)

func TestPoolWaitTraceIdentifiesEligibleTask(t *testing.T) {
	t.Setenv("WEKNORA_PG_POOL_DELAYED_RETRY", "true")
	const id = "246b7915-a1a5-470c-8ffe-b4c87037162a"
	const document = "a3557491-a9bf-4e9b-9ec9-cf40ff5023cf"
	task := asynq.NewTask(types.TypeDocumentProcess, []byte(`{"knowledge_id":"`+document+`","file_path":"/private"}`))
	err := &pgconn.PgError{Code: "08P01", Message: "query_wait_timeout"}
	line := poolWaitTraceLine(id, "default", 1, 3, task, err)
	require.Contains(t, line, "task_id="+id+" knowledge_id="+document+" queue=default prior_retries=1 delay_ms=")
	require.NotContains(t, line, "/private")
	require.Empty(t, poolWaitTraceLine(id, "default", 3, 3, task, err))
	require.Empty(t, poolWaitTraceLine(id, "default", 1, 3, task, &pgconn.PgError{Code: "08P01", Message: "other"}))
	require.Empty(t, poolWaitTraceLine(id, "other", 1, 3, task, err))
	t.Setenv("WEKNORA_PG_POOL_DELAYED_RETRY", "false")
	require.Empty(t, poolWaitTraceLine(id, "default", 1, 3, task, err))
}
