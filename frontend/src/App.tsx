import { Route, Routes } from "react-router-dom";

import { AuthProvider } from "./auth/AuthContext";
import { RequireAuth } from "./auth/RequireAuth";
import { Layout } from "./components/Layout";
import { ApprovalsPage } from "./pages/ApprovalsPage";
import { AuditLogsPage } from "./pages/AuditLogsPage";
import { ChatPage } from "./pages/ChatPage";
import { DashboardPage } from "./pages/DashboardPage";
import { EventsPage } from "./pages/EventsPage";
import { IntegrationsPage } from "./pages/IntegrationsPage";
import { DocumentDetailPage } from "./pages/DocumentDetailPage";
import { DocumentsPage } from "./pages/DocumentsPage";
import { LoginPage } from "./pages/LoginPage";
import { ForgotPasswordPage, ResetPasswordPage, SsoCompletePage, VerifyEmailPage } from "./pages/AccountPages";
import { OrgSecurityPage, SecurityPage } from "./pages/SecurityPage";
import { NotFoundPage } from "./pages/NotFoundPage";
import { IncidentDetailPage, IncidentsPage } from "./pages/IncidentsPage";
import { ObservabilityPage } from "./pages/ObservabilityPage";
import { RegisterPage } from "./pages/RegisterPage";
import { SearchPage } from "./pages/SearchPage";
import { UsersPage } from "./pages/UsersPage";
import { WorkflowsPage } from "./pages/WorkflowsPage";

export function App() {
  return (
    <AuthProvider>
      <Routes>
        <Route path="/login" element={<LoginPage />} />
        <Route path="/register" element={<RegisterPage />} />
        <Route path="/forgot-password" element={<ForgotPasswordPage />} />
        <Route path="/reset-password" element={<ResetPasswordPage />} />
        <Route path="/verify-email" element={<VerifyEmailPage />} />
        <Route path="/sso/complete" element={<SsoCompletePage />} />
        <Route element={<RequireAuth />}>
          <Route element={<Layout />}>
            <Route index element={<DashboardPage />} />
            <Route path="account/security" element={<SecurityPage />} />
            <Route element={<RequireAuth roles={["org_admin", "manager", "employee"]} />}>
              <Route path="documents" element={<DocumentsPage />} />
              <Route path="documents/:id" element={<DocumentDetailPage />} />
              <Route path="chat" element={<ChatPage />} />
              <Route path="chat/:id" element={<ChatPage />} />
              <Route path="search" element={<SearchPage />} />
              <Route path="workflows" element={<WorkflowsPage />} />
              <Route path="workflows/:id" element={<WorkflowsPage />} />
            </Route>
            <Route element={<RequireAuth roles={["org_admin", "manager"]} />}>
              <Route path="users" element={<UsersPage />} />
              <Route path="approvals" element={<ApprovalsPage />} />
              <Route path="integrations" element={<IntegrationsPage />} />
              <Route path="events" element={<EventsPage />} />
              <Route path="observability" element={<ObservabilityPage />} />
              <Route path="incidents" element={<IncidentsPage />} />
              <Route path="incidents/:incidentId" element={<IncidentDetailPage />} />
            </Route>
            <Route element={<RequireAuth roles={["org_admin"]} />}>
              <Route path="audit-logs" element={<AuditLogsPage />} />
              <Route path="settings/security" element={<OrgSecurityPage />} />
            </Route>
            <Route path="*" element={<NotFoundPage />} />
          </Route>
        </Route>
      </Routes>
    </AuthProvider>
  );
}
