import { Component, Suspense, type ReactNode, type ErrorInfo } from 'react';
import { BrowserRouter, Routes, Route, Navigate } from 'react-router-dom';
import { QueryClient, QueryClientProvider, useQuery } from '@tanstack/react-query';
import { Loader2 } from 'lucide-react';
import { api } from './api/client';
import { useFarmBrandingSync } from './hooks/useFarmBrandingSync';
import { Layout } from './components/Layout';
import { lazyWithRetry } from './utils/lazyPage';
import { appBasePath } from './utils/assetPaths';
import { useWebSocket } from './hooks/useWebSocket';
import { useBrowserTabPrintProgress } from './hooks/useBrowserTabPrintProgress';
import { useStreamTokenSync } from './hooks/useCameraStreamToken';
import { ThemeProvider } from './contexts/ThemeContext';
import { ToastProvider } from './contexts/ToastContext';
import { SliceJobTrackerProvider } from './contexts/SliceJobTrackerContext';
import { AuthProvider, useAuth } from './contexts/AuthContext';
import { ColorCatalogProvider } from './contexts/ColorCatalogContext';
import { ProLicenseProvider } from './contexts/ProLicenseContext';
import { EmbeddedCameraProvider } from './contexts/EmbeddedCameraContext';
import { UpgradeModal } from './components/UpgradeModal';

const PrintersPage = lazyWithRetry(() => import('./pages/PrintersPage').then((m) => ({ default: m.PrintersPage })));
const ArchivesPage = lazyWithRetry(() => import('./pages/ArchivesPage').then((m) => ({ default: m.ArchivesPage })));
const QueuePage = lazyWithRetry(() => import('./pages/QueuePage').then((m) => ({ default: m.QueuePage })));
const StatsPage = lazyWithRetry(() => import('./pages/StatsPage').then((m) => ({ default: m.StatsPage })));
const SettingsPage = lazyWithRetry(() => import('./pages/SettingsPage').then((m) => ({ default: m.SettingsPage })));
const ProfilesPage = lazyWithRetry(() => import('./pages/ProfilesPage').then((m) => ({ default: m.ProfilesPage })));
const MaintenancePage = lazyWithRetry(() => import('./pages/MaintenancePage').then((m) => ({ default: m.MaintenancePage })));
const ProjectsPage = lazyWithRetry(() => import('./pages/ProjectsPage').then((m) => ({ default: m.ProjectsPage })));
const ProjectDetailPage = lazyWithRetry(() => import('./pages/ProjectDetailPage').then((m) => ({ default: m.ProjectDetailPage })));
const FileManagerPage = lazyWithRetry(() => import('./pages/FileManagerPage').then((m) => ({ default: m.FileManagerPage })));
const LibraryTrashPage = lazyWithRetry(() => import('./pages/LibraryTrashPage').then((m) => ({ default: m.LibraryTrashPage })));
const CameraPage = lazyWithRetry(() => import('./pages/CameraPage').then((m) => ({ default: m.CameraPage })));
const StreamOverlayPage = lazyWithRetry(() => import('./pages/StreamOverlayPage').then((m) => ({ default: m.StreamOverlayPage })));
const ExternalLinkPage = lazyWithRetry(() => import('./pages/ExternalLinkPage').then((m) => ({ default: m.ExternalLinkPage })));
const GroupEditPage = lazyWithRetry(() => import('./pages/GroupEditPage').then((m) => ({ default: m.GroupEditPage })));
const InventoryPage = lazyWithRetry(() => import('./pages/InventoryPage'));
const MakerworldPage = lazyWithRetry(() => import('./pages/MakerworldPage').then((m) => ({ default: m.MakerworldPage })));
const SystemInfoPage = lazyWithRetry(() => import('./pages/SystemInfoPage').then((m) => ({ default: m.SystemInfoPage })));
const LoginPage = lazyWithRetry(() => import('./pages/LoginPage').then((m) => ({ default: m.LoginPage })));
const SetupPage = lazyWithRetry(() => import('./pages/SetupPage').then((m) => ({ default: m.SetupPage })));
const NotificationsPage = lazyWithRetry(() => import('./pages/NotificationsPage').then((m) => ({ default: m.NotificationsPage })));
const GCodeViewerPage = lazyWithRetry(() => import('./pages/GCodeViewerPage').then((m) => ({ default: m.GCodeViewerPage })));
const FarmCommandCenterPage = lazyWithRetry(() => import('./pages/FarmCommandCenterPage').then((m) => ({ default: m.FarmCommandCenterPage })));
const PrintFarmMonitorPage = lazyWithRetry(() => import('./pages/PrintFarmMonitorPage').then((m) => ({ default: m.PrintFarmMonitorPage })));

function FullScreenRouteFallback() {
  return (
    <div className="min-h-screen flex items-center justify-center bg-bambu-dark text-bambu-gray">
      <Loader2 className="w-6 h-6 animate-spin text-bambu-green" />
    </div>
  );
}
class ErrorBoundary extends Component<{ children: ReactNode }, { error: Error | null; errorInfo: ErrorInfo | null }> {
  state = { error: null as Error | null, errorInfo: null as ErrorInfo | null };

  static getDerivedStateFromError(error: Error) {
    return { error };
  }

  componentDidCatch(error: Error, errorInfo: ErrorInfo) {
    this.setState({ errorInfo });
    console.error('React crash:', error, errorInfo);
  }

  render() {
    if (this.state.error) {
      return (
        <div style={{ padding: 24, color: '#ef4444', backgroundColor: '#18181b', minHeight: '100vh', fontFamily: 'monospace' }}>
          <h1 style={{ fontSize: 20, marginBottom: 12 }}>UI Crash</h1>
          <pre style={{ whiteSpace: 'pre-wrap', fontSize: 14 }}>{this.state.error.message}</pre>
          <pre style={{ whiteSpace: 'pre-wrap', fontSize: 12, color: '#a1a1aa', marginTop: 12 }}>
            {this.state.error.stack}
          </pre>
          <button
            onClick={() => { this.setState({ error: null, errorInfo: null }); }}
            style={{ marginTop: 16, padding: '8px 16px', backgroundColor: '#3b82f6', color: '#fff', border: 'none', borderRadius: 8, cursor: 'pointer' }}
          >
            Retry
          </button>
        </div>
      );
    }
    return this.props.children;
  }
}

const queryClient = new QueryClient({
  defaultOptions: {
    queries: {
      staleTime: 1000 * 60,
      retry: 1,
    },
  },
});

function StreamTokenSync() {
  useStreamTokenSync();
  return null;
}

function FarmBrandingSync() {
  useFarmBrandingSync();
  return null;
}

function WebSocketProvider({ children }: { children: React.ReactNode }) {
  const { data: uiPreferences } = useQuery({
    queryKey: ['ui-preferences'],
    queryFn: api.getUiPreferences,
    staleTime: 5 * 60 * 1000,
  });
  const farmName = uiPreferences?.farm_name?.trim() || undefined;
  const farmAvatar = uiPreferences?.farm_avatar?.trim() || undefined;

  useWebSocket();
  useBrowserTabPrintProgress({ baseTitle: farmName, baseFavicon: farmAvatar });
  return <>{children}</>;
}

function ProtectedRoute({ children }: { children: React.ReactNode }) {
  const { authEnabled, loading, user } = useAuth();

  if (loading) {
    return <div className="min-h-screen flex items-center justify-center">Loading...</div>;
  }

  if (authEnabled && !user) {
    return <Navigate to="/login" replace />;
  }

  return <>{children}</>;
}

function PermissionRoute({ permission, children }: { permission: string; children: React.ReactNode }) {
  // Permission-gated route: any user with the given permission can enter, not
  // just admins. Individual components below this guard apply their own
  // per-action permission checks. Used for pages where delegation is supported
  // (e.g. settings:read grants read-only access to Settings; specific tabs
  // require their own permissions like users:read, groups:update, etc.).
  const { authEnabled, loading, user, hasPermission } = useAuth();

  if (loading) {
    return <div className="min-h-screen flex items-center justify-center">Loading...</div>;
  }

  // Auth disabled → open access (backward compatibility)
  if (!authEnabled) {
    return <>{children}</>;
  }

  if (!user) {
    return <Navigate to="/login" replace />;
  }

  if (!hasPermission(permission as Parameters<typeof hasPermission>[0])) {
    return <Navigate to="/" replace />;
  }

  return <>{children}</>;
}

