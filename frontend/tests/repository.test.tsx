import { describe, it, expect, vi, beforeEach } from "vitest";
import { render, screen } from "@testing-library/react";
import { parseMessageContent } from "@/utils/messagePayload";
import { AgentResponseCard } from "@/components/chat/AgentResponseCard";

describe("Wave 6 Developer Payload Hydration & Repository Card", () => {
  beforeEach(() => {
    vi.restoreAllMocks();
  });

  it("hydrates repo_analysis payload without defaulting to code_gen", () => {
    const raw = JSON.stringify({
      version: 1,
      intent: "developer",
      answer: "### ForgeAI Architecture\nUses LangGraph.",
      status: "success",
      metadata: {
        task_type: "repo_analysis",
        mode: "preview",
        files_analyzed: ["main.py", "agent_factory.py"],
        repository: { owner: "SagarSinghThapa", name: "ForgeAI-Agent-Factory-", commit_sha: "a".repeat(40) },
        analysis: {
          languages: ["Python"],
          frameworks: ["LangGraph"],
          architecture: { pattern: "Factory" },
          important_files: ["main.py"],
          dependencies: ["langgraph"],
          entry_points: ["main.py"],
          modules: ["agent_factory"],
          tests: { has_tests: true },
          risks: ["Sample risk"],
          recommendations: ["Sample rec"],
        },
        source_references: [
          { path: "main.py", symbol: "run", line_start: 1, line_end: 20, commit_sha: "a".repeat(40) },
        ],
        limitations: ["Bounded to 10 files."],
      },
    });

    const parsed = parseMessageContent(raw);
    expect(parsed.isStructured).toBe(true);
    expect(parsed.intent).toBe("developer");
    expect(parsed.developerResult?.task_type).toBe("repo_analysis");
    expect(parsed.developerResult?.source_references?.length).toBe(1);
    expect(parsed.developerResult?.limitations).toContain("Bounded to 10 files.");
  });

  it("falls back legacy missing task_type without patches to unknown instead of code_gen", () => {
    const raw = JSON.stringify({
      version: 1,
      intent: "developer",
      answer: "Legacy summary",
      status: "success",
      metadata: {},
    });
    const parsed = parseMessageContent(raw);
    expect(parsed.developerResult?.task_type).toBe("unknown");
  });

  it("renders Repository Analysis card without Generated 0 files", () => {
    render(
      <AgentResponseCard
        projectId={1}
        developerResult={{
          status: "partial",
          task_type: "repo_analysis",
          mode: "preview",
          summary: "ForgeAI uses a LangGraph critic-optimizer loop.",
          files_analyzed: ["main.py"],
          proposed_patches: [],
          repository: { owner: "SagarSinghThapa", name: "ForgeAI-Agent-Factory-", commit_sha: "abcdef1234567890" },
          source_references: [{ path: "main.py", symbol: "app", line_start: 1, line_end: 15 }],
          limitations: ["Bounded inspection."],
          warnings: [],
          tool_events: [],
          metadata: {},
        }}
      />
    );

    expect(screen.getByText("Repository Analysis")).toBeInTheDocument();
    expect(screen.getByText("PARTIAL")).toBeInTheDocument();
    expect(screen.getByText(/ForgeAI-Agent-Factory-/)).toBeInTheDocument();
    expect(screen.getByText(/main\.py:1-15/)).toBeInTheDocument();
    expect(screen.queryByText(/Generated 0 files/i)).not.toBeInTheDocument();
  });
});
