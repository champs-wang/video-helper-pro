"use client";

import { useRef, useState, useEffect, useCallback } from "react";
import { useParams, useSearchParams, useRouter } from "next/navigation";
import { useLatestResult, useTranscription, useProjectVideoAsset } from "@/lib/api/resultQueries";
import { useProjectDetail } from "@/lib/api/projectQueries";
import { useJobQueryWithOptions, useJobLogsQueryWithOptions } from "@/lib/api/jobQueries";
import { useJobSse } from "@/lib/sse/useJobSse";
import { ResultLayout } from "@/components/layout/ResultLayout";
import { VideoPlayer, type VideoPlayerRef } from "@/components/features/player/VideoPlayer";
import { MindmapEditor } from "@/components/features/editor/MindmapEditor";
import { FloatingPlayer } from "@/components/features/player/FloatingPlayer";
import { NoteEditor, NoteEditorRef } from "@/components/features/editor/NoteEditor";
import { TranscriptionPanel } from "@/components/features/editor/TranscriptionPanel";
import { endpoints } from "@/lib/api/endpoints";
import { useQueryClient } from "@tanstack/react-query";
import { queryKeys } from "@/lib/api/queryKeys";
import { AIChat } from "@/components/features/editor/AIChat";
import { ExercisesCanvas } from "@/components/features/editor/ExercisesCanvas";
import { fetchQuizSessions } from "@/lib/api/ai";
import { MessageSquare, Layout, BrainCircuit, ChevronDown, ChevronRight, Captions } from "lucide-react";
import { useTranslations } from "next-intl";
import { cancelJob, resumeProjectJob } from "@/lib/api/jobApi";
import { deleteProject } from "@/lib/api/projectApi";
import { AnalysisProgressPanel } from "@/components/features/analysis/AnalysisProgressPanel";
import { AnalysisStepCards } from "@/components/features/analysis/AnalysisStepCards";
import { useDownloadPhase } from "@/components/features/analysis/useDownloadPhase";
import { isDuplicateAnalyzedBlocked } from "@/lib/utils/analysisViewMode";
import type { Job } from "@/lib/contracts/types";

const SUCCESS_NAV_DELAY_MS = 450;

/** Consecutive poll failures (polling mode) before showing "backend unreachable". */
const BACKEND_UNREACHABLE_FAILURE_THRESHOLD = 3;

