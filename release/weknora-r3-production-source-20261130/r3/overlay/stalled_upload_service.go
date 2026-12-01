package service

import (
	"context"
	"time"

	werrors "github.com/Tencent/WeKnora/internal/errors"
	"github.com/Tencent/WeKnora/internal/types"
)

const stalledUploadMinAge = 30 * time.Minute

type suppressGuardedRecoveryHeartbeat struct{}

type stalledUploadWriter interface {
	UpdateStalledUpload(context.Context, *types.Knowledge, *time.Time, map[string]any) (bool, error)
}

func stalledUploadConflict() error {
	return werrors.NewConflictError("upload revision changed or still has work")
}

func (s *knowledgeService) updateStalledUpload(
	ctx context.Context, expected *types.Knowledge, cutoff *time.Time, columns map[string]any,
) error {
	repo, ok := s.repo.(stalledUploadWriter)
	if !ok {
		return werrors.NewInternalServerError("guarded upload recovery unavailable")
	}
	changed, err := repo.UpdateStalledUpload(ctx, expected, cutoff, columns)
	if err != nil {
		return err
	}
	if !changed {
		return stalledUploadConflict()
	}
	return nil
}

func stalledUploadMatches(k *types.Knowledge, kb *types.KnowledgeBase, kbID, status string, at time.Time) bool {
	if k.Type != "file" || k.FilePath == "" || kb.IsTemporary || kb.ID != kbID ||
		k.ParseStatus != status || !k.UpdatedAt.Equal(at) {
		return false
	}
	return isInFlightParseStatus(status) || status == types.ParseStatusFailed
}

// RecoverStalledUpload requires the operator's exact snapshot version and
// acquires both transitions before making their respective side effects.
func (s *knowledgeService) RecoverStalledUpload(
	ctx context.Context, id, kbID, status string, updatedMicros int64,
) (*types.Knowledge, error) {
	if !types.IsSystemAdminFromContext(ctx) {
		return nil, werrors.NewForbiddenError("system administrator required")
	}
	existing, kb, err := loadKnowledgeWrite(ctx, s.repo, s.kbService, id)
	if err != nil {
		return nil, err
	}
	cutoff := time.Now().Add(-stalledUploadMinAge)
	expected := time.UnixMicro(updatedMicros).UTC()
	if !stalledUploadMatches(existing, kb, kbID, status, expected) || (status != types.ParseStatusFailed && !expected.Before(cutoff)) {
		return nil, stalledUploadConflict()
	}
	if s.taskInspector == nil {
		return nil, werrors.NewInternalServerError("task inspection unavailable")
	}
	queued, err := s.taskInspector.HasQueuedTasksForKnowledge(ctx, id)
	if err != nil {
		return nil, werrors.NewInternalServerError("task inspection unavailable")
	}
	if queued {
		return nil, stalledUploadConflict()
	}

	if status == types.ParseStatusFailed {
		guarded := context.WithValue(ctx, suppressGuardedRecoveryHeartbeat{}, true)
		return s.reparseKnowledgeWithGuard(guarded, id, nil, true, existing)
	}

	now := time.Now().UTC().Truncate(time.Microsecond)
	if err := s.updateStalledUpload(ctx, existing, &cutoff, knowledgeParseCancellationColumns(now)); err != nil {
		return nil, err
	}
	// AbortAttempt and OpenAttempt both touch UpdatedAt. The recovery CAS
	// already advances it, so skip those two heartbeat writes in this request.
	// Queue workers use a separate context and still touch their heartbeat.
	guarded := context.WithValue(ctx, suppressGuardedRecoveryHeartbeat{}, true)
	s.finishKnowledgeParseCancellation(guarded, existing, now)
	return s.reparseKnowledgeWithGuard(guarded, id, nil, true, existing)
}

func (s *knowledgeService) claimStalledUploadReparse(ctx context.Context, existing, cancelled *types.Knowledge) error {
	if existing.TenantID != cancelled.TenantID ||
		existing.KnowledgeBaseID != cancelled.KnowledgeBaseID ||
		existing.ParseStatus != cancelled.ParseStatus || !existing.UpdatedAt.Equal(cancelled.UpdatedAt) ||
		(cancelled.ParseStatus != types.ParseStatusCancelled && cancelled.ParseStatus != types.ParseStatusFailed) {
		return stalledUploadConflict()
	}
	claim := time.Now().UTC().Truncate(time.Microsecond)
	if !claim.After(existing.UpdatedAt) {
		claim = existing.UpdatedAt.Add(time.Microsecond)
	}
	if err := s.updateStalledUpload(ctx, existing, nil, map[string]any{"updated_at": claim}); err != nil {
		return err
	}
	existing.UpdatedAt = claim
	return nil
}

func (s *knowledgeService) publishStalledUploadReparse(ctx context.Context, existing *types.Knowledge, kb *types.KnowledgeBase) error {
	claimed := *existing
	resetKnowledgeForReparse(existing, kb)
	existing.UpdatedAt = time.Now().UTC().Truncate(time.Microsecond)
	return s.updateStalledUpload(ctx, &claimed, nil, map[string]any{
		"parse_status": existing.ParseStatus, "enable_status": existing.EnableStatus,
		"description": existing.Description, "processed_at": existing.ProcessedAt,
		"error_message": existing.ErrorMessage, "embedding_model_id": existing.EmbeddingModelID,
		"storage_size":           existing.StorageSize,
		"pending_subtasks_count": existing.PendingSubtasksCount, "updated_at": existing.UpdatedAt,
	})
}
