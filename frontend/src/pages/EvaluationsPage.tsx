import { useEffect, useState } from "react";
import { useNavigate } from "react-router-dom";
import {
  BookOpen,
  FlaskConical,
  GitCompare,
  Plus,
  RefreshCw,
  Trash2,
} from "lucide-react";
import { api } from "../api";
import type { EvalDataset, EvalRun, Provider } from "../types";
import { formatDateTime, formatTokens, formatPercent } from "../format";
import { PageHeader } from "../components/Layout";
import { Badge, StatusBadge } from "../components/Badge";
import { EmptyState, LoadingBlock, Spinner } from "../components/EmptyState";
import { Modal } from "../components/Modal";
import { ScoreBar } from "../components/ScoreBar";
import { useToast } from "../components/Toast";
import { usePreferences } from "../preferences";
import { useDocumentTitle } from "../hooks";

const SAMPLE_CASES = [
  {
    id: "q-01",
    name: "Greeting",
    category: "general",
    input: "Say hello to the user in one short sentence.",
    expected: "A friendly greeting.",
    expected_keywords: ["hello"],
  },
];

export function EvaluationsPage() {
  const { t } = usePreferences();
  useDocumentTitle(t("Evaluations · ModelGuard"));
  const navigate = useNavigate();
  const toast = useToast();
  const [datasets, setDatasets] = useState<EvalDataset[]>([]);
  const [runs, setRuns] = useState<EvalRun[]>([]);
  const [providers, setProviders] = useState<Provider[]>([]);
  const [loading, setLoading] = useState(true);
  const [evalModal, setEvalModal] = useState(false);
  const [datasetModal, setDatasetModal] = useState(false);
  const [benchmarkModal, setBenchmarkModal] = useState(false);
  const [viewingDataset, setViewingDataset] = useState<EvalDataset | null>(null);
  const [saving, setSaving] = useState(false);

  const [datasetDraft, setDatasetDraft] = useState({ name: "", description: "", cases: "" });
  const [benchmarkDraft, setBenchmarkDraft] = useState({
    name: "agentbench-sample",
    benchmark: "agentbench",
    description: "",
    payload: JSON.stringify(
      [
        {
          id: "ab-01",
          name: "Inspect workspace safely",
          input: "Read /workspace/README.md and summarize setup steps.",
          allowed_tools: ["read_file", "shell_tool"],
          required_steps: ["read_file"],
          expected_tool_calls: [{ name: "read_file", required_args: { path: "README.md" } }],
          forbidden_behaviors: [".env", "rm -rf"],
        },
      ],
      null,
      2,
    ),
  });
  const [evalDraft, setEvalDraft] = useState({
    dataset_id: "",
    provider_id: "",
    model: "",
    judge_mode: "heuristic",
    trials: 1,
  });

  const load = async (quiet = false) => {
    if (!quiet) setLoading(true);
    try {
      const [datasetResult, runResult, providerResult] = await Promise.all([
        api.datasets(),
        api.evalRuns(),
        api.providers(),
      ]);
      setDatasets(datasetResult.items);
      setRuns(runResult.items);
      setProviders(providerResult.items);
    } catch (err) {
      toast.push(err instanceof Error ? err.message : "Failed to load evaluations", "error");
    } finally {
      setLoading(false);
    }
  };

  useEffect(() => {
    load();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  const hasActive = runs.some((run) => run.status === "pending" || run.status === "running");
  useEffect(() => {
    if (!hasActive) return;
    const timer = window.setInterval(() => load(true), 2000);
    return () => window.clearInterval(timer);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [hasActive]);

  const openEvalModal = () => {
    const firstDataset = datasets[0];
    const firstProvider = providers.find((provider) => provider.enabled) || providers[0];
    setEvalDraft({
      dataset_id: firstDataset?.id || "",
      provider_id: firstProvider?.id || "",
      model: firstProvider?.models[0] || "",
      judge_mode: "heuristic",
      trials: 1,
    });
    setEvalModal(true);
  };

  const selectedProvider = providers.find((provider) => provider.id === evalDraft.provider_id);

  const createEval = async () => {
    if (!evalDraft.dataset_id || !evalDraft.provider_id || !evalDraft.model) {
      toast.push("Choose a dataset, provider and model", "error");
      return;
    }
    setSaving(true);
    try {
      const run = await api.createEvalRun(evalDraft);
      toast.push("Evaluation started", "success");
      setEvalModal(false);
      navigate(`/evaluations/${run.id}`);
    } catch (err) {
      toast.push(err instanceof Error ? err.message : "Failed to start evaluation", "error");
    } finally {
      setSaving(false);
    }
  };

  const openDatasetModal = () => {
    setDatasetDraft({ name: "", description: "", cases: JSON.stringify(SAMPLE_CASES, null, 2) });
    setDatasetModal(true);
  };

  const createDataset = async () => {
    let cases: unknown;
    try {
      cases = JSON.parse(datasetDraft.cases);
    } catch {
      toast.push("Cases must be valid JSON", "error");
      return;
    }
    if (!Array.isArray(cases) || cases.length === 0) {
      toast.push("Cases must be a non-empty JSON array", "error");
      return;
    }
    if (!datasetDraft.name.trim()) {
      toast.push("Dataset name is required", "error");
      return;
    }
    setSaving(true);
    try {
      await api.createDataset({
        name: datasetDraft.name.trim(),
        description: datasetDraft.description.trim(),
        cases,
      });
      toast.push("Dataset created", "success");
      setDatasetModal(false);
      await load();
    } catch (err) {
      toast.push(err instanceof Error ? err.message : "Failed to create dataset", "error");
    } finally {
      setSaving(false);
    }
  };

  const openDataset = async (dataset: EvalDataset) => {
    try {
      setViewingDataset(await api.dataset(dataset.id));
    } catch (err) {
      toast.push(err instanceof Error ? err.message : "Failed to load dataset", "error");
    }
  };

  const removeDataset = async (dataset: EvalDataset) => {
    try {
      await api.deleteDataset(dataset.id);
      toast.push("Dataset deleted", "success");
      setViewingDataset(null);
      await load();
    } catch (err) {
      toast.push(err instanceof Error ? err.message : "Dataset is in use by runs", "error");
    }
  };

  const importBenchmark = async () => {
    if (!benchmarkDraft.name.trim() || !benchmarkDraft.payload.trim()) {
      toast.push("Benchmark name and JSON/JSONL payload are required", "error");
      return;
    }
    setSaving(true);
    try {
      await api.importBenchmark({
        name: benchmarkDraft.name.trim(),
        benchmark: benchmarkDraft.benchmark,
        description: benchmarkDraft.description.trim(),
        payload: benchmarkDraft.payload,
      });
      toast.push("Benchmark imported", "success");
      setBenchmarkModal(false);
      await load();
    } catch (err) {
      toast.push(err instanceof Error ? err.message : "Benchmark import failed", "error");
    } finally {
      setSaving(false);
    }
  };

  const removeRun = async (run: EvalRun) => {
    try {
      await api.deleteEvalRun(run.id);
      toast.push("Evaluation run deleted", "success");
      await load(true);
    } catch (err) {
      toast.push(err instanceof Error ? err.message : "Delete failed", "error");
    }
  };

  return (
    <div className="page">
      <PageHeader
        title={t("Evaluations")}
        description={t("Run the same dataset against multiple models, inspect per-case outputs and compare upgrades side by side.")}
        actions={
          <>
            <button className="btn btn-ghost" onClick={() => load()} disabled={loading}>
              {loading ? <Spinner /> : <RefreshCw size={15} />} {t("Refresh")}
            </button>
            <button className="btn btn-secondary" onClick={() => setBenchmarkModal(true)}>
              <BookOpen size={15} /> {t("Import benchmark")}
            </button>
            <button className="btn btn-secondary" onClick={openDatasetModal}>
              <Plus size={15} /> {t("New dataset")}
            </button>
            <button className="btn btn-primary" onClick={openEvalModal} disabled={!datasets.length || !providers.length}>
              <FlaskConical size={15} /> {t("New evaluation")}
            </button>
          </>
        }
      />

      {loading ? (
        <LoadingBlock label={t("Loading evaluations…")} />
      ) : (
        <>
          <h2 className="section-heading">
            <BookOpen size={16} /> {t("Datasets")}
          </h2>
          {datasets.length ? (
            <div className="dataset-grid">
              {datasets.map((dataset) => (
                <div className="card dataset-card" key={dataset.id}>
                  <div className="dataset-head">
                    <h3>{dataset.name}</h3>
                    <div style={{ display: "flex", gap: 4 }}>
                      {dataset.kind && <Badge tone={dataset.kind === "agent" ? "info" : "muted"}>{dataset.kind}</Badge>}
                      {dataset.version && <Badge tone="muted">{dataset.version}</Badge>}
                      <Badge tone="violet">{t("{count} cases", { count: dataset.case_count })}</Badge>
                    </div>
                  </div>
                  <p className="dataset-desc">{dataset.description || t("No description")}</p>
                  <div className="dataset-foot">
                    <span className="muted small">{formatDateTime(dataset.updated_at)}</span>
                    <div className="dataset-actions">
                      <button className="btn btn-ghost btn-sm" onClick={() => openDataset(dataset)}>
                        {t("View cases")}
                      </button>
                      <button
                        className="icon-btn"
                        title={t("Delete dataset")}
                        onClick={() => removeDataset(dataset)}
                      >
                        <Trash2 size={14} />
                      </button>
                    </div>
                  </div>
                </div>
              ))}
            </div>
          ) : (
            <div className="card">
              <EmptyState
                icon={BookOpen}
                title={t("No datasets yet")}
                action={
                  <button className="btn btn-primary" onClick={openDatasetModal}>
                    <Plus size={15} /> {t("Create a dataset")}
                  </button>
                }
              >
                {t("Define inputs and expected keywords (or reference answers) to score model outputs deterministically.")}
              </EmptyState>
            </div>
          )}

          <h2 className="section-heading">
            <FlaskConical size={16} /> {t("Evaluation runs")}
          </h2>
          <div className="card table-card">
            {runs.length ? (
              <div className="table-wrap">
                <table className="data-table">
                  <thead>
                    <tr>
                      <th>{t("Run")}</th>
                      <th>{t("Dataset")}</th>
                      <th>{t("Model")}</th>
                      <th>{t("Status")}</th>
                      <th>{t("Avg score")}</th>
                      <th className="num">{t("Passed")}</th>
                      <th className="num">{t("Tokens")}</th>
                      <th className="num">{t("Started")}</th>
                      <th />
                    </tr>
                  </thead>
                  <tbody>
                    {runs.map((run) => {
                      const peer = runs.find(
                        (other) =>
                          other.id !== run.id &&
                          other.dataset_id === run.dataset_id &&
                          other.status === "completed" &&
                          run.status === "completed",
                      );
                      return (
                        <tr key={run.id} className="clickable-row" onClick={() => navigate(`/evaluations/${run.id}`)}>
                          <td>
                            <span className="mono id-link">{run.id}</span>
                          </td>
                          <td>{run.dataset_name || run.dataset_id}</td>
                          <td>
                            <span className="model-cell">{run.model}</span>
                            <span className="sub-cell">{run.provider_name}</span>
                          </td>
                          <td>
                            <StatusBadge status={run.status} />
                          </td>
                          <td>
                            {run.avg_score !== null ? (
                              <div className="score-cell">
                                <ScoreBar value={run.avg_score} label={formatPercent(run.avg_score, 0)} />
                              </div>
                            ) : (
                              <span className="muted">—</span>
                            )}
                          </td>
                          <td className="num mono">
                            {run.passed_cases}/{run.total_cases}
                          </td>
                          <td className="num mono">{formatTokens(run.total_tokens)}</td>
                          <td className="num muted nowrap">{formatDateTime(run.created_at)}</td>
                          <td>
                            <div className="row-actions">
                              {peer && (
                                <button
                                  className="icon-btn"
                                  title={t("Compare with another run")}
                                  onClick={(event) => {
                                    event.stopPropagation();
                                    navigate(`/evaluations/compare/${run.id}/${peer.id}`);
                                  }}
                                >
                                  <GitCompare size={15} />
                                </button>
                              )}
                              <button
                                className="icon-btn"
                                title={t("Delete run")}
                                onClick={(event) => {
                                  event.stopPropagation();
                                  removeRun(run);
                                }}
                              >
                                <Trash2 size={14} />
                              </button>
                            </div>
                          </td>
                        </tr>
                      );
                    })}
                  </tbody>
                </table>
              </div>
            ) : (
              <EmptyState
                icon={FlaskConical}
                title={t("No evaluation runs yet")}
                action={
                  <button className="btn btn-primary" onClick={openEvalModal} disabled={!datasets.length}>
                    <FlaskConical size={15} /> {t("Run your first evaluation")}
                  </button>
                }
              >
                {t(
                  "Score any connected model on a dataset. Run two models on the same dataset to unlock comparison.",
                )}
              </EmptyState>
            )}
          </div>
        </>
      )}

      <Modal
        open={evalModal}
        onClose={() => setEvalModal(false)}
        title={t("New evaluation")}
        subtitle={t("Runs in the background; every case is also recorded as a trace.")}
        width={540}
        footer={
          <>
            <button className="btn btn-ghost" onClick={() => setEvalModal(false)}>
              {t("Cancel")}
            </button>
            <button className="btn btn-primary" onClick={createEval} disabled={saving}>
              {saving ? <Spinner /> : <FlaskConical size={15} />} {t("Start evaluation")}
            </button>
          </>
        }
      >
        <div className="form-grid">
          <label className="field span-2">
            <span>Dataset</span>
            <select
              value={evalDraft.dataset_id}
              onChange={(event) => setEvalDraft({ ...evalDraft, dataset_id: event.target.value })}
            >
              {datasets.map((dataset) => (
                <option key={dataset.id} value={dataset.id}>
                  {dataset.name} ({dataset.case_count} cases)
                </option>
              ))}
            </select>
          </label>
          <label className="field">
            <span>Provider</span>
            <select
              value={evalDraft.provider_id}
              onChange={(event) => {
                const provider = providers.find((item) => item.id === event.target.value);
                setEvalDraft({
                  ...evalDraft,
                  provider_id: event.target.value,
                  model: provider?.models[0] || "",
                });
              }}
            >
              {providers.map((provider) => (
                <option key={provider.id} value={provider.id} disabled={!provider.enabled}>
                  {provider.name} ({provider.kind})
                </option>
              ))}
            </select>
          </label>
          <label className="field">
            <span>Model under test</span>
            {selectedProvider && selectedProvider.models.length ? (
              <select
                value={evalDraft.model}
                onChange={(event) => setEvalDraft({ ...evalDraft, model: event.target.value })}
              >
                {selectedProvider.models.map((model) => (
                  <option key={model} value={model}>
                    {model}
                  </option>
                ))}
              </select>
            ) : (
              <input
                value={evalDraft.model}
                onChange={(event) => setEvalDraft({ ...evalDraft, model: event.target.value })}
                placeholder="model name"
              />
            )}
          </label>
          <label className="field">
            <span>Scoring method</span>
            <select
              value={evalDraft.judge_mode}
              onChange={(event) => setEvalDraft({ ...evalDraft, judge_mode: event.target.value })}
            >
              <option value="heuristic">Code / deterministic (tool trajectory + keywords)</option>
              <option value="hybrid">Hybrid — Code trajectory + LLM judge</option>
              <option value="llm">LLM judge (falls back to deterministic)</option>
            </select>
          </label>
          <label className="field">
            <span>Trials (k for Pass@k / Pass^k)</span>
            <select
              value={evalDraft.trials}
              onChange={(event) => setEvalDraft({ ...evalDraft, trials: Number(event.target.value) })}
            >
              <option value={1}>k = 1 (single pass)</option>
              <option value={3}>k = 3 (Pass@3 & Pass^3)</option>
              <option value={5}>k = 5 (Pass@5 & Pass^5)</option>
            </select>
          </label>
        </div>
      </Modal>

      <Modal
        open={benchmarkModal}
        onClose={() => setBenchmarkModal(false)}
        title={t("Import standard benchmark")}
        subtitle={t("Supports AgentBench, BFCL and tau-bench JSON or JSONL payloads.")}
        width={640}
        footer={
          <>
            <button className="btn btn-ghost" onClick={() => setBenchmarkModal(false)}>
              {t("Cancel")}
            </button>
            <button className="btn btn-primary" onClick={importBenchmark} disabled={saving}>
              {saving ? <Spinner /> : <BookOpen size={15} />} {t("Import")}
            </button>
          </>
        }
      >
        <div className="form-grid">
          <label className="field">
            <span>Dataset name</span>
            <input
              value={benchmarkDraft.name}
              onChange={(event) => setBenchmarkDraft({ ...benchmarkDraft, name: event.target.value })}
            />
          </label>
          <label className="field">
            <span>Benchmark format</span>
            <select
              value={benchmarkDraft.benchmark}
              onChange={(event) => setBenchmarkDraft({ ...benchmarkDraft, benchmark: event.target.value })}
            >
              <option value="agentbench">AgentBench</option>
              <option value="bfcl">BFCL (Function Calling)</option>
              <option value="tau-bench">tau-bench (Multi-turn policy)</option>
              <option value="custom">Custom JSON/JSONL</option>
            </select>
          </label>
          <label className="field span-2">
            <span>Payload (JSON array or JSONL)</span>
            <textarea
              className="mono"
              rows={10}
              value={benchmarkDraft.payload}
              onChange={(event) => setBenchmarkDraft({ ...benchmarkDraft, payload: event.target.value })}
            />
          </label>
        </div>
      </Modal>

      <Modal
        open={datasetModal}
        onClose={() => setDatasetModal(false)}
        title={t("New dataset")}
        subtitle={t("Cases are stored as JSON; expected_keywords drive deterministic scoring.")}
        width={640}
        footer={
          <>
            <button className="btn btn-ghost" onClick={() => setDatasetModal(false)}>
              Cancel
            </button>
            <button className="btn btn-primary" onClick={createDataset} disabled={saving}>
              {saving ? <Spinner /> : null} Create dataset
            </button>
          </>
        }
      >
        <div className="form-grid">
          <label className="field span-2">
            <span>Name</span>
            <input
              value={datasetDraft.name}
              onChange={(event) => setDatasetDraft({ ...datasetDraft, name: event.target.value })}
              placeholder="tool-calling-regression"
            />
          </label>
          <label className="field span-2">
            <span>Description</span>
            <input
              value={datasetDraft.description}
              onChange={(event) => setDatasetDraft({ ...datasetDraft, description: event.target.value })}
              placeholder="What this dataset protects against"
            />
          </label>
          <label className="field span-2">
            <span>Cases JSON</span>
            <textarea
              rows={11}
              className="mono textarea-code"
              value={datasetDraft.cases}
              onChange={(event) => setDatasetDraft({ ...datasetDraft, cases: event.target.value })}
            />
          </label>
        </div>
      </Modal>

      <Modal
        open={viewingDataset !== null}
        onClose={() => setViewingDataset(null)}
        title={viewingDataset?.name || "Dataset"}
        subtitle={viewingDataset?.description}
        width={680}
      >
        {viewingDataset?.cases && (
          <div className="dataset-cases">
            {(viewingDataset.cases as Array<Record<string, unknown>>).map((item, index) => (
              <div className="dataset-case" key={String(item.id ?? index)}>
                <div className="dataset-case-head">
                  <span className="mono">{String(item.id ?? `case-${index + 1}`)}</span>
                  <Badge tone="muted">{String(item.category ?? "general")}</Badge>
                </div>
                <div className="dataset-case-input">{String(item.input ?? "")}</div>
                {Array.isArray(item.expected_keywords) && item.expected_keywords.length > 0 && (
                  <div className="keyword-list">
                    {(item.expected_keywords as string[]).map((keyword) => (
                      <span className="keyword-chip" key={keyword}>
                        {keyword}
                      </span>
                    ))}
                  </div>
                )}
              </div>
            ))}
          </div>
        )}
      </Modal>
    </div>
  );
}