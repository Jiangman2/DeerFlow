package service

import (
	"context"
	"errors"
	"fmt"
	"testing"

	werrors "github.com/Tencent/WeKnora/internal/errors"
	"github.com/Tencent/WeKnora/internal/types"
	"github.com/jackc/pgx/v5/pgconn"
	"github.com/stretchr/testify/require"
)

type poolWaitChunkRepo struct {
	parentChildChunkService
	writeErr error
}

func (r *poolWaitChunkRepo) CreateChunks(context.Context, []*types.Chunk) error {
	return r.writeErr
}

type poolWaitKnowledgeRepo struct {
	parentChildKnowledgeRepo
	updates       []types.Knowledge
	checkpointErr error
}

func (r *poolWaitKnowledgeRepo) UpdateKnowledge(_ context.Context, k *types.Knowledge) error {
	r.updates = append(r.updates, *k)
	return nil
}

func (r *poolWaitKnowledgeRepo) UpdateKnowledgeForTransfer(_ context.Context, before, after *types.Knowledge) error {
	if r.checkpointErr != nil {
		return r.checkpointErr
	}
	if before != r.knowledge {
		return errors.New("stale knowledge checkpoint")
	}
	r.updates = append(r.updates, *after)
	return nil
}

func TestProcessChunksPoolWaitRetry(t *testing.T) {
	poolWait := fmt.Errorf("wrapped: %w", &pgconn.PgError{Severity: "FATAL", Code: "08P01", Message: "query_wait_timeout"})
	protocol := &pgconn.PgError{Severity: "FATAL", Code: "08P01", Message: "unrelated protocol error"}
	for _, tt := range []struct {
		name        string
		cause       error
		retried     int
		enabled     bool
		wantErr     bool
		wantUpdates int
		wantRoot    string
	}{
		{"flag disabled", poolWait, 0, false, false, 1, types.SpanStatusFailed},
		{"first delivery", poolWait, 0, true, true, 0, types.SpanStatusRunning},
		{"retry remaining", poolWait, 2, true, true, 0, types.SpanStatusRunning},
		{"retry exhausted", poolWait, 3, true, true, 1, types.SpanStatusFailed},
		{"unrelated protocol failure", protocol, 0, true, false, 1, types.SpanStatusFailed},
	} {
		t.Run(tt.name, func(t *testing.T) {
			ctx := types.WithTaskRetryMetadata(context.Background(), tt.retried, 3)
			ctx = context.WithValue(ctx, documentPoolRetryKey{}, tt.enabled)
			ctx = context.WithValue(ctx, types.TenantInfoContextKey, &types.Tenant{ID: 1})
			tracker, trackerDB := setupSpanTrackerTest(t)
			_, attempt, err := tracker.OpenAttempt(ctx, "knowledge-1", "")
			require.NoError(t, err)
			ctx = withAttempt(ctx, attempt)
			knowledge := &types.Knowledge{ID: "knowledge-1", TenantID: 1, KnowledgeBaseID: "kb-1", ParseStatus: types.ParseStatusProcessing}
			repo := &poolWaitKnowledgeRepo{parentChildKnowledgeRepo: parentChildKnowledgeRepo{knowledge: knowledge}}
			chunks := &poolWaitChunkRepo{writeErr: tt.cause}
			svc := &knowledgeService{
				repo: repo, spanTracker: tracker, chunkRepo: chunks,
				graphEngine: parentChildGraphRepo{},
			}
			kb := &types.KnowledgeBase{ID: "kb-1", TenantID: 1}
			err = svc.processChunks(ctx, kb, knowledge, []types.ParsedChunk{{Content: "synthetic", Seq: 0, End: 9, ParentIndex: -1}})
			if tt.wantErr {
				require.ErrorIs(t, err, tt.cause)
			} else {
				require.NoError(t, err)
			}
			require.Len(t, repo.updates, tt.wantUpdates)
			if tt.wantUpdates != 0 {
				require.Equal(t, types.ParseStatusFailed, repo.updates[0].ParseStatus)
			}
			status, code, _ := rootSpan(t, trackerDB, knowledge.ID, attempt)
			require.Equal(t, tt.wantRoot, status)
			if tt.wantRoot == types.SpanStatusFailed {
				require.Equal(t, werrors.ErrCodeChunkingFailed, code)
			}
		})
	}
}

func TestFinalChunkPoolWaitDoesNotOverwriteCancelledKnowledge(t *testing.T) {
	knowledge := &types.Knowledge{ID: "knowledge-1", TenantID: 1, KnowledgeBaseID: "kb-1", ParseStatus: types.ParseStatusProcessing}
	cancelled := *knowledge
	cancelled.ParseStatus = types.ParseStatusCancelled
	repo := &poolWaitKnowledgeRepo{parentChildKnowledgeRepo: parentChildKnowledgeRepo{knowledge: &cancelled}}
	svc := &knowledgeService{repo: repo}
	cause := &pgconn.PgError{Code: "08P01", Message: "query_wait_timeout"}
	require.NoError(t, svc.handleChunkPoolWaitTimeout(context.Background(), knowledge, cause))
	require.Empty(t, repo.updates)
}

func TestFinalChunkPoolWaitReturnsErrorWhenFailureCannotBeSaved(t *testing.T) {
	knowledge := &types.Knowledge{ID: "knowledge-1", TenantID: 1, KnowledgeBaseID: "kb-1", ParseStatus: types.ParseStatusProcessing}
	writeErr := errors.New("status update unavailable")
	repo := &poolWaitKnowledgeRepo{parentChildKnowledgeRepo: parentChildKnowledgeRepo{knowledge: knowledge}, checkpointErr: writeErr}
	svc := &knowledgeService{repo: repo}
	cause := &pgconn.PgError{Code: "08P01", Message: "query_wait_timeout"}
	err := svc.handleChunkPoolWaitTimeout(context.Background(), knowledge, cause)
	require.ErrorIs(t, err, cause)
	require.ErrorIs(t, err, writeErr)
	require.Empty(t, repo.updates)
}
