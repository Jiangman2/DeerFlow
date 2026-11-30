package router

import (
	"errors"
	"hash/crc32"
	"time"

	"github.com/Tencent/WeKnora/internal/database/workloadpool"
	"github.com/Tencent/WeKnora/internal/types"
	"github.com/hibiken/asynq"
)

func poolWaitRetryDelay(retried int, err error, task *asynq.Task) (time.Duration, bool) {
	if !workloadpool.DelayedQueryWaitRetryEnabled() || task == nil ||
		errors.Is(err, asynq.SkipRetry) ||
		(task.Type() != types.TypeDocumentProcess && task.Type() != types.TypeKnowledgePostProcess) ||
		!workloadpool.IsQueryWaitTimeout(err) {
		return 0, false
	}

	delay := 120 * time.Second
	switch retried {
	case 0:
		delay = 30 * time.Second
	case 1:
		delay = 60 * time.Second
	}
	// Keep retry waves from waking together after the same saturated interval.
	jitter := time.Duration(crc32.ChecksumIEEE(task.Payload())%15000) * time.Millisecond
	return delay + jitter, true
}
