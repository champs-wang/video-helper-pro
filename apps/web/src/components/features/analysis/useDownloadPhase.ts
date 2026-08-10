"use client";

import { useEffect, useRef, useState } from "react";
import type { Job } from "@/lib/contracts/types";

/**
 * Download sub-phase detection for the transcribe stage.
 *
 * The backend maps real yt-dlp progress onto the [0.10, 0.20) sub-range of the
 * overall job progress (see transcribe_real.py `_download_progress_cb`), so:
 *   - active  : stage === "speech_to_text" && progress in [0.10, 0.20)
 *   - percent : the download percentage derived from that sub-range (0..100)
 *   - stalled : no progress change for `stallMs` while active (backend keeps a
 *               1200s download timeout; the UI surfaces a warning much earlier)
 */
export const DOWNLOAD_PHASE_MIN = 0.1;
export const DOWNLOAD_PHASE_MAX = 0.2;
export const DEFAULT_DOWNLOAD_STALL_MS = 3 * 60 * 1000; // 3 minutes without progress
export const DEFAULT_STALL_CHECK_INTERVAL_MS = 10_000;

export type DownloadPhaseState = {
  active: boolean;
  percent: number; // 0..100
  stalled: boolean;
};

const clampPct = (v: number) => Math.max(0, Math.min(100, Math.round(v)));

export function useDownloadPhase(
  job: Job | undefined,
  opts?: { stallMs?: number; checkIntervalMs?: number }
): DownloadPhaseState {
  const stallMs = opts?.stallMs ?? DEFAULT_DOWNLOAD_STALL_MS;
  const checkIntervalMs = opts?.checkIntervalMs ?? DEFAULT_STALL_CHECK_INTERVAL_MS;

  const lastProgressRef = useRef<number | null>(null);
  const lastChangedAtRef = useRef<number>(Date.now());
  const [stalled, setStalled] = useState(false);

  const progress = job?.progress;

  // Reset the "no progress" clock whenever the job progress value changes.
  useEffect(() => {
    if (typeof progress !== "number") return;
    if (lastProgressRef.current === null || progress !== lastProgressRef.current) {
      lastProgressRef.current = progress;
      lastChangedAtRef.current = Date.now();
      setStalled(false);
    }
  }, [progress]);

  const active =
    !!job &&
    job.stage === "speech_to_text" &&
    typeof job.progress === "number" &&
    job.progress >= DOWNLOAD_PHASE_MIN &&
    job.progress < DOWNLOAD_PHASE_MAX;

  const percent = active
    ? clampPct(
        ((job!.progress! - DOWNLOAD_PHASE_MIN) / (DOWNLOAD_PHASE_MAX - DOWNLOAD_PHASE_MIN)) * 100
      )
    : 0;

  useEffect(() => {
    if (!active) {
      setStalled(false);
      return;
    }
    const id = window.setInterval(() => {
      if (Date.now() - lastChangedAtRef.current >= stallMs) {
        setStalled(true);
      }
    }, checkIntervalMs);
    return () => window.clearInterval(id);
  }, [active, stallMs, checkIntervalMs]);

  return { active, percent, stalled };
}
