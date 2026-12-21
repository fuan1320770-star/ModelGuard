import { useEffect } from "react";
import { BrowserRouter, Route, Routes, useLocation } from "react-router-dom";
import { Shell } from "./components/Layout";
import { ToastProvider } from "./components/Toast";
import { OverviewPage } from "./pages/OverviewPage";
import { TracesPage } from "./pages/TracesPage";
import { TraceDetailPage } from "./pages/TraceDetailPage";
import { ModelsPage } from "./pages/ModelsPage";
import { EvaluationsPage } from "./pages/EvaluationsPage";
import { EvalRunPage } from "./pages/EvalRunPage";
import { ComparePage } from "./pages/ComparePage";
import { SecurityPage } from "./pages/SecurityPage";
import { ProbeRunPage } from "./pages/ProbeRunPage";
import { AuditPage } from "./pages/AuditPage";
import { AuditSessionPage } from "./pages/AuditSessionPage";
import { SandboxPage } from "./pages/SandboxPage";
import { NotificationsPage } from "./pages/NotificationsPage";
import { IntegrationsPage } from "./pages/IntegrationsPage";
import { ToolGovernancePage } from "./pages/ToolGovernancePage";
import { PromptSkillsPage } from "./pages/PromptSkillsPage";
import { ClosedLoopPage } from "./pages/ClosedLoopPage";
import { KeysPage } from "./pages/KeysPage";
import { UsersPage } from "./pages/UsersPage";
import { NotFoundPage } from "./pages/NotFoundPage";

function ScrollToTop() {
  const location = useLocation();
  useEffect(() => {
    window.scrollTo(0, 0);
  }, [location.pathname]);
  return null;
}

export default function App() {
  return (
    <ToastProvider>
      <BrowserRouter>
        <ScrollToTop />
        <Routes>
          <Route element={<Shell />}>
            <Route index element={<OverviewPage />} />
            <Route path="traces" element={<TracesPage />} />
            <Route path="traces/:traceId" element={<TraceDetailPage />} />
            <Route path="models" element={<ModelsPage />} />
            <Route path="evaluations" element={<EvaluationsPage />} />
            <Route path="evaluations/compare/:leftId/:rightId" element={<ComparePage />} />
            <Route path="evaluations/:runId" element={<EvalRunPage />} />
            <Route path="security" element={<SecurityPage />} />
            <Route path="security/:runId" element={<ProbeRunPage />} />
            <Route path="audit" element={<AuditPage />} />
            <Route path="audit/:sessionId" element={<AuditSessionPage />} />
            <Route path="sandbox" element={<SandboxPage />} />
            <Route path="tool-governance" element={<ToolGovernancePage />} />
            <Route path="prompt-governance" element={<PromptSkillsPage />} />
            <Route path="closed-loop" element={<ClosedLoopPage />} />
            <Route path="notifications" element={<NotificationsPage />} />
            <Route path="integrations" element={<IntegrationsPage />} />
            <Route path="keys" element={<KeysPage />} />
            <Route path="users" element={<UsersPage />} />
            <Route path="*" element={<NotFoundPage />} />
          </Route>
        </Routes>
      </BrowserRouter>
    </ToastProvider>
  );
}