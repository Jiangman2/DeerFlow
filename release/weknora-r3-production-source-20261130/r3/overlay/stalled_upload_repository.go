package repository

import (
	"context"
	"time"

	"github.com/Tencent/WeKnora/internal/types"
)

// UpdateStalledUpload applies a recovery transition only to the exact observed
// revision of a file in a live, non-temporary knowledge base.
func (r *knowledgeRepository) UpdateStalledUpload(
	ctx context.Context, expected *types.Knowledge, cutoff *time.Time, values map[string]any,
) (bool, error) {
	row := r.db.WithContext(ctx).Model(&types.Knowledge{}).
		Where("id = ? AND tenant_id = ? AND knowledge_base_id = ? AND parse_status = ? AND updated_at = ?",
			expected.ID, expected.TenantID, expected.KnowledgeBaseID, expected.ParseStatus, expected.UpdatedAt).
		Where("type = 'file' AND file_path <> '' AND parse_status IN ?",
			[]string{types.ParseStatusPending, types.ParseStatusProcessing, types.ParseStatusFinalizing, types.ParseStatusCancelled, types.ParseStatusFailed}).
		Where(`EXISTS (SELECT 1 FROM knowledge_bases kb
			WHERE kb.id = knowledges.knowledge_base_id AND kb.tenant_id = knowledges.tenant_id
			  AND kb.deleted_at IS NULL AND COALESCE(kb.is_temporary, false) = false)`).
		Where(`NOT EXISTS (SELECT 1 FROM task_pending_ops p
			WHERE p.tenant_id = knowledges.tenant_id AND p.scope = 'knowledge_base'
			  AND p.scope_id = knowledges.knowledge_base_id
			  AND ((p.task_type = 'wiki:ingest' AND p.op = 'ingest' AND p.dedup_key = knowledges.id)
			       OR p.task_type = 'wiki:finalize'))`)
	if cutoff != nil {
		row = row.Where("updated_at < ?", *cutoff).
			Where(`NOT EXISTS (SELECT 1 FROM knowledge_processing_spans s
				WHERE s.knowledge_id = knowledges.id AND s.updated_at >= ?)`, *cutoff)
	}
	result := row.Updates(values)
	return result.RowsAffected == 1, result.Error
}