function JobProgress({ jobId, projectId, onDelete }: { jobId: string; projectId: string; onDelete?: () => Promise<void> }) {
    const searchParams = useSearchParams();
    const queryClient = useQueryClient();
    const router = useRouter();
    const t = useTranslations("Results");

    const didNavigateRef = useRef(false);
    const successScheduledRef = useRef(false);
    const [showSuccessTransition, setShowSuccessTransition] = useState(false);

    const buildResultUrl = useCallback(() => {
        const params = new URLSearchParams(searchParams?.toString() || "");
        params.delete("jobId");
        const qs = params.toString();
        return qs ? `/projects/${projectId}/results?${qs}` : `/projects/${projectId}/results`;
    }, [projectId, searchParams]);

    const navigateToResult = useCallback(() => {
        if (didNavigateRef.current) return;
        didNavigateRef.current = true;
        queryClient.invalidateQueries({ queryKey: queryKeys.result(projectId) });
        router.replace(buildResultUrl(), { scroll: false });
    }, [buildResultUrl, projectId, queryClient, router]);

    const scheduleNavigateAfterSuccess = useCallback(() => {
        if (didNavigateRef.current || successScheduledRef.current) return;
        successScheduledRef.current = true;
        setShowSuccessTransition(true);
        // 修复闪烁：导航前把最终 job 状态（succeeded）同步写入查询缓存，
        // 否则结果页挂载时会读到旧的 running 缓存，把视图又切回进度页，反复切换。
        const latestJob = queryClient.getQueryData(queryKeys.job(jobId)) as Job | undefined;
        if (latestJob && latestJob.status === "succeeded") {
            queryClient.setQueryData(queryKeys.job(jobId), latestJob);
        }
        window.setTimeout(() => navigateToResult(), SUCCESS_NAV_DELAY_MS);
    }, [jobId, navigateToResult, queryClient]);

    const { connectionMode } = useJobSse({
        jobId,
        onEvent: (event) => {
            if (event.type === "state" && event.stage === "assemble_result" && event.message === "status=succeeded") {
                scheduleNavigateAfterSuccess();
            }
        },
    });

    // Always poll regardless of SSE state, so the page self-heals even if
    // SSE events are lost (backend restart, network blip). Polling only runs
    // while the job is running/queued and stops automatically at terminal state.
    const pollingEnabled = true;
    const { data: job, failureCount, isError } = useJobQueryWithOptions(jobId, { pollingEnabled });
    const { data: logs } = useJobLogsQueryWithOptions(jobId, undefined, { pollingEnabled });

    // Requirement 1: stop silent infinite spinner. After N consecutive poll
    // failures (polling mode only; SSE mode does not poll), surface a clear
    // "backend unreachable" notice. Polling keeps running and the notice
    // disappears automatically once a poll succeeds.
    const backendUnreachable =
        pollingEnabled && failureCount >= BACKEND_UNREACHABLE_FAILURE_THRESHOLD;

    // Requirements 2+3: download sub-phase progress + long-no-progress warning.
    const download = useDownloadPhase(job);

    const [actionError, setActionError] = useState<string | null>(null);
    const [isResuming, setIsResuming] = useState(false);
    const [isCanceling, setIsCanceling] = useState(false);

    useEffect(() => {
        if (job?.status === "succeeded") {
            scheduleNavigateAfterSuccess();
        }
    }, [job?.status, scheduleNavigateAfterSuccess]);

    const handleResume = async () => {
        if (isResuming) return;
        setIsResuming(true);
        setActionError(null);
        try {
            await resumeProjectJob(projectId, jobId);
            queryClient.invalidateQueries({ queryKey: queryKeys.job(jobId) });
            queryClient.invalidateQueries({ queryKey: queryKeys.logs(jobId) });
        } catch (e) {
            const msg = (e as { message?: unknown } | null)?.message;
            setActionError(typeof msg === "string" && msg.trim() ? msg : String(e));
        } finally {
            setIsResuming(false);
        }
    };

    const handleCancel = async () => {
        if (isCanceling) return;
        setIsCanceling(true);
        setActionError(null);
        try {
            await cancelJob(jobId);
            queryClient.invalidateQueries({ queryKey: queryKeys.job(jobId) });
            queryClient.invalidateQueries({ queryKey: queryKeys.logs(jobId) });
        } catch (e) {
            const msg = (e as { message?: unknown } | null)?.message;
            setActionError(typeof msg === "string" && msg.trim() ? msg : String(e));
        } finally {
            setIsCanceling(false);
        }
    };

    const duplicateBlocked = isDuplicateAnalyzedBlocked(job);

    // Show transcript + video as soon as transcription succeeds, so the user
    // can watch while analysis is still running (or after it fails).
    const transcribeSucceeded = !!job?.steps?.some(
        (s) => s.stage === "transcribe" && s.status === "succeeded",
    );
    const showTranscriptPreview = transcribeSucceeded;

    const { data: transcription, isLoading: transcriptionLoading } = useTranscription(projectId, {
        enabled: showTranscriptPreview,
    });
    const { data: videoAsset } = useProjectVideoAsset(projectId, {
        enabled: showTranscriptPreview,
    });
    const failedVideoSrc = videoAsset ? endpoints.assetContent(videoAsset.assetId) : undefined;
    const failedVideoRef = useRef<VideoPlayerRef>(null);
    const [failedCurrentTimeMs, setFailedCurrentTimeMs] = useState(0);
    const [isFailedTranscriptExpanded, setIsFailedTranscriptExpanded] = useState(true);

    const handleFailedSeek = (timeMs: number) => {
        failedVideoRef.current?.seekTo(timeMs);
        failedVideoRef.current?.play();
    };

    // When the job query permanently fails (e.g., job doesn't exist or backend is
    // unreachable), stop showing an infinite loading spinner and display a clear
    // error message instead.
    if (isError && !job) {
        return (
            <ResultLayout onDelete={onDelete}>
                <div className="flex flex-col items-center justify-center min-h-[55vh] max-w-4xl mx-auto px-8 py-10 w-full space-y-8">
                    <div className="w-full max-w-lg rounded-xl border border-amber-200 bg-amber-50 p-6 text-amber-900">
                        <p className="text-base font-semibold">{t("progress.backendUnreachable")}</p>
                    </div>
                </div>
            </ResultLayout>
        );
    }

    return (
        <ResultLayout onDelete={onDelete}>
            <AnalysisProgressPanel
                job={job}
                logs={logs}
                connectionMode={connectionMode}
                projectId={projectId}
                jobId={jobId}
                showSuccessTransition={showSuccessTransition}
                onResume={handleResume}
                onCancel={handleCancel}
                onNavigateToResult={duplicateBlocked ? navigateToResult : undefined}
                isResuming={isResuming}
                isCanceling={isCanceling}
                actionError={actionError}
                backendUnreachable={backendUnreachable}
                download={download}
            />

            {showTranscriptPreview && (
                <section className="mt-6">
                    <div className="bg-white rounded-xl border border-stone-200 shadow-sm p-4">
                        <h2 className="text-lg font-semibold text-stone-900 mb-3">
                            {t("transcript.title")}
                        </h2>
                        <div className="bg-black rounded-lg mb-4">
                            <VideoPlayer
                                ref={failedVideoRef}
                                src={failedVideoSrc}
                                onTimeUpdate={setFailedCurrentTimeMs}
                            />
                        </div>
                        <button
                            type="button"
                            onClick={() => setIsFailedTranscriptExpanded((v) => !v)}
                            className="flex items-center justify-between w-full px-4 py-3 text-sm font-semibold text-stone-800 hover:bg-stone-50 transition-colors border border-stone-200 rounded-lg"
                        >
                            <span className="flex items-center gap-2">
                                <Captions className="w-4 h-4 text-stone-400" />
                                {t("transcript.title")}
                            </span>
                            <span className="text-stone-400">
                                {isFailedTranscriptExpanded ? (
                                    <ChevronDown className="w-4 h-4" />
                                ) : (
                                    <ChevronRight className="w-4 h-4" />
                                )}
                            </span>
                        </button>
                        {isFailedTranscriptExpanded && (
                            <div className="h-72 border border-stone-200 rounded-b-lg overflow-hidden mt-2">
                                <TranscriptionPanel
                                    segments={transcription?.segments ?? []}
                                    currentTimeMs={failedCurrentTimeMs}
                                    onSegmentClick={handleFailedSeek}
                                    isLoading={transcriptionLoading}
                                />
                            </div>
                        )}
                    </div>
                </section>
            )}
        </ResultLayout>
    );
}

