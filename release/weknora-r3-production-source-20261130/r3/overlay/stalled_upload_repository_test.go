package repository

import (
	"context"
	"testing"
	"time"

	"github.com/Tencent/WeKnora/internal/types"
	"github.com/stretchr/testify/require"
	"gorm.io/gorm"
)

func TestStalledUploadRecoveryStateGuard(t *testing.T) {
	for _, tc := range []struct {
		name   string
		state  string
		change func(*gorm.DB) error
		ok     bool
	}{
		{name: "unchanged orphan", ok: true},
		{name: "unchanged failed", state: "failed", ok: true},
		{name: "failed then completed", state: "failed", change: func(db *gorm.DB) error {
			return db.Exec("UPDATE knowledges SET parse_status='completed'").Error
		}},
		{name: "completed after preview", change: func(db *gorm.DB) error {
			return db.Exec("UPDATE knowledges SET parse_status='completed'").Error
		}},
		{name: "same status new revision", change: func(db *gorm.DB) error {
			return db.Exec("UPDATE knowledges SET updated_at=?", time.Now().UTC()).Error
		}},
		{name: "recent span", change: func(db *gorm.DB) error {
			return db.Exec("INSERT INTO knowledge_processing_spans VALUES ('doc', ?)", time.Now().UTC()).Error
		}},
		{name: "durable wiki ingest", change: func(db *gorm.DB) error {
			return db.Exec("INSERT INTO task_pending_ops(tenant_id,task_type,scope,scope_id,op,dedup_key) VALUES (1,'wiki:ingest','knowledge_base','kb','ingest','doc')").Error
		}},
		{name: "durable knowledge base work", change: func(db *gorm.DB) error {
			return db.Exec("INSERT INTO task_pending_ops(tenant_id,task_type,scope,scope_id,op) VALUES (1,'wiki:finalize','knowledge_base','kb','finalize')").Error
		}},
		{name: "moved to another knowledge base", change: func(db *gorm.DB) error {
			return db.Exec("UPDATE knowledges SET knowledge_base_id='other'").Error
		}},
		{name: "temporary knowledge base", change: func(db *gorm.DB) error {
			return db.Exec("UPDATE knowledge_bases SET is_temporary=true").Error
		}},
		{name: "source removed", change: func(db *gorm.DB) error {
			return db.Exec("UPDATE knowledges SET file_path=''").Error
		}},
	} {
		t.Run(tc.name, func(t *testing.T) {
			db := setupKnowledgeTestDB(t)
			require.NoError(t, db.Exec("CREATE TABLE knowledge_bases(id TEXT, tenant_id INTEGER, deleted_at DATETIME, is_temporary BOOLEAN)").Error)
			require.NoError(t, db.Exec("CREATE TABLE knowledge_processing_spans(knowledge_id TEXT, updated_at DATETIME)").Error)
			require.NoError(t, db.Exec(taskPendingOpsTestDDL).Error)
			require.NoError(t, db.Exec("INSERT INTO knowledge_bases VALUES ('kb',1,NULL,false)").Error)
			initial := tc.state
			if initial == "" {
				initial = "finalizing"
			}
			at := time.Now().UTC().Add(-time.Hour).Truncate(time.Microsecond)
			require.NoError(t, db.Exec(`INSERT INTO knowledges(id,tenant_id,knowledge_base_id,type,file_path,parse_status,pending_subtasks_count,updated_at)
				VALUES ('doc',1,'kb','file','source',?,4,?)`, initial, at).Error)
			if tc.change != nil {
				require.NoError(t, tc.change(db))
			}
			match := &types.Knowledge{ID: "doc", TenantID: 1, KnowledgeBaseID: "kb", ParseStatus: initial, UpdatedAt: at}
			repo := NewKnowledgeRepository(db).(*knowledgeRepository)
			ctx := context.Background()
			cutoff := at.Add(30 * time.Minute)
			now := time.Now().UTC().Truncate(time.Microsecond)
			cols := map[string]any{"parse_status": "cancelled", "pending_subtasks_count": 0, "updated_at": now}
			ok, err := repo.UpdateStalledUpload(ctx, match, &cutoff, cols)
			require.NoError(t, err)
			require.Equal(t, tc.ok, ok)
			state, count := reloadKnowledgeRow(t, db, "doc")
			if !ok {
				require.Equal(t, 4, count)
				if tc.name == "completed after preview" || tc.name == "failed then completed" {
					require.Equal(t, types.ParseStatusCompleted, state)
				}
				return
			}
			require.Equal(t, "cancelled", state)
			require.Zero(t, count)
			// The exact old revision loses even when a second runner replays it.
			ok, err = repo.UpdateStalledUpload(ctx, match, &cutoff, cols)
			require.NoError(t, err)
			require.False(t, ok)
			match.ParseStatus, match.UpdatedAt = state, now
			pending := map[string]any{"parse_status": "pending"}
			ok, err = repo.UpdateStalledUpload(ctx, match, nil, pending)
			require.NoError(t, err)
			require.True(t, ok)
			require.NoError(t, db.Exec("UPDATE knowledges SET parse_status='completed' WHERE id='doc'").Error)
			ok, err = repo.UpdateStalledUpload(ctx, match, nil, pending)
			require.NoError(t, err)
			require.False(t, ok)
			state, _ = reloadKnowledgeRow(t, db, "doc")
			require.Equal(t, types.ParseStatusCompleted, state)
		})
	}
}
