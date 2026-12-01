package service

import (
	"context"
	"fmt"
	"os"
	"path/filepath"
	"strings"
	"testing"

	"github.com/Tencent/WeKnora/internal/models/chat"
	"github.com/Tencent/WeKnora/internal/types"
	"github.com/stretchr/testify/require"
)

type excelPromptRecorder struct {
	tableSummaryChatAPI
	prompts string
	calls   int
}

func (m *excelPromptRecorder) Chat(_ context.Context, messages []chat.Message, _ *chat.ChatOptions) (*types.ChatResponse, error) {
	m.prompts += fmt.Sprint(messages)
	m.calls++
	return &types.ChatResponse{Content: "Synthetic table description", FinishReason: "stop"}, nil
}

// Real service handler, file storage, DuckDB, SQLite chunk repository; model
// and vector provider effects are recorded locally and never sent externally.
func TestExcelOfflineTableSummaryHandler(t *testing.T) {
	for _, name := range []string{"legacy.xls", "fifteen.xlsx"} {
		t.Run(name, func(t *testing.T) {
			svc, task, f, _, index := newTableSummaryOutputFixture(t)
			k, err := f.svc.GetKnowledgeByID(f.ctx, "doc")
			require.NoError(t, err)
			content, err := os.ReadFile(filepath.Join("../../agent/tools/testdata/excel-repair", name))
			require.NoError(t, err)
			require.NoError(t, os.WriteFile(k.FilePath, content, 0600))
			ext := strings.TrimPrefix(filepath.Ext(name), ".")
			require.NoError(t, f.db.Model(&types.Knowledge{}).Where("id = ?", "doc").Update("file_type", ext).Error)
			model := &excelPromptRecorder{}
			svc.modelService = tableSummaryModelService{model: model}
			require.NoError(t, svc.Handle(context.Background(), task))
			require.Equal(t, 2, model.calls)
			require.Len(t, index.indexed, 2)
			chunks, err := f.chunkRepo.ListChunksByKnowledgeIDAndTypes(f.ctx, 7, "doc", []types.ChunkType{types.ChunkTypeTableSummary, types.ChunkTypeTableColumn})
			require.NoError(t, err)
			require.Len(t, chunks, 2)
			for _, c := range chunks {
				require.Equal(t, int(types.ChunkStatusIndexed), c.Status)
			}
			if ext == "xls" {
				require.Contains(t, model.prompts, "00012")
				require.Contains(t, model.prompts, "旧版表")
			}
		})
	}
}

func TestExcelOfflineCorruptHandlerDoesNotPublishAndCanRetry(t *testing.T) {
	svc, task, f, _, index := newTableSummaryOutputFixture(t)
	k, err := f.svc.GetKnowledgeByID(f.ctx, "doc")
	require.NoError(t, err)
	require.NoError(t, os.WriteFile(k.FilePath, []byte("not a workbook"), 0600))
	require.NoError(t, f.db.Model(&types.Knowledge{}).Where("id = ?", "doc").Update("file_type", "xls").Error)
	model := &excelPromptRecorder{}
	svc.modelService = tableSummaryModelService{model: model}
	require.Error(t, svc.Handle(context.Background(), task))
	require.Zero(t, model.calls)
	require.Empty(t, index.indexed)
	chunks, err := f.chunkRepo.ListAllChunksByKnowledgeID(f.ctx, 7, "doc")
	require.NoError(t, err)
	require.Len(t, chunks, 1)
	require.Equal(t, "original", chunks[0].Content)
	content, err := os.ReadFile("../../agent/tools/testdata/excel-repair/legacy.xls")
	require.NoError(t, err)
	require.NoError(t, os.WriteFile(k.FilePath, content, 0600))
	require.NoError(t, svc.Handle(context.Background(), task))
	require.Equal(t, 2, model.calls)
	require.Len(t, index.indexed, 2)
}
