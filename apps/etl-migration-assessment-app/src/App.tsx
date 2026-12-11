import { useState } from "react";
import {
  BarChart3,
  ClipboardList,
  History,
  FileUp,
  Gauge,
  GitPullRequestArrow,
  Moon,
  PanelTopOpen,
  Rocket,
  Sun,
  Wrench,
} from "lucide-react";

import { useThemeContext } from "@/hooks/theme.context";
import { useAssessmentRunContext } from "@/hooks/assessment-run.context";
import { AssessmentRunProvider } from "@/hooks/use-assessment-run";
import { BusinessFilterProvider } from "@/hooks/use-business-filter";
import { useBusinessFilterContext } from "@/hooks/business-filter.context";
import { IntakeRunPage } from "@/pages/intake-run.page";
import { DeploymentPage } from "@/pages/deployment.page";
import { MigrationPage } from "@/pages/migration.page";
import { CapacityPage } from "@/pages/capacity.page";
import { PortfolioPage } from "@/pages/portfolio.page";
import { TechnicalPage } from "@/pages/technical.page";
import { WorkflowsPage } from "@/pages/workflows.page";

type PageKey = "intake" | "portfolio" | "workflows" | "migration" | "capacity" | "technical" | "deployment";

const navigation = [
  { key: "intake", label: "Intake & run", icon: FileUp },
  { key: "portfolio", label: "Portfolio", icon: BarChart3 },
  { key: "workflows", label: "Workflows", icon: ClipboardList },
  { key: "migration", label: "Migration plan", icon: GitPullRequestArrow },
  { key: "capacity", label: "Capacity planning", icon: Gauge },
  { key: "technical", label: "Technical evidence", icon: Wrench },
  { key: "deployment", label: "CI/CD dispatch", icon: Rocket },
] as const;

function App() {
  return (
    <AssessmentRunProvider>
      <BusinessFilterProvider>
        <AppShell />
      </BusinessFilterProvider>
    </AssessmentRunProvider>
  );
}

