import { useEffect, useState } from 'react';
import { BrowserRouter, Routes, Route, Navigate } from 'react-router-dom';
import Layout from './components/Layout';
import FilmsPage from './pages/FilmsPage';
import FilmDetailPage from './pages/FilmDetailPage';
import TasksPage from './pages/TasksPage';
import SettingsPage from './pages/SettingsPage';
import LibrariesPage from './pages/LibrariesPage';
import TaskLivePage from './pages/TaskLivePage';
import LoginPage from './pages/LoginPage';
import { api } from './api/client';

type AuthState =
  | { loading: true }
  | { loading: false; authenticated: boolean };

function Splash() {
  return (
    <div className="min-h-screen flex items-center justify-center bg-surface-0">
      <div className="w-10 h-10 border-2 border-brand-500/30 border-t-brand-500 rounded-full animate-spin" />
    </div>
  );
}

export default function App() {
  const [auth, setAuth] = useState<AuthState>({ loading: true });

  useEffect(() => {
    let cancelled = false;
    api
      .me()
      .then((m) => {
        if (!cancelled) setAuth({ loading: false, authenticated: m.authenticated });
      })
      .catch(() => {
        if (!cancelled) setAuth({ loading: false, authenticated: false });
      });
    return () => {
      cancelled = true;
    };
  }, []);

  if (auth.loading) return <Splash />;

  if (!auth.authenticated) {
    return (
      <BrowserRouter>
        <Routes>
          <Route
            path="/login"
            element={<LoginPage onLogin={() => setAuth({ loading: false, authenticated: true })} />}
          />
          <Route path="*" element={<Navigate to="/login" replace />} />
        </Routes>
      </BrowserRouter>
    );
  }

  return (
    <BrowserRouter>
      <Layout>
        <Routes>
          <Route path="/" element={<FilmsPage />} />
          <Route path="/films/:id" element={<FilmDetailPage />} />
          <Route path="/tasks" element={<TasksPage />} />
          <Route path="/settings" element={<SettingsPage />} />
          <Route path="/libraries" element={<LibrariesPage />} />
          <Route path="/tasks/:taskId/live" element={<TaskLivePage />} />
          <Route path="*" element={<Navigate to="/" replace />} />
        </Routes>
      </Layout>
    </BrowserRouter>
  );
}
