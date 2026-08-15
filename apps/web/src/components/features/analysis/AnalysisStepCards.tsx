"use client";

import { useEffect, useMemo, useState } from "react";
import { useRouter } from "next/navigation";
import { useTranslations } from "next-intl";
import { toast } from "sonner";
import type { Job, JobStep, PublicStage } from "@/lib/contracts/types";
import { useRerunJobStepMutation, useStopJobStepMutation } from "@/lib/api/jobQueries";

const PUBLIC_STAGES_ORDER: PublicStage[] = [
    "ingest",
    "transcribe",
    "analyze",
    "extract_keyframes",
    "assemble_result",
];

const STEP_LABEL_KEYS: Record<PublicStage, string> = {
    ingest: "stages.ingest",
    transcribe: "stages.transcribe",
    analyze: "stages.analyze",
    extract_keyframes: "stages.extractKeyframes",
    assemble_result: "stages.assembleResult",
};

function formatCountdown(totalSeconds: number): string {
    const s = Math.max(0, Math.ceil(totalSeconds));
    const mm = Math.floor(s / 60);
    const ss = s % 60;
    return `${String(mm).padStart(2, "0")}:${String(ss).padStart(2, "0")}`;
}

type StepCardProps = {
    step: JobStep | undefined;
    stage: PublicStage;
    jobRunning: boolean;
    canRerun: boolean;
    jobId: string;
};

