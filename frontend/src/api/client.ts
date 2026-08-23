/**
 * API client — all calls go through here.
 * In dev, Vite proxies /api → backend:8000.
 * In prod (Docker), the same proxy or an nginx reverse-proxy handles it.
 */

const BASE = '/api';

async function request<T>(path: string, init?: RequestInit): Promise<T> {
  const res = await fetch(`${BASE}${path}`, {
    headers: { 'Content-Type': 'application/json', ...init?.headers },
    ...init,
  });
  if (!res.ok) {
    const body = await res.text();
    throw new Error(`API ${res.status}: ${body}`);
  }
  // 204 No Content
  if (res.status === 204) return undefined as T;
  return res.json();
}

/**
 * Extract a readable message from a request() error.
 * request() throws `API <status>: <body>` where <body> is usually FastAPI's
 * `{"detail": "..."}` JSON — surface the detail string when possible.
 */
export function getApiErrorMessage(err: unknown): string {
  const raw = err instanceof Error ? err.message : String(err);
  const m = raw.match(/^API \d+: ([\s\S]*)$/);
  if (!m) return raw;
  try {
    const parsed = JSON.parse(m[1]);
    if (parsed && typeof parsed.detail === 'string') return parsed.detail;
  } catch { /* body wasn't JSON */ }
  return m[1];
}

import type { Film, FilmCreate } from '../types';

export const api = {
  // Auth
  me: () => request<{ authenticated: boolean; username?: string | null }>('/auth/me'),
  login: (username: string, password: string) =>
    request<{ ok: boolean; username?: string }>('/auth/login', {
      method: 'POST',
      body: JSON.stringify({ username, password }),
    }),
  logout: () => request<{ ok: boolean }>('/auth/logout', { method: 'POST' }),

  // Films
  listFilms: () => request<Film[]>('/films/'),
  getFilm: (id: string) => request<Film>(`/films/${id}`),
  createFilm: (data: FilmCreate) =>
    request<Film>('/films/', { method: 'POST', body: JSON.stringify(data) }),
  deleteFilm: (id: string) =>
    request<void>(`/films/${id}`, { method: 'DELETE' }),
  getCharacters: (filmId: string) =>
    request<Character[]>(`/films/${filmId}/characters`),
  getFilmGlossary: (filmId: string) =>
    request<GlossaryEntry[]>(`/films/${filmId}/glossary`),
  getFilmLore: (filmId: string) =>
    request<{ lore_summary: string | null; task_id: string | null; task_status: string | null }>(`/films/${filmId}/lore`),
  getFilmPosterUrl: (filmId: string) => `/api/films/${filmId}/poster`,
  getFilmVideoUrl: (filmId: string) => `/api/films/${filmId}/video-stream`,
  getFilmSubtitles: (filmId: string) =>
    request<ExistingSubtitle[]>(`/films/${filmId}/subtitles`),
  translateExistingSubtitle: (filmId: string, subtitlePath: string, sourceLanguage?: string, taskType?: string) =>
    request<Task>(`/tasks/${filmId}/translate-existing`, {
      method: 'POST',
      body: JSON.stringify({ subtitle_path: subtitlePath, source_language: sourceLanguage, task_type: taskType || 'translation' }),
    }),
  analyzeFilm: (filmId: string) =>
    request<{ status: string; film_id: string }>(`/films/${filmId}/analyze`, { method: 'POST' }),
  rescanFilm: (filmId: string) =>
    request<{ status: string; film_id: string }>(`/films/${filmId}/rescan`, { method: 'POST' }),
  enrichFilm: (filmId: string) =>
    request<{ status: string; film_id: string; source: string; title: string; fields_updated: boolean }>(`/films/${filmId}/enrich`, { method: 'POST' }),
  transcribeFilm: (filmId: string, modelSize?: string, language?: string) =>
    request<{ status: string; film_id: string; model: string }>(`/films/${filmId}/transcribe?model_size=${modelSize || 'medium'}${language ? `&language=${language}` : ''}`, { method: 'POST' }),
  syncSubtitles: (filmId: string, subtitlePath: string, modelSize?: string) =>
    request<{ status: string; film_id: string }>(`/films/${filmId}/sync-subtitles?subtitle_path=${encodeURIComponent(subtitlePath)}&model_size=${modelSize || 'medium'}`, { method: 'POST' }),
  // Reference mode: re-align subtitle_path onto the timings of reference_path
  // (synchronous, text untouched). Returns the written .synced.srt path + stats.
  syncSubtitleWithReference: (filmId: string, subtitlePath: string, referencePath: string) =>
    request<SyncReferenceResult>(`/films/${filmId}/sync-subtitles`, {
      method: 'POST',
      body: JSON.stringify({ subtitle_path: subtitlePath, reference_path: referencePath }),
    }),

  // Embedded tracks
  getFilmTracks: (filmId: string) =>
    request<{ film_id: string; video_path: string; audio: TrackInfo[]; subtitle: TrackInfo[]; video: TrackInfo[] }>(`/films/${filmId}/tracks`),
  extractSubtitles: (filmId: string, trackIndex?: number, extractAll?: boolean) =>
    request<{ status: string; film_id: string; tracks: ExtractedTrack[]; message?: string }>(`/films/${filmId}/extract-subtitles?track_index=${trackIndex ?? ''}&extract_all=${extractAll ?? true}`, { method: 'POST' }),
  extractAudio: (filmId: string, trackIndex?: number, language?: string) =>
    request<{ status: string; film_id: string; audio_path: string }>(`/films/${filmId}/extract-audio?track_index=${trackIndex ?? ''}&language=${language || 'und'}`, { method: 'POST' }),
  getWorkFiles: (filmId: string) =>
    request<{ film_id: string; files: WorkFiles }>(`/films/${filmId}/work-files`),
  cleanWorkFiles: (filmId: string, category?: string) =>
    request<{ status: string; film_id: string; category: string }>(`/films/${filmId}/work-files?category=${category || 'all'}`, { method: 'DELETE' }),

  // Subtitle comparison (side-by-side)
  listCompareSubtitles: (filmId: string) =>
    request<CompareSubtitle[]>(`/films/${filmId}/subtitles/compare`),
  readSubtitleContent: (filmId: string, path: string) =>
    request<{ filename: string; raw_text: string; lines: SubtitleLine[]; line_count: number }>(`/films/${filmId}/subtitles/content`, {
      method: 'POST',
      body: JSON.stringify({ path }),
    }),

  // Tasks
  uploadSubtitle: (filmId: string, file: File) => {
    const form = new FormData();
    form.append('file', file);
    return request<Task>(`/tasks/${filmId}/upload`, {
      method: 'POST',
      headers: {},
      body: form,
    });
  },
  startTranslation: (taskId: string, body?: object) =>
    request<TaskProgress>(`/tasks/${taskId}/start`, { method: 'POST', body: JSON.stringify(body || {}) }),
  listTasks: () => request<Task[]>('/tasks/'),
  fetchTasks: (params?: { limit?: number; status?: string; film_id?: number }) => {
    const q = new URLSearchParams();
    if (params?.limit) q.set('limit', String(params.limit));
    if (params?.status) q.set('status', params.status);
    if (params?.film_id) q.set('film_id', String(params.film_id));
    const qs = q.toString();
    return request<Task[]>(`/tasks/${qs ? '?' + qs : ''}`);
  },
  getTask: (id: string) => request<Task>(`/tasks/${id}`),
  getTaskProgress: (id: string) => request<TaskProgress>(`/tasks/${id}/progress`),
  cancelTask: (taskId: string) =>
    request<{ status: string; task_id: string }>(`/tasks/${taskId}/cancel`, { method: 'POST' }),
  taskEventStream: (taskId: string) => new EventSource(`/api/tasks/${taskId}/events`),
  deleteTask: (taskId: string) =>
    request<void>(`/tasks/${taskId}`, { method: 'DELETE' }),
  fetchTaskContent: (taskId: string) =>
    request<SubtitleLine[]>(`/tasks/${taskId}/content`),
  getGlossary: (taskId: string) =>
    request<GlossaryEntry[]>(`/tasks/${taskId}/glossary`),
  installSubtitle: (taskId: string) =>
    request<{ status: string; task_id: string; destination: string }>(`/tasks/${taskId}/install`, { method: 'POST' }),

  // Translation versions
  listTranslations: (filmId: string) =>
    request<{ film_id: string; target_language: string; versions: TranslationVersion[] }>(`/films/${filmId}/translations`),
  installTranslation: (filmId: string, path: string) =>
    request<{ status: string; film_id: string; source: string; destination: string; backup: string | null }>(`/films/${filmId}/translations/install`, {
      method: 'POST',
      body: JSON.stringify({ path }),
    }),
  readTranslationContent: (filmId: string, path: string) =>
    request<{ filename: string; raw_text: string; lines: SubtitleLine[]; line_count: number }>(`/films/${filmId}/translations/content`, {
      method: 'POST',
      body: JSON.stringify({ path }),
    }),
  // URL of a translation converted to WebVTT, for <track> preview on the player.
  getTranslationVttUrl: (filmId: string, path: string) =>
    `/api/films/${filmId}/translations/vtt?path=${encodeURIComponent(path)}`,

  // Pipeline
  pipelineFilm: (filmId: string) =>
    request<Task>(`/tasks/${filmId}/translate-existing`, {
      method: 'POST',
      body: JSON.stringify({ subtitle_path: '', task_type: 'pipeline' }),
    }),

  // Settings
  getSettings: () => request<Setting[]>('/settings/'),
  updateSettings: (updates: Record<string, string>) =>
    request<Setting[]>('/settings/', {
      method: 'PUT',
      body: JSON.stringify({ updates }),
    }),
  // OpenAI-compatible endpoints
  testOpenAI: () => request<{ ok: boolean; models?: string[]; error?: string }>('/settings/test-openai', { method: 'POST' }),
  fetchOpenAIModels: (baseUrl: string, apiKey?: string) =>
    request<{ ok: boolean; models: string[]; error?: string }>(
      '/settings/openai-models',
      { method: 'POST', body: JSON.stringify({ base_url: baseUrl, api_key: apiKey || '' }) }
    ),
};

import type { Character, Task, TaskProgress, GlossaryEntry, Setting, ExistingSubtitle, TrackInfo, ExtractedTrack, WorkFiles, TranslationVersion, SubtitleLine, CompareSubtitle, SyncReferenceResult } from '../types';