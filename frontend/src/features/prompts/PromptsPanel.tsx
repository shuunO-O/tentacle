import {
  useCallback,
  useEffect,
  useMemo,
  useRef,
  useState,
  type PointerEvent as ReactPointerEvent,
} from "react";
import {
  ArrowDown,
  ArrowUp,
  Check,
  Eye,
  FileCode2,
  FileText,
  GripVertical,
  RefreshCw,
  RotateCcw,
  Save,
} from "lucide-react";
import { apiFetch } from "../../api/client";
import type { components } from "../../api/schema";
import { Badge } from "../../components/ui/Badge";
import { Button, cn } from "../../components/ui/Button";
import { Textarea } from "../../components/ui/Input";
import { Tabs, TabsContent, TabsList, TabsTrigger } from "../../components/ui/Tabs";
import { toast } from "../../components/ui/Toast";

type PromptSection = components["schemas"]["PromptSectionDto"];
type PromptsState = components["schemas"]["PromptsStateResponse"];
type PromptSectionUpdateResp = components["schemas"]["PromptSectionUpdateResponse"];
type PromptOrderUpdateResp = components["schemas"]["PromptOrderUpdateResponse"];
type PromptPreviewResp = components["schemas"]["PromptPreviewResponse"];

interface SlotMetric {
  id: string;
  top: number;
  height: number;
}

interface ActiveDragState {
  id: string;
  fromIndex: number;
  previewIndex: number;
  startClientY: number;
  deltaY: number;
  minDeltaY: number;
  maxDeltaY: number;
  itemTop: number;
  itemHeight: number;
  slotStep: number;
  metrics: SlotMetric[];
  pointerId: number;
  active: boolean; // 超过拖拽阈值后才进入真实拖拽态，避免影响点击选中
}

const DRAG_THRESHOLD_PX = 4;

function arraysEqual(a: string[], b: string[]): boolean {
  if (a.length !== b.length) return false;
  return a.every((item, idx) => item === b[idx]);
}

function clamp(value: number, min: number, max: number): number {
  return Math.max(min, Math.min(max, value));
}

