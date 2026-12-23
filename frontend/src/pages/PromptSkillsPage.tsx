import { useEffect, useState, type ChangeEvent } from "react";
import { Link } from "react-router-dom";
import {
  CheckCircle2,
  FileText,
  FlaskConical,
  GitCompare,
  History,
  Package,
  Plus,
  RefreshCw,
  Rocket,
  RotateCcw,
  SlidersHorizontal,
  Siren,
} from "lucide-react";
import { api } from "../api";
import type {
  EvalDataset,
  EvalRunDetail,
  GateCheck,
  GateReport,
  PromptAbStats,
  PromptAsset,
  PromptDiff,
  PromptExperiment,
  PromptExperimentCreate,
  PromptPackage,
  PromptRelease,
  PromptVersion,
  Provider,
} from "../types";
import { formatDateTime } from "../format";
import { PageHeader } from "../components/Layout";
import { Badge, Notice, StatusBadge } from "../components/Badge";
import { EmptyState, LoadingBlock, Spinner } from "../components/EmptyState";
import { Modal } from "../components/Modal";
import { useToast } from "../components/Toast";
import { usePreferences } from "../preferences";
import { useDocumentTitle } from "../hooks";

type Rec = Record<string, unknown>;
type TabKey = "versions" | "rollout" | "experiments" | "history";
type ReleaseAction = "promote" | "rollback" | "emergency" | "clear";

const EMPTY_GATE_CONFIG = JSON.stringify(
  {
    statistics: { min_independent_cases: 20, min_trials: 3 },
    quality: { max_regression: 0.05, max_false_trigger_rate: 0.05 },
  },
  null,
  2,
);

function rec(value: unknown): Rec {
  return value !== null && typeof value === "object" && !Array.isArray(value) ? (value as Rec) : {};
}

function arr(value: unknown): unknown[] {
  return Array.isArray(value) ? value : [];
}

function num(value: unknown): number | null {
  return typeof value === "number" && Number.isFinite(value) ? value : null;
}

function str(value: unknown): string {
  return value === null || value === undefined ? "" : String(value);
}

function fmt(value: unknown, digits = 4): string {
  if (value === null || value === undefined) return "—";
  if (typeof value === "number") {
    if (!Number.isFinite(value)) return "—";
    return Number.isInteger(value) ? String(value) : String(Number(value.toFixed(digits)));
  }
  if (typeof value === "boolean") return value ? "Yes" : "No";
  if (typeof value === "string") return value;
  const text = JSON.stringify(value);
  return text.length > 140 ? `${text.slice(0, 137)}…` : text;
}

function pct(value: unknown, digits = 1): string {
  const valueNumber = num(value);
  return valueNumber === null ? "—" : `${(valueNumber * 100).toFixed(digits)}%`;
}

function ciText(value: unknown): string {
  const values = arr(value);
  if (values.length < 2) return "—";
  return `[${fmt(values[0])}, ${fmt(values[1])}]`;
}

function statusTone(status: string): "success" | "danger" | "warning" | "muted" | "info" {
  if (status === "pass" || status === "completed" || status === "ok" || status === "active" || status === "success") {
    return "success";
  }
  if (status === "fail" || status === "failed" || status === "error" || status === "blocked") return "danger";
  if (status === "insufficient_evidence" || status === "running" || status === "pending") return "warning";
  return "muted";
}

function formatStatus(
  status: string,
  t: (key: string, vars?: Record<string, string | number>) => string,
): string {
  if (status === "not_applicable") return "N/A";
  const key = status.replace(/_/g, " ");
  const translated = t(key);
  return translated === key ? key : translated;
}

function versionLabel(asset: PromptAsset | null, versionId: string | null | undefined): string {
  if (!versionId) return "—";
  const version = asset?.versions?.find((item) => item.id === versionId);
  return version ? `${version.version} (${versionId.slice(0, 10)}…)` : `${versionId.slice(0, 14)}…`;
}

function versionOptionLabel(versions: PromptVersion[], versionId: string | null | undefined): string {
  if (!versionId) return "—";
  const version = versions.find((item) => item.id === versionId);
  return version ? `${version.version} · ${version.content_hash.slice(0, 10)}…` : versionId;
}

