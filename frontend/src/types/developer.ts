export type DeveloperTaskType =
  | "repo_analysis"
  | "code_explanation"
  | "architecture_analysis"
  | "bug_investigation"
  | "code_review"
  | "code_gen"
  | "test_generation"
  | "doc_gen"
  | "unknown";

export type DeveloperMode = "preview" | "apply";
export type TaskStatus = "success" | "partial" | "error";

export interface SourceReference {
  path: string;
  symbol?: string | null;
  line_start: number;
  line_end: number;
  commit_sha?: string | null;
  snippet_hash?: string | null;
}

export interface ProjectRepositoryInfo {
  id?: number | null;
  project_id: number;
  repo_url?: string | null;
  owner?: string | null;
  name?: string | null;
  selected_ref?: string | null;
  default_branch?: string | null;
  status: "not_connected" | "importing" | "indexing" | "ready" | "failed";
  is_ready: boolean;
  active_commit_sha?: string | null;
  active_file_count: number;
  active_total_bytes: number;
  error_message?: string | null;
  imported_at?: string | null;
  last_synced_at?: string | null;
  updated_at?: string | null;
}

export interface ProposedPatch {
  path: string;
  diff: string;
  validation_status: string;
  original_hash?: string | null;
  new_hash?: string | null;
  applied: boolean;
}

export interface ToolEventRecord {
  tool_name: string;
  target_path?: string | null;
  duration_ms: number;
  status: string;
}

export interface DeveloperRequest {
  task_type: DeveloperTaskType;
  prompt: string;
  target_files?: string[];
  mode: DeveloperMode;
  expected_file_hashes?: Record<string, string>;
  context_hints?: Record<string, string>;
}

export interface RepositoryAnalysisResult {
  repository: Record<string, unknown>;
  languages: string[];
  frameworks: string[];
  architecture: Record<string, unknown>;
  important_files: string[];
  dependencies: string[];
  entry_points: string[];
  modules: string[];
  tests: Record<string, unknown>;
  risks: string[];
  recommendations: string[];
}

export interface DeveloperResponse {
  status: TaskStatus;
  task_type: DeveloperTaskType;
  mode: DeveloperMode;
  summary: string;
  files_analyzed: string[];
  files_changed?: string[];
  proposed_patches: ProposedPatch[];
  documentation?: string | null;
  repository?: Record<string, unknown> | null;
  analysis?: RepositoryAnalysisResult | null;
  source_references?: SourceReference[];
  limitations?: string[];
  warnings: string[];
  tool_events: ToolEventRecord[];
  metadata: Record<string, unknown>;
}

export type TaskType = DeveloperTaskType;
