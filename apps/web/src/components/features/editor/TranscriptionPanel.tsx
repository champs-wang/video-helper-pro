"use client";

import { useRef, useEffect, useCallback } from "react";
import { formatTime, msToSeconds } from "@/lib/utils/timeUtils";
import type { TranscriptionSegment } from "@/lib/api/resultApi";

type TranscriptionPanelProps = {
    segments: TranscriptionSegment[];
    currentTimeMs?: number;
    onSegmentClick?: (timeMs: number) => void;
    isLoading?: boolean;
};

export function TranscriptionPanel({
    segments,
    currentTimeMs,
    onSegmentClick,
    isLoading = false,
}: TranscriptionPanelProps) {
    const activeRef = useRef<HTMLButtonElement | null>(null);
    const containerRef = useRef<HTMLDivElement>(null);

    // Auto-scroll active segment into view (container-scoped) when currentTimeMs changes.
    // Uses containerRef.scrollTo() instead of element.scrollIntoView() to avoid scrolling
    // ancestor containers (e.g. the right pane on the results page), which would cause the
    // "scrolls down → bounces back up" bug during video playback.
    useEffect(() => {
        if (!activeRef.current || !containerRef.current) return;
        const container = containerRef.current;
        const activeEl = activeRef.current;
        const containerRect = container.getBoundingClientRect();
        const activeRect = activeEl.getBoundingClientRect();
        const relativeTop = activeRect.top - containerRect.top + container.scrollTop;
        const target = relativeTop - container.clientHeight / 2 + activeRect.height / 2;
        container.scrollTo({ top: target, behavior: "smooth" });
    }, [currentTimeMs]);

    const handleSegmentClick = useCallback(
        (startMs: number) => {
            onSegmentClick?.(startMs);
        },
        [onSegmentClick],
    );

    if (isLoading) {
        return (
            <div className="space-y-2 p-4">
                {Array.from({ length: 12 }).map((_, i) => (
                    <div key={i} className="flex gap-3 animate-pulse">
                        <div className="w-12 h-4 bg-stone-200 rounded" />
                        <div className="flex-1 h-4 bg-stone-100 rounded" />
                    </div>
                ))}
            </div>
        );
    }

    if (segments.length === 0) {
        return (
            <div className="flex items-center justify-center py-12 text-stone-400 text-sm">
                暂无转录内容
            </div>
        );
    }

    // Group segments by blockIdx for visual separation
    let lastBlockIdx = -1;

    return (
        <div
            ref={containerRef}
            className="h-full overflow-y-auto overscroll-contain"
        >
            <div className="p-2">
                {segments.map((seg) => {
                    const isActive =
                        typeof currentTimeMs === "number" &&
                        currentTimeMs >= seg.startMs &&
                        currentTimeMs < seg.endMs;
                    const isNewBlock = seg.blockIdx !== lastBlockIdx;
                    lastBlockIdx = seg.blockIdx;

                    return (
                        <div key={seg.segmentId}>
                            {/* Block separator */}
                            {isNewBlock && seg.blockIdx > 0 && (
                                <div className="my-2 border-t border-stone-200" />
                            )}
                            <button
                                ref={isActive ? activeRef : undefined}
                                type="button"
                                onClick={() => handleSegmentClick(seg.startMs)}
                                className={`group flex w-full items-start gap-3 px-3 py-2 rounded-lg text-left transition-colors ${
                                    isActive
                                        ? "bg-orange-50 border border-orange-200"
                                        : "hover:bg-stone-50 border border-transparent"
                                }`}
                            >
                                <span
                                    className={`flex-shrink-0 w-11 text-xs font-mono pt-0.5 ${
                                        isActive
                                            ? "text-orange-600 font-semibold"
                                            : "text-stone-400 group-hover:text-stone-600"
                                    }`}
                                >
                                    {formatTime(msToSeconds(seg.startMs))}
                                </span>
                                <span
                                    className={`flex-1 text-sm leading-relaxed ${
                                        isActive
                                            ? "text-stone-900"
                                            : "text-stone-600 group-hover:text-stone-800"
                                    }`}
                                >
                                    {seg.text}
                                </span>
                            </button>
                        </div>
                    );
                })}
            </div>
        </div>
    );
}