function StepCard({ step, stage, jobRunning, canRerun, jobId }: StepCardProps) {
    const t = useTranslations("Results.progress");
    const router = useRouter();
    const label = t(STEP_LABEL_KEYS[stage]);
    const rerunMutation = useRerunJobStepMutation(jobId);
    const stopMutation = useStopJobStepMutation(jobId);

    const status: string = step?.status ?? "pending";
    const timeoutS = step?.timeoutS ?? 600;
    const startedAtMs = step?.startedAtMs ?? null;
    const error = step?.error ?? null;
    const attempt = step?.attempt ?? 0;

    const isRunning = status === "running";
    const isSucceeded = status === "succeeded";
    const isFailed = status === "failed";

    // Countdown timer
    const [nowMs, setNowMs] = useState(() => Date.now());
    useEffect(() => {
        if (!isRunning) return;
        const id = setInterval(() => setNowMs(Date.now()), 250);
        return () => clearInterval(id);
    }, [isRunning]);

    const remainingS = isRunning && startedAtMs != null
        ? timeoutS - (nowMs - startedAtMs) / 1000
        : -1;

    return (
        <div
            className={`flex items-center gap-3 px-4 py-3 rounded-xl border transition-colors ${
                isRunning
                    ? "border-blue-200 bg-blue-50/60"
                    : isSucceeded
                    ? "border-emerald-200 bg-emerald-50/30"
                    : isFailed
                    ? "border-red-200 bg-red-50/40"
                    : "border-stone-200 bg-stone-50/30"
            }`}
        >
            {/* Status icon */}
            <div className="flex-shrink-0 w-7 h-7 flex items-center justify-center">
                {isSucceeded ? (
                    <svg className="w-5 h-5 text-emerald-600" fill="currentColor" viewBox="0 0 20 20">
                        <path
                            fillRule="evenodd"
                            d="M10 18a8 8 0 100-16 8 8 0 000 16zm3.707-9.293a1 1 0 00-1.414-1.414L9 10.586 7.707 9.293a1 1 0 00-1.414 1.414l2 2a1 1 0 001.414 0l4-4z"
                            clipRule="evenodd"
                        />
                    </svg>
                ) : isFailed ? (
                    <svg className="w-5 h-5 text-red-600" fill="none" viewBox="0 0 24 24" stroke="currentColor" strokeWidth={2}>
                        <path strokeLinecap="round" strokeLinejoin="round" d="M6 18L18 6M6 6l12 12" />
                    </svg>
                ) : isRunning ? (
                    <div className="w-5 h-5 border-2 border-blue-400 border-t-blue-600 rounded-full animate-spin" />
                ) : (
                    <div className="w-5 h-5 rounded-full border-2 border-stone-300" />
                )}
            </div>

            {/* Label + sub info */}
            <div className="flex-1 min-w-0">
                <div className="flex items-center gap-2">
                    <span
                        className={`text-sm font-medium ${
                            isRunning ? "text-blue-800" : isSucceeded ? "text-emerald-800" : isFailed ? "text-red-800" : "text-stone-500"
                        }`}
                    >
                        {label}
                    </span>
                    {attempt > 0 ? (
                        <span className="text-xs text-stone-400">({t("attempt", { n: attempt })})</span>
                    ) : null}
                </div>
                {step?.model ? (
                    <p className="text-xs text-stone-500 mt-0.5 truncate" title={step.model}>
                        {t("modelLabel")}: {step.model}
                    </p>
                ) : null}
                {step?.source ? (
                    /^https?:\/\//i.test(step.source) ? (
                        <a
                            href={step.source}
                            target="_blank"
                            rel="noopener noreferrer"
                            className="text-xs text-blue-600 hover:underline mt-0.5 block truncate"
                            title={step.source}
                        >
                            {t("sourceLabel")}: {step.source}
                        </a>
                    ) : (
                        <p className="text-xs text-stone-500 mt-0.5 truncate" title={step.source}>
                            {t("sourceLabel")}: {step.source}
                        </p>
                    )
                ) : null}
                {step?.videoUrl ? (
                    <a
                        href={step.videoUrl}
                        target="_blank"
                        rel="noopener noreferrer"
                        className="text-xs text-blue-600 hover:underline mt-0.5 inline-flex items-center gap-1"
                    >
                        {t("videoLinkLabel")}
                    </a>
                ) : null}
                {isFailed && error ? (
                    <p className="text-xs text-red-600 mt-0.5 truncate">{error.message}</p>
                ) : null}
            </div>

            {/* Countdown */}
            {isRunning && remainingS >= 0 ? (
                <span
                    className={`flex-shrink-0 text-xs font-mono tabular-nums px-2 py-0.5 rounded-full ${
                        remainingS < 10
                            ? "text-red-600 bg-red-100 border border-red-200"
                            : remainingS < 30
                            ? "text-amber-600 bg-amber-100 border border-amber-200"
                            : "text-blue-600 bg-blue-100 border border-blue-200"
                    }`}
                    title={t("stepTimeoutHint", { timeoutS: Math.round(timeoutS) })}
                >
                    {formatCountdown(remainingS)}
                </span>
            ) : null}

            {/* Action buttons */}
            {isRunning ? (
                <button
                    type="button"
                    onClick={() =>
                        stopMutation.mutate(stage, {
                            onError: () => toast.error(t("stepNotStoppable")),
                        })
                    }
                    disabled={stopMutation.isPending}
                    className="flex-shrink-0 text-xs font-medium px-3 py-1 rounded-lg transition-colors bg-white border border-red-300 text-red-600 hover:bg-red-50 disabled:opacity-60"
                >
                    {stopMutation.isPending ? t("stoppingStep") : t("stopStep")}
                </button>
            ) : null}
            {canRerun && !isRunning ? (
                <button
                    type="button"
                    onClick={() =>
                        rerunMutation.mutate(stage, {
                            onSuccess: () => {
                                // 重跑开始后立即切换到带 jobId 的进度视图：
                                // URL 语义与状态机保持一致，避免结果页隐式切换造成界面闪烁。
                                const pathname = window.location.pathname;
                                router.replace(`${pathname}?jobId=${jobId}`, { scroll: false });
                            },
                        })
                    }
                    disabled={rerunMutation.isPending}
                    className={`flex-shrink-0 text-xs font-medium px-3 py-1 rounded-lg transition-colors disabled:opacity-50 ${
                        isFailed
                            ? "bg-red-600 text-white hover:bg-red-700"
                            : "bg-white border border-stone-300 text-stone-600 hover:bg-stone-50"
                    }`}
                >
                    {rerunMutation.isPending ? "..." : isFailed ? t("retryStep") : t("rerunStep")}
                </button>
            ) : null}
        </div>
    );
}

export type AnalysisStepCardsProps = {
    job: Job;
    jobRunning: boolean;
    canRerun: boolean;
};

export function AnalysisStepCards({ job, jobRunning, canRerun }: AnalysisStepCardsProps) {
    const steps = job.steps ?? [];
    const stepMap = useMemo<Record<PublicStage, JobStep | undefined>>(() => {
        const m: Record<string, JobStep> = {};
        for (const s of steps) {
            m[s.stage] = s;
        }
        return m;
    }, [steps]);

    return (
        <div className="w-full space-y-2">
            {PUBLIC_STAGES_ORDER.map((stage) => (
                <StepCard
                    key={stage}
                    stage={stage}
                    step={stepMap[stage]}
                    jobRunning={jobRunning}
                    canRerun={canRerun}
                    jobId={job.jobId}
                />
            ))}
        </div>
    );
}
