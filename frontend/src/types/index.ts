export type { Setting } from './settings';

// ─── Film ─────────────────────────────────────────────────────

export interface Film {
  id: string;
  title: string;
  year: number | null;
  director: string | null;
  summary: string | null;
  source_language: string;
  target_language: string;
  characters: Character[];
  lore_summary: string | null;
  analysis_status: string;  // idle | analyzing | failed
  // NFO / metadata enrichment
  genre: string | null;
  studio: string | null;
  rating: number | null;
  imdb_id: string | null;
  tmdb_id: string | null;
  // Library / filesystem integration
  library_id: string | null;
  path: string | null;
  video_path: string | null;
  poster_path: string | null;
  has_existing_subs: boolean;
  created_at: string | null;
}

export interface ExistingSubtitle {
  filename: string;
  path: string;
  language: string | null;
  is_sdh: boolean;
  is_forced: boolean;
  is_gendered: boolean;
  format: string;
  source: 'scanner' | 'uploaded' | 'extracted' | 'transcribed';
}

export interface Character {
  id?: string;
  name: string;
  gender: 'male' | 'female' | 'neutral' | 'unknown';
  description: string | null;
}

export interface FilmCreate {
  title: string;
  year?: number | null;
  director?: string | null;
  summary?: string | null;
  source_language?: string;
  target_language?: string;
}

// ─── Task ─────────────────────────────────────────────────────

export type TaskStatus =
  | 'pending'
  | 'analyzing_context'
  | 'translating'
  | 'refining'
  | 'extracting'
  | 'transcribing'
  | 'syncing'
  | 'rescanning'
  | 'installing'
  | 'completed'
  | 'failed'
  | 'cancelled';

export type TaskType =
  | 'translation'
  | 'improve'
  | 'sync'
  | 'transcription'
  | 'extract_subs'
  | 'extract_audio'
  | 'analyze'
  | 'pipeline';

export interface Task {
  id: string;
  film_id: string;
  film_title?: string;
  task_type: TaskType;
  status: TaskStatus;
  source_filename: string;
  source_format: string;
  target_filename: string | null;
  target_path: string | null;
  progress_pct: number;
  error_message: string | null;
  created_at: string | null;
}

export interface TaskProgress {
  id: string;
  status: TaskStatus;
  progress_pct: number;
  error_message: string | null;
}

// ─── Glossary ─────────────────────────────────────────────────

export interface GlossaryEntry {
  id?: string;
  source_term: string;
  target_term: string;
  notes: string | null;
}

// ─── Media Tracks ─────────────────────────────────────────────

export interface TrackInfo {
  index: number;
  codec: string;
  language: string;
  title?: string;
  default?: boolean;
  forced?: boolean;
  channels?: number;
  sample_rate?: string;
  width?: number;
  height?: number;
  format?: string;
  extractable?: boolean;
}

export interface ExtractedTrack {
  index: number;
  language: string;
  format: string;
  path: string;
  title?: string;
  default?: boolean;
  forced?: boolean;
}

export interface WorkFile {
  name: string;
  path: string;
  size: number;
}

export interface WorkFiles {
  audio: WorkFile[];
  subs: WorkFile[];
  whisper: WorkFile[];
  uploads: WorkFile[];
  sync: WorkFile[];
}

export interface TranslationVersion {
  filename: string;
  path: string;
  size: number;
  created: string;
}

// ─── Subtitle comparison ───────────────────────────────────────

export interface CompareSubtitle {
  path: string;
  label: string;
  source: 'upload' | 'work' | 'output';
  lang: string | null;
}

// ─── Reference-subtitle resync ────────────────────────────────

export interface SyncReferenceResult {
  /** Absolute path of the written "<stem>.synced.srt" (film work dir). */
  output_path: string;
  entries_count: number;
  matched_count: number;
  retained_count: number;
  /** Always "reference" for this endpoint variant. */
  mode: string;
  /** "1:1" or "two_pointer". */
  strategy?: string;
  /** Global offset applied to orphan lines, in ms (0 = none). */
  offset_ms?: number;
}

// ─── Subtitle lines ───────────────────────────────────────────

export interface SubtitleLine {
  index: number;
  // Timestamps are numeric milliseconds from the backend (content + SSE),
  // but can also be an empty string for blank lines.
  start: number | string;
  end: number | string;
  text: string;
}