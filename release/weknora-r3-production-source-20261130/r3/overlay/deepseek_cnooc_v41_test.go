package providers

import (
	"testing"

	"github.com/Tencent/WeKnora/internal/models/api"
	"github.com/Tencent/WeKnora/internal/types"
)

func TestCNOOCDeepSeekV41RouteIsExactAndScoped(t *testing.T) {
	const url = "https://aiapi.cnooc.com.cn/DeepSeek-V4.1-Flash-1017/FNC-01"
	const model = "DeepSeek-V4.1-Flash-1017"
	endpoint := newDeepseekProvider().Endpoint
	tests := []struct {
		name string
		model string
		base string
		kind types.ModelType
		protocol api.API
		want string
	}{
		{"exact", model, url, types.ModelTypeKnowledgeQA, api.APIOpenAICompletions, url},
		{"legacy V4", "DeepSeek-V4-Flash", "https://aiapi.cnooc.com.cn/DeepSeek-V4-Flash/FEAT-511-001/v1", types.ModelTypeKnowledgeQA, api.APIOpenAICompletions, ""},
		{"public provider", "deepseek-v4-pro", "https://api.deepseek.com/v1", types.ModelTypeKnowledgeQA, api.APIOpenAICompletions, ""},
		{"different model", "deepseek-v4-pro", url, types.ModelTypeKnowledgeQA, api.APIOpenAICompletions, ""},
		{"different host", model, "https://example.com/DeepSeek-V4.1-Flash-1017/FNC-01", types.ModelTypeKnowledgeQA, api.APIOpenAICompletions, ""},
		{"different API", model, url, types.ModelTypeKnowledgeQA, api.APIAnthropicMessages, ""},
		{"different capability", model, url, types.ModelTypeVLLM, api.APIOpenAICompletions, ""},
		{"extra path", model, url + "/chat/completions", types.ModelTypeKnowledgeQA, api.APIOpenAICompletions, ""},
	}
	for _, tc := range tests {
		t.Run(tc.name, func(t *testing.T) {
			got, query := endpoint(EndpointRequest{
				BaseURL: tc.base, Model: tc.model, ModelType: tc.kind, API: tc.protocol,
			})
			if got != tc.want || len(query) != 0 {
				t.Fatalf("endpoint = %q, query = %v; want %q, no query", got, query, tc.want)
			}
		})
	}
}
