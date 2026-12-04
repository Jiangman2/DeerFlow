import { useCallback, useMemo, useState } from "react";

import type { LocalSettings } from "@/core/settings";
import { useWeKnoraKnowledgeBases } from "@/core/weknora/hooks";
import {
  buildWeKnoraScopeContext,
  normalizeWeKnoraScopeItems,
} from "@/core/weknora/scope";
import type { WeKnoraScopeItem } from "@/core/weknora/types";

const STANDARD_DATABASE_ID = "56309b32-423d-483d-b2d7-56ba5d157fc0";
const STANDARD_EMPLOYEES = new Set([
  "标准知识问答专家",
  "标准信息检索专家",
  "标准政策解读专家",
  "标准对比分析专家",
  "标准适用性分析专家",
  "标准合规自检与预警专家",
  "标准编审专家",
]);

type ComposerContext = LocalSettings["context"];
type KnowledgeScope = ReturnType<typeof buildWeKnoraScopeContext>;
const scopeFields = Object.keys(buildWeKnoraScopeContext([])) as Array<
  keyof KnowledgeScope
>;

export function useEmployeeDefaultKnowledgeScope({
  agentName,
  threadId,
  isNewThread,
  context,
  onContextChange,
}: {
  agentName: string;
  threadId: string;
  isNewThread: boolean;
  context: ComposerContext;
  onContextChange: (context: ComposerContext) => void;
}) {
  const [selection, setSelection] = useState<{
    agentName: string;
    threadId: string;
    items: WeKnoraScopeItem[];
  }>();
  const selectedItems =
    selection?.agentName === agentName && selection.threadId === threadId
      ? selection.items
      : undefined;
  const useDefault = isNewThread && STANDARD_EMPLOYEES.has(agentName);
  const needsDefault = useDefault && selectedItems === undefined;
  const { data, isLoading } = useWeKnoraKnowledgeBases(undefined, needsDefault);
  const defaultBase = needsDefault
    ? data?.items.find((base) => base.id === STANDARD_DATABASE_ID)
    : undefined;
  const scope = useMemo(() => {
    // An explicit empty selection is distinct from an uninitialized draft.
    if (selectedItems !== undefined) {
      return buildWeKnoraScopeContext(selectedItems);
    }
    if (!useDefault) {
      return undefined;
    }
    if (!defaultBase) {
      return buildWeKnoraScopeContext([]);
    }
    const tenantId = defaultBase.access_tenant_id ?? defaultBase.tenant_id;
    return buildWeKnoraScopeContext([
      {
        type: "kb",
        id: defaultBase.id,
        name: defaultBase.name,
        kb_type: defaultBase.type,
        tenant_id: tenantId === undefined ? undefined : String(tenantId),
      },
    ]);
  }, [defaultBase, selectedItems, useDefault]);

  const effectiveContext = useMemo(
    () => (scope ? { ...context, ...scope } : context),
    [context, scope],
  );

  const changeContext = useCallback(
    (next: ComposerContext) => {
      if (!scope) {
        onContextChange(next);
        return;
      }
      if (next.weknora_scope_items !== scope.weknora_scope_items) {
        setSelection({
          agentName,
          threadId,
          items: normalizeWeKnoraScopeItems(next.weknora_scope_items),
        });
      }
      // Only non-knowledge preferences should reach the shared settings store.
      const sharedContext = { ...next };
      for (const field of scopeFields) {
        delete sharedContext[field];
      }
      onContextChange(sharedContext);
    },
    [agentName, onContextChange, scope, threadId],
  );

  function retainSelection(createdThreadId: string) {
    if (scope) {
      setSelection({
        agentName,
        threadId: createdThreadId,
        items: scope.weknora_scope_items,
      });
    }
  }

  return {
    context: effectiveContext,
    onContextChange: changeContext,
    retainSelection,
    isLoading: needsDefault && isLoading,
  };
}