function AppShell() {
  const [page, setPage] = useState<PageKey>("portfolio");
  const [deploymentWorkflowPath, setDeploymentWorkflowPath] = useState<string>();
  const [selectedWorkflowPath, setSelectedWorkflowPath] = useState<string>();
  const [technicalWorkflowPath, setTechnicalWorkflowPath] = useState<string>();
  const { isDark, toggleTheme } = useThemeContext();
  const { activeRunId, runs, isLoading: runsLoading, error: runsError, selectRun } =
    useAssessmentRunContext();
  const {
    businessDomain,
    businessOwner,
    domains,
    owners,
    setBusinessDomain,
    setBusinessOwner,
  } = useBusinessFilterContext();
  const reportUrl = import.meta.env.VITE_REPORT_URL as string | undefined;

  return (
    <div className="min-h-full bg-background text-foreground">
      <a
        className="fixed left-2 top-2 z-50 -translate-y-24 border-2 border-brand bg-card px-3 py-2 text-200 font-semibold focus:translate-y-0"
        href="#main-content"
      >
        Skip to main content
      </a>
      <header className="border-b bg-card">
        <div className="mx-auto flex max-w-screen-2xl flex-col gap-5 px-4 py-5 lg:flex-row lg:items-center lg:justify-between lg:px-8">
          <div className="flex items-stretch gap-4">
            <span className="w-1 shrink-0 bg-brand" aria-hidden="true" />
            <div>
              <p className="text-100 font-semibold uppercase tracking-widest text-muted-foreground">Microsoft Fabric</p>
              <h1 className="mt-1 font-page-title text-hero-800 font-normal leading-hero-800 text-emphasis-foreground">
              ETL Migration Assessment
              </h1>
            </div>
          </div>
          <div className="flex flex-wrap items-center gap-2">
            <label className="relative flex min-w-0 items-center gap-2" title={runsError?.message}>
              <History className="icon-size-200 shrink-0 text-muted-foreground" aria-hidden="true" />
              <span className="sr-only">Assessment run</span>
              <select
                className="max-w-72 rounded-sm border bg-card px-3 py-2 text-200 font-semibold focus:outline-none focus:ring-2 focus:ring-ring"
                aria-label="Assessment run"
                value={activeRunId ?? ""}
                disabled={runsLoading}
                onChange={(event) => selectRun(event.target.value || null)}
              >
                <option value="">Latest completed run</option>
                {runs.map((run) => (
                  <option key={run.runId} value={run.runId}>
                    {formatRunOption(run.runLabel, run.completedAtUtc, run.workflowCount)}
                  </option>
                ))}
              </select>
            </label>
            <label className="relative flex min-w-0 items-center gap-2">
              <span className="sr-only">Business domain</span>
              <select
                className="max-w-52 rounded-sm border bg-card px-3 py-2 text-200 font-semibold"
                aria-label="Business domain"
                value={businessDomain}
                onChange={(event) => setBusinessDomain(event.target.value)}
              >
                <option value="">All domains</option>
                {domains.map((domain) => <option key={domain}>{domain}</option>)}
              </select>
            </label>
            <label className="relative flex min-w-0 items-center gap-2">
              <span className="sr-only">Business owner</span>
              <select
                className="max-w-52 rounded-sm border bg-card px-3 py-2 text-200 font-semibold"
                aria-label="Business owner"
                value={businessOwner}
                onChange={(event) => setBusinessOwner(event.target.value)}
              >
                <option value="">All owners</option>
                {owners.map((owner) => <option key={owner}>{owner}</option>)}
              </select>
            </label>
            {reportUrl && (
              <a
                className="inline-flex items-center gap-2 rounded-sm border bg-card px-3 py-2 text-200 font-semibold hover:bg-hover focus:outline-none focus:ring-2 focus:ring-ring"
                href={reportUrl}
                target="_blank"
                rel="noreferrer"
              >
                <PanelTopOpen className="icon-size-200" aria-hidden="true" />
                Power BI report
              </a>
            )}
            <button
              className="rounded-sm border bg-card p-2 hover:bg-hover focus:outline-none focus:ring-2 focus:ring-ring"
              type="button"
              onClick={toggleTheme}
              aria-label={isDark ? "Use light theme" : "Use dark theme"}
            >
              {isDark ? <Sun className="icon-size-200" /> : <Moon className="icon-size-200" />}
            </button>
          </div>
        </div>
      </header>

      <div className="mx-auto grid min-w-0 max-w-screen-2xl gap-8 overflow-hidden px-4 py-8 lg:grid-cols-[14rem_minmax(0,1fr)] lg:px-8">
        <nav className="grid min-w-0 max-w-full grid-cols-2 gap-1 border-b lg:flex lg:flex-col lg:border-b-0 lg:border-r lg:pr-6" aria-label="Application sections">
          {navigation.map((item) => {
            const Icon = item.icon;
            const selected = page === item.key;
            return (
              <button
                key={item.key}
                className={`inline-flex shrink-0 items-center gap-3 border-b-2 px-4 py-3 text-left text-300 font-semibold focus:outline-none focus:ring-2 focus:ring-ring lg:border-b-0 lg:border-l-2 ${
                  selected ? "border-brand bg-card text-brand-foreground" : "border-transparent hover:bg-hover"
                }`}
                type="button"
                aria-current={selected ? "page" : undefined}
                onClick={() => setPage(item.key)}
              >
                <Icon className="icon-size-200" aria-hidden="true" />
                {item.label}
              </button>
            );
          })}
        </nav>

        <main id="main-content" className="min-w-0" tabIndex={-1}>
          {page === "intake" && <IntakeRunPage onOpenPortfolio={() => setPage("portfolio")} />}
          {page === "portfolio" && (
            <PortfolioPage
              onOpenCapacity={() => setPage("capacity")}
              onOpenDeployment={() => setPage("deployment")}
              onOpenWorkflows={(workflowPath) => {
                setSelectedWorkflowPath(workflowPath);
                setPage("workflows");
              }}
            />
          )}
          {page === "workflows" && (
            <WorkflowsPage
              key={selectedWorkflowPath ?? "default"}
              initialWorkflowPath={selectedWorkflowPath}
              onOpenDeployment={(workflowPath) => {
                setDeploymentWorkflowPath(workflowPath);
                setPage("deployment");
              }}
              onOpenTechnical={(workflowPath) => {
                setTechnicalWorkflowPath(workflowPath);
                setPage("technical");
              }}
            />
          )}
          {page === "migration" && <MigrationPage />}
          {page === "capacity" && <CapacityPage />}
          {page === "technical" && (
            <TechnicalPage
              key={technicalWorkflowPath ?? "all"}
              initialWorkflowPath={technicalWorkflowPath}
            />
          )}
          {page === "deployment" && (
            <DeploymentPage
              key={deploymentWorkflowPath ?? "default"}
              preselectedWorkflowPath={deploymentWorkflowPath}
            />
          )}
        </main>
      </div>
    </div>
  );
}

function formatRunOption(label: string, completedAtUtc: string, workflowCount: number): string {
  const completed = new Date(completedAtUtc);
  const timestamp = Number.isNaN(completed.getTime())
    ? completedAtUtc
    : new Intl.DateTimeFormat(undefined, {
        dateStyle: "medium",
        timeStyle: "short",
      }).format(completed);
  return `${label} · ${timestamp} · ${workflowCount} workflows`;
}

export default App;