function SetupRoute({ children }: { children: React.ReactNode }) {
  const { authEnabled, loading } = useAuth();

  if (loading) {
    return <div className="min-h-screen flex items-center justify-center">Loading...</div>;
  }

  // If auth is already enabled, redirect to login
  // Otherwise, allow access to setup page (even if setup was completed before)
  // This allows users to enable auth later if they skipped it during initial setup
  if (authEnabled) {
    return <Navigate to="/login" replace />;
  }

  return <>{children}</>;
}

function App() {
  return (
    <ErrorBoundary>
    <ThemeProvider>
      <ToastProvider>
        <QueryClientProvider client={queryClient}>
          <AuthProvider>
            <ProLicenseProvider>
            <ColorCatalogProvider>
            <SliceJobTrackerProvider>
            <StreamTokenSync />
            <FarmBrandingSync />
            <BrowserRouter basename={appBasePath() || undefined}>
              <EmbeddedCameraProvider>
              <UpgradeModal />
              <Routes>
                {/* Setup page - only accessible if auth not enabled */}
                <Route path="/setup" element={<SetupRoute><Suspense fallback={<FullScreenRouteFallback />}><SetupPage /></Suspense></SetupRoute>} />

                {/* Login page */}
                <Route path="/login" element={<Suspense fallback={<FullScreenRouteFallback />}><LoginPage /></Suspense>} />

                {/* Camera page - standalone, no layout, no WebSocket (doesn't need real-time updates) */}
                <Route path="/camera/:printerId" element={<Suspense fallback={<FullScreenRouteFallback />}><CameraPage /></Suspense>} />

                {/* Stream overlay page - standalone for OBS/streaming embeds, no auth required */}
                <Route path="/overlay/:printerId" element={<Suspense fallback={<FullScreenRouteFallback />}><StreamOverlayPage /></Suspense>} />

                {/* TV/kiosk farm monitor - opened from Farm Command Center TV Mode */}
                <Route path="/farm-monitor" element={<ProtectedRoute><WebSocketProvider><Suspense fallback={<FullScreenRouteFallback />}><PrintFarmMonitorPage /></Suspense></WebSocketProvider></ProtectedRoute>} />

                {/* Main app with WebSocket for real-time updates */}
                <Route element={<ProtectedRoute><WebSocketProvider><Layout /></WebSocketProvider></ProtectedRoute>}>
                  <Route index element={<PrintersPage />} />
                  <Route path="archives" element={<ArchivesPage />} />
                  <Route path="queue" element={<QueuePage />} />
                  <Route path="stats" element={<StatsPage />} />
                  <Route path="farm-command-center" element={<FarmCommandCenterPage />} />
                  <Route path="profiles" element={<ProfilesPage />} />
                  <Route path="maintenance" element={<MaintenancePage />} />
                  <Route path="projects" element={<ProjectsPage />} />
                  <Route path="projects/:id" element={<ProjectDetailPage />} />
                  <Route path="inventory" element={<InventoryPage />} />
                  <Route path="files" element={<FileManagerPage />} />
                  <Route path="files/trash" element={<LibraryTrashPage />} />
                  <Route path="makerworld" element={<PermissionRoute permission="makerworld:view"><MakerworldPage /></PermissionRoute>} />
                  <Route path="settings" element={<PermissionRoute permission="settings:read"><SettingsPage /></PermissionRoute>} />
                  <Route path="groups/new" element={<PermissionRoute permission="groups:create"><GroupEditPage /></PermissionRoute>} />
                  <Route path="groups/:id/edit" element={<PermissionRoute permission="groups:update"><GroupEditPage /></PermissionRoute>} />
                  <Route path="users" element={<Navigate to="/settings?tab=users" replace />} />
                  <Route path="groups" element={<Navigate to="/settings?tab=users" replace />} />
                  <Route path="system" element={<SystemInfoPage />} />
                  <Route path="notifications" element={<NotificationsPage />} />
                  <Route path="gcode-viewer" element={<GCodeViewerPage />} />
                  <Route path="external/:id" element={<ExternalLinkPage />} />
                  <Route path="camera-tokens" element={<Navigate to="/settings?tab=apikeys#card-camera-tokens" replace />} />
                </Route>
              </Routes>
              </EmbeddedCameraProvider>
            </BrowserRouter>
            </SliceJobTrackerProvider>
            </ColorCatalogProvider>
            </ProLicenseProvider>
          </AuthProvider>
        </QueryClientProvider>
      </ToastProvider>
    </ThemeProvider>
    </ErrorBoundary>
  );
}

export default App;
