"use client";

import React, { useCallback, useEffect, useState } from "react";
import Link from "next/link";
import { useProject } from "@/features/projects/ProjectContext";
import { api } from "@/services/apiClient";
import { Card } from "@/components/ui/Card";
import { EmptyState } from "@/components/ui/StateWrappers";
import { ProjectRepositoryInfo } from "@/types/developer";

const STATUS_BADGE: Record<ProjectRepositoryInfo["status"], { label: string; cls: string }> = {
  not_connected: {
    label: "NOT CONNECTED",
    cls: "bg-slate-500/15 text-[#A4A6B8] border-white/[0.1]",
  },
  importing: {
    label: "IMPORTING",
    cls: "bg-blue-500/15 text-blue-300 border-blue-500/30",
  },
  indexing: {
    label: "INDEXING",
    cls: "bg-amber-500/15 text-amber-300 border-amber-500/30",
  },
  ready: {
    label: "READY",
    cls: "bg-emerald-500/15 text-emerald-400 border-emerald-500/30",
  },
  failed: {
    label: "FAILED",
    cls: "bg-rose-500/15 text-rose-400 border-rose-500/30",
  },
};

export default function RepositoriesPage() {
  const { selectedProject } = useProject();
  const [repoInfo, setRepoInfo] = useState<ProjectRepositoryInfo | null>(null);
  const [repoUrl, setRepoUrl] = useState("");
  const [branch, setBranch] = useState("");
  const [loading, setLoading] = useState(false);
  const [submitting, setSubmitting] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const fetchRepo = useCallback(async () => {
    if (!selectedProject) return;
    try {
      const data = await api.get<ProjectRepositoryInfo>(`/projects/${selectedProject.id}/repository`);
      setRepoInfo(data);
      if (data.repo_url) {
        setRepoUrl((prev) => prev || data.repo_url || "");
      }
      if (data.selected_ref) {
        setBranch((prev) => prev || data.selected_ref || "");
      }
    } catch (err: unknown) {
      setError(err instanceof Error ? err.message : "Failed to load repository status");
    } finally {
      setLoading(false);
    }
  }, [selectedProject]);

  useEffect(() => {
    if (!selectedProject) return;
    let active = true;
    const loadInitial = async () => {
      setLoading(true);
      setError(null);
      try {
        const data = await api.get<ProjectRepositoryInfo>(`/projects/${selectedProject.id}/repository`);
        if (!active) return;
        setRepoInfo(data);
        setRepoUrl(data.repo_url || "");
        setBranch(data.selected_ref || "");
      } catch (err: unknown) {
        if (!active) return;
        setError(err instanceof Error ? err.message : "Failed to load repository status");
        setRepoInfo(null);
      } finally {
        if (active) setLoading(false);
      }
    };
    void loadInitial();
    return () => {
      active = false;
    };
  }, [selectedProject]);

  // Bounded polling while importing/indexing
  useEffect(() => {
    if (!selectedProject || !repoInfo) return;
    if (repoInfo.status !== "importing" && repoInfo.status !== "indexing") return;
    const timer = setInterval(() => {
      fetchRepo();
    }, 2000);
    return () => clearInterval(timer);
  }, [selectedProject, repoInfo, fetchRepo]);

  const handleConnect = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!selectedProject || submitting || !repoUrl.trim()) return;
    setSubmitting(true);
    setError(null);
    try {
      const res = await api.post<ProjectRepositoryInfo>(
        `/projects/${selectedProject.id}/repository`,
        {
          repo_url: repoUrl.trim(),
          branch: branch.trim() || undefined,
        }
      );
      setRepoInfo(res);
    } catch (err: unknown) {
      setError(err instanceof Error ? err.message : "Failed to connect repository");
      await fetchRepo();
    } finally {
      setSubmitting(false);
    }
  };

  const handleSync = async () => {
    if (!selectedProject || submitting) return;
    setSubmitting(true);
    setError(null);
    try {
      const res = await api.post<ProjectRepositoryInfo>(
        `/projects/${selectedProject.id}/repository/sync`,
        { branch: branch.trim() || undefined }
      );
      setRepoInfo(res);
    } catch (err: unknown) {
      setError(err instanceof Error ? err.message : "Failed to synchronize repository");
      await fetchRepo();
    } finally {
      setSubmitting(false);
    }
  };

  const handleDisconnect = async () => {
    if (!selectedProject || submitting) return;
    setSubmitting(true);
    setError(null);
    try {
      await api.delete(`/projects/${selectedProject.id}/repository`);
      setRepoUrl("");
      setBranch("");
      await fetchRepo();
    } catch (err: unknown) {
      setError(err instanceof Error ? err.message : "Failed to disconnect repository");
    } finally {
      setSubmitting(false);
    }
  };

  if (!selectedProject) {
    return (
      <div className="p-8 workspace-gradient-bg min-h-[calc(100vh-3.5rem)]">
        <div className="max-w-4xl mx-auto py-12 px-4">
          <EmptyState
            title="No Project Selected"
            description="Select or create an active project workspace to connect a public GitHub repository."
          />
        </div>
      </div>
    );
  }

  const badge = repoInfo ? STATUS_BADGE[repoInfo.status] : STATUS_BADGE.not_connected;

  return (
    <div className="p-6 sm:p-8 space-y-6 max-w-5xl mx-auto pb-12">
      <div className="flex flex-wrap items-center justify-between gap-3">
        <div>
          <h1 className="text-2xl sm:text-3xl font-bold text-[#F8F8FC] tracking-tight">
            GitHub Repository Connection
          </h1>
          <p className="text-xs sm:text-sm text-[#A4A6B8] mt-1">
            Connect a public GitHub repository snapshot to ground Developer Intelligence in real source files.
          </p>
        </div>
        <div className="flex items-center gap-2">
          <span className="text-xs font-medium px-3 py-1 bg-[#20212B] text-[#8B7CFF] rounded-lg border border-white/[0.08]">
            Project: {selectedProject.name}
          </span>
          <span className={`text-[11px] font-semibold px-2.5 py-1 rounded-lg border ${badge.cls}`}>
            {badge.label}
          </span>
        </div>
      </div>

      {error && (
        <div className="rounded-xl bg-rose-500/10 p-4 border border-rose-500/20 text-xs text-rose-300 flex items-start justify-between">
          <span>{error}</span>
          <button onClick={() => setError(null)} className="text-rose-400 hover:text-rose-200 font-bold ml-4 cursor-pointer">
            ✕
          </button>
        </div>
      )}

      <Card>
        <form onSubmit={handleConnect} className="space-y-4">
          <div className="grid grid-cols-1 md:grid-cols-3 gap-3">
            <div className="md:col-span-2 space-y-1.5">
              <label className="block text-[11px] font-semibold uppercase tracking-wider text-[#929292]">
                Public GitHub Repository URL
              </label>
              <input
                type="url"
                required
                placeholder="https://github.com/owner/repository"
                value={repoUrl}
                onChange={(e) => setRepoUrl(e.target.value)}
                disabled={submitting}
                className="w-full bg-[#15151B] border border-white/[0.08] rounded-xl px-4 py-2.5 text-xs text-[#F5F5F5] placeholder-[#929292] focus:outline-none focus:border-[#5146FF]"
              />
            </div>
            <div className="space-y-1.5">
              <label className="block text-[11px] font-semibold uppercase tracking-wider text-[#929292]">
                Branch (Optional)
              </label>
              <input
                type="text"
                placeholder="main"
                value={branch}
                onChange={(e) => setBranch(e.target.value)}
                disabled={submitting}
                className="w-full bg-[#15151B] border border-white/[0.08] rounded-xl px-4 py-2.5 text-xs text-[#F5F5F5] placeholder-[#929292] focus:outline-none focus:border-[#5146FF]"
              />
            </div>
          </div>

          <div className="flex flex-wrap items-center gap-3">
            <button
              type="submit"
              disabled={submitting || !repoUrl.trim()}
              className="px-5 py-2.5 rounded-xl text-xs font-semibold text-white bg-[#5146FF] hover:bg-[#4338e8] disabled:opacity-50 transition cursor-pointer"
            >
              {submitting ? "Importing Snapshot..." : repoInfo?.is_ready ? "Update & Re-Import" : "Connect Repository"}
            </button>

            {repoInfo && repoInfo.status !== "not_connected" && (
              <>
                <button
                  type="button"
                  onClick={handleSync}
                  disabled={submitting}
                  className="px-4 py-2.5 rounded-xl text-xs font-semibold text-[#F8F8FC] bg-[#20212B] hover:bg-[#262836] border border-white/[0.1] disabled:opacity-50 transition cursor-pointer"
                >
                  Synchronize
                </button>
                <button
                  type="button"
                  onClick={handleDisconnect}
                  disabled={submitting}
                  className="px-4 py-2.5 rounded-xl text-xs font-semibold text-rose-300 bg-rose-500/10 hover:bg-rose-500/20 border border-rose-500/20 disabled:opacity-50 transition cursor-pointer"
                >
                  Disconnect
                </button>
              </>
            )}

            {repoInfo?.is_ready && (
              <Link
                href="/chat"
                className="ml-auto px-4 py-2.5 rounded-xl text-xs font-semibold text-emerald-300 bg-emerald-500/10 hover:bg-emerald-500/20 border border-emerald-500/30 transition"
              >
                Analyze in Chat →
              </Link>
            )}
          </div>
        </form>
      </Card>

      {loading && !repoInfo && (
        <div className="text-xs text-[#929292]">Loading repository metadata...</div>
      )}

      {repoInfo && repoInfo.status !== "not_connected" && (
        <Card>
          <h2 className="text-sm font-semibold text-[#F8F8FC] mb-3">Snapshot Metadata</h2>
          <div className="grid grid-cols-2 sm:grid-cols-4 gap-4 text-xs">
            <div>
              <div className="text-[#929292] text-[11px]">Repository</div>
              <div className="font-mono text-[#F8F8FC] mt-0.5 truncate">
                {repoInfo.owner}/{repoInfo.name}
              </div>
            </div>
            <div>
              <div className="text-[#929292] text-[11px]">Commit SHA</div>
              <div className="font-mono text-[#8B7CFF] mt-0.5" title={repoInfo.active_commit_sha || ""}>
                {repoInfo.active_commit_sha ? repoInfo.active_commit_sha.slice(0, 12) : "Pending"}
              </div>
            </div>
            <div>
              <div className="text-[#929292] text-[11px]">Imported Files</div>
              <div className="font-mono text-[#F8F8FC] mt-0.5">{repoInfo.active_file_count}</div>
            </div>
            <div>
              <div className="text-[#929292] text-[11px]">Snapshot Size</div>
              <div className="font-mono text-[#F8F8FC] mt-0.5">
                {(repoInfo.active_total_bytes / 1024).toFixed(1)} KB
              </div>
            </div>
          </div>
          {repoInfo.error_message && (
            <div className="mt-4 rounded-lg bg-rose-500/10 border border-rose-500/20 p-3 text-xs text-rose-300">
              Latest sync error: {repoInfo.error_message}
            </div>
          )}
        </Card>
      )}
    </div>
  );
}
