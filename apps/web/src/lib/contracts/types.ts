// Job status and stage types (aligned with API contract)
export type JobStatus = "queued" | "running" | "blocked" | "succeeded" | "failed" | "canceled";

export type JobStage =
  // Legacy stages (older pipeline names)
  | "ingest"
  | "transcribe"
  | "analyze"
  | "extract_keyframes"
  // Current stages (services/core worker pipeline)
  | "speech_to_text"
  | "chunk_summaries"
  | "plan"
  | "keyframes"
  | "keyframe_verify"
  | "assemble_result";

export type PublicStage = "ingest" | "transcribe" | "analyze" | "extract_keyframes" | "assemble_result";

export type StepStatus = "pending" | "running" | "succeeded" | "failed";

export type JobStep = {
  stage: PublicStage;
  status: StepStatus;
  startedAtMs?: number | null;
  finishedAtMs?: number | null;
  durationMs?: number | null;
  error?: {
    code: string;
    message: string;
    details?: unknown;
  } | null;
  attempt: number;
  timeoutS?: number;
  model?: string | null;
  videoUrl?: string | null;
  source?: string | null;
};

export type Job = {
  jobId: string;
  projectId: string;
  type: string;
  status: JobStatus;
  stage?: JobStage;
  progress?: number; // 0..1
  error?: {
    code: string;
    message: string;
    details?: unknown;
  } | null;
  steps?: JobStep[];
  updatedAtMs: number;
  createdAtMs?: number;
  startedAtMs?: number;
  finishedAtMs?: number;
};

export type LogEntry = {
  tsMs: number;
  level: "INFO" | "WARN" | "ERROR" | "DEBUG";
  message: string;
  stage?: JobStage;
};

export type LogsResponse = {
  items: LogEntry[];
  nextCursor: string | null;
};