export default function ResultPage() {
    const params = useParams();
    const searchParams = useSearchParams();
    const router = useRouter();
    const projectId = params?.projectId as string;
    const jobId = searchParams?.get("jobId");

    const t = useTranslations("Results");

    const queryClient = useQueryClient();

    // Only fetch the result when we do NOT already have a jobId.
    // When jobId is present (freshly redirected from ingest), the analysis is
    // definitely still running, so the result fetch would be a guaranteed 404.
    const resultEnabled = !jobId;
    const { data: result, isLoading: resultLoading, error: resultError } = useLatestResult(projectId, { enabled: resultEnabled });

    // When there's no jobId in the URL and result is absent (404), we need to
    // find the latest job for this project to show progress.
    const resultIs404 = !!resultError;
    const needsJobDiscovery = resultEnabled && resultIs404 && !jobId;

    const { data: projectDetail, isLoading: projectDetailLoading } = useProjectDetail(projectId, {
        enabled: needsJobDiscovery || !!result,
    });
    const discoveredJobId = projectDetail?.latestJobId;

    // 结果页关联的 job（用于步骤卡片/重新生成）
    const resultJobId = projectDetail?.latestJobId;
    const hasResult = !!result;
    useJobSse({
        jobId: resultJobId ?? "",
        enabled: hasResult && !!resultJobId,
    });
    const { data: resultJob } = useJobQueryWithOptions(resultJobId ?? "", {
        enabled: hasResult && !!resultJobId,
        pollingEnabled: true,
    });
    const resultJobRunning = resultJob?.status === "running" || resultJob?.status === "queued";

    // 重跑状态监听：关联 job 从 running 变为终态时，刷新结果数据。
    const [prevResultJobStatus, setPrevResultJobStatus] = useState<string | null>(null);
    useEffect(() => {
        if (!resultJob) return;
        const status = resultJob.status;
        const terminal = status === "succeeded" || status === "failed" || status === "canceled";
        if (prevResultJobStatus === "running" && terminal) {
            queryClient.invalidateQueries({ queryKey: queryKeys.result(projectId) });
            queryClient.invalidateQueries({ queryKey: queryKeys.transcription(projectId) });
        }
        setPrevResultJobStatus(status);
    }, [resultJob?.status, prevResultJobStatus, projectId, queryClient]);

    // Raw per-sentence transcript (transcript.json based) for the transcript panel.
    const { data: transcription, isLoading: transcriptionLoading } = useTranscription(projectId, {
        enabled: !!result,
    });

    // Refs
    const videoPlayerRef = useRef<VideoPlayerRef>(null);
    const noteEditorRef = useRef<NoteEditorRef>(null);
    const playerContainerRef = useRef<HTMLDivElement>(null);
    const [videoElement, setVideoElement] = useState<HTMLVideoElement | null>(null);

    const videoPlayerCallbackRef = useCallback((instance: VideoPlayerRef | null) => {
        videoPlayerRef.current = instance;
        const element = instance?.getVideoElement() ?? null;
        setVideoElement((prev) => (prev === element ? prev : element));
    }, []);

    // State
    const [isFloatingVisible, setIsFloatingVisible] = useState(false);
    const [isDismissed, setIsDismissed] = useState(false); // Track if user dismissed the floating player
    const [currentTimeMs, setCurrentTimeMs] = useState(0);
    const [isTranscriptExpanded, setIsTranscriptExpanded] = useState(true);
    const activeTabParam = searchParams?.get("tab");
    const activeTab: "mindmap" | "chat" | "exercises" =
        activeTabParam === "chat" || activeTabParam === "exercises" || activeTabParam === "mindmap"
            ? activeTabParam
            : "mindmap";

    // Handle Tab change with URL updates
    const handleTabChange = (tab: "mindmap" | "chat" | "exercises") => {
        // Update URL
        const params = new URLSearchParams(searchParams?.toString() || "");
        params.set("tab", tab);
        router.replace(`${window.location.pathname}?${params.toString()}`, { scroll: false });

        // Prefetch for exercises
        if (tab === "exercises" && projectId) {
            queryClient.prefetchQuery({
                queryKey: queryKeys.quizSessions(projectId),
                queryFn: () => fetchQuizSessions(projectId),
            });
        }
    };

    // Handle project deletion
    const handleDelete = async () => {
        await deleteProject(projectId);
        queryClient.invalidateQueries({ queryKey: queryKeys.projects() });
        router.replace("/projects");
    };

    // Callback ref for player container - sets up observer when element is attached
    const playerContainerCallbackRef = useCallback((element: HTMLDivElement | null) => {
        // Store ref for other uses
        (playerContainerRef as React.MutableRefObject<HTMLDivElement | null>).current = element;

        if (!element) return;

        const observer = new IntersectionObserver(
            (entries) => {
                const entry = entries[0];
                // Show floating player when the main player is NOT intersecting (scrolled out of view)
                if (!entry.isIntersecting && entry.boundingClientRect.top < 0 && !isDismissed) {
                    setIsFloatingVisible(true);
                } else if (entry.isIntersecting) {
                    setIsFloatingVisible(false);
                }
            },
            {
                threshold: 0,
                rootMargin: '0px'
            }
        );

        observer.observe(element);

        // Cleanup when component unmounts or element changes
        return () => observer.disconnect();
    }, [isDismissed]); // Re-run when isDismissed changes

    // Handle seek
    const handleSeek = (timeMs: number) => {
        videoPlayerRef.current?.seekTo(timeMs);
        videoPlayerRef.current?.play();
    };

    // Handle expand (回到顶部)
    const handleExpand = () => {
        playerContainerRef.current?.scrollIntoView({ behavior: "smooth", block: "start" });
    };

    // Handle close floating player
    const handleCloseFloating = () => {
        setIsFloatingVisible(false);
        setIsDismissed(true); // Mark as dismissed for the session
    };

    // Mindmap Navigation
    const handleMindmapNavigation = (targetBlockId: string, targetHighlightId?: string) => {
        if (targetHighlightId) {
            noteEditorRef.current?.scrollToHighlight(targetHighlightId);
        } else {
            noteEditorRef.current?.scrollToBlock(targetBlockId);
        }
    };

    // ─── State Machine ────────────────────────────────────────────────────────

    // 1. If we have a result, show the dashboard (Happy path)
    if (result) {
        // 关联 job 重跑时保持结果页原位显示，由步骤卡展示 running 状态与进度，
        // 不再切回进度视图，避免页面反复切换造成闪烁。
        // 若重跑导致 result 被后端移除，下方 resultIs404 分支会自动兜底到进度页。

        // 获取视频资源 URL
        const videoAsset = result.assetRefs?.find((ref) => ref.kind === "video");
        const videoSrc = videoAsset ? endpoints.assetContent(videoAsset.assetId) : undefined;

        return (
            <ResultLayout onDelete={handleDelete}>

                {/* 处理步骤卡片（可单独重新生成） */}
                {resultJob && (
                    <section className="mb-6">
                        <h2 className="text-lg font-semibold text-stone-900 mb-3">
                            {t("stepsTitle")}
                        </h2>
                        <AnalysisStepCards job={resultJob} jobRunning={resultJobRunning} canRerun />
                    </section>
                )}

                <div className="grid grid-cols-1 lg:grid-cols-2 gap-6 min-h-screen pb-20">
                    {/* Left Pane: Tabs (Mindmap | Chat | Exercises) */}
                    <div className="lg:sticky lg:top-6 lg:h-[calc(100vh-3rem)] bg-white rounded-xl border border-stone-200 overflow-hidden flex flex-col shadow-sm">

                        {/* Tab Header */}
                        <div className="flex border-b border-stone-200 bg-stone-50/50">
                            <button
                                onClick={() => handleTabChange("mindmap")}
                                className={`flex-1 py-3 xl:py-4 text-sm xl:text-lg font-medium flex items-center justify-center gap-2 xl:gap-3 border-b-2 transition-colors ${activeTab === "mindmap"
                                    ? "border-orange-500 text-orange-700 bg-white"
                                    : "border-transparent text-stone-600 hover:text-stone-900 hover:bg-stone-100"
                                    }`}
                            >
                                <BrainCircuit className="w-4 h-4 xl:w-5 xl:h-5" />
                                {t("tabs.mindmap")}
                            </button>
                            <button
                                onClick={() => handleTabChange("chat")}
                                className={`flex-1 py-3 xl:py-4 text-sm xl:text-lg font-medium flex items-center justify-center gap-2 xl:gap-3 border-b-2 transition-colors ${activeTab === "chat"
                                    ? "border-orange-500 text-orange-700 bg-white"
                                    : "border-transparent text-stone-600 hover:text-stone-900 hover:bg-stone-100"
                                    }`}
                            >
                                <MessageSquare className="w-4 h-4 xl:w-5 xl:h-5" />
                                {t("tabs.chat")}
                            </button>
                            <button
                                onClick={() => handleTabChange("exercises")}
                                className={`flex-1 py-3 xl:py-4 text-sm xl:text-lg font-medium flex items-center justify-center gap-2 xl:gap-3 border-b-2 transition-colors ${activeTab === "exercises"
                                    ? "border-orange-500 text-orange-700 bg-white"
                                    : "border-transparent text-stone-600 hover:text-stone-900 hover:bg-stone-100"
                                    }`}
                            >
                                <Layout className="w-4 h-4 xl:w-5 xl:h-5" />
                                {t("tabs.exercises")}
                            </button>
                        </div>

                        {/* Tab Content */}
                        <div className="flex-1 relative overflow-hidden">
                            {activeTab === "mindmap" && (
                                <MindmapEditor
                                    projectId={projectId}
                                    resultId={result.resultId}
                                    initialMindmap={result.mindmap}
                                    onNodeNavigation={handleMindmapNavigation}
                                    onSaveSuccess={() => console.log("Mindmap saved successfully")}
                                    onSaveError={(error) => console.error("Failed to save mindmap:", error instanceof Error ? error.message : error)}
                                />
                            )}
                            {activeTab === "chat" && <AIChat />}
                            {activeTab === "exercises" && <ExercisesCanvas projectId={projectId} />}
                        </div>
                    </div>

                    {/* Right Pane: Video + Note - Independent Scroll */}
                    <div className="flex flex-col space-y-6 lg:sticky lg:top-6 lg:h-[calc(100vh-3rem)] overflow-y-auto overscroll-contain pb-10 [&::-webkit-scrollbar]:hidden [-ms-overflow-style:none] [scrollbar-width:none]">
                        {/* Video Player Container */}
                        <div
                            ref={playerContainerCallbackRef}
                            className={`shrink-0 bg-black rounded-xl shadow-lg border border-stone-800 transition-opacity duration-300 ${isFloatingVisible ? 'opacity-20 pointer-events-none grayscale' : 'opacity-100'}`}
                        >
                            <VideoPlayer
                                ref={videoPlayerCallbackRef}
                                src={videoSrc}
                                onTimeUpdate={setCurrentTimeMs}
                            />
                        </div>

                        {/* Note Editor */}
                        <div className="bg-white rounded-xl border border-stone-200 shadow-sm flex-none flex flex-col">
                            <NoteEditor
                                ref={noteEditorRef}
                                projectId={projectId}
                                projectTitle={projectDetail?.title}
                                resultId={result.resultId}
                                contentBlocks={result.contentBlocks || []}
                                onBlockNavigation={handleSeek}
                                onSaveSuccess={() => console.log("ContentBlocks saved successfully")}
                                onSaveError={(error) => console.error("Failed to save content blocks:", error instanceof Error ? error.message : error)}
                            />
                        </div>

                        {/* Transcript Panel (raw per-sentence transcript with timestamps) */}
                        <div className="bg-white rounded-xl border border-stone-200 shadow-sm flex-none flex flex-col overflow-hidden">
                            <button
                                type="button"
                                onClick={() => setIsTranscriptExpanded((v) => !v)}
                                className="flex items-center justify-between px-4 py-3 text-sm font-semibold text-stone-800 hover:bg-stone-50 transition-colors"
                            >
                                <span className="flex items-center gap-2">
                                    <Captions className="w-4 h-4 text-stone-400" />
                                    {t("transcript.title")}
                                </span>
                                <span className="text-stone-400">
                                    {isTranscriptExpanded ? (
                                        <ChevronDown className="w-4 h-4" />
                                    ) : (
                                        <ChevronRight className="w-4 h-4" />
                                    )}
                                </span>
                            </button>
                            {isTranscriptExpanded && (
                                <div className="h-72 border-t border-stone-100">
                                    <TranscriptionPanel
                                        segments={transcription?.segments ?? []}
                                        currentTimeMs={currentTimeMs}
                                        onSegmentClick={handleSeek}
                                        isLoading={transcriptionLoading}
                                    />
                                </div>
                            )}
                        </div>
                    </div>
                </div>

                {/* Floating Player */}
                <FloatingPlayer
                    videoElement={videoElement}
                    isVisible={isFloatingVisible}
                    onExpand={handleExpand}
                    onClose={handleCloseFloating}
                />
            </ResultLayout>
        );
    }

    // 2. If we came from ingest with an explicit jobId, show progress immediately
    //    (result is disabled, so we never fetched it)
    if (jobId) {
        return <JobProgress jobId={jobId} projectId={projectId} onDelete={handleDelete} />;
    }

    // 3. Loading the result (no jobId, result fetch in-flight)
    if (resultLoading) {
        return (
            <ResultLayout>
                <div className="flex items-center justify-center min-h-[60vh]">
                    <div className="text-center">
                        <div className="inline-block w-12 h-12 border-4 border-stone-300 border-t-orange-600 rounded-full animate-spin mb-4" />
                        <p className="text-stone-600">{t("loading")}</p>
                    </div>
                </div>
            </ResultLayout>
        );
    }

    // 4. Result is 404 — try to discover the latest job for this project
    if (resultIs404) {
        // Still fetching the project detail to find the job
        if (projectDetailLoading) {
            return (
                <ResultLayout>
                    <div className="flex items-center justify-center min-h-[60vh]">
                        <div className="text-center">
                            <div className="inline-block w-12 h-12 border-4 border-stone-300 border-t-orange-600 rounded-full animate-spin mb-4" />
                            <p className="text-stone-600">{t("loading")}</p>
                        </div>
                    </div>
                </ResultLayout>
            );
        }

        // Found a job — show progress view (JobProgress handles its own SSE/polling
        // and will invalidate the result query when it detects success)
        if (discoveredJobId) {
            return <JobProgress jobId={discoveredJobId} projectId={projectId} onDelete={handleDelete} />;
        }

        // No job found at all — project exists but no analysis has ever been created
        return (
            <ResultLayout>
                <div className="flex items-center justify-center min-h-[60vh]">
                    <p className="text-stone-600">{t("noResult")}</p>
                </div>
            </ResultLayout>
        );
    }

    // 5. Other errors (network failure, 5xx, etc.)
    if (resultError) {
        const messageCandidate = (resultError as { message?: unknown } | null)?.message;
        const resultErrorMessage =
            typeof messageCandidate === "string" && messageCandidate.trim().length > 0
                ? messageCandidate
                : t("notFound");

        return (
            <ResultLayout>
                <div className="flex items-center justify-center min-h-[60vh]">
                    <div className="text-center max-w-md">
                        <h2 className="text-xl font-semibold text-stone-900 mb-2">{t("loadFailed")}</h2>
                        <p className="text-stone-600 mb-4">
                            {resultErrorMessage}
                        </p>
                    </div>
                </div>
            </ResultLayout>
        );
    }

    // 6. Fallback: no result, no error, no jobId (should rarely happen)
    return (
        <ResultLayout>
            <div className="flex items-center justify-center min-h-[60vh]">
                <p className="text-stone-600">{t("noResult")}</p>
            </div>
        </ResultLayout>
    );
}

