import { afterEach, beforeEach, describe, expect, it, rs } from "@rstest/core";
import { act, cleanup, renderHook } from "@testing-library/react";

import { useEmployeeDefaultKnowledgeScope } from "@/core/agents/default-knowledge-scope";
import type { LocalSettings } from "@/core/settings";
import { useWeKnoraKnowledgeBases } from "@/core/weknora/hooks";
import { buildWeKnoraScopeContext } from "@/core/weknora/scope";
import type { WeKnoraKnowledgeBase } from "@/core/weknora/types";

rs.mock("@/core/weknora/hooks", () => ({
  useWeKnoraKnowledgeBases: rs.fn(),
}));

const standardBase = {
  id: "56309b32-423d-483d-b2d7-56ba5d157fc0",
  name: "标准数据库",
  access_tenant_id: "20000",
  tenant_id: 10000,
};
const otherBase = { id: "other-kb", name: "其他知识库" };
const baseContext: LocalSettings["context"] = {
  mode: "flash",
  ...buildWeKnoraScopeContext([{ ...otherBase, type: "kb" }]),
};

let bases: WeKnoraKnowledgeBase[] | undefined;
const props = {
  agentName: "标准知识问答专家",
  threadId: "new-draft",
  isNewThread: true,
  context: baseContext,
  onContextChange: rs.fn(),
};

beforeEach(() => {
  bases = [otherBase, standardBase];
  props.onContextChange.mockClear();
  rs.mocked(useWeKnoraKnowledgeBases).mockImplementation(
    (_userId, enabled = true) =>
      ({
        data: bases ? { items: bases } : undefined,
        isLoading: enabled && !bases,
      }) as ReturnType<typeof useWeKnoraKnowledgeBases>,
  );
});
afterEach(cleanup);

describe("employee default knowledge scope", () => {
  it.each([
    "标准知识问答专家",
    "标准信息检索专家",
    "标准政策解读专家",
    "标准对比分析专家",
    "标准适用性分析专家",
    "标准合规自检与预警专家",
    "标准编审专家",
  ])("selects the standard database for %s", (agentName) => {
    const { result } = renderHook(() =>
      useEmployeeDefaultKnowledgeScope({ ...props, agentName }),
    );

    expect(result.current.context.weknora_knowledge_base_ids).toEqual([
      standardBase.id,
    ]);
    expect(result.current.context.weknora_scope_items).toEqual([
      {
        id: standardBase.id,
        name: "标准数据库",
        tenant_id: "20000",
        type: "kb",
      },
    ]);
    expect(props.onContextChange).not.toHaveBeenCalled();
  });

  it("preserves an explicit removal across rerenders and thread creation", () => {
    const { result, rerender } = renderHook(useEmployeeDefaultKnowledgeScope, {
      initialProps: props,
    });
    act(() =>
      result.current.onContextChange({
        ...result.current.context,
        ...buildWeKnoraScopeContext([]),
      }),
    );
    expect(result.current.context.weknora_scope_items).toEqual([]);
    expect(props.onContextChange).toHaveBeenLastCalledWith({ mode: "flash" });

    act(() => result.current.retainSelection("created-thread"));
    rerender({ ...props, threadId: "created-thread", isNewThread: false });
    expect(result.current.context.weknora_knowledge_base_ids).toEqual([]);

    rerender({ ...props, threadId: "another-draft" });
    expect(result.current.context.weknora_knowledge_base_ids).toEqual([
      standardBase.id,
    ]);
  });

  it("keeps a replacement in this chat and leaves other employees' settings alone", () => {
    const { result, rerender } = renderHook(useEmployeeDefaultKnowledgeScope, {
      initialProps: props,
    });
    const replacement = {
      type: "kb" as const,
      id: "replacement",
      name: "新库",
    };
    act(() =>
      result.current.onContextChange({
        ...result.current.context,
        ...buildWeKnoraScopeContext([replacement]),
        mode: "pro",
      }),
    );
    expect(result.current.context.weknora_scope_items).toEqual([replacement]);
    expect(props.onContextChange).toHaveBeenLastCalledWith({ mode: "pro" });

    act(() => result.current.retainSelection("created-thread"));
    rerender({ ...props, threadId: "created-thread", isNewThread: false });
    expect(result.current.context.weknora_scope_items).toEqual([replacement]);

    rerender({ ...props, agentName: "其他数字员工" });
    expect(result.current.context).toBe(baseContext);
    expect(useWeKnoraKnowledgeBases).toHaveBeenLastCalledWith(undefined, false);
  });

  it("waits for the accessible list and leaves the scope empty when the database is unavailable", () => {
    bases = undefined;
    const { result, rerender } = renderHook(useEmployeeDefaultKnowledgeScope, {
      initialProps: props,
    });
    expect(result.current.isLoading).toBe(true);
    expect(result.current.context.weknora_knowledge_base_ids).toEqual([]);

    bases = [otherBase];
    rerender(props);
    expect(result.current.isLoading).toBe(false);
    expect(result.current.context.weknora_knowledge_base_ids).toEqual([]);

    rerender({ ...props, threadId: "old-thread", isNewThread: false });
    expect(result.current.context).toBe(baseContext);
  });
});