export function PromptsPanel({ embedded = false }: { embedded?: boolean }) {
  const [tab, setTab] = useState("sections");
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);

  const [sections, setSections] = useState<PromptSection[]>([]);
  const [savedOrder, setSavedOrder] = useState<string[]>([]);
  const [draftOrder, setDraftOrder] = useState<string[]>([]);
  const [defaultOrder, setDefaultOrder] = useState<string[]>([]);

  const [activeId, setActiveId] = useState<string>("guild");
  const [draftContent, setDraftContent] = useState<string>("");
  const [savingSection, setSavingSection] = useState(false);
  const [savingOrder, setSavingOrder] = useState(false);

  // 框内受限拖拽状态
  const listContainerRef = useRef<HTMLDivElement | null>(null);
  const itemRefs = useRef<Map<string, HTMLDivElement>>(new Map());
  const dragRef = useRef<ActiveDragState | null>(null);
  const suppressNextClickRef = useRef(false);
  const [dragVisual, setDragVisual] = useState<{
    id: string;
    fromIndex: number;
    previewIndex: number;
    deltaY: number;
    slotStep: number;
    previewTop: number;
    previewHeight: number;
  } | null>(null);

  const [previewText, setPreviewText] = useState<string>("");
  const [previewChars, setPreviewChars] = useState<number>(0);
  const [loadingPreview, setLoadingPreview] = useState(false);

  const sectionMap = useMemo(() => {
    const map = new Map<string, PromptSection>();
    for (const s of sections) {
      map.set(s.id, s);
    }
    return map;
  }, [sections]);

  const activeSection = sectionMap.get(activeId) ?? sections[0] ?? null;
  const isSectionDirty = Boolean(
    activeSection && activeSection.editable && draftContent !== activeSection.content,
  );
  const isOrderDirty = !arraysEqual(draftOrder, savedOrder);

  const loadState = useCallback(async (keepActiveId?: string) => {
    setLoading(true);
    setError(null);
    try {
      const data = await apiFetch<PromptsState>("/api/prompts");
      setSections(data.sections);
      setSavedOrder(data.order);
      setDraftOrder(data.order);
      setDefaultOrder(data.default_order);

      const targetId =
        keepActiveId && data.sections.some((s) => s.id === keepActiveId)
          ? keepActiveId
          : data.sections.some((s) => s.id === "guild")
            ? "guild"
            : data.sections[0]?.id ?? "";
      setActiveId(targetId);
      const target = data.sections.find((s) => s.id === targetId);
      setDraftContent(target?.content ?? "");
    } catch (err) {
      setError(err instanceof Error ? err.message : "加载系统提示词失败");
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    void loadState();
  }, [loadState]);

  const loadPreview = useCallback(async () => {
    setLoadingPreview(true);
    try {
      const resp = await apiFetch<PromptPreviewResp>("/api/prompts/preview");
      setPreviewText(resp.content);
      setPreviewChars(resp.char_count);
    } catch (err) {
      toast(err instanceof Error ? err.message : "加载预览失败", "error");
    } finally {
      setLoadingPreview(false);
    }
  }, []);

  useEffect(() => {
    if (tab === "preview") {
      void loadPreview();
    }
  }, [tab, loadPreview]);

  // Esc 取消正在进行的拖拽
  useEffect(() => {
    if (!dragVisual) return;
    const onKeyDown = (e: KeyboardEvent) => {
      if (e.key === "Escape") {
        dragRef.current = null;
        setDragVisual(null);
      }
    };
    window.addEventListener("keydown", onKeyDown);
    return () => window.removeEventListener("keydown", onKeyDown);
  }, [dragVisual]);

  const selectSection = (id: string) => {
    if (suppressNextClickRef.current) {
      suppressNextClickRef.current = false;
      return;
    }
    if (id === activeId) return;
    if (isSectionDirty) {
      const confirmed = window.confirm("当前区块有未保存的修改，切换将丢弃未保存内容，确定继续吗？");
      if (!confirmed) return;
    }
    setActiveId(id);
    const next = sectionMap.get(id);
    setDraftContent(next?.content ?? "");
  };

  const handleSaveSection = async () => {
    if (!activeSection || !activeSection.editable) return;
    setSavingSection(true);
    try {
      const resp = await apiFetch<PromptSectionUpdateResp>(
        `/api/prompts/sections/${encodeURIComponent(activeSection.id)}`,
        {
          method: "PUT",
          body: JSON.stringify({ content: draftContent }),
        },
      );
      setSections((prev) =>
        prev.map((item) => (item.id === resp.section.id ? resp.section : item)),
      );
      setDraftContent(resp.section.content);
      toast(resp.effective_hint || "已保存，新会话生效", "ok");
    } catch (err) {
      toast(err instanceof Error ? err.message : "保存失败", "error");
    } finally {
      setSavingSection(false);
    }
  };

  const moveOrder = (index: number, delta: -1 | 1) => {
    const nextIndex = index + delta;
    if (nextIndex < 0 || nextIndex >= draftOrder.length) return;
    setDraftOrder((prev) => {
      const next = [...prev];
      const [moved] = next.splice(index, 1);
      if (moved !== undefined) {
        next.splice(nextIndex, 0, moved);
      }
      return next;
    });
  };

  // ---------- 框内受限拖拽 + 实时位置预览 + 松手确认 ----------

  const computePreviewTop = (metrics: SlotMetric[], fromIndex: number, previewIndex: number): number => {
    const targetMetric = metrics[previewIndex];
    if (!targetMetric) return 0;
    const draggedHeight = metrics[fromIndex]?.height ?? targetMetric.height;
    if (previewIndex > fromIndex) {
      return targetMetric.top + targetMetric.height - draggedHeight;
    }
    return targetMetric.top;
  };

  const handleItemPointerDown = (e: ReactPointerEvent<HTMLDivElement>, id: string, index: number) => {
    if (e.button !== 0) return;
    const target = e.target as HTMLElement | null;
    if (target?.closest("button")) return;

    const container = listContainerRef.current;
    if (!container) return;

    const containerRect = container.getBoundingClientRect();
    const metrics: SlotMetric[] = [];
    for (const itemId of draftOrder) {
      const el = itemRefs.current.get(itemId);
      if (!el) continue;
      const rect = el.getBoundingClientRect();
      metrics.push({
        id: itemId,
        top: rect.top - containerRect.top + container.scrollTop,
        height: rect.height,
      });
    }
    const current = metrics[index];
    if (!current || metrics.length < 2) return;

    const firstTop = metrics[0]!.top;
    const lastMetric = metrics[metrics.length - 1]!;
    const lastBottom = lastMetric.top + lastMetric.height;

    const slotStep =
      metrics.length > 1
        ? metrics[1]!.top - metrics[0]!.top
        : current.height + 6;

    dragRef.current = {
      id,
      fromIndex: index,
      previewIndex: index,
      startClientY: e.clientY,
      deltaY: 0,
      minDeltaY: firstTop - current.top,
      maxDeltaY: lastBottom - (current.top + current.height),
      itemTop: current.top,
      itemHeight: current.height,
      slotStep,
      metrics,
      pointerId: e.pointerId,
      active: false,
    };

    try {
      e.currentTarget.setPointerCapture(e.pointerId);
    } catch {
      // 某些测试环境（jsdom）不支持 setPointerCapture
    }
  };

  const handleItemPointerMove = (e: ReactPointerEvent<HTMLDivElement>) => {
    const drag = dragRef.current;
    if (!drag || drag.pointerId !== e.pointerId) return;

    const rawDelta = e.clientY - drag.startClientY;
    if (!drag.active) {
      if (Math.abs(rawDelta) < DRAG_THRESHOLD_PX) return;
      drag.active = true;
      suppressNextClickRef.current = true;
    }

    const clampedDelta = clamp(rawDelta, drag.minDeltaY, drag.maxDeltaY);
    drag.deltaY = clampedDelta;

    const draggedCenterY = drag.itemTop + clampedDelta + drag.itemHeight / 2;
    let nextPreview = drag.fromIndex;
    if (clampedDelta > 0) {
      for (let i = drag.fromIndex + 1; i < drag.metrics.length; i++) {
        const m = drag.metrics[i]!;
        if (draggedCenterY > m.top + m.height / 2) {
          nextPreview = i;
        }
      }
    } else if (clampedDelta < 0) {
      for (let i = drag.fromIndex - 1; i >= 0; i--) {
        const m = drag.metrics[i]!;
        if (draggedCenterY < m.top + m.height / 2) {
          nextPreview = i;
        }
      }
    }
    drag.previewIndex = nextPreview;

    setDragVisual({
      id: drag.id,
      fromIndex: drag.fromIndex,
      previewIndex: nextPreview,
      deltaY: clampedDelta,
      slotStep: drag.slotStep,
      previewTop: computePreviewTop(drag.metrics, drag.fromIndex, nextPreview),
      previewHeight: drag.itemHeight,
    });
  };

  const finishDrag = (e: ReactPointerEvent<HTMLDivElement>, commit: boolean) => {
    const drag = dragRef.current;
    if (!drag || drag.pointerId !== e.pointerId) return;

    try {
      if (e.currentTarget.hasPointerCapture?.(e.pointerId)) {
        e.currentTarget.releasePointerCapture(e.pointerId);
      }
    } catch {
      // ignore
    }

    const wasActive = drag.active;
    const { fromIndex, previewIndex } = drag;
    dragRef.current = null;
    setDragVisual(null);

    if (commit && wasActive && fromIndex !== previewIndex) {
      setDraftOrder((prev) => {
        const next = [...prev];
        const [moved] = next.splice(fromIndex, 1);
        if (moved !== undefined) {
          next.splice(previewIndex, 0, moved);
        }
        return next;
      });
    }
  };

  const handleSaveOrder = async (orderToSave: string[] = draftOrder) => {
    setSavingOrder(true);
    try {
      const resp = await apiFetch<PromptOrderUpdateResp>("/api/prompts/order", {
        method: "PUT",
        body: JSON.stringify({ order: orderToSave }),
      });
      setSavedOrder(resp.order);
      setDraftOrder(resp.order);
      toast(resp.effective_hint || "顺序已保存，新会话生效", "ok");
    } catch (err) {
      toast(err instanceof Error ? err.message : "保存顺序失败", "error");
    } finally {
      setSavingOrder(false);
    }
  };

  const handleResetDefaultOrder = () => {
    if (defaultOrder.length) {
      setDraftOrder([...defaultOrder]);
    }
  };

  return (
    <div className="flex h-full min-h-0 flex-1 flex-col bg-bg text-fg">
      {/* 独立面板模式才显示顶栏；嵌入系统配置时复用外层顶栏 */}
      {!embedded && (
        <div className="flex flex-wrap items-center justify-between gap-3 border-b border-border-soft bg-surface/60 px-5 py-3.5">
          <div className="min-w-0">
            <div className="flex items-center gap-2">
              <FileText className="h-4 w-4 text-accent" />
              <h1 className="text-sm font-semibold">提示词管理</h1>
            </div>
            <p className="mt-0.5 text-xs text-fg-dim">
              查看与编辑系统提示词文件、调整区块拼装顺序，并预览最终组装结果。
            </p>
          </div>

          <div className="flex items-center gap-2">
            <Button
              variant="ghost"
              size="sm"
              onClick={() => void loadState(activeId)}
              disabled={loading}
            >
              <RefreshCw className={cn("h-3.5 w-3.5", loading && "animate-spin")} />
              刷新
            </Button>
          </div>
        </div>
      )}

      {/* 主内容 */}
      <div
        className={cn(
          "flex min-h-0 flex-1 flex-col overflow-hidden",
          embedded ? "px-4 py-3" : "px-5 py-4",
        )}
      >
        {error && (
          <div className="mb-3 rounded-xl border border-danger/40 bg-danger-soft px-3.5 py-2.5 text-xs text-danger">
            {error}
          </div>
        )}

        <Tabs value={tab} onValueChange={setTab} className="flex min-h-0 flex-1 flex-col gap-3">
          <div className="flex flex-wrap items-center justify-between gap-2">
            <TabsList>
              <TabsTrigger value="sections">
                <span className="inline-flex items-center gap-1.5">
                  <FileCode2 className="h-3.5 w-3.5" />
                  区块与编辑
                </span>
              </TabsTrigger>
              <TabsTrigger value="preview">
                <span className="inline-flex items-center gap-1.5">
                  <Eye className="h-3.5 w-3.5" />
                  完整预览
                </span>
              </TabsTrigger>
            </TabsList>

            <div className="flex items-center gap-2">
              <span className="text-[11px] text-fg-faint">
                修改自动备份至 data/self_backups/，新会话生效
              </span>
              {embedded && (
                <Button
                  variant="ghost"
                  size="sm"
                  onClick={() => void loadState(activeId)}
                  disabled={loading}
                >
                  <RefreshCw className={cn("h-3.5 w-3.5", loading && "animate-spin")} />
                  刷新
                </Button>
              )}
            </div>
          </div>

          {/* Tab 1: 区块与编辑 */}
          <TabsContent value="sections" className="min-h-0 flex-1 overflow-hidden">
            <div className="grid h-full min-h-0 grid-cols-1 gap-4 lg:grid-cols-[310px_minmax(0,1fr)]">
              {/* 左侧：受限长方形轨道框 + 实时位置预览 */}
              <div className="flex min-h-0 flex-col rounded-xl border border-border-soft bg-surface">
                <div className="flex items-center justify-between border-b border-border-soft px-3.5 py-2.5">
                  <div>
                    <div className="text-xs font-semibold">区块拼装顺序</div>
                    <div className="text-[11px] text-fg-faint">
                      {dragVisual
                        ? `预览位置：第 ${dragVisual.previewIndex + 1} 位（松开鼠标确认）`
                        : "按住区块在框内上下拖动，松手确认位置"}
                    </div>
                  </div>
                  <div className="flex items-center gap-1">
                    {!arraysEqual(draftOrder, defaultOrder) && (
                      <Button
                        variant="ghost"
                        size="sm"
                        onClick={handleResetDefaultOrder}
                        title="恢复默认顺序"
                      >
                        <RotateCcw className="h-3 w-3" />
                        默认
                      </Button>
                    )}
                    {isOrderDirty && (
                      <Button
                        variant="primary"
                        size="sm"
                        onClick={() => void handleSaveOrder()}
                        disabled={savingOrder}
                      >
                        <Check className="h-3 w-3" />
                        {savingOrder ? "保存中…" : "保存顺序"}
                      </Button>
                    )}
                  </div>
                </div>

                {/* 长方形轨道容器：所有拖拽严格限制在此框内 */}
                <div className="min-h-0 flex-1 overflow-y-auto p-2.5">
                  <div
                    ref={listContainerRef}
                    data-testid="prompt-order-rail"
                    className={cn(
                      "relative space-y-1.5 rounded-lg border p-1.5 transition-colors",
                      dragVisual
                        ? "select-none border-accent/50 bg-elevated/40"
                        : "border-border-soft bg-bg/40",
                    )}
                  >
                    {/* 落点预览虚线槽位 */}
                    {dragVisual && (
                      <div
                        data-testid="prompt-drop-preview"
                        style={{
                          top: `${dragVisual.previewTop}px`,
                          height: `${dragVisual.previewHeight}px`,
                        }}
                        className="pointer-events-none absolute right-1.5 left-1.5 z-0 rounded-lg border-2 border-dashed border-accent/70 bg-accent-soft/35 transition-[top] duration-150 ease-out"
                      />
                    )}

                    {draftOrder.map((id, index) => {
                      const sec = sectionMap.get(id);
                      if (!sec) return null;
                      const isActive = id === activeSection?.id;
                      const isDragged = dragVisual?.id === id;

                      // 计算其它非拖拽区块的平滑让位偏移与实时序号预览
                      let shiftY = 0;
                      let displayRank = index + 1;
                      if (dragVisual) {
                        const { fromIndex, previewIndex, slotStep } = dragVisual;
                        if (isDragged) {
                          displayRank = previewIndex + 1;
                        } else if (previewIndex > fromIndex && index > fromIndex && index <= previewIndex) {
                          shiftY = -slotStep;
                          displayRank = index;
                        } else if (previewIndex < fromIndex && index >= previewIndex && index < fromIndex) {
                          shiftY = slotStep;
                          displayRank = index + 2;
                        }
                      }

                      const transformStyle = isDragged
                        ? `translate3d(0, ${dragVisual.deltaY}px, 0)`
                        : shiftY !== 0
                          ? `translate3d(0, ${shiftY}px, 0)`
                          : undefined;

                      return (
                        <div
                          key={id}
                          ref={(node) => {
                            if (node) {
                              itemRefs.current.set(id, node);
                            } else {
                              itemRefs.current.delete(id);
                            }
                          }}
                          data-section-id={id}
                          onPointerDown={(e) => handleItemPointerDown(e, id, index)}
                          onPointerMove={handleItemPointerMove}
                          onPointerUp={(e) => finishDrag(e, true)}
                          onPointerCancel={(e) => finishDrag(e, false)}
                          onClick={() => selectSection(id)}
                          style={{
                            transform: transformStyle,
                            touchAction: "none",
                          }}
                          className={cn(
                            "group relative flex items-center gap-2 rounded-lg border px-2.5 py-2",
                            isDragged
                              ? "z-20 cursor-grabbing border-accent bg-surface shadow-lg ring-2 ring-accent/30"
                              : "z-10 cursor-grab transition-transform duration-150 ease-out",
                            !isDragged && isActive
                              ? "border-accent/50 bg-accent-soft/60 text-fg"
                              : !isDragged &&
                                "border-transparent bg-elevated/60 hover:border-border hover:bg-elevated",
                          )}
                        >
                          <GripVertical
                            className={cn(
                              "h-3.5 w-3.5 shrink-0",
                              isDragged ? "text-accent" : "text-fg-faint",
                            )}
                          />
                          <span
                            className={cn(
                              "w-4 shrink-0 text-center font-mono text-[11px]",
                              isDragged ? "font-semibold text-accent" : "text-fg-faint",
                            )}
                          >
                            {displayRank}
                          </span>
                          <div className="min-w-0 flex-1">
                            <div className="flex items-center gap-1.5">
                              <span className="truncate text-xs font-medium">{sec.label}</span>
                            </div>
                            <div className="mt-0.5 flex flex-wrap items-center gap-1.5 text-[11px] text-fg-faint">
                              <span>{sec.filename ?? "动态生成"}</span>
                              <span>·</span>
                              <span>{sec.char_count} 字</span>
                              {sec.using_example && <Badge variant="warn">默认示例</Badge>}
                              {!sec.editable && <Badge variant="info">只读</Badge>}
                            </div>
                          </div>
                          <div
                            className="flex shrink-0 flex-col gap-0.5"
                            onClick={(e) => e.stopPropagation()}
                          >
                            <button
                              type="button"
                              aria-label={`上移 ${sec.id}`}
                              disabled={index === 0 || Boolean(dragVisual)}
                              onClick={() => moveOrder(index, -1)}
                              className="rounded p-0.5 text-fg-dim hover:bg-hover hover:text-fg disabled:opacity-30 cursor-pointer"
                            >
                              <ArrowUp className="h-3 w-3" />
                            </button>
                            <button
                              type="button"
                              aria-label={`下移 ${sec.id}`}
                              disabled={index === draftOrder.length - 1 || Boolean(dragVisual)}
                              onClick={() => moveOrder(index, 1)}
                              className="rounded p-0.5 text-fg-dim hover:bg-hover hover:text-fg disabled:opacity-30 cursor-pointer"
                            >
                              <ArrowDown className="h-3 w-3" />
                            </button>
                          </div>
                        </div>
                      );
                    })}
                  </div>
                </div>
              </div>

              {/* 右侧：文件编辑器 */}
              <div className="flex min-h-0 flex-col rounded-xl border border-border-soft bg-surface">
                {activeSection ? (
                  <>
                    <div className="flex flex-wrap items-center justify-between gap-2 border-b border-border-soft px-4 py-3">
                      <div className="min-w-0">
                        <div className="flex flex-wrap items-center gap-2">
                          <h2 className="text-sm font-semibold">{activeSection.label}</h2>
                          <Badge variant="default">&lt;{activeSection.tag_name}&gt;</Badge>
                          {activeSection.using_example && (
                            <Badge variant="warn">尚未创建本地文件，当前显示默认示例</Badge>
                          )}
                          {isSectionDirty && <Badge variant="accent">未保存</Badge>}
                        </div>
                        <p className="mt-0.5 text-xs text-fg-dim">{activeSection.description}</p>
                      </div>

                      {activeSection.editable && (
                        <div className="flex items-center gap-2">
                          {isSectionDirty && (
                            <Button
                              variant="ghost"
                              size="sm"
                              onClick={() => setDraftContent(activeSection.content)}
                            >
                              <RotateCcw className="h-3.5 w-3.5" />
                              撤销修改
                            </Button>
                          )}
                          <Button
                            variant="primary"
                            size="sm"
                            onClick={() => void handleSaveSection()}
                            disabled={savingSection || (!isSectionDirty && activeSection.exists)}
                          >
                            <Save className="h-3.5 w-3.5" />
                            {savingSection ? "保存中…" : "保存"}
                          </Button>
                        </div>
                      )}
                    </div>

                    <div className="flex min-h-0 flex-1 flex-col p-4">
                      <Textarea
                        value={activeSection.editable ? draftContent : activeSection.content}
                        onChange={(e) => setDraftContent(e.target.value)}
                        readOnly={!activeSection.editable}
                        spellCheck={false}
                        placeholder={
                          activeSection.editable
                            ? `在此编辑 ${activeSection.filename ?? activeSection.id} 内容…`
                            : "此区块由系统动态生成，只读展示。"
                        }
                        className="min-h-[320px] flex-1 resize-none font-mono text-xs leading-relaxed"
                      />
                      <div className="mt-2 flex items-center justify-between text-[11px] text-fg-faint">
                        <span>
                          路径：
                          {activeSection.filename ? `prompt/${activeSection.filename}` : "动态扫描"}
                        </span>
                        <span>
                          {(activeSection.editable ? draftContent : activeSection.content).length} 字符
                        </span>
                      </div>
                    </div>
                  </>
                ) : (
                  <div className="flex flex-1 items-center justify-center text-xs text-fg-dim">
                    {loading ? "正在加载系统提示词…" : "暂无可展示区块"}
                  </div>
                )}
              </div>
            </div>
          </TabsContent>

          {/* Tab 2: 完整预览 */}
          <TabsContent value="preview" className="min-h-0 flex-1 overflow-hidden">
            <div className="flex h-full min-h-0 flex-col rounded-xl border border-border-soft bg-surface">
              <div className="flex items-center justify-between border-b border-border-soft px-4 py-2.5">
                <div className="flex items-center gap-2">
                  <span className="text-xs font-semibold">最终系统提示词预览</span>
                  <Badge variant="default">{previewChars} 字符</Badge>
                </div>
                <Button
                  variant="ghost"
                  size="sm"
                  onClick={() => void loadPreview()}
                  disabled={loadingPreview}
                >
                  <RefreshCw className={cn("h-3.5 w-3.5", loadingPreview && "animate-spin")} />
                  重新渲染
                </Button>
              </div>
              <pre className="min-h-0 flex-1 overflow-auto whitespace-pre-wrap break-words p-4 font-mono text-xs leading-relaxed text-fg">
                {loadingPreview ? "正在渲染完整系统提示词…" : previewText || "（内容为空）"}
              </pre>
            </div>
          </TabsContent>
        </Tabs>
      </div>
    </div>
  );
}
