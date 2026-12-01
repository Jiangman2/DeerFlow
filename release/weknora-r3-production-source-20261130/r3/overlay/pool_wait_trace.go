package router

import (
	"context"
	"encoding/json"
	"fmt"
	"log"
	"regexp"

	"github.com/Tencent/WeKnora/internal/types"
	"github.com/hibiken/asynq"
)

var poolWaitTraceUUID = regexp.MustCompile(`^[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}$`)

// logPoolWaitRetryTask runs at the Asynq failure boundary, where the context
// carries the task ID. It logs the planned retry before Redis acknowledges it.
func logPoolWaitRetryTask(ctx context.Context, task *asynq.Task, err error) {
	retried, hasCount := asynq.GetRetryCount(ctx)
	maxRetry, hasMax := asynq.GetMaxRetry(ctx)
	id, hasID := asynq.GetTaskID(ctx)
	queue, hasQueue := asynq.GetQueueName(ctx)
	if !hasCount || !hasMax || !hasID || !hasQueue {
		return
	}
	if line := poolWaitTraceLine(id, queue, retried, maxRetry, task, err); line != "" {
		log.Print(line)
	}
}

func poolWaitTraceLine(id, queue string, retried, maxRetry int, task *asynq.Task, err error) string {
	if retried >= maxRetry ||
		queue != "default" || !poolWaitTraceUUID.MatchString(id) || task == nil ||
		task.Type() != types.TypeDocumentProcess {
		return ""
	}
	delay, ok := poolWaitRetryDelay(retried, err, task)
	if !ok {
		return ""
	}
	var payload struct {
		KnowledgeID string `json:"knowledge_id"`
	}
	if json.Unmarshal(task.Payload(), &payload) != nil || !poolWaitTraceUUID.MatchString(payload.KnowledgeID) {
		return ""
	}
	return fmt.Sprintf("[DocumentPoolWaitTrace] task_id=%s knowledge_id=%s queue=default prior_retries=%d delay_ms=%d",
		id, payload.KnowledgeID, retried, delay.Milliseconds())
}