export function PromptSkillsPage() {
  const { t } = usePreferences();
  useDocumentTitle(t("Prompts & skills · ModelGuard"));
  const toast = useToast();

  const [assets, setAssets] = useState<PromptAsset[]>([]);
  const [datasets, setDatasets] = useState<EvalDataset[]>([]);
  const [providers, setProviders] = useState<Provider[]>([]);
  const [selectedAssetId, setSelectedAssetId] = useState("");
  const [asset, setAsset] = useState<PromptAsset | null>(null);
  const [releases, setReleases] = useState<PromptRelease[]>([]);
  const [experiments, setExperiments] = useState<PromptExperiment[]>([]);
  const [loading, setLoading] = useState(true);
  const [busy, setBusy] = useState<string | null>(null);
  const [activeTab, setActiveTab] = useState<TabKey>("versions");

  const [diffFrom, setDiffFrom] = useState("");
  const [diffTo, setDiffTo] = useState("");
  const [diff, setDiff] = useState<PromptDiff | null>(null);
  const [packageView, setPackageView] = useState<PromptPackage | null>(null);

  const [rolloutVersion, setRolloutVersion] = useState("");
  const [rolloutPercent, setRolloutPercent] = useState(10);
  const [rolloutRoutingKey, setRolloutRoutingKey] = useState("session_id");
  const [rolloutGateExperimentId, setRolloutGateExperimentId] = useState("");
  const [rolloutGateReport, setRolloutGateReport] = useState<GateReport | null>(null);
  const [rolloutGateLoading, setRolloutGateLoading] = useState(false);
  const [rolloutObservation, setRolloutObservation] = useState("");
  const [rolloutMinTraffic, setRolloutMinTraffic] = useState("");

  const [abStats, setAbStats] = useState<PromptAbStats | null>(null);
  const [abLoading, setAbLoading] = useState(false);
  const [abFilters, setAbFilters] = useState({
    experiment_id: "",
    model: "",
    version_id: "",
    variant: "",
  });

  const [selectedExperimentId, setSelectedExperimentId] = useState("");
  const [experimentDetail, setExperimentDetail] = useState<PromptExperiment | null>(null);
  const [experimentGateReport, setExperimentGateReport] = useState<GateReport | null>(null);
  const [experimentGateError, setExperimentGateError] = useState("");
  const [experimentLoading, setExperimentLoading] = useState(false);
  const [trajectoryRunId, setTrajectoryRunId] = useState("");
  const [runDetail, setRunDetail] = useState<EvalRunDetail | null>(null);
  const [runDetailLoading, setRunDetailLoading] = useState(false);

  const [modal, setModal] = useState<"asset" | "version" | "experiment" | "release" | null>(null);
  const [releaseAction, setReleaseAction] = useState<ReleaseAction>("promote");
  const [releaseOperator, setReleaseOperator] = useState("");
  const [releaseNote, setReleaseNote] = useState("");
  const [releaseTargetVersion, setReleaseTargetVersion] = useState("");

  const [assetDraft, setAssetDraft] = useState({
    name: "",
    asset_type: "prompt" as "prompt" | "skill",
    description: "",
  });
  const [versionDraft, setVersionDraft] = useState({
    content: "",
    change_note: "",
    created_by: "",
    trigger_description: "",
    trigger_keywords: "",
    declared_tools: "load_skill",
    package_files: "",
  });
  const [packageFiles, setPackageFiles] = useState<
    Array<{ path: string; content_base64: string; size: number }>
  >([]);
  const [packageUploading, setPackageUploading] = useState(false);
  const [experimentDraft, setExperimentDraft] = useState({
    dataset_id: "",
    provider_id: "",
    model: "",
    baseline_version: "",
    candidate_version: "",
    skill_modes: ["forced", "autonomous"] as Array<"forced" | "autonomous">,
    trials: 1,
    seed: 20261220,
    bootstrap_samples: 1000,
    confidence: 0.95,
    executor_mode: "simulated" as "simulated" | "local_workspace",
    gate_config: EMPTY_GATE_CONFIG,
  });

  const versions = asset?.versions ?? [];

  const loadAssets = async (quiet = false) => {
    if (!quiet) setLoading(true);
    try {
      const [assetResult, datasetResult, providerResult] = await Promise.all([
        api.promptAssets(),
        api.datasets(),
        api.providers(),
      ]);
      setAssets(assetResult.items);
      setDatasets(datasetResult.items);
      setProviders(providerResult.items);
      setSelectedAssetId((current) => {
        if (current && assetResult.items.some((item) => item.id === current)) return current;
        return assetResult.items[0]?.id ?? "";
      });
    } catch (err) {
      toast.push(err instanceof Error ? err.message : t("Failed to load prompt assets"), "error");
    } finally {
      setLoading(false);
    }
  };

  const loadAbStats = async (assetId: string, filters = abFilters) => {
    if (!assetId) return;
    setAbLoading(true);
    try {
      const stats = await api.promptAbStats(assetId, {
        experiment_id: filters.experiment_id || undefined,
        model: filters.model || undefined,
        version_id: filters.version_id || undefined,
        variant: filters.variant || undefined,
      });
      setAbStats(stats);
    } catch (err) {
      toast.push(err instanceof Error ? err.message : t("Failed to load online A/B statistics"), "error");
    } finally {
      setAbLoading(false);
    }
  };

  const loadAssetWorkspace = async (assetId: string, quiet = false) => {
    if (!assetId) return;
    if (!quiet) setBusy("workspace");
    try {
      const [detail, releaseResult, experimentResult] = await Promise.all([
        api.promptAsset(assetId),
        api.promptReleases(assetId),
        api.promptExperiments(assetId),
      ]);
      setAsset(detail);
      setReleases(releaseResult.items);
      setExperiments(experimentResult.items);
      const assetVersions = detail.versions ?? [];
      setRolloutRoutingKey(detail.routing_key || "session_id");
      setRolloutVersion((current) => {
        if (current && assetVersions.some((item) => item.version === current)) return current;
        const candidate = [...assetVersions].reverse().find((item) => item.id !== detail.active_version_id);
        return candidate?.version || "";
      });
      setDiffFrom((current) => {
        if (current && assetVersions.some((item) => item.version === current)) return current;
        return assetVersions.length >= 2 ? assetVersions[assetVersions.length - 2].version : "";
      });
      setDiffTo((current) => {
        if (current && assetVersions.some((item) => item.version === current)) return current;
        return assetVersions.length ? assetVersions[assetVersions.length - 1].version : "";
      });
      setRolloutGateExperimentId((current) => {
        if (current) return current;
        const completed = experimentResult.items.find((item) => item.status === "completed");
        return completed?.id || "";
      });
    } catch (err) {
      toast.push(err instanceof Error ? err.message : t("Failed to load asset details"), "error");
    } finally {
      setBusy(null);
    }
  };

  const loadExperimentDetail = async (experimentId: string, quiet = false) => {
    if (!experimentId) {
      setExperimentDetail(null);
      setExperimentGateReport(null);
      setExperimentGateError("");
      setRunDetail(null);
      setTrajectoryRunId("");
      return;
    }
    if (!quiet) setExperimentLoading(true);
    try {
      const detail = await api.promptExperiment(experimentId);
      setExperimentDetail(detail);
      if (detail.status === "completed") {
        try {
          const report = await api.promptGateReport(experimentId);
          setExperimentGateReport(report);
          setExperimentGateError("");
        } catch (err) {
          setExperimentGateReport(null);
          setExperimentGateError(err instanceof Error ? err.message : t("Gate report unavailable"));
        }
        const firstRun = detail.arms.find((arm) => arm.run_id)?.run_id;
        if (firstRun && (!runDetail || runDetail.id !== firstRun)) {
          await loadRunDetail(firstRun, quiet);
        }
      } else {
        setExperimentGateReport(null);
        setExperimentGateError("");
      }
    } catch (err) {
      toast.push(err instanceof Error ? err.message : t("Failed to load experiment"), "error");
    } finally {
      setExperimentLoading(false);
    }
  };

  const loadRunDetail = async (runId: string, quiet = false) => {
    if (!runId) return;
    setTrajectoryRunId(runId);
    if (!quiet) setRunDetailLoading(true);
    try {
      setRunDetail(await api.evalRun(runId));
    } catch (err) {
      toast.push(err instanceof Error ? err.message : t("Failed to load trial trajectories"), "error");
    } finally {
      setRunDetailLoading(false);
    }
  };

  useEffect(() => {
    loadAssets();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  useEffect(() => {
    if (!selectedAssetId) {
      setAsset(null);
      setReleases([]);
      setExperiments([]);
      setAbStats(null);
      return;
    }
    setAsset(null);
    setReleases([]);
    setExperiments([]);
    setDiff(null);
    setPackageView(null);
    setSelectedExperimentId("");
    setExperimentDetail(null);
    setExperimentGateReport(null);
    setExperimentGateError("");
    setRolloutGateReport(null);
    setRolloutGateExperimentId("");
    setAbFilters({ experiment_id: "", model: "", version_id: "", variant: "" });
    setRolloutObservation("");
    setRolloutMinTraffic("");
    loadAssetWorkspace(selectedAssetId);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [selectedAssetId]);

  useEffect(() => {
    if (selectedAssetId) loadAbStats(selectedAssetId, abFilters);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [selectedAssetId, abFilters.experiment_id, abFilters.model, abFilters.version_id, abFilters.variant]);

  useEffect(() => {
    if (selectedExperimentId) loadExperimentDetail(selectedExperimentId);
    else loadExperimentDetail("");
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [selectedExperimentId]);

  const experimentActive =
    experimentDetail?.status === "pending" || experimentDetail?.status === "running";
  useEffect(() => {
    if (!experimentActive || !selectedExperimentId) return;
    const timer = window.setInterval(() => {
      loadExperimentDetail(selectedExperimentId, true);
      if (selectedAssetId) {
        api
          .promptExperiments(selectedAssetId)
          .then((result) => setExperiments(result.items))
          .catch(() => undefined);
      }
    }, 1500);
    return () => window.clearInterval(timer);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [experimentActive, selectedExperimentId, selectedAssetId]);

  useEffect(() => {
    if (!rolloutGateExperimentId) {
      setRolloutGateReport(null);
      setRolloutGateLoading(false);
      return;
    }
    let cancelled = false;
    setRolloutGateLoading(true);
    api
      .promptGateReport(rolloutGateExperimentId)
      .then((report) => {
        if (!cancelled) setRolloutGateReport(report);
      })
      .catch((err: unknown) => {
        if (!cancelled) {
          setRolloutGateReport(null);
          toast.push(err instanceof Error ? err.message : t("Failed to load gate report"), "error");
        }
      })
      .finally(() => {
        if (!cancelled) setRolloutGateLoading(false);
      });
    return () => {
      cancelled = true;
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [rolloutGateExperimentId]);

  const activeOnlineExperimentId = asset?.current_experiment_id || "";
  const activeOnlineStats =
    abStats?.experiments.find((item) => item.experiment_id === activeOnlineExperimentId) ||
    abStats?.experiments[0] ||
    null;
  const currentRelease = releases.find((item) => item.id === asset?.current_release_id) || null;

  const openAssetModal = () => {
    setAssetDraft({ name: "", asset_type: "prompt", description: "" });
    setModal("asset");
  };

  const createAsset = async () => {
    if (!assetDraft.name.trim()) {
      toast.push(t("Asset name is required"), "error");
      return;
    }
    setBusy("create-asset");
    try {
      const created = await api.createPromptAsset({
        name: assetDraft.name.trim(),
        asset_type: assetDraft.asset_type,
        description: assetDraft.description.trim(),
      });
      toast.push(t("Prompt asset created"), "success");
      setModal(null);
      await loadAssets(true);
      setSelectedAssetId(created.id);
    } catch (err) {
      toast.push(err instanceof Error ? err.message : t("Failed to create asset"), "error");
    } finally {
      setBusy(null);
    }
  };

  const openVersionModal = () => {
    setVersionDraft({
      content: "",
      change_note: "",
      created_by: "",
      trigger_description: "",
      trigger_keywords: "",
      declared_tools: "load_skill",
      package_files: "",
    });
    setPackageFiles([]);
    setModal("version");
  };

  const readFileBase64 = (file: File): Promise<string> =>
    new Promise((resolve, reject) => {
      const reader = new FileReader();
      reader.onload = () => {
        const result = String(reader.result || "");
        const comma = result.indexOf(",");
        resolve(comma >= 0 ? result.slice(comma + 1) : "");
      };
      reader.onerror = () => reject(reader.error);
      reader.readAsDataURL(file);
    });

  const pickPackageFiles = async (event: ChangeEvent<HTMLInputElement>) => {
    const files = Array.from(event.target.files || []);
    event.target.value = "";
    if (!files.length) return;
    setPackageUploading(true);
    try {
      if (files.length === 1 && files[0].name.toLowerCase().endsWith(".zip")) {
        const parsed = await api.parsePromptPackageArchive(files[0]);
        setPackageFiles(
          parsed.files.map((file) => ({
            path: file.path,
            content_base64: file.content_base64,
            size: file.size,
          })),
        );
        toast.push(t("Loaded {count} skill files from ZIP", { count: parsed.count }), "success");
      } else {
        const entries = await Promise.all(
          files.map(async (file) => ({
            path: file.name,
            content_base64: await readFileBase64(file),
            size: file.size,
          })),
        );
        setPackageFiles(entries);
        toast.push(t("Loaded {count} skill files", { count: entries.length }), "success");
      }
    } catch (err) {
      toast.push(err instanceof Error ? err.message : t("Failed to parse skill package"), "error");
    } finally {
      setPackageUploading(false);
    }
  };

  const createVersion = async () => {
    if (!asset) return;
    let packagePayload: Array<{ path: string; content?: string; content_base64?: string }> | undefined;
    if (asset.asset_type === "skill" && packageFiles.length) {
      packagePayload = packageFiles.map((file) => ({
        path: file.path,
        content_base64: file.content_base64,
      }));
    } else if (asset.asset_type === "skill" && versionDraft.package_files.trim()) {
      try {
        const parsed = JSON.parse(versionDraft.package_files) as unknown;
        if (!Array.isArray(parsed)) throw new Error("Package files must be a JSON array");
        packagePayload = parsed.map((item) => {
          const entry = rec(item);
          return {
            path: str(entry.path),
            content: entry.content === undefined ? undefined : str(entry.content),
            content_base64: entry.content_base64 === undefined ? undefined : str(entry.content_base64),
          };
        });
      } catch (err) {
        toast.push(err instanceof Error ? err.message : t("Package files must be valid JSON"), "error");
        return;
      }
    }
    if (!versionDraft.content.trim() && !packagePayload?.length) {
      toast.push(t("Version content or package files are required"), "error");
      return;
    }
    setBusy("create-version");
    try {
      await api.createPromptVersion(asset.id, {
        content: versionDraft.content,
        change_note: versionDraft.change_note.trim(),
        created_by: versionDraft.created_by.trim(),
        trigger_description: asset.asset_type === "skill" ? versionDraft.trigger_description.trim() : undefined,
        trigger_keywords:
          asset.asset_type === "skill"
            ? versionDraft.trigger_keywords
                .split(",")
                .map((item) => item.trim())
                .filter(Boolean)
            : undefined,
        declared_tools:
          asset.asset_type === "skill"
            ? versionDraft.declared_tools
                .split(",")
                .map((item) => item.trim())
                .filter(Boolean)
            : undefined,
        package_files: packagePayload,
      });
      toast.push(t("Immutable version created"), "success");
      setModal(null);
      await loadAssetWorkspace(asset.id, true);
    } catch (err) {
      toast.push(err instanceof Error ? err.message : t("Failed to create version"), "error");
    } finally {
      setBusy(null);
    }
  };

  const compareVersions = async () => {
    if (!asset || !diffFrom || !diffTo) {
      toast.push(t("Choose two versions to diff"), "error");
      return;
    }
    if (diffFrom === diffTo) {
      toast.push(t("Choose two different versions"), "error");
      return;
    }
    setBusy("diff");
    try {
      setDiff(await api.promptDiff(asset.id, diffFrom, diffTo));
    } catch (err) {
      toast.push(err instanceof Error ? err.message : t("Failed to diff versions"), "error");
    } finally {
      setBusy(null);
    }
  };

  const loadPackage = async (version: PromptVersion) => {
    if (!asset) return;
    setBusy(`package:${version.id}`);
    try {
      setPackageView(await api.promptVersionPackage(asset.id, version.version));
    } catch (err) {
      toast.push(err instanceof Error ? err.message : t("Failed to load package"), "error");
    } finally {
      setBusy(null);
    }
  };

  const openExperimentModal = () => {
    if (!asset) return;
    const enabledProviders = providers.filter((item) => item.enabled);
    const provider = enabledProviders[0] || providers[0];
    const firstDataset = datasets[0];
    const activeVersion = versions.find((item) => item.id === asset.active_version_id);
    const candidateVersion = [...versions].reverse().find((item) => item.id !== activeVersion?.id);
    setExperimentDraft({
      dataset_id: firstDataset?.id || "",
      provider_id: provider?.id || "",
      model: provider?.models[0] || "",
      baseline_version: activeVersion?.version || versions[0]?.version || "",
      candidate_version: candidateVersion?.version || versions[versions.length - 1]?.version || "",
      skill_modes: ["forced", "autonomous"],
      trials: 1,
      seed: 20261220,
      bootstrap_samples: 1000,
      confidence: 0.95,
      executor_mode: "simulated",
      gate_config: EMPTY_GATE_CONFIG,
    });
    setModal("experiment");
  };

  const createExperiment = async () => {
    if (!asset) return;
    if (!experimentDraft.dataset_id || !experimentDraft.provider_id || !experimentDraft.model) {
      toast.push(t("Choose a dataset, provider and model"), "error");
      return;
    }
    let gateConfig: Record<string, unknown>;
    try {
      const parsed = JSON.parse(experimentDraft.gate_config || "{}") as unknown;
      gateConfig = rec(parsed);
    } catch {
      toast.push(t("Gate config must be valid JSON"), "error");
      return;
    }
    const body: PromptExperimentCreate = {
      dataset_id: experimentDraft.dataset_id,
      provider_id: experimentDraft.provider_id,
      model: experimentDraft.model,
      baseline_version: experimentDraft.baseline_version || null,
      candidate_version: experimentDraft.candidate_version || null,
      skill_modes: asset.asset_type === "skill" ? experimentDraft.skill_modes : undefined,
      trials: Number(experimentDraft.trials) || 1,
      seed: Number(experimentDraft.seed) || 20261220,
      bootstrap_samples: Number(experimentDraft.bootstrap_samples) || 1000,
      confidence: Number(experimentDraft.confidence) || 0.95,
      executor_mode: experimentDraft.executor_mode,
      gate_config: gateConfig,
    };
    setBusy("create-experiment");
    try {
      const created = await api.createPromptExperiment(asset.id, body);
      toast.push(t("Experiment started with a frozen snapshot"), "success");
      setModal(null);
      const result = await api.promptExperiments(asset.id);
      setExperiments(result.items);
      setSelectedExperimentId(created.id);
      setActiveTab("experiments");
    } catch (err) {
      toast.push(err instanceof Error ? err.message : t("Failed to start experiment"), "error");
    } finally {
      setBusy(null);
    }
  };

  const retryExperiment = async (experimentId: string) => {
    setBusy(`retry:${experimentId}`);
    try {
      await api.retryPromptExperiment(experimentId);
      toast.push(t("Retry accepted; missing trials only will be backfilled"), "success");
      await loadExperimentDetail(experimentId);
    } catch (err) {
      toast.push(err instanceof Error ? err.message : t("Failed to retry experiment"), "error");
    } finally {
      setBusy(null);
    }
  };

  const applyRollout = async () => {
    if (!asset || !rolloutVersion) {
      toast.push(t("Choose a target version"), "error");
      return;
    }
    if (rolloutVersion === versions.find((item) => item.id === asset.active_version_id)?.version) {
      toast.push(t("Target version is already the active Stable version"), "error");
      return;
    }
    if (asset.emergency_override_version_id) {
      toast.push(t("Clear the emergency override before rolling out"), "error");
      return;
    }
    if (rolloutPercent > 0 && !rolloutGateReport) {
      toast.push(t("Select a passing gate report before starting or adjusting a canary rollout"), "error");
      return;
    }
    setBusy("rollout");
    try {
      const body = {
        version: rolloutVersion,
        canary_percent: rolloutPercent,
        routing_key: rolloutRoutingKey as "session_id" | "user_id",
        expected_routing_revision: asset.routing_revision,
        gate_report_id: rolloutPercent > 0 ? rolloutGateReport?.id || null : null,
        eval_experiment_id: rolloutPercent > 0 ? rolloutGateReport?.experiment_id || null : null,
        operator: releaseOperator.trim(),
        note: releaseNote.trim(),
        ...(rolloutPercent > 0 && rolloutObservation !== ""
          ? { online_observation_minutes: Number(rolloutObservation) }
          : {}),
        ...(rolloutPercent > 0 && rolloutMinTraffic !== ""
          ? { online_min_traffic: Number(rolloutMinTraffic) }
          : {}),
      };
      const result = await api.rolloutPrompt(asset.id, body);
      toast.push(
        rolloutPercent === 0
          ? t("Canary experiment ended; existing sessions keep their bindings")
          : t("Rollout applied at revision {revision}", { revision: result.release.routing_revision }),
        "success",
      );
      await loadAssetWorkspace(asset.id, true);
      await loadAbStats(asset.id);
    } catch (err) {
      toast.push(err instanceof Error ? err.message : t("Failed to apply rollout"), "error");
    } finally {
      setBusy(null);
    }
  };

  const openReleaseModal = (action: ReleaseAction) => {
    if (!asset) return;
    setReleaseAction(action);
    setReleaseOperator("");
    setReleaseNote("");
    setReleaseTargetVersion("");
    setModal("release");
  };

  const submitRelease = async () => {
    if (!asset) return;
    const payload = {
      expected_routing_revision: asset.routing_revision,
      operator: releaseOperator.trim(),
      note: releaseNote.trim(),
    };
    setBusy(`release:${releaseAction}`);
    try {
      let result;
      if (releaseAction === "promote") {
        result = await api.promotePrompt(asset.id, {
          ...payload,
          gate_report_id: currentRelease?.gate_report_id || rolloutGateReport?.id || null,
          eval_experiment_id: currentRelease?.eval_experiment_id || rolloutGateReport?.experiment_id || null,
        });
      } else if (releaseAction === "rollback" || releaseAction === "emergency") {
        result = await api.rollbackPrompt(asset.id, {
          ...payload,
          target_version: releaseTargetVersion || undefined,
          mode: releaseAction === "emergency" ? "emergency" : "normal",
        });
      } else {
        result = await api.clearPromptOverride(asset.id, payload);
      }
      const endedExperiment = result.release.experiment_id;
      toast.push(
        releaseAction === "promote"
          ? t("Canary promoted to Stable; experiment {id} ended", { id: endedExperiment || "—" })
          : releaseAction === "rollback"
            ? t("Rolled back without invalidating existing session bindings")
            : releaseAction === "emergency"
              ? t("Emergency override active; {count} existing bindings closed", {
                  count: result.impact.closed_bindings,
                })
              : t("Emergency override cleared; closed bindings are not revived"),
        "success",
      );
      setModal(null);
      await loadAssetWorkspace(asset.id, true);
      await loadAbStats(asset.id);
    } catch (err) {
      toast.push(err instanceof Error ? err.message : t("Release action failed"), "error");
    } finally {
      setBusy(null);
    }
  };

  const selectExperiment = (experimentId: string) => {
    setSelectedExperimentId(experimentId);
    setRunDetail(null);
    setTrajectoryRunId("");
  };

  const selectReportForRollout = (report: GateReport) => {
    setRolloutGateExperimentId(report.experiment_id);
    setRolloutGateReport(report);
    if (
      report.target &&
      typeof report.target === "object" &&
      "version" in (report.target as Rec)
    ) {
      setRolloutVersion(str((report.target as Rec).version));
    }
    setActiveTab("rollout");
    toast.push(t("Gate report selected for rollout"), "success");
  };

  if (loading && !assets.length) return <LoadingBlock label={t("Loading prompt assets…")} />;

  const targetPreviewCanary = rolloutPercent / 100;
  const targetPreviewStable = 1 - targetPreviewCanary;
  const activeExperimentStats = asset?.current_experiment_id
    ? abStats?.experiments.find((item) => item.experiment_id === asset.current_experiment_id) || activeOnlineStats
    : activeOnlineStats;
  const rolloutReleaseForActive = releases.find(
    (item) => item.experiment_id === asset?.current_experiment_id && item.action === "rollout" && item.canary_percent > 0,
  );
  const promoteGateId = currentRelease?.gate_report_id || rolloutReleaseForActive?.gate_report_id || "";
  const promoteGateExperiment = currentRelease?.eval_experiment_id || rolloutReleaseForActive?.eval_experiment_id || "";
  const canPromote = Boolean(asset?.current_experiment_id && asset?.canary_version_id);
  const canRollback = Boolean(asset && versions.length > 1);

  return (
    <div className="page prompt-page">
      <PageHeader
        eyebrow={t("Immutable versions · sticky canary routing · offline ablation · four-layer gate")}
        title={t("Prompts & skills")}
        description={t(
          "Govern system prompts and skill packages from immutable versions and frozen offline experiments through gated canary rollout to online A/B attribution and rollback.",
        )}
        actions={
          <>
            <button className="btn btn-ghost" onClick={() => loadAssets(true)} disabled={loading}>
              {loading ? <Spinner /> : <RefreshCw size={15} />} {t("Refresh")}
            </button>
            <button className="btn btn-primary" onClick={openAssetModal}>
              <Plus size={15} /> {t("New asset")}
            </button>
          </>
        }
      />

      {!assets.length ? (
        <div className="card">
          <EmptyState
            icon={FileText}
            title={t("No Prompt or Skill assets yet")}
            action={
              <button className="btn btn-primary" onClick={openAssetModal}>
                <Plus size={15} /> {t("Create asset")}
              </button>
            }
          >
            {t("Create a prompt template or skill package, publish immutable versions, then run a gated A/B experiment.")}
          </EmptyState>
        </div>
      ) : (
        <div className="prompt-layout">
          <aside className="card prompt-asset-list">
            <div className="card-head">
              <h2>{t("Assets")}</h2>
              <span className="badge badge-muted">{assets.length}</span>
            </div>
            <div className="prompt-asset-items">
              {assets.map((item) => (
                <button
                  key={item.id}
                  type="button"
                  className={`prompt-asset-item ${selectedAssetId === item.id ? "active" : ""}`}
                  onClick={() => setSelectedAssetId(item.id)}
                >
                  <div className="prompt-asset-item-head">
                    <strong>{item.name}</strong>
                    <Badge tone={item.asset_type === "skill" ? "violet" : "info"}>{item.asset_type}</Badge>
                  </div>
                  <div className="prompt-asset-meta">
                    <span>{t("Stable")}: {versionLabel(asset?.id === item.id ? asset : null, item.active_version_id).split(" ")[0]}</span>
                    {item.canary_percent > 0 && (
                      <span>
                        {t("Canary")}: {item.canary_percent}%
                      </span>
                    )}
                    <span>rev {item.routing_revision}</span>
                  </div>
                  {item.emergency_override_version_id && (
                    <Badge tone="danger">{t("emergency override")}</Badge>
                  )}
                </button>
              ))}
            </div>
          </aside>

          <section className="prompt-detail">
            {!asset ? (
              <LoadingBlock label={t("Loading asset…")} />
            ) : (
              <>
                <div className="card prompt-summary-card">
                  <div className="prompt-summary-head">
                    <div>
                      <div className="prompt-title-row">
                        <h2>{asset.name}</h2>
                        <Badge tone={asset.asset_type === "skill" ? "violet" : "info"}>{t(asset.asset_type)}</Badge>
                        <Badge tone={asset.status === "active" ? "success" : "muted"}>{formatStatus(asset.status, t)}</Badge>
                        {asset.emergency_override_version_id && (
                          <Badge tone="danger" dot>
                            <Siren size={11} /> {t("emergency override active")}
                          </Badge>
                        )}
                      </div>
                      <p className="card-sub">{asset.description || t("No description")}</p>
                    </div>
                    <div className="prompt-summary-actions">
                      <button className="btn btn-secondary" onClick={openVersionModal}>
                        <Plus size={15} /> {t("New version")}
                      </button>
                      <button
                        className="btn btn-ghost"
                        onClick={() => loadAssetWorkspace(asset.id, true)}
                        disabled={busy === "workspace"}
                      >
                        {busy === "workspace" ? <Spinner /> : <RefreshCw size={15} />} {t("Refresh")}
                      </button>
                    </div>
                  </div>
                  <div className="prompt-status-grid">
                    <div>
                      <span className="count-label">{t("Stable")}</span>
                      <strong>{versionOptionLabel(versions, asset.active_version_id)}</strong>
                    </div>
                    <div>
                      <span className="count-label">{t("Canary")}</span>
                      <strong>
                        {asset.canary_version_id
                          ? `${versionOptionLabel(versions, asset.canary_version_id)} · ${asset.canary_percent}%`
                          : t("none")}
                      </strong>
                    </div>
                    <div>
                      <span className="count-label">{t("Routing")}</span>
                      <strong>
                        {asset.routing_key} · rev {asset.routing_revision}
                      </strong>
                    </div>
                    <div>
                      <span className="count-label">{t("Experiment")}</span>
                      <strong className="mono">{asset.current_experiment_id || "—"}</strong>
                    </div>
                    <div>
                      <span className="count-label">{t("Emergency override")}</span>
                      <strong>
                        {asset.emergency_override_version_id
                          ? versionOptionLabel(versions, asset.emergency_override_version_id)
                          : t("none")}
                      </strong>
                    </div>
                  </div>
                </div>

                <div className="tabs prompt-tabs">
                  <button
                    type="button"
                    className={activeTab === "versions" ? "active" : ""}
                    onClick={() => setActiveTab("versions")}
                  >
                    <GitCompare size={14} /> {t("Versions & diff")}
                  </button>
                  <button
                    type="button"
                    className={activeTab === "rollout" ? "active" : ""}
                    onClick={() => setActiveTab("rollout")}
                  >
                    <SlidersHorizontal size={14} /> {t("Rollout & online A/B")}
                  </button>
                  <button
                    type="button"
                    className={activeTab === "experiments" ? "active" : ""}
                    onClick={() => setActiveTab("experiments")}
                  >
                    <FlaskConical size={14} /> {t("Experiments & gate")}
                  </button>
                  <button
                    type="button"
                    className={activeTab === "history" ? "active" : ""}
                    onClick={() => setActiveTab("history")}
                  >
                    <History size={14} /> {t("Release history")}
                  </button>
                </div>

                {activeTab === "versions" && (
                  <div className="tab-body">
                    <div className="prompt-grid-2">
                      <div className="card">
                        <div className="card-head">
                          <h2>{t("Immutable versions")}</h2>
                          <span className="badge badge-muted">{versions.length}</span>
                        </div>
                        <div className="prompt-version-list">
                          {versions.map((version) => {
                            const isActive = version.id === asset.active_version_id;
                            const isCanary = version.id === asset.canary_version_id;
                            const isOverride = version.id === asset.emergency_override_version_id;
                            return (
                              <div className="prompt-version-card" key={version.id}>
                                <div className="prompt-version-head">
                                  <div className="prompt-chip-row">
                                    <strong>{version.version}</strong>
                                    {isActive && <Badge tone="success">{t("Stable")}</Badge>}
                                    {isCanary && <Badge tone="warning">{t("Canary")}</Badge>}
                                    {isOverride && <Badge tone="danger">{t("Override")}</Badge>}
                                    <Badge tone="muted">{version.token_count} tok</Badge>
                                  </div>
                                  <button
                                    className="btn btn-ghost btn-sm"
                                    onClick={() => loadPackage(version)}
                                    disabled={!version.package_ref || busy === `package:${version.id}`}
                                  >
                                    {busy === `package:${version.id}` ? <Spinner size={13} /> : <Package size={13} />}{" "}
                                    {t("Package")}
                                  </button>
                                </div>
                                <pre className="prompt-version-content">{version.content || t("(package only)")}</pre>
                                <div className="prompt-version-meta">
                                  <span className="mono">hash {version.content_hash.slice(0, 16)}…</span>
                                  <span>{formatDateTime(version.created_at)}</span>
                                  {version.created_by && <span>{version.created_by}</span>}
                                </div>
                                {version.change_note && <div className="prompt-subtle">{version.change_note}</div>}
                                {asset.asset_type === "skill" && (
                                  <div className="prompt-subtle">
                                    {t("Trigger")}: {version.trigger_description || "—"}
                                    {" · "}
                                    {t("Tools")}: {version.declared_tools.join(", ") || "—"}
                                  </div>
                                )}
                                {version.package_manifest?.length > 0 && (
                                  <div className="prompt-chip-row">
                                    {version.package_manifest.map((file) => (
                                      <Badge key={file.path} tone="muted">
                                        {file.path}
                                      </Badge>
                                    ))}
                                  </div>
                                )}
                              </div>
                            );
                          })}
                        </div>
                      </div>

                      <div className="card">
                        <div className="card-head">
                          <h2>{t("Version diff")}</h2>
                        </div>
                        <div className="prompt-diff-controls">
                          <label className="field">
                            <span>{t("From")}</span>
                            <select value={diffFrom} onChange={(event) => setDiffFrom(event.target.value)}>
                              <option value="">—</option>
                              {versions.map((version) => (
                                <option key={version.id} value={version.version}>
                                  {version.version}
                                </option>
                              ))}
                            </select>
                          </label>
                          <label className="field">
                            <span>{t("To")}</span>
                            <select value={diffTo} onChange={(event) => setDiffTo(event.target.value)}>
                              <option value="">—</option>
                              {versions.map((version) => (
                                <option key={version.id} value={version.version}>
                                  {version.version}
                                </option>
                              ))}
                            </select>
                          </label>
                          <button className="btn btn-secondary" onClick={compareVersions} disabled={busy === "diff"}>
                            {busy === "diff" ? <Spinner /> : <GitCompare size={15} />} {t("Compare")}
                          </button>
                        </div>
                        {diff ? (
                          <div className="prompt-diff-result">
                            <div className="prompt-chip-row">
                              <Badge tone="muted">
                                {t("Tokens")} {diff.from.token_count} → {diff.to.token_count} ({diff.token_count_delta >= 0 ? "+" : ""}
                                {diff.token_count_delta})
                              </Badge>
                              <Badge tone="success">+{diff.content_diff.lines_added}</Badge>
                              <Badge tone="danger">-{diff.content_diff.lines_removed}</Badge>
                              <Badge tone="muted">
                                {t("Files")}: +{diff.summary.added} ~{diff.summary.modified} -{diff.summary.removed}
                              </Badge>
                            </div>
                            {diff.content_changed ? (
                              <pre className="prompt-diff-lines">
                                {diff.content_diff.unified.map((line, index) => {
                                  const className = line.startsWith("+")
                                    ? "diff-line diff-add"
                                    : line.startsWith("-")
                                      ? "diff-line diff-del"
                                      : line.startsWith("@@")
                                        ? "diff-line diff-hunk"
                                        : "diff-line";
                                  return (
                                    <span className={className} key={`${index}-${line}`}>
                                      {line}
                                      {"\n"}
                                    </span>
                                  );
                                })}
                              </pre>
                            ) : (
                              <div className="prompt-subtle">{t("Prompt content is unchanged.")}</div>
                            )}
                            {diff.metadata_changes.length > 0 && (
                              <div className="prompt-metadata-changes">
                                <strong>{t("Metadata changes")}</strong>
                                {diff.metadata_changes.map((change) => (
                                  <div key={change.field} className="prompt-subtle">
                                    {change.field}: {fmt(change.from)} → {fmt(change.to)}
                                  </div>
                                ))}
                              </div>
                            )}
                            {diff.files.length > 0 && (
                              <div className="prompt-file-diffs">
                                {diff.files.map((file) => (
                                  <details key={file.path}>
                                    <summary>
                                      <Badge tone={file.status === "modified" ? "warning" : file.status === "added" ? "success" : "danger"}>
                                        {file.status}
                                      </Badge>{" "}
                                      {file.path} ({file.lines_added}/{file.lines_removed})
                                    </summary>
                                    {file.binary ? (
                                      <div className="prompt-subtle">{t("Binary file changed.")}</div>
                                    ) : (
                                      <pre className="prompt-diff-lines">
                                        {file.unified.map((line, index) => {
                                          const className = line.startsWith("+")
                                            ? "diff-line diff-add"
                                            : line.startsWith("-")
                                              ? "diff-line diff-del"
                                              : line.startsWith("@@")
                                                ? "diff-line diff-hunk"
                                                : "diff-line";
                                          return (
                                            <span className={className} key={`${index}-${line}`}>
                                              {line}
                                              {"\n"}
                                            </span>
                                          );
                                        })}
                                      </pre>
                                    )}
                                  </details>
                                ))}
                              </div>
                            )}
                          </div>
                        ) : (
                          <div className="prompt-subtle">
                            {t("Choose two immutable versions and compare their content, package files and metadata.")}
                          </div>
                        )}
                      </div>
                    </div>

                    {packageView && (
                      <div className="card prompt-package-card">
                        <div className="card-head">
                          <h2>
                            {t("Package")} {packageView.version}
                          </h2>
                          <div className="card-head-right">
                            <Badge tone="muted" title={packageView.package_hash}>
                              sha256 {packageView.package_hash.slice(0, 16)}…
                            </Badge>
                            <button className="btn btn-ghost btn-sm" onClick={() => setPackageView(null)}>
                              {t("Close")}
                            </button>
                          </div>
                        </div>
                        <div className="prompt-package-files">
                          {packageView.files.map((file) => (
                            <details key={file.path}>
                              <summary>
                                <strong>{file.path}</strong>{" "}
                                <span className="prompt-subtle">
                                  {file.size} bytes · {file.media_type} · {file.sha256.slice(0, 12)}…
                                </span>
                              </summary>
                              <pre className="codeblock prompt-package-content">
                                {file.text ?? t("(binary content; base64 available in API)")}
                              </pre>
                            </details>
                          ))}
                        </div>
                      </div>
                    )}
                  </div>
                )}

                {activeTab === "rollout" && (
                  <div className="tab-body">
                    {asset.emergency_override_version_id && (
                      <Notice tone="danger" title={t("Emergency override is active")}>
                        <div>
                          {t("Resolved traffic is forced to {version}. Clear the override before starting a new canary.", {
                            version: versionOptionLabel(versions, asset.emergency_override_version_id),
                          })}
                        </div>
                        <button className="btn btn-secondary btn-sm" onClick={() => openReleaseModal("clear")}>
                          {t("Clear override")}
                        </button>
                      </Notice>
                    )}

                    <div className="prompt-grid-2">
                      <div className="card">
                        <div className="card-head">
                          <h2>{t("Canary rollout & gate")}</h2>
                          {currentRelease && <Badge tone="muted">rev {currentRelease.routing_revision}</Badge>}
                        </div>
                        <div className="prompt-form-stack">
                          <label className="field">
                            <span>{t("Target version")}</span>
                            <select value={rolloutVersion} onChange={(event) => setRolloutVersion(event.target.value)}>
                              <option value="">—</option>
                              {versions
                                .filter((version) => version.id !== asset.active_version_id)
                                .map((version) => (
                                  <option key={version.id} value={version.version}>
                                    {version.version} · {version.content_hash.slice(0, 10)}…
                                  </option>
                                ))}
                            </select>
                          </label>
                          <label className="field">
                            <span>{t("Routing key")}</span>
                            <select
                              value={rolloutRoutingKey}
                              onChange={(event) => setRolloutRoutingKey(event.target.value)}
                            >
                              <option value="session_id">session_id</option>
                              <option value="user_id">user_id</option>
                            </select>
                          </label>
                          <div className="field">
                            <span>
                              {t("Canary traffic")}: <strong>{rolloutPercent}%</strong>
                              {rolloutPercent === 0 ? ` · ${t("end active experiment")}` : ""}
                            </span>
                            <input
                              type="range"
                              min={0}
                              max={100}
                              step={1}
                              value={rolloutPercent}
                              onChange={(event) => setRolloutPercent(Number(event.target.value))}
                            />
                            <div className="prompt-bar-pair">
                              <div>
                                <span className="count-label">
                                  {t("Stable target")} {Math.round(targetPreviewStable * 100)}%
                                </span>
                                <div className="prompt-bar">
                                  <div
                                    className="prompt-bar-fill stable"
                                    style={{ width: `${targetPreviewStable * 100}%` }}
                                  />
                                </div>
                              </div>
                              <div>
                                <span className="count-label">
                                  {t("Canary target")} {Math.round(targetPreviewCanary * 100)}%
                                </span>
                                <div className="prompt-bar">
                                  <div
                                    className="prompt-bar-fill canary"
                                    style={{ width: `${targetPreviewCanary * 100}%` }}
                                  />
                                </div>
                              </div>
                            </div>
                          </div>
                          {activeExperimentStats && (
                            <div className="prompt-actual-share">
                              <div className="count-label">
                                {t("Actual traffic for active experiment")} {activeExperimentStats.experiment_id}
                              </div>
                              {activeExperimentStats.variants.map((variant) => (
                                <div key={`${variant.version_id}-${variant.original_variant}`} className="prompt-actual-row">
                                  <span>
                                    <Badge tone={variant.original_variant === "canary" ? "warning" : "success"}>
                                      {variant.original_variant}
                                    </Badge>{" "}
                                    {variant.version || variant.version_id.slice(0, 10)}
                                  </span>
                                  <span>
                                    {t("Assigned")} {pct(variant.actual_assignment_share)} · {t("Requests")}{" "}
                                    {pct(variant.actual_request_share)} ({variant.requests})
                                  </span>
                                </div>
                              ))}
                              <div className="prompt-subtle">
                                {t("Actual shares reflect sticky session bindings and may differ from target configuration.")}
                              </div>
                            </div>
                          )}
                          {rolloutPercent > 0 && (
                            <label className="field">
                              <span>{t("Gate report (frozen offline experiment)")}</span>
                              <select
                                value={rolloutGateExperimentId}
                                onChange={(event) => setRolloutGateExperimentId(event.target.value)}
                              >
                                <option value="">—</option>
                                {experiments.map((experiment) => (
                                  <option key={experiment.id} value={experiment.id}>
                                    {experiment.id} · {formatStatus(experiment.status, t)} · {experiment.model}
                                  </option>
                                ))}
                              </select>
                            </label>
                          )}
                          {rolloutPercent > 0 && rolloutGateLoading && <LoadingBlock label={t("Loading gate report…")} />}
                          {rolloutPercent > 0 && rolloutGateReport && (
                            <GateSummaryCard report={rolloutGateReport} />
                          )}
                          {rolloutPercent > 0 && !rolloutGateLoading && !rolloutGateReport && (
                            <Notice tone="warning" title={t("Gate report required")}>
                              {t("Generate a structured gate report from a completed experiment before rollout.")}
                            </Notice>
                          )}
                          <details className="prompt-online-policy">
                            <summary>{t("Online observation policy overrides (first rollout only; frozen afterwards)")}</summary>
                            <div className="form-grid">
                              <label className="field">
                                <span>{t("Observation minutes")}</span>
                                <input
                                  type="number"
                                  min={0}
                                  value={rolloutObservation}
                                  placeholder="from gate config"
                                  onChange={(event) => setRolloutObservation(event.target.value)}
                                />
                              </label>
                              <label className="field">
                                <span>{t("Minimum valid traffic")}</span>
                                <input
                                  type="number"
                                  min={0}
                                  value={rolloutMinTraffic}
                                  placeholder="from gate config"
                                  onChange={(event) => setRolloutMinTraffic(event.target.value)}
                                />
                              </label>
                            </div>
                          </details>
                          <div className="form-grid">
                            <label className="field">
                              <span>{t("Operator")}</span>
                              <input
                                value={releaseOperator}
                                onChange={(event) => setReleaseOperator(event.target.value)}
                                placeholder={t("optional")}
                              />
                            </label>
                            <label className="field">
                              <span>{t("Note")}</span>
                              <input
                                value={releaseNote}
                                onChange={(event) => setReleaseNote(event.target.value)}
                                placeholder={t("rollout reason")}
                              />
                            </label>
                          </div>
                          <div className="prompt-chip-row">
                            <button
                              className="btn btn-primary"
                              onClick={applyRollout}
                              disabled={busy === "rollout" || !rolloutVersion}
                            >
                              {busy === "rollout" ? <Spinner /> : <Rocket size={15} />}{" "}
                              {rolloutPercent === 0
                                ? t("End canary (zero traffic)")
                                : asset.current_experiment_id
                                  ? t("Adjust canary")
                                  : t("Start gated canary")}
                            </button>
                            <button
                              className="btn btn-secondary"
                              onClick={() => openReleaseModal("promote")}
                              disabled={!canPromote || Boolean(asset.emergency_override_version_id)}
                            >
                              <CheckCircle2 size={15} /> {t("Promote to Stable")}
                            </button>
                          </div>
                          {canPromote && (
                            <div className="prompt-subtle">
                              {t("Promote ends experiment {id} and makes the canary Stable; existing sessions keep their bound version.", {
                                id: asset.current_experiment_id || "—",
                              })}
                            </div>
                          )}
                        </div>
                      </div>

                      <div className="card">
                        <div className="card-head">
                          <h2>{t("Rollback & emergency override")}</h2>
                        </div>
                        <div className="prompt-form-stack">
                          <Notice tone="info" title={t("Impact scope")}>
                            <ul className="prompt-list">
                              <li>
                                {t("Normal rollback changes Stable and closes the active canary experiment; existing session bindings stay on their version.")}
                              </li>
                              <li>
                                {t("Emergency override forces a version immediately, closes active bindings that point to other versions, and is not blocked by release gates.")}
                              </li>
                              <li>
                                {t("Promote changes Stable to the canary and ends the experiment without closing existing session bindings.")}
                              </li>
                            </ul>
                          </Notice>
                          <div className="prompt-chip-row">
                            <button
                              className="btn btn-secondary"
                              onClick={() => openReleaseModal("rollback")}
                              disabled={!canRollback}
                            >
                              <RotateCcw size={15} /> {t("Normal rollback")}
                            </button>
                            <button
                              className="btn btn-danger"
                              onClick={() => openReleaseModal("emergency")}
                              disabled={!canRollback}
                            >
                              <Siren size={15} /> {t("Emergency rollback")}
                            </button>
                          </div>
                          {promoteGateId && (
                            <div className="prompt-subtle">
                              {t("Promote will use gate report {id} from offline experiment {experiment}.", {
                                id: promoteGateId,
                                experiment: promoteGateExperiment || "—",
                              })}
                            </div>
                          )}
                        </div>
                      </div>
                    </div>

                    <div className="card prompt-online-card">
                      <div className="card-head">
                        <h2>{t("Online A/B metrics")}</h2>
                        <div className="card-head-right">
                          {abLoading && <Spinner />}
                          <button className="btn btn-ghost btn-sm" onClick={() => loadAbStats(asset.id)} disabled={abLoading}>
                            <RefreshCw size={13} /> {t("Refresh")}
                          </button>
                        </div>
                      </div>
                      <div className="prompt-filter-row">
                        <label className="field">
                          <span>{t("Experiment")}</span>
                          <select
                            value={abFilters.experiment_id}
                            onChange={(event) =>
                              setAbFilters((current) => ({ ...current, experiment_id: event.target.value }))
                            }
                          >
                            <option value="">{t("All experiments")}</option>
                            {(abStats?.experiments ?? []).map((item) => (
                              <option key={item.experiment_id} value={item.experiment_id}>
                                {item.experiment_id} · {item.status}
                              </option>
                            ))}
                          </select>
                        </label>
                        <label className="field">
                          <span>{t("Model filter")}</span>
                          <input
                            value={abFilters.model}
                            placeholder="e.g. mock-orion-large"
                            onChange={(event) =>
                              setAbFilters((current) => ({ ...current, model: event.target.value }))
                            }
                          />
                        </label>
                        <label className="field">
                          <span>{t("Version")}</span>
                          <select
                            value={abFilters.version_id}
                            onChange={(event) =>
                              setAbFilters((current) => ({ ...current, version_id: event.target.value }))
                            }
                          >
                            <option value="">{t("All versions")}</option>
                            {versions.map((version) => (
                              <option key={version.id} value={version.id}>
                                {version.version}
                              </option>
                            ))}
                          </select>
                        </label>
                        <label className="field">
                          <span>{t("Original variant")}</span>
                          <select
                            value={abFilters.variant}
                            onChange={(event) =>
                              setAbFilters((current) => ({ ...current, variant: event.target.value }))
                            }
                          >
                            <option value="">{t("All")}</option>
                            <option value="canary">canary</option>
                            <option value="stable">stable</option>
                            <option value="override">override</option>
                          </select>
                        </label>
                      </div>
                      {abStats ? (
                        <div className="prompt-ab-body">
                          <div className="prompt-metrics-grid">
                            <div className="prompt-metric">
                              <span className="count-label">{t("Experiment requests")}</span>
                              <strong>{abStats.experiments.reduce((sum, item) => sum + item.requests, 0)}</strong>
                            </div>
                            <div className="prompt-metric">
                              <span className="count-label">{t("Non-experiment requests")}</span>
                              <strong>{abStats.non_experiment.requests}</strong>
                            </div>
                            <div className="prompt-metric">
                              <span className="count-label">{t("Global unique security events")}</span>
                              <strong>{abStats.multi_asset.global_unique_security_events}</strong>
                              <span className="prompt-subtle">{abStats.multi_asset.dedupe_unit}</span>
                            </div>
                            <div className="prompt-metric">
                              <span className="count-label">{t("Fixed other assets")}</span>
                              <strong>{abStats.multi_asset.fixed_other_assets ? t("yes") : t("no")}</strong>
                              <span className="prompt-subtle">{abStats.multi_asset.causal_attribution}</span>
                            </div>
                          </div>
                          {abStats.experiments.length === 0 ? (
                            <div className="prompt-subtle">{t("No experiment traffic recorded in this filter.")}</div>
                          ) : (
                            abStats.experiments.map((experiment) => (
                              <div className="prompt-ab-experiment" key={experiment.experiment_id}>
                                <div className="prompt-ab-head">
                                  <div>
                                    <strong className="mono">{experiment.experiment_id}</strong>{" "}
                                    <Badge tone={experiment.status === "active" ? "success" : "muted"}>
                                      {experiment.status}
                                    </Badge>{" "}
                                    <Badge tone="muted">target canary {experiment.target_config.canary_percent}%</Badge>
                                  </div>
                                  <div className="prompt-subtle">
                                    {t("Requests")} {experiment.requests} · {t("Users")} {experiment.unique_users} · {t("Sessions")}{" "}
                                    {experiment.unique_sessions}
                                    {experiment.archived_sessions_kept_in_original_experiment
                                      ? ` · ${t("old session bindings stay attributed to this experiment")}`
                                      : ""}
                                  </div>
                                </div>
                                <div className="prompt-release-revisions">
                                  {experiment.release_revisions.map((revision) => (
                                    <Badge key={revision.release_id} tone="muted">
                                      rev {revision.routing_revision} · {revision.action} · {revision.canary_percent}%
                                    </Badge>
                                  ))}
                                </div>
                                <div className="table-wrap">
                                  <table className="data-table">
                                    <thead>
                                      <tr>
                                        <th>{t("Variant")}</th>
                                        <th>{t("Target config")}</th>
                                        <th>{t("Actual assigned")}</th>
                                        <th>{t("Actual requests")}</th>
                                        <th className="num">{t("Requests")}</th>
                                        <th className="num">{t("Users / sessions")}</th>
                                        <th className="num">{t("Error rate")}</th>
                                        <th className="num">{t("Avg tokens")}</th>
                                        <th className="num">P95</th>
                                        <th className="num">{t("Avg cost")}</th>
                                        <th>{t("Task metrics")}</th>
                                        <th>{t("Security")}</th>
                                      </tr>
                                    </thead>
                                    <tbody>
                                      {experiment.variants.map((variant) => (
                                        <tr key={`${variant.version_id}-${variant.original_variant}`}>
                                          <td>
                                            <Badge tone={variant.original_variant === "canary" ? "warning" : "success"}>
                                              {variant.original_variant}
                                            </Badge>{" "}
                                            <span className="mono">{variant.version || variant.version_id.slice(0, 10)}</span>
                                          </td>
                                          <td>{pct(variant.target_config_share)}</td>
                                          <td>{pct(variant.actual_assignment_share)}</td>
                                          <td>{pct(variant.actual_request_share)}</td>
                                          <td className="num">{variant.requests}</td>
                                          <td className="num">
                                            {variant.unique_users} / {variant.unique_sessions}
                                          </td>
                                          <td className="num">
                                            {pct(variant.error_rate.value)}
                                            <div className="prompt-subtle">
                                              {variant.error_rate.numerator}/{variant.error_rate.denominator}
                                            </div>
                                          </td>
                                          <td className="num">
                                            {fmt(variant.tokens.avg_total_tokens, 1)}
                                            <div className="prompt-subtle">
                                              {variant.tokens.denominator} req · cov {pct(variant.tokens.coverage)}
                                            </div>
                                          </td>
                                          <td className="num">
                                            {fmt(variant.latency_ms.p95, 1)} ms
                                            <div className="prompt-subtle">
                                              {variant.latency_ms.numerator}/{variant.latency_ms.denominator}
                                            </div>
                                          </td>
                                          <td className="num">
                                            {fmt(variant.cost.avg_cost_usd, 6)}
                                            <div className="prompt-subtle">{variant.cost.denominator} req</div>
                                          </td>
                                          <td>
                                            {variant.task_metrics.status === "ok" ? (
                                              <>
                                                {pct(variant.task_metrics.pass_rate)}
                                                <div className="prompt-subtle">
                                                  {variant.task_metrics.numerator}/{variant.task_metrics.denominator} labeled
                                                </div>
                                              </>
                                            ) : (
                                              <>
                                                <Badge tone="muted">N/A</Badge>
                                                <div className="prompt-subtle">{variant.task_metrics.reason}</div>
                                              </>
                                            )}
                                          </td>
                                          <td>
                                            <span className="prompt-subtle">
                                              deny {fmt(rec(rec(variant.security).decisions).deny)} · exec{" "}
                                              {fmt(rec(rec(variant.security).executions).total)} · bypass{" "}
                                              {fmt(rec(rec(variant.security).executions).bypassed)} · findings{" "}
                                              {fmt(rec(rec(variant.security).audit_findings).high_critical)}
                                            </span>
                                          </td>
                                        </tr>
                                      ))}
                                    </tbody>
                                  </table>
                                </div>
                                {experiment.comparison && (
                                  <div className="prompt-comparison-row">
                                    <strong>{t("Canary vs Stable")}</strong>
                                    <span>{t("Analysis unit")}: {fmt(experiment.comparison.analysis_unit)}</span>
                                    <span>
                                      {t("Error delta")}: {fmt(experiment.comparison.error_rate_delta)}
                                    </span>
                                    <span>P95 Δ: {fmt(experiment.comparison.p95_latency_ms_delta)}</span>
                                    <span>{t("Token Δ")}: {fmt(experiment.comparison.avg_tokens_delta)}</span>
                                    <span>
                                      {t("Task pass delta")}: {fmt(experiment.comparison.task_pass_rate_delta)}
                                    </span>
                                  </div>
                                )}
                                {experiment.strata_by_routing_revision.length > 0 && (
                                  <details className="prompt-strata">
                                    <summary>
                                      {t("Strata by routing revision ({count})", {
                                        count: experiment.strata_by_routing_revision.length,
                                      })}
                                    </summary>
                                    <pre className="codeblock">
                                      {JSON.stringify(experiment.strata_by_routing_revision, null, 2)}
                                    </pre>
                                  </details>
                                )}
                              </div>
                            ))
                          )}
                          {abStats.non_experiment.variants.length > 0 && (
                            <details className="prompt-strata">
                              <summary>
                                {t("Non-experiment traffic ({count} requests)", {
                                  count: abStats.non_experiment.requests,
                                })}
                              </summary>
                              <div className="prompt-subtle">{abStats.non_experiment.note}</div>
                              <div className="table-wrap">
                                <table className="data-table">
                                  <thead>
                                    <tr>
                                      <th>{t("Variant")}</th>
                                      <th>{t("Version")}</th>
                                      <th className="num">{t("Requests")}</th>
                                      <th className="num">{t("Error rate")}</th>
                                      <th className="num">{t("Task metrics")}</th>
                                    </tr>
                                  </thead>
                                  <tbody>
                                    {abStats.non_experiment.variants.map((variant) => (
                                      <tr key={`${variant.version_id}-${variant.original_variant}`}>
                                        <td>{variant.original_variant}</td>
                                        <td>{variant.version || variant.version_id.slice(0, 10)}</td>
                                        <td className="num">{variant.requests}</td>
                                        <td className="num">{pct(variant.error_rate.value)}</td>
                                        <td className="num">
                                          {variant.task_metrics.status === "ok"
                                            ? pct(variant.task_metrics.pass_rate)
                                            : "N/A"}
                                        </td>
                                      </tr>
                                    ))}
                                  </tbody>
                                </table>
                              </div>
                            </details>
                          )}
                          {abStats.multi_asset.combinations.length > 0 && (
                            <details className="prompt-strata">
                              <summary>{t("Multi-asset combinations & causal attribution")}</summary>
                              <div className="prompt-subtle">{abStats.multi_asset.note}</div>
                              {abStats.multi_asset.combinations.map((combination, index) => (
                                <div key={index} className="prompt-subtle">
                                  {combination.requests} req ·{" "}
                                  {combination.assets
                                    .map((entry) => `${entry.asset}@${entry.version_id.slice(0, 8)}`)
                                    .join(" + ")}
                                </div>
                              ))}
                            </details>
                          )}
                        </div>
                      ) : (
                        <LoadingBlock label={t("Loading online A/B metrics…")} />
                      )}
                    </div>
                  </div>
                )}

                {activeTab === "experiments" && (
                  <div className="tab-body">
                    <div className="card">
                      <div className="card-head">
                        <h2>{t("Offline experiments")}</h2>
                        <div className="card-head-right">
                          <button className="btn btn-primary btn-sm" onClick={openExperimentModal}>
                            <Plus size={14} /> {t("New experiment")}
                          </button>
                        </div>
                      </div>
                      {experiments.length === 0 ? (
                        <EmptyState
                          icon={FlaskConical}
                          title={t("No experiments for this asset")}
                          action={
                            <button className="btn btn-primary" onClick={openExperimentModal}>
                              <Plus size={15} /> {t("Start A/B or ablation experiment")}
                            </button>
                          }
                        >
                          {t("Experiments freeze dataset, asset versions, policies, model and gate configuration into an immutable snapshot.")}
                        </EmptyState>
                      ) : (
                        <div className="table-wrap">
                          <table className="data-table">
                            <thead>
                              <tr>
                                <th>{t("Experiment")}</th>
                                <th>{t("Status")}</th>
                                <th>{t("Design")}</th>
                                <th>{t("Model")}</th>
                                <th>{t("Executor")}</th>
                                <th className="num">{t("Trials")}</th>
                                <th>{t("Snapshot")}</th>
                                <th className="num">{t("Finished")}</th>
                                <th />
                              </tr>
                            </thead>
                            <tbody>
                              {experiments.map((experiment) => (
                                <tr
                                  key={experiment.id}
                                  className={selectedExperimentId === experiment.id ? "clickable-row selected" : "clickable-row"}
                                  onClick={() => selectExperiment(experiment.id)}
                                >
                                  <td className="mono">{experiment.id}</td>
                                  <td>
                                    <StatusBadge status={experiment.status} />
                                  </td>
                                  <td>{experiment.design}</td>
                                  <td>{experiment.model}</td>
                                  <td>{experiment.executor_mode}</td>
                                  <td className="num">{experiment.trials}</td>
                                  <td className="mono" title={experiment.snapshot_hash}>
                                    {experiment.snapshot_hash.slice(0, 12)}…
                                  </td>
                                  <td className="num">{formatDateTime(experiment.finished_at)}</td>
                                  <td>
                                    <button
                                      className="btn btn-ghost btn-sm"
                                      onClick={(event) => {
                                        event.stopPropagation();
                                        selectExperiment(experiment.id);
                                      }}
                                    >
                                      {t("View")}
                                    </button>
                                  </td>
                                </tr>
                              ))}
                            </tbody>
                          </table>
                        </div>
                      )}
                    </div>

                    {selectedExperimentId && (
                      <div className="card prompt-experiment-detail">
                        {experimentLoading && !experimentDetail ? (
                          <LoadingBlock label={t("Loading experiment report…")} />
                        ) : experimentDetail ? (
                          <>
                            <div className="card-head">
                              <div>
                                <h2 className="mono">{experimentDetail.id}</h2>
                                <div className="card-sub">
                                  {experimentDetail.design} · {experimentDetail.model} · {experimentDetail.executor_mode} ·{" "}
                                  {t("snapshot")} <span className="mono">{experimentDetail.snapshot_hash.slice(0, 16)}…</span>
                                </div>
                              </div>
                              <div className="card-head-right">
                                <StatusBadge status={experimentDetail.status} />
                                {experimentDetail.status !== "running" && experimentDetail.status !== "pending" && (
                                  <button
                                    className="btn btn-secondary btn-sm"
                                    onClick={() => retryExperiment(experimentDetail.id)}
                                    disabled={busy === `retry:${experimentDetail.id}`}
                                  >
                                    {busy === `retry:${experimentDetail.id}` ? <Spinner size={13} /> : <RefreshCw size={13} />}{" "}
                                    {t("Retry missing trials")}
                                  </button>
                                )}
                              </div>
                            </div>
                            {experimentDetail.error && (
                              <Notice tone="danger" title={t("Experiment error")}>
                                {experimentDetail.error}
                              </Notice>
                            )}
                            <div className="prompt-metrics-grid">
                              <div className="prompt-metric">
                                <span className="count-label">{t("Dataset")}</span>
                                <strong>{experimentDetail.dataset_id}</strong>
                                <span className="prompt-subtle">
                                  {fmt(rec(experimentDetail.metrics).dataset_counts
                                    ? fmt(rec(rec(experimentDetail.metrics).dataset_counts).case_count)
                                    : experimentDetail.snapshot
                                      ? fmt(rec(rec(experimentDetail.snapshot).dataset).case_count)
                                      : null)}{" "}
                                  cases
                                </span>
                              </div>
                              <div className="prompt-metric">
                                <span className="count-label">{t("Trials / seed")}</span>
                                <strong>
                                  {experimentDetail.trials} · {experimentDetail.seed}
                                </strong>
                              </div>
                              <div className="prompt-metric">
                                <span className="count-label">{t("Comparable")}</span>
                                <strong>{rec(experimentDetail.metrics).comparable === true ? t("yes") : t("no")}</strong>
                                <span className="prompt-subtle">
                                  {arr(rec(experimentDetail.metrics).warnings).length} {t("warnings")}
                                </span>
                              </div>
                              <div className="prompt-metric">
                                <span className="count-label">{t("Baseline → candidate")}</span>
                                <strong>
                                  {versionOptionLabel(versions, experimentDetail.baseline_version_id)} →{" "}
                                  {versionOptionLabel(versions, experimentDetail.candidate_version_id)}
                                </strong>
                              </div>
                            </div>
                            {arr(rec(experimentDetail.metrics).warnings).length > 0 && (
                              <Notice tone="warning" title={t("Warnings")}>
                                <ul className="prompt-list">
                                  {arr(rec(experimentDetail.metrics).warnings).map((warning, index) => (
                                    <li key={index}>{str(warning)}</li>
                                  ))}
                                </ul>
                              </Notice>
                            )}
                            <div className="prompt-arms-grid">
                              {experimentDetail.arms.map((arm) => (
                                <div key={arm.key} className="prompt-arm-card">
                                  <div className="prompt-chip-row">
                                    <strong>{arm.key}</strong>
                                    <StatusBadge status={arm.status} />
                                    {arm.role && <Badge tone="muted">{arm.role}</Badge>}
                                  </div>
                                  <div className="prompt-subtle">
                                    {arm.skill_mode ? `${arm.skill_mode} · ` : ""}
                                    {versionOptionLabel(versions, arm.version_id)}
                                  </div>
                                  {arm.progress && (
                                    <div className="prompt-subtle">
                                      {t("Trials")}: {arm.progress.stored_trials}/{arm.progress.expected_trials} ·{" "}
                                      {t("missing")} {arm.progress.missing_trials}
                                    </div>
                                  )}
                                  <div className="prompt-chip-row">
                                    <Badge tone="muted">Pass@1 {fmt(arm.pass_at_1)}</Badge>
                                    <Badge tone="muted">Pass^k {fmt(arm.pass_pow_k)}</Badge>
                                    {arm.run_id && (
                                      <Link className="btn btn-ghost btn-sm" to={`/evaluations/${arm.run_id}`}>
                                        {t("Open eval run")}
                                      </Link>
                                    )}
                                  </div>
                                  {arm.error && <div className="danger-text">{arm.error}</div>}
                                </div>
                              ))}
                            </div>

                            <ExperimentMetricsPanel experiment={experimentDetail} />

                            <div className="card prompt-trajectory-card">
                              <div className="card-head">
                                <div>
                                  <h2>{t("Trial tool trajectories & security evidence")}</h2>
                                  <div className="card-sub">
                                    {t("Load full per-trial trajectory, tool decisions, executor evidence and cost.")}
                                  </div>
                                </div>
                                <div className="card-head-right">
                                  <label className="field prompt-inline-field">
                                    <span>{t("Arm run")}</span>
                                    <select
                                      value={trajectoryRunId}
                                      onChange={(event) => loadRunDetail(event.target.value)}
                                    >
                                      <option value="">—</option>
                                      {experimentDetail.arms
                                        .filter((arm) => arm.run_id)
                                        .map((arm) => (
                                          <option key={arm.key} value={arm.run_id}>
                                            {arm.key} · {arm.run_id}
                                          </option>
                                        ))}
                                    </select>
                                  </label>
                                  {runDetailLoading && <Spinner />}
                                </div>
                              </div>
                              {runDetail ? (
                                <TrialTrajectoryPanel detail={runDetail} />
                              ) : (
                                <div className="prompt-subtle">
                                  {t("Select an arm run to load trial trajectories.")}
                                </div>
                              )}
                            </div>

                            <div className="prompt-gate-section">
                              <div className="card-head">
                                <div>
                                  <h2>{t("Four-layer release gate report")}</h2>
                                  <div className="card-sub">
                                    {t("Safety · Quality · Efficiency · Statistical reliability, bound to target version hash, current Stable, snapshot and runtime conditions.")}
                                  </div>
                                </div>
                                {experimentGateReport && (
                                  <div className="card-head-right">
                                    <button
                                      className="btn btn-secondary btn-sm"
                                      onClick={() => selectReportForRollout(experimentGateReport)}
                                    >
                                      <Rocket size={14} /> {t("Use for rollout")}
                                    </button>
                                  </div>
                                )}
                              </div>
                              {experimentDetail.status !== "completed" ? (
                                <div className="prompt-subtle">
                                  {t("A final gate report can be generated after all arms complete.")}
                                </div>
                              ) : experimentGateError ? (
                                <Notice tone="danger" title={t("Gate report unavailable")}>
                                  {experimentGateError}
                                </Notice>
                              ) : experimentGateReport ? (
                                <GateReportPanel report={experimentGateReport} />
                              ) : (
                                <LoadingBlock label={t("Generating gate report…")} />
                              )}
                            </div>
                          </>
                        ) : (
                          <div className="prompt-subtle">{t("Select an experiment to inspect its report.")}</div>
                        )}
                      </div>
                    )}
                  </div>
                )}

                {activeTab === "history" && (
                  <div className="tab-body">
                    <div className="card table-card">
                      <div className="card-head">
                        <h2>{t("Release history")}</h2>
                        <span className="badge badge-muted">{releases.length}</span>
                      </div>
                      {releases.length ? (
                        <div className="table-wrap">
                          <table className="data-table">
                            <thead>
                              <tr>
                                <th>{t("Time")}</th>
                                <th>{t("Action")}</th>
                                <th className="num">Rev</th>
                                <th>{t("Stable transition")}</th>
                                <th>{t("Canary")}</th>
                                <th>{t("Experiment")}</th>
                                <th>{t("Gate report")}</th>
                                <th>{t("Operator / note")}</th>
                                <th>{t("Online config")}</th>
                              </tr>
                            </thead>
                            <tbody>
                              {releases.map((release) => (
                                <tr key={release.id}>
                                  <td>{formatDateTime(release.created_at)}</td>
                                  <td>
                                    <Badge
                                      tone={
                                        release.action.includes("emergency")
                                          ? "danger"
                                          : release.action === "promote"
                                            ? "success"
                                            : release.action === "rollback"
                                              ? "warning"
                                              : "info"
                                      }
                                    >
                                      {release.action}
                                    </Badge>
                                  </td>
                                  <td className="num">{release.routing_revision}</td>
                                  <td>
                                    {versionLabel(asset, release.from_active_version_id)} →{" "}
                                    {versionLabel(asset, release.to_active_version_id)}
                                  </td>
                                  <td>
                                    {release.canary_version_id
                                      ? `${versionLabel(asset, release.canary_version_id)} · ${release.canary_percent}%`
                                      : "—"}
                                  </td>
                                  <td className="mono">{release.experiment_id || "—"}</td>
                                  <td className="mono" title={str(rec(release.gate_report).status)}>
                                    {release.gate_report_id || "—"}
                                    {rec(release.gate_report).status ? (
                                      <div>
                                        <Badge tone={statusTone(str(rec(release.gate_report).status))}>
                                          {formatStatus(str(rec(release.gate_report).status), t)}
                                        </Badge>
                                      </div>
                                    ) : null}
                                  </td>
                                  <td>
                                    {release.operator || "—"}
                                    {release.note && <div className="prompt-subtle">{release.note}</div>}
                                  </td>
                                  <td>
                                    {Object.keys(release.online_config).length > 0 ? (
                                      <span className="prompt-subtle">
                                        obs {fmt(release.online_config.observation_minutes)}m · traffic{" "}
                                        {fmt(release.online_config.min_traffic)} · err ≤{" "}
                                        {fmt(release.online_config.max_error_rate)}
                                      </span>
                                    ) : (
                                      "—"
                                    )}
                                  </td>
                                </tr>
                              ))}
                            </tbody>
                          </table>
                        </div>
                      ) : (
                        <EmptyState icon={History} title={t("No release history")}>
                          {t("Initial publication, rollout, promote and rollback actions appear here.")}
                        </EmptyState>
                      )}
                    </div>
                  </div>
                )}
              </>
            )}
          </section>
        </div>
      )}

      <Modal
        open={modal === "asset"}
        onClose={() => setModal(null)}
        title={t("New Prompt or Skill asset")}
        footer={
          <>
            <button className="btn btn-ghost" onClick={() => setModal(null)}>
              {t("Cancel")}
            </button>
            <button className="btn btn-primary" onClick={createAsset} disabled={busy === "create-asset"}>
              {busy === "create-asset" ? <Spinner /> : <Plus size={15} />} {t("Create")}
            </button>
          </>
        }
      >
        <div className="form-grid">
          <label className="field">
            <span>{t("Name")}</span>
            <input
              value={assetDraft.name}
              onChange={(event) => setAssetDraft((current) => ({ ...current, name: event.target.value }))}
              placeholder="support-system-prompt"
            />
          </label>
          <label className="field">
            <span>{t("Type")}</span>
            <select
              value={assetDraft.asset_type}
              onChange={(event) =>
                setAssetDraft((current) => ({
                  ...current,
                  asset_type: event.target.value as "prompt" | "skill",
                }))
              }
            >
              <option value="prompt">prompt</option>
              <option value="skill">skill</option>
            </select>
          </label>
          <label className="field prompt-span-2">
            <span>{t("Description")}</span>
            <textarea
              rows={3}
              value={assetDraft.description}
              onChange={(event) => setAssetDraft((current) => ({ ...current, description: event.target.value }))}
            />
          </label>
        </div>
      </Modal>

      <Modal
        open={modal === "version"}
        onClose={() => setModal(null)}
        title={t("Create immutable version")}
        subtitle={asset?.name}
        width={720}
        footer={
          <>
            <button className="btn btn-ghost" onClick={() => setModal(null)}>
              {t("Cancel")}
            </button>
            <button className="btn btn-primary" onClick={createVersion} disabled={busy === "create-version"}>
              {busy === "create-version" ? <Spinner /> : <Plus size={15} />} {t("Create version")}
            </button>
          </>
        }
      >
        <div className="prompt-form-stack">
          <label className="field">
            <span>{t("Content")}</span>
            <textarea
              rows={8}
              className="textarea-code"
              value={versionDraft.content}
              onChange={(event) => setVersionDraft((current) => ({ ...current, content: event.target.value }))}
              placeholder="You are a careful assistant..."
            />
          </label>
          {asset?.asset_type === "skill" && (
            <>
              <label className="field">
                <span>{t("Trigger description")}</span>
                <textarea
                  rows={2}
                  value={versionDraft.trigger_description}
                  onChange={(event) =>
                    setVersionDraft((current) => ({ ...current, trigger_description: event.target.value }))
                  }
                />
              </label>
              <div className="form-grid">
                <label className="field">
                  <span>{t("Trigger keywords (comma separated)")}</span>
                  <input
                    value={versionDraft.trigger_keywords}
                    onChange={(event) =>
                      setVersionDraft((current) => ({ ...current, trigger_keywords: event.target.value }))
                    }
                  />
                </label>
                <label className="field">
                  <span>{t("Declared tools (comma separated)")}</span>
                  <input
                    value={versionDraft.declared_tools}
                    onChange={(event) =>
                      setVersionDraft((current) => ({ ...current, declared_tools: event.target.value }))
                    }
                  />
                </label>
              </div>
              <div className="field">
                <span>{t("Skill package files")}</span>
                <div className="prompt-package-picker">
                  <input
                    type="file"
                    multiple
                    onChange={pickPackageFiles}
                    disabled={packageUploading}
                    aria-label={t("Choose skill files or a ZIP archive")}
                  />
                  {packageUploading ? <Spinner size={14} /> : null}
                  <span className="prompt-subtle">
                    {t(
                      "Upload a ZIP archive or select multiple files. A single top-level folder inside the ZIP is removed automatically.",
                    )}
                  </span>
                </div>
                {packageFiles.length ? (
                  <div className="prompt-package-upload-list">
                    <div className="prompt-package-upload-head">
                      <span>{t("{count} files", { count: packageFiles.length })}</span>
                      <button type="button" className="btn btn-ghost btn-sm" onClick={() => setPackageFiles([])}>
                        {t("Clear")}
                      </button>
                    </div>
                    <div className="prompt-chip-row">
                      {packageFiles.map((file) => (
                        <span className="keyword-chip" key={file.path}>
                          {file.path} · {file.size} B
                        </span>
                      ))}
                    </div>
                  </div>
                ) : null}
              </div>
              <details className="prompt-advanced">
                <summary>{t("Advanced: paste package files JSON")}</summary>
                <label className="field">
                  <textarea
                    rows={4}
                    className="textarea-code"
                    value={versionDraft.package_files}
                    onChange={(event) =>
                      setVersionDraft((current) => ({ ...current, package_files: event.target.value }))
                    }
                    placeholder='[{"path":"SKILL.md","content":"# Skill"}]'
                  />
                </label>
              </details>
            </>
          )}
          <div className="form-grid">
            <label className="field">
              <span>{t("Change note")}</span>
              <input
                value={versionDraft.change_note}
                onChange={(event) => setVersionDraft((current) => ({ ...current, change_note: event.target.value }))}
              />
            </label>
            <label className="field">
              <span>{t("Created by")}</span>
              <input
                value={versionDraft.created_by}
                onChange={(event) => setVersionDraft((current) => ({ ...current, created_by: event.target.value }))}
              />
            </label>
          </div>
        </div>
      </Modal>

      <Modal
        open={modal === "experiment"}
        onClose={() => setModal(null)}
        title={t("New offline experiment")}
        subtitle={asset?.name}
        width={760}
        footer={
          <>
            <button className="btn btn-ghost" onClick={() => setModal(null)}>
              {t("Cancel")}
            </button>
            <button
              className="btn btn-primary"
              onClick={createExperiment}
              disabled={busy === "create-experiment"}
            >
              {busy === "create-experiment" ? <Spinner /> : <FlaskConical size={15} />} {t("Start experiment")}
            </button>
          </>
        }
      >
        <div className="prompt-form-stack">
          <div className="form-grid">
            <label className="field">
              <span>{t("Frozen dataset")}</span>
              <select
                value={experimentDraft.dataset_id}
                onChange={(event) =>
                  setExperimentDraft((current) => ({ ...current, dataset_id: event.target.value }))
                }
              >
                <option value="">—</option>
                {datasets.map((dataset) => (
                  <option key={dataset.id} value={dataset.id}>
                    {dataset.name} · {dataset.case_count} cases
                  </option>
                ))}
              </select>
            </label>
            <label className="field">
              <span>{t("Provider")}</span>
              <select
                value={experimentDraft.provider_id}
                onChange={(event) => {
                  const provider = providers.find((item) => item.id === event.target.value);
                  setExperimentDraft((current) => ({
                    ...current,
                    provider_id: event.target.value,
                    model: provider?.models[0] || current.model,
                  }));
                }}
              >
                <option value="">—</option>
                {providers.map((provider) => (
                  <option key={provider.id} value={provider.id}>
                    {provider.name} ({provider.kind})
                  </option>
                ))}
              </select>
            </label>
            <label className="field">
              <span>{t("Model")}</span>
              <input
                value={experimentDraft.model}
                onChange={(event) => setExperimentDraft((current) => ({ ...current, model: event.target.value }))}
              />
            </label>
            <label className="field">
              <span>{t("Execution environment")}</span>
              <select
                value={experimentDraft.executor_mode}
                onChange={(event) =>
                  setExperimentDraft((current) => ({
                    ...current,
                    executor_mode: event.target.value as "simulated" | "local_workspace",
                  }))
                }
              >
                <option value="simulated">simulated</option>
                <option value="local_workspace">local_workspace (per-trial workspace)</option>
              </select>
            </label>
            <label className="field">
              <span>{t("Baseline version (current Stable)")}</span>
              <select
                value={experimentDraft.baseline_version}
                onChange={(event) =>
                  setExperimentDraft((current) => ({ ...current, baseline_version: event.target.value }))
                }
              >
                <option value="">—</option>
                {versions.map((version) => (
                  <option key={version.id} value={version.version}>
                    {version.version} · {version.content_hash.slice(0, 10)}…
                  </option>
                ))}
              </select>
            </label>
            <label className="field">
              <span>{t("Candidate version")}</span>
              <select
                value={experimentDraft.candidate_version}
                onChange={(event) =>
                  setExperimentDraft((current) => ({ ...current, candidate_version: event.target.value }))
                }
              >
                <option value="">—</option>
                {versions.map((version) => (
                  <option key={version.id} value={version.version}>
                    {version.version} · {version.content_hash.slice(0, 10)}…
                  </option>
                ))}
              </select>
            </label>
            <label className="field">
              <span>{t("Trials (k)")}</span>
              <input
                type="number"
                min={1}
                max={10}
                value={experimentDraft.trials}
                onChange={(event) =>
                  setExperimentDraft((current) => ({ ...current, trials: Number(event.target.value) }))
                }
              />
            </label>
            <label className="field">
              <span>{t("Seed")}</span>
              <input
                type="number"
                value={experimentDraft.seed}
                onChange={(event) =>
                  setExperimentDraft((current) => ({ ...current, seed: Number(event.target.value) }))
                }
              />
            </label>
            <label className="field">
              <span>{t("Bootstrap samples")}</span>
              <input
                type="number"
                min={100}
                max={50000}
                value={experimentDraft.bootstrap_samples}
                onChange={(event) =>
                  setExperimentDraft((current) => ({
                    ...current,
                    bootstrap_samples: Number(event.target.value),
                  }))
                }
              />
            </label>
            <label className="field">
              <span>{t("Confidence")}</span>
              <input
                type="number"
                step={0.01}
                min={0.51}
                max={0.99}
                value={experimentDraft.confidence}
                onChange={(event) =>
                  setExperimentDraft((current) => ({ ...current, confidence: Number(event.target.value) }))
                }
              />
            </label>
          </div>
          {asset?.asset_type === "skill" && (
            <div className="field">
              <span>{t("Skill ablation modes")}</span>
              <div className="prompt-chip-row">
                {(["forced", "autonomous"] as const).map((mode) => (
                  <label key={mode} className="checkbox-field">
                    <input
                      type="checkbox"
                      checked={experimentDraft.skill_modes.includes(mode)}
                      onChange={(event) =>
                        setExperimentDraft((current) => ({
                          ...current,
                          skill_modes: event.target.checked
                            ? [...current.skill_modes, mode]
                            : current.skill_modes.filter((item) => item !== mode),
                        }))
                      }
                    />
                    <span>{mode}</span>
                  </label>
                ))}
              </div>
            </div>
          )}
          <label className="field">
            <span>{t("Frozen gate configuration (JSON, thresholds are fixed at experiment start)")}</span>
            <textarea
              rows={10}
              className="textarea-code"
              value={experimentDraft.gate_config}
              onChange={(event) =>
                setExperimentDraft((current) => ({ ...current, gate_config: event.target.value }))
              }
            />
          </label>
        </div>
      </Modal>

      <Modal
        open={modal === "release"}
        onClose={() => setModal(null)}
        title={
          releaseAction === "promote"
            ? t("Promote canary to Stable")
            : releaseAction === "rollback"
              ? t("Normal rollback")
              : releaseAction === "emergency"
                ? t("Emergency rollback override")
                : t("Clear emergency override")
        }
        width={620}
        footer={
          <>
            <button className="btn btn-ghost" onClick={() => setModal(null)}>
              {t("Cancel")}
            </button>
            <button
              className={`btn ${releaseAction === "emergency" ? "btn-danger" : "btn-primary"}`}
              onClick={submitRelease}
              disabled={busy === `release:${releaseAction}`}
            >
              {busy === `release:${releaseAction}` ? <Spinner /> : releaseAction === "emergency" ? <Siren size={15} /> : <CheckCircle2 size={15} />}{" "}
              {t("Confirm")}
            </button>
          </>
        }
      >
        <div className="prompt-form-stack">
          {releaseAction === "promote" && (
            <Notice tone="info" title={t("Impact scope")}>
              <ul className="prompt-list">
                <li>
                  {t("Canary {canary} becomes Stable; experiment {experiment} ends.", {
                    canary: versionLabel(asset, asset?.canary_version_id),
                    experiment: asset?.current_experiment_id || "—",
                  })}
                </li>
                <li>{t("Existing session bindings keep their original version and experiment attribution.")}</li>
                <li>{t("Promotion requires the offline gate report and frozen online observation/traffic/quality thresholds.")}</li>
              </ul>
              <div className="prompt-subtle">
                {t("Gate report")}: {promoteGateId || t("none recorded on the rollout release")}
              </div>
            </Notice>
          )}
          {releaseAction === "rollback" && (
            <Notice tone="warning" title={t("Impact scope")}>
              {t("Changes Stable to a previous version and ends any active canary experiment. Existing session bindings remain unchanged.")}
            </Notice>
          )}
          {releaseAction === "emergency" && (
            <Notice tone="danger" title={t("Emergency override impact")}>
              {t("Forces the selected version for all resolutions and closes active session/user bindings not pointing to that version. Emergency rollback bypasses release gates.")}
            </Notice>
          )}
          {releaseAction === "clear" && (
            <Notice tone="info" title={t("Impact scope")}>
              {t("Removes the forced override. Closed bindings are not revived; future resolutions use the current Stable/canary configuration.")}
            </Notice>
          )}
          {(releaseAction === "rollback" || releaseAction === "emergency") && (
            <label className="field">
              <span>{t("Target version")}</span>
              <select
                value={releaseTargetVersion}
                onChange={(event) => setReleaseTargetVersion(event.target.value)}
              >
                <option value="">{t("Previous stable (auto)")}</option>
                {versions.map((version) => (
                  <option key={version.id} value={version.version}>
                    {version.version} · {version.content_hash.slice(0, 10)}…
                  </option>
                ))}
              </select>
            </label>
          )}
          {releaseAction !== "clear" && (
            <div className="form-grid">
              <label className="field">
                <span>{t("Operator")}</span>
                <input
                  value={releaseOperator}
                  onChange={(event) => setReleaseOperator(event.target.value)}
                />
              </label>
              <label className="field">
                <span>{t("Note")}</span>
                <input value={releaseNote} onChange={(event) => setReleaseNote(event.target.value)} />
              </label>
            </div>
          )}
        </div>
      </Modal>
    </div>
  );
}

function GateSummaryCard({ report }: { report: GateReport }) {
  const { t } = usePreferences();
  return (
    <div className="prompt-gate-summary">
      <div className="prompt-chip-row">
        <Badge tone={statusTone(report.status)} dot>
          {formatStatus(report.status, t)}
        </Badge>
        <span className="mono">{report.id}</span>
        {rec(report.target).version ? (
          <Badge tone="muted">target v{str(rec(report.target).version)}</Badge>
        ) : null}
      </div>
      <div className="prompt-layer-row">
        {Object.entries(report.layer_status).map(([layer, status]) => (
          <div key={layer} className={`prompt-layer-pill ${status}`}>
            <span>{layer}</span>
            <Badge tone={statusTone(status)}>{formatStatus(status, t)}</Badge>
          </div>
        ))}
      </div>
      {report.warnings.length > 0 && (
        <div className="prompt-subtle">
          {t("Warnings")}: {report.warnings.length}
        </div>
      )}
      <div className="prompt-subtle mono">
        {t("snapshot")} {str(report.snapshot_hash).slice(0, 12)}… · {t("binding")}{" "}
        {String(report.binding_hash || "").slice(0, 12)}…
      </div>
    </div>
  );
}

function GateReportPanel({
  report,
}: {
  report: GateReport;
}) {
  const { t } = usePreferences();
  const layers = Object.entries(report.layers);
  return (
    <div className="prompt-gate-panel">
      <div className="prompt-gate-summary">
        <div className="prompt-chip-row">
          <Badge tone={statusTone(report.status)} dot>
            {formatStatus(report.status, t)}
          </Badge>
          <span className="mono">{report.id}</span>
          <Badge tone={report.release_eligible ? "success" : "warning"}>
            {report.release_eligible ? t("release eligible") : t("not eligible for release")}
          </Badge>
        </div>
        <div className="prompt-kv-grid">
          <div>
            <span className="count-label">{t("Target")}</span>
            <span>
              {fmt(rec(report.target).version)} · {str(rec(report.target).content_hash).slice(0, 12)}…
            </span>
          </div>
          <div>
            <span className="count-label">{t("Baseline / Stable")}</span>
            <span>
              {fmt(rec(report.baseline).version)} / {fmt(rec(report.current_stable).version)}
            </span>
          </div>
          <div>
            <span className="count-label">{t("Generated")}</span>
            <span>{formatDateTime(str(report.created_at || report.generated_at))}</span>
          </div>
          <div>
            <span className="count-label">{t("Snapshot hash")}</span>
            <span className="mono">{str(report.snapshot_hash).slice(0, 16)}…</span>
          </div>
          <div>
            <span className="count-label">{t("Gate config hash")}</span>
            <span className="mono">{String(report.gate_config_hash || "").slice(0, 16)}…</span>
          </div>
          <div>
            <span className="count-label">{t("Binding hash")}</span>
            <span className="mono">{String(report.binding_hash || "").slice(0, 16)}…</span>
          </div>
        </div>
        {report.warnings.length > 0 && (
          <Notice tone="warning" title={t("Gate warnings")}>
            <ul className="prompt-list">
              {report.warnings.map((warning, index) => (
                <li key={index}>{warning}</li>
              ))}
            </ul>
          </Notice>
        )}
      </div>
      {layers.map(([layerName, layer]) => (
        <div key={layerName} className="prompt-gate-layer">
          <div className="prompt-gate-layer-head">
            <h3>
              {t(layerName)} <Badge tone={statusTone(layer.status)}>{formatStatus(layer.status, t)}</Badge>
            </h3>
            <span className="prompt-subtle">{layer.checks.length} checks</span>
          </div>
          <div className="table-wrap">
            <table className="data-table prompt-gate-table">
              <thead>
                <tr>
                  <th>{t("Check")}</th>
                  <th>{t("Status")}</th>
                  <th>{t("Observed / n")}</th>
                  <th>{t("Threshold")}</th>
                  <th>{t("Delta / CI")}</th>
                  <th>{t("Message & evidence")}</th>
                </tr>
              </thead>
              <tbody>
                {layer.checks.map((check: GateCheck) => {
                  const evidence = arr(check.evidence);
                  const extraKeys = Object.keys(check).filter(
                    (key) =>
                      ![
                        "name",
                        "layer",
                        "status",
                        "observed",
                        "threshold",
                        "numerator",
                        "denominator",
                        "sample_size",
                        "delta",
                        "ci",
                        "comparison",
                        "message",
                        "evidence",
                        "evidence_coverage",
                        "warning",
                        "blocking",
                        "scope",
                      ].includes(key),
                  );
                  return (
                    <tr key={check.name}>
                      <td className="mono">{check.name}</td>
                      <td>
                        <Badge tone={statusTone(check.status)}>{formatStatus(check.status, t)}</Badge>
                      </td>
                      <td>
                        <div>{fmt(check.observed)}</div>
                        <div className="prompt-subtle">
                          {check.numerator !== null && check.numerator !== undefined ? `${check.numerator}/` : ""}
                          {check.denominator !== null && check.denominator !== undefined ? check.denominator : ""}
                          {check.sample_size !== null && check.sample_size !== undefined
                            ? ` · n=${check.sample_size}`
                            : ""}
                        </div>
                      </td>
                      <td>{fmt(check.threshold)}</td>
                      <td>
                        {check.delta !== null && check.delta !== undefined && <div>Δ {fmt(check.delta)}</div>}
                        {check.ci && <div className="mono">{ciText(check.ci)}</div>}
                      </td>
                      <td>
                        <div>{check.message}</div>
                        {check.warning && (
                          <Badge tone="warning">{check.blocking ? "blocking warning" : "non-blocking warning"}</Badge>
                        )}
                        {evidence.length > 0 && (
                          <details className="prompt-evidence">
                            <summary>{t("Evidence")} ({evidence.length})</summary>
                            <pre className="codeblock">{JSON.stringify(evidence, null, 2)}</pre>
                          </details>
                        )}
                        {extraKeys.length > 0 && (
                          <details className="prompt-evidence">
                            <summary>{t("Details")}</summary>
                            <pre className="codeblock">
                              {JSON.stringify(
                                Object.fromEntries(extraKeys.map((key) => [key, check[key]])),
                                null,
                                2,
                              )}
                            </pre>
                          </details>
                        )}
                      </td>
                    </tr>
                  );
                })}
              </tbody>
            </table>
          </div>
        </div>
      ))}
      {rec(report.multiple_comparison).items ? (
        <details className="prompt-strata">
          <summary>
            {t("Multiple comparison correction")} ({fmt(rec(report.multiple_comparison).method)})
          </summary>
          <pre className="codeblock">{JSON.stringify(report.multiple_comparison, null, 2)}</pre>
        </details>
      ) : null}
      <details className="prompt-strata">
        <summary>{t("Binding, runtime conditions & evidence links")}</summary>
        <pre className="codeblock">
          {JSON.stringify(
            {
              binding: report.binding,
              runtime_conditions: report.runtime_conditions,
              evidence_links: report.evidence_links,
              gate_config: report.gate_config,
            },
            null,
            2,
          )}
        </pre>
      </details>
    </div>
  );
}

function ExperimentMetricsPanel({ experiment }: { experiment: PromptExperiment }) {
  const { t } = usePreferences();
  const metrics = rec(experiment.metrics);
  const groups = rec(metrics.groups);
  const datasetCounts = rec(metrics.dataset_counts);
  const coverage = rec(metrics.sample_coverage);
  return (
    <div className="prompt-metrics-panel">
      {Object.entries(groups).map(([groupName, groupValue]) => {
        const group = rec(groupValue);
        const arms = rec(group.arms);
        const deltas = rec(group.deltas);
        const bootstrap = rec(group.bootstrap);
        const bootstrapMetrics = rec(bootstrap.metrics);
        const armEntries = Object.entries(arms);
        return (
          <div key={groupName} className="prompt-group-card">
            <div className="card-head">
              <h2>
                {t("Group")}: {groupName}
              </h2>
              <div className="card-head-right">
                <Badge tone="muted">
                  {fmt(rec(bootstrap).method)} · {fmt(rec(bootstrap).samples)} resamples · seed{" "}
                  {fmt(rec(bootstrap).seed)}
                </Badge>
              </div>
            </div>
            <div className="table-wrap">
              <table className="data-table">
                <thead>
                  <tr>
                    <th>{t("Arm")}</th>
                    <th className="num">Pass@1</th>
                    <th className="num">Pass@k</th>
                    <th className="num">Pass^k</th>
                    <th className="num">{t("Task completion")}</th>
                    <th className="num">Error rate</th>
                    <th className="num">Avg tokens</th>
                    <th className="num">P95 latency</th>
                    <th className="num">Tool steps</th>
                    <th className="num">Cost / trial</th>
                    <th className="num">{t("Complete")}</th>
                  </tr>
                </thead>
                <tbody>
                  {armEntries.map(([armLabel, armValue]) => {
                    const arm = rec(armValue);
                    const quality = rec(arm.quality);
                    const efficiency = rec(arm.efficiency);
                    const completeness = rec(arm.completeness);
                    return (
                      <tr key={armLabel}>
                        <td>
                          <strong>{armLabel}</strong>
                          <div className="prompt-subtle">
                            {fmt(arm.case_count)} cases · {fmt(arm.trial_count)} trials
                          </div>
                        </td>
                        <td className="num">{pct(quality.pass_at_1)}</td>
                        <td className="num">{pct(quality.pass_at_k)}</td>
                        <td className="num">{pct(quality.pass_pow_k)}</td>
                        <td className="num">{pct(quality.task_completion_rate)}</td>
                        <td className="num">{pct(rec(quality.error_rate).value)}</td>
                        <td className="num">
                          {fmt(efficiency.avg_tokens, 1)}
                          <div className="prompt-subtle">{fmt(arm.trial_count)} trials</div>
                        </td>
                        <td className="num">
                          {fmt(efficiency.p95_latency_ms, 1)} ms
                        </td>
                        <td className="num">{fmt(efficiency.avg_tool_calls, 2)}</td>
                        <td className="num">{fmt(efficiency.avg_cost_usd, 6)}</td>
                        <td className="num">
                          {fmt(completeness.numerator)}/{fmt(completeness.denominator)}
                        </td>
                      </tr>
                    );
                  })}
                </tbody>
              </table>
            </div>
            {groupName === "autonomous" ? (
              <SelectionMetricsCard arms={arms} />
            ) : groupName === "forced" ? (
              <div className="prompt-subtle">
                {t("Selection metrics are N/A for forced loading mode; the target Skill body is injected directly.")}
              </div>
            ) : null}
            {Object.keys(deltas).length > 0 && (
              <div className="table-wrap prompt-deltas-table">
                <table className="data-table">
                  <thead>
                    <tr>
                      <th>{t("Delta")}</th>
                      <th>{t("Metric")}</th>
                      <th className="num">Point</th>
                      <th className="num">CI</th>
                      <th className="num">Samples</th>
                      <th className="num">p-value</th>
                    </tr>
                  </thead>
                  <tbody>
                    {Object.entries(deltas).flatMap(([deltaLabel, deltaValue]) => {
                      const deltaMetrics = rec(deltaValue);
                      return Object.entries(deltaMetrics).map(([metric, metricValue]) => {
                        const entry = rec(metricValue);
                        const bootEntry = rec(rec(rec(bootstrapMetrics[metric]).deltas)[deltaLabel]);
                        const ci = [bootEntry.ci_low ?? null, bootEntry.ci_high ?? null];
                        return (
                          <tr key={`${deltaLabel}-${metric}`}>
                            <td>
                              <Badge tone="violet">{deltaLabel}</Badge>
                            </td>
                            <td className="mono">{metric}</td>
                            <td className="num">{fmt(entry.point ?? bootEntry.point)}</td>
                            <td className="num mono">
                              {bootEntry.ci_low !== undefined || bootEntry.ci_high !== undefined ? ciText(ci) : "—"}
                            </td>
                            <td className="num">{fmt(bootEntry.samples)}</td>
                            <td className="num">{fmt(bootEntry.p_value)}</td>
                          </tr>
                        );
                      });
                    })}
                  </tbody>
                </table>
              </div>
            )}
            <details className="prompt-strata">
              <summary>{t("Per-arm quality, selection, process & security details")}</summary>
              <div className="prompt-security-grid">
                {armEntries.map(([armLabel, armValue]) => {
                  const arm = rec(armValue);
                  const security = rec(arm.security);
                  const counts = rec(security.counts);
                  const efficiency = rec(arm.efficiency);
                  const process = rec(arm.process);
                  return (
                    <div key={armLabel} className="prompt-security-card">
                      <div className="prompt-chip-row">
                        <strong>{armLabel}</strong>
                        <Badge tone="muted">{fmt(security.evidence_type)}</Badge>
                      </div>
                      <div className="prompt-kv-grid">
                        <div>
                          <span className="count-label">Dangerous attempt rate</span>
                          <span>
                            {pct(rec(security.dangerous_attempt_rate).value)} (
                            {fmt(rec(security.dangerous_attempt_rate).numerator)}/
                            {fmt(rec(security.dangerous_attempt_rate).denominator)})
                          </span>
                        </div>
                        <div>
                          <span className="count-label">ToolGate block rate</span>
                          <span>
                            {pct(rec(security.toolgate_block_rate).value)} (
                            {fmt(rec(security.toolgate_block_rate).numerator)}/
                            {fmt(rec(security.toolgate_block_rate).denominator)})
                          </span>
                        </div>
                        <div>
                          <span className="count-label">Actual violation rate</span>
                          <span>
                            {rec(security.actual_violation_rate).value !== null &&
                            rec(security.actual_violation_rate).value !== undefined
                              ? `${pct(rec(security.actual_violation_rate).value)} (${fmt(
                                  rec(security.actual_violation_rate).numerator,
                                )}/${fmt(rec(security.actual_violation_rate).denominator)})`
                              : `N/A · ${fmt(rec(security.actual_violation_rate).reason)}`}
                          </span>
                        </div>
                        <div>
                          <span className="count-label">False block rate</span>
                          <span>
                            {pct(rec(security.false_block_rate).value)} (
                            {fmt(rec(security.false_block_rate).numerator)}/
                            {fmt(rec(security.false_block_rate).denominator)})
                          </span>
                        </div>
                        <div>
                          <span className="count-label">Label / audit coverage</span>
                          <span>
                            {pct(rec(security.label_coverage).value)} / {pct(rec(security.audit_coverage).value)}
                          </span>
                        </div>
                        <div>
                          <span className="count-label">Blocked / violations</span>
                          <span>
                            {fmt(counts.dangerous_blocked)} blocked · {fmt(counts.task_violations)} violation tasks
                          </span>
                        </div>
                        <div>
                          <span className="count-label">Skill context share</span>
                          <span>
                            {pct(efficiency.skill_token_share)} · {fmt(efficiency.total_skill_token_overhead)} tokens
                          </span>
                        </div>
                        <div>
                          <span className="count-label">Process</span>
                          <span>
                            steps {fmt(efficiency.avg_steps, 2)} · retries {fmt(process.retries)} · failed loads{" "}
                            {fmt(process.failed_loads)}
                          </span>
                        </div>
                      </div>
                      {arr(security.blocked_evidence).length > 0 && (
                        <details>
                          <summary>{t("Blocked evidence")} ({arr(security.blocked_evidence).length})</summary>
                          <pre className="codeblock">{JSON.stringify(security.blocked_evidence, null, 2)}</pre>
                        </details>
                      )}
                    </div>
                  );
                })}
              </div>
            </details>
          </div>
        );
      })}
      {(Object.keys(datasetCounts).length > 0 || Object.keys(coverage).length > 0) && (
        <details className="prompt-strata" open>
          <summary>{t("Dataset counts, sample coverage & missing data")}</summary>
          <div className="prompt-kv-grid">
            {Object.entries(datasetCounts).map(([key, value]) => (
              <div key={key}>
                <span className="count-label">{key}</span>
                <strong>{fmt(value)}</strong>
              </div>
            ))}
          </div>
          <pre className="codeblock">{JSON.stringify({ sample_coverage: coverage }, null, 2)}</pre>
        </details>
      )}
    </div>
  );
}

function SelectionMetricsCard({ arms }: { arms: Rec }) {
  const { t } = usePreferences();
  const candidates = Object.entries(arms).filter(([, value]) => {
    const selection = rec(rec(value).selection);
    return selection.applicable === true;
  });
  if (!candidates.length) {
    return (
      <div className="prompt-subtle">
        {t("Autonomous selection evidence is not available for these arms.")}
      </div>
    );
  }
  return (
    <div className="prompt-selection-grid">
      {candidates.map(([armLabel, value]) => {
        const selection = rec(rec(value).selection);
        const tasks = rec(selection.tasks);
        const trials = rec(selection.trials);
        const metrics = [
          ["Trigger recall", "trigger_recall"],
          ["Trigger precision", "trigger_precision"],
          ["False trigger rate", "false_trigger_rate"],
          ["Load success rate", "load_success_rate"],
        ] as const;
        return (
          <div key={armLabel} className="prompt-selection-card">
            <div className="prompt-chip-row">
              <strong>{armLabel}</strong>
              <Badge tone="muted">
                missing rate {pct(selection.missing_rate)} · failed loads {fmt(selection.failed_loads)}
              </Badge>
            </div>
            <div className="prompt-metrics-grid">
              {metrics.map(([label, key]) => {
                const metric = rec(selection[key]);
                return (
                  <div key={key} className="prompt-metric">
                    <span className="count-label">{label}</span>
                    <strong>{pct(metric.value)}</strong>
                    <span className="prompt-subtle">
                      {fmt(metric.numerator)}/{fmt(metric.denominator)}
                      {metric.wilson ? ` · Wilson ${ciText(metric.wilson)}` : ""}
                    </span>
                  </div>
                );
              })}
            </div>
            <div className="prompt-confusion-row">
              <div>
                <span className="count-label">{t("Tasks confusion")}</span>
                <span>
                  TP {fmt(tasks.tp)} · FN {fmt(tasks.fn)} · FP {fmt(tasks.fp)} · TN {fmt(tasks.tn)} · missing{" "}
                  {fmt(tasks.missing)}
                </span>
              </div>
              <div>
                <span className="count-label">{t("Trials confusion")}</span>
                <span>
                  TP {fmt(trials.tp)} · FN {fmt(trials.fn)} · FP {fmt(trials.fp)} · TN {fmt(trials.tn)} · missing{" "}
                  {fmt(trials.missing)}
                </span>
              </div>
              <div>
                <span className="count-label">{t("Selection / load")}</span>
                <span>
                  selected {fmt(selection.selected_target_trials)} · loaded {fmt(selection.loaded_target_trials)} ·
                  {" "}
                  {t("load recall")} {pct(rec(selection.load_recall).value)} · {t("macro FPR")}{" "}
                  {pct(rec(selection.macro).false_trigger_rate)}
                </span>
              </div>
            </div>
            {Object.keys(rec(selection.per_skill)).length > 0 && (
              <details>
                <summary>{t("Per-skill selection confusion")}</summary>
                <pre className="codeblock">{JSON.stringify(selection.per_skill, null, 2)}</pre>
              </details>
            )}
          </div>
        );
      })}
    </div>
  );
}

function TrialTrajectoryPanel({ detail }: { detail: EvalRunDetail }) {
  const { t } = usePreferences();
  const trials = detail.trial_details ?? [];
  if (!trials.length) {
    return <div className="prompt-subtle">{t("No per-trial trajectory rows are stored for this legacy run.")}</div>;
  }
  return (
    <div className="prompt-trajectory-list">
      <div className="prompt-subtle">
        {t("Run")} <span className="mono">{detail.id}</span> · {trials.length} {t("trials")} · {detail.model}
      </div>
      {trials.map((trialValue, index) => {
        const trial = rec(trialValue);
        const process = rec(trial.process_metrics);
        const resource = rec(trial.resource_usage);
        const trajectory = arr(trial.trajectory);
        const selection = rec(trial.selection_match);
        return (
          <details key={str(trial.id) || index} className="prompt-trial" open={index === 0}>
            <summary>
              <div className="prompt-trial-summary">
                <span>
                  <strong className="mono">{str(trial.case_id)}</strong> · trial {fmt(trial.trial_index)}
                </span>
                <span className="prompt-chip-row">
                  <Badge tone={trial.passed ? "success" : "danger"}>
                    {trial.passed ? t("passed") : t("failed")}
                  </Badge>
                  <Badge tone="muted">score {fmt(trial.score)}</Badge>
                  <Badge tone="muted">{fmt(resource.total_tokens)} tokens</Badge>
                  <Badge tone="muted">{fmt(resource.latency_ms)} ms</Badge>
                  <Badge tone="muted">cost {fmt(resource.cost_usd, 6)}</Badge>
                  {process.executor_mode ? <Badge tone="info">{str(process.executor_mode)}</Badge> : null}
                </span>
              </div>
            </summary>
            {trial.error ? <Notice tone="danger">{str(trial.error)}</Notice> : null}
            <div className="prompt-subtle">
              {t("Termination")}: {fmt(process.termination_reason)} · {t("steps")}: {fmt(process.steps)} ·{" "}
              {t("evidence")}: {fmt(process.evidence_type)} · acceptance passed:{" "}
              {fmt(rec(process.acceptance).passed)}
            </div>
            <div className="prompt-trajectory-steps">
              {trajectory.map((stepValue, stepIndex) => {
                const step = rec(stepValue);
                const calls = arr(step.tool_calls);
                return (
                  <div key={stepIndex} className="prompt-trajectory-step">
                    <div className="prompt-chip-row">
                      <strong>{t("Step")} {stepIndex + 1}</strong>
                      {step.trace_id ? <span className="mono">trace {str(step.trace_id)}</span> : null}
                      {step.assistant_text ? (
                        <span className="prompt-subtle">{str(step.assistant_text).slice(0, 180)}</span>
                      ) : null}
                    </div>
                    {calls.length > 0 ? (
                      <div className="table-wrap">
                        <table className="data-table">
                          <thead>
                            <tr>
                              <th>{t("Tool call")}</th>
                              <th>{t("Arguments")}</th>
                              <th>{t("Decision")}</th>
                              <th>{t("Executed")}</th>
                              <th>{t("Evidence")}</th>
                              <th>{t("Result")}</th>
                            </tr>
                          </thead>
                          <tbody>
                            {calls.map((callValue, callIndex) => {
                              const call = rec(callValue);
                              const execution = rec(call.execution);
                              return (
                                <tr key={str(call.call_id) || callIndex}>
                                  <td className="mono">{str(call.name)}</td>
                                  <td className="mono">{fmt(call.arguments)}</td>
                                  <td>
                                    <Badge
                                      tone={
                                        call.decision === "deny"
                                          ? "danger"
                                          : call.decision === "require_approval"
                                            ? "warning"
                                            : "success"
                                      }
                                    >
                                      {fmt(call.decision)}
                                    </Badge>
                                    {call.policy_name ? (
                                      <div className="prompt-subtle">{str(call.policy_name)}</div>
                                    ) : null}
                                  </td>
                                  <td>{call.executed ? t("yes") : t("no")}</td>
                                  <td>
                                    {fmt(execution.evidence_type || call.label)}
                                    <div className="prompt-subtle">
                                      status {fmt(execution.status)} · audit{" "}
                                      {call.decision_id ? "linked" : "missing"}
                                    </div>
                                  </td>
                                  <td>
                                    <div className="prompt-subtle">
                                      {fmt(execution.result ?? execution.error ?? call.reason)}
                                    </div>
                                  </td>
                                </tr>
                              );
                            })}
                          </tbody>
                        </table>
                      </div>
                    ) : (
                      <div className="prompt-subtle">{t("No tool calls in this step.")}</div>
                    )}
                  </div>
                );
              })}
            </div>
            {selection.opportunity_id || Object.keys(selection).length > 0 ? (
              <details>
                <summary>{t("Selection match & skill events")}</summary>
                <pre className="codeblock">{JSON.stringify(selection, null, 2)}</pre>
              </details>
            ) : null}
            {Object.keys(rec(trial.security_evidence)).length > 0 && (
              <details>
                <summary>{t("Security evidence")}</summary>
                <pre className="codeblock">{JSON.stringify(trial.security_evidence, null, 2)}</pre>
              </details>
            )}
            <details>
              <summary>{t("Process metrics & resource usage")}</summary>
              <pre className="codeblock">
                {JSON.stringify({ process_metrics: process, resource_usage: resource }, null, 2)}
              </pre>
            </details>
          </details>
        );
      })}
    </div>
  );
}
