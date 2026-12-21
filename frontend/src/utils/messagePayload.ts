import { ResearchResponse, IntentType } from "@/types/chat";
import { DeveloperResponse, DeveloperTaskType, TaskStatus } from "@/types/developer";

export interface ParsedMessagePayload {
  displayText: string;
  intent?: IntentType;
  researchResult?: ResearchResponse | null;
  developerResult?: DeveloperResponse | null;
  isStructured: boolean;
}

const VALID_DEV_TASKS = new Set<string>([
  "repo_analysis",
  "code_explanation",
  "architecture_analysis",
  "bug_investigation",
  "code_review",
  "code_gen",
  "test_generation",
  "doc_gen",
  "unknown",
]);

function normalizeTaskType(raw: unknown): DeveloperTaskType {
  if (typeof raw === "string" && VALID_DEV_TASKS.has(raw)) {
    return raw as DeveloperTaskType;
  }
  return "unknown";
}

function normalizeStatus(raw: unknown): TaskStatus {
  if (raw === "partial") return "partial";
  if (raw === "error" || raw === "failed") return "error";
  return "success";
}

export function parseMessageContent(content: string): ParsedMessagePayload {
  if (!content || typeof content !== "string") {
    return { displayText: "", isStructured: false };
  }
  const trimmed = content.trim();
  if (trimmed.startsWith("{") && trimmed.endsWith("}")) {
    try {
      const parsed = JSON.parse(trimmed);
      if (parsed && typeof parsed === "object") {
        // Case 1: Structured Research
        if (
          ("version" in parsed || "intent" in parsed) &&
          (parsed.intent === "research" || "citations" in parsed)
        ) {
          const researchResult: ResearchResponse = {
            question: parsed.question || "",
            status: parsed.status || "completed",
            answer: parsed.answer || "",
            claims: parsed.claims || [],
            citations: parsed.citations || [],
            evidence_count: parsed.evidence_count || (parsed.citations ? parsed.citations.length : 0),
            metadata: parsed.metadata || {},
          };
          return {
            displayText: parsed.answer || "",
            intent: "research",
            researchResult,
            isStructured: true,
          };
        }
        // Case 2: Structured Developer (supports nested metadata from serialize_assistant_payload)
        if (
          ("version" in parsed && parsed.intent === "developer") ||
          ("status" in parsed && ("summary" in parsed || "patches" in parsed || "proposed_patches" in parsed))
        ) {
          const meta = (parsed.metadata && typeof parsed.metadata === "object" ? parsed.metadata : {}) as Record<string, unknown>;
          const patches = (parsed.proposed_patches || parsed.patches || meta.proposed_patches || meta.patches || []) as DeveloperResponse["proposed_patches"];
          const rawTask = parsed.task_type || meta.task_type;
          const inferredLegacyTask: DeveloperTaskType =
            rawTask ? normalizeTaskType(rawTask) : patches.length > 0 ? "code_gen" : "unknown";

          const devResult: DeveloperResponse = {
            status: normalizeStatus(parsed.status),
            task_type: inferredLegacyTask,
            mode: ((parsed.mode || meta.mode || "preview") as DeveloperResponse["mode"]),
            summary: parsed.summary || parsed.answer || "",
            files_analyzed: (parsed.files_analyzed || meta.files_analyzed || []) as string[],
            files_changed: (parsed.files_changed || meta.files_changed || []) as string[],
            proposed_patches: patches,
            documentation: (parsed.documentation ?? meta.documentation ?? null) as string | null,
            repository: (parsed.repository ?? meta.repository ?? null) as Record<string, unknown> | null,
            analysis: (parsed.analysis ?? meta.analysis ?? null) as DeveloperResponse["analysis"],
            source_references: (parsed.source_references || meta.source_references || []) as DeveloperResponse["source_references"],
            limitations: (parsed.limitations || meta.limitations || []) as string[],
            warnings: (parsed.warnings || meta.warnings || []) as string[],
            tool_events: (parsed.tool_events || meta.tool_events || []) as DeveloperResponse["tool_events"],
            metadata: meta,
          };
          return {
            displayText: parsed.answer || parsed.summary || "",
            intent: "developer",
            developerResult: devResult,
            isStructured: true,
          };
        }
        // Case 3: Generic object with answer or summary
        if ("answer" in parsed && typeof parsed.answer === "string") {
          return {
            displayText: parsed.answer,
            isStructured: true,
          };
        }
      }
    } catch {
      // Fallback to plain content
    }
  }
  return {
    displayText: content,
    isStructured: false,
  };
}
