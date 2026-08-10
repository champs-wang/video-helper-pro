import { apiFetch } from "./apiClient";
import { endpoints } from "./endpoints";
import type { Job, LogsResponse, PublicStage } from "../contracts/types";
import { config } from "../config";

/**
 * Fetch job status (for polling fallback)
 */
export async function fetchJob(jobId: string): Promise<Job> {
    const url = `${config.apiBaseUrl}${endpoints.job(jobId)}`;
    return apiFetch<Job>(url);
}

/**
 * Fetch job logs with cursor-based pagination
 */
export async function fetchJobLogs(
    jobId: string,
    cursor?: string,
    limit = 200
): Promise<LogsResponse> {
    const baseUrl = config.apiBaseUrl || window.location.origin;
    const url = new URL(endpoints.jobLogs(jobId), baseUrl);
    if (cursor) url.searchParams.set("cursor", cursor);
    url.searchParams.set("limit", String(limit));

    return apiFetch<LogsResponse>(url.toString());
}

/**
 * Cancel a job
 */
export async function cancelJob(jobId: string): Promise<{ ok: boolean }> {
    const url = `${config.apiBaseUrl}${endpoints.jobCancel(jobId)}`;
    return apiFetch<{ ok: boolean }>(url, {
        method: "POST",
    });
}

/**
 * Retry a job
 */
export async function retryJob(jobId: string): Promise<{ ok: boolean }> {
    const url = `${config.apiBaseUrl}${endpoints.jobRetry(jobId)}`;
    return apiFetch<{ ok: boolean }>(url, {
        method: "POST",
    });
}

/**
 * Resume a failed/canceled/blocked job for a project (same jobId, best-effort).
 */
export async function resumeProjectJob(projectId: string, jobId?: string): Promise<Job> {
    const url = `${config.apiBaseUrl}${endpoints.projectJobResume(projectId)}`;
    return apiFetch<Job>(url, {
        method: "POST",
        headers: {
            "content-type": "application/json",
        },
        body: JSON.stringify(jobId ? { jobId } : {}),
    });
}

/**
 * Rerun a single step (and downstream) of a job.
 */
export async function rerunJobStep(jobId: string, stage: PublicStage): Promise<Job> {
    const url = `${config.apiBaseUrl}${endpoints.jobStepRerun(jobId)}`;
    return apiFetch<Job>(url, {
        method: "POST",
        headers: {
            "content-type": "application/json",
        },
        body: JSON.stringify({ stage }),
    });
}

/**
 * Stop a single running step of a job. The worker observes the stop flag at
 * its next checkpoint and fails the step (reason=stopped_by_user), after which
 * it can be retried.
 */
export async function stopJobStep(jobId: string, stage: PublicStage): Promise<{ ok: boolean }> {
    const url = `${config.apiBaseUrl}${endpoints.jobStepStop(jobId, stage)}`;
    return apiFetch<{ ok: boolean }>(url, {
        method: "POST",
        headers: {
            "content-type": "application/json",
        },
    });
}
