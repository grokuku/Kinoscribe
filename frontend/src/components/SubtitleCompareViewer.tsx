import { useEffect, useMemo, useRef, useState } from 'react';
import { AlertCircle, Clock, Loader2 } from 'lucide-react';
import type { SubtitleLine, CompareSubtitle } from '../types';
import { api } from '../api/client';
import SubtitleViewer from './SubtitleViewer';

// ─── Constants ────────────────────────────────────────────────────────────

const LANG_NAMES: Record<string, string> = {
  en: 'Anglais', fr: 'Français', es: 'Espagnol', de: 'Allemand',
  it: 'Italien', pt: 'Portugais', ja: 'Japonais', ko: 'Coréen', zh: 'Chinois',
  ru: 'Russe', ar: 'Arabe', und: 'Inconnu',
};

const SOURCE_LABELS: Record<string, string> = {
  upload: 'Original',
  work: 'Extrait / Whisper',
  output: 'Traduction',
};

const ALIGN_TOLERANCE_MS = 1000;

function subtitleLangFromFilename(filename: string): string {
  // Fallback for timestamped translation outputs (<base>.<lang>.<ts>.srt)
  // that parse_subtitle_filename can't see: pick the first known language
  // token found between dots.
  const known = Object.keys(LANG_NAMES).filter(k => k !== 'und');
  for (const code of known) {
    if (new RegExp(`\\.${code}\\.`, 'i').test(filename)) return code;
  }
  return 'und';
}

function displayLang(option: CompareSubtitle): string {
  if (option.lang && option.lang !== 'und') return option.lang;
  return subtitleLangFromFilename(option.label);
}

// ─── Alignment ────────────────────────────────────────────────────────────

type AlignedRow = { left: SubtitleLine | null; right: SubtitleLine | null };

function startOf(line: SubtitleLine | null): number | null {
  if (!line) return null;
  return typeof line.start === 'number' ? line.start : null;
}

function alignLines(
  a: SubtitleLine[],
  b: SubtitleLine[] | null,
  byTime: boolean,
): AlignedRow[] {
  if (!b) return a.map(line => ({ left: line, right: null }));

  if (!byTime) {
    // Simple index alignment for non-timestamped content.
    const rows: AlignedRow[] = [];
    const len = Math.max(a.length, b.length);
    for (let i = 0; i < len; i++) rows.push({ left: a[i] ?? null, right: b[i] ?? null });
    return rows;
  }

  // Two-pointer alignment by start-time proximity (~1s tolerance).
  const rows: AlignedRow[] = [];
  let i = 0;
  let j = 0;
  while (i < a.length && j < b.length) {
    const sa = startOf(a[i]);
    const sb = startOf(b[j]);
    if (sa === null || sb === null) {
      // A line without a numeric timestamp can't be aligned by time — pair by
      // index and move on.
      rows.push({ left: a[i], right: b[j] });
      i++;
      j++;
      continue;
    }
    if (Math.abs(sa - sb) <= ALIGN_TOLERANCE_MS) {
      rows.push({ left: a[i], right: b[j] });
      i++;
      j++;
    } else if (sa < sb) {
      rows.push({ left: a[i], right: null });
      i++;
    } else {
      rows.push({ left: null, right: b[j] });
      j++;
    }
  }
  while (i < a.length) rows.push({ left: a[i++], right: null });
  while (j < b.length) rows.push({ left: null, right: b[j++] });
  return rows;
}

// ─── Row ──────────────────────────────────────────────────────────────────

function CompareLineRow({ line, empty }: { line: SubtitleLine | null; empty?: boolean }) {
  if (!line) {
    return (
      <div className="px-5 py-2.5 border-l-2 border-transparent">
        <span className="text-gray-600 italic text-xs select-none">—</span>
      </div>
    );
  }
  return (
    <div
      className={`flex gap-3 px-5 py-2.5 border-l-2 border-transparent hover:bg-white/[0.02] ${
        empty ? 'opacity-40' : ''
      }`}
    >
      <span className="text-gray-500 w-8 text-right flex-shrink-0 select-none text-xs leading-5 font-mono">
        {line.index}
      </span>
      <span className="text-gray-600 w-40 flex-shrink-0 font-mono text-xs leading-5 select-none">
        {line.start} <span className="text-gray-700">→</span> {line.end}
      </span>
      <span className="text-gray-200 break-words leading-5 text-sm whitespace-pre-line">
        {line.text}
      </span>
    </div>
  );
}

function CompareColumnHeader({ label, count }: { label: string; count: number }) {
  return (
    <div className="flex items-center justify-between px-5 py-3 border-b border-white/[0.06]">
      <h4 className="text-sm font-semibold text-gray-200 truncate pr-3">{label || 'Sous-titre'}</h4>
      <span className="text-xs text-gray-500 font-mono shrink-0">
        {count} ligne{count !== 1 ? 's' : ''}
      </span>
    </div>
  );
}

// ─── Component ────────────────────────────────────────────────────────────

interface SubtitleCompareViewerProps {
  filmId: string;
  primaryLines: SubtitleLine[];
  /** Path of the translation currently being viewed — excluded from the dropdown. */
  currentPath: string;
  /** Filename of the translation currently being viewed (left column header). */
  primaryLabel?: string;
  /** Optional: called with the selected comparison path — lets the parent open
   *  its resync panel with this file pre-selected as reference. */
  onUseAsReference?: (path: string) => void;
}

export default function SubtitleCompareViewer({
  filmId,
  primaryLines,
  currentPath,
  primaryLabel,
  onUseAsReference,
}: SubtitleCompareViewerProps) {
  const [options, setOptions] = useState<CompareSubtitle[]>([]);
  const [selectedPath, setSelectedPath] = useState('');
  const [compareLines, setCompareLines] = useState<SubtitleLine[] | null>(null);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const leftRef = useRef<HTMLDivElement>(null);
  const rightRef = useRef<HTMLDivElement>(null);
  const syncLock = useRef(false);

  // Load available comparison subtitles (excluding the viewed translation).
  useEffect(() => {
    let cancelled = false;
    api
      .listCompareSubtitles(filmId)
      .then(items => {
        if (!cancelled) setOptions(items.filter(i => i.path !== currentPath));
      })
      .catch(() => {
        if (!cancelled) setOptions([]);
      });
    return () => { cancelled = true; };
  }, [filmId, currentPath]);

  // Reset the selection whenever the viewed translation changes.
  useEffect(() => {
    setSelectedPath('');
    setCompareLines(null);
    setError(null);
    setLoading(false);
  }, [currentPath]);

  const handleSelect = async (path: string) => {
    setSelectedPath(path);
    setCompareLines(null);
    setError(null);
    if (!path) return;
    setLoading(true);
    try {
      const result = await api.readSubtitleContent(filmId, path);
      setCompareLines(result.lines);
    } catch (e: any) {
      setError(e.message || 'Erreur de chargement du sous-titre de comparaison.');
      setCompareLines(null);
    } finally {
      setLoading(false);
    }
  };

  const hasTimestamps = useMemo(
    () =>
      primaryLines.some(l => typeof l.start === 'number') &&
      (compareLines ? compareLines.some(l => typeof l.start === 'number') : false),
    [primaryLines, compareLines],
  );

  const paired = useMemo(
    () => alignLines(primaryLines, compareLines, hasTimestamps),
    [primaryLines, compareLines, hasTimestamps],
  );

  const selectedOption = options.find(o => o.path === selectedPath);

  // Simple linked scroll: scrolling one column mirrors the other.
  const syncScroll = (source: HTMLDivElement | null, target: HTMLDivElement | null) => {
    if (!source || !target || syncLock.current) return;
    syncLock.current = true;
    target.scrollTop = source.scrollTop;
    requestAnimationFrame(() => { syncLock.current = false; });
  };

  const isComparing = !!selectedPath && !!compareLines;

  return (
    <div className="space-y-3">
      {/* Dropdown */}
      <div className="flex items-center gap-3">
        <label htmlFor="subtitle-compare" className="text-xs text-gray-400 shrink-0">
          Comparer avec…
        </label>
        <select
          id="subtitle-compare"
          className="select-field !py-1.5 !text-xs flex-1 min-w-0"
          value={selectedPath}
          onChange={e => handleSelect(e.target.value)}
          disabled={options.length === 0}
        >
          <option value="">— Aucun —</option>
          {options.map(o => {
            const lang = displayLang(o);
            const langName = LANG_NAMES[lang] || lang.toUpperCase();
            return (
              <option key={o.path} value={o.path}>
                {o.label} · {langName} · {SOURCE_LABELS[o.source] || o.source}
              </option>
            );
          })}
        </select>
        {isComparing && onUseAsReference && (
          <button
            onClick={() => onUseAsReference(selectedPath)}
            className="btn-secondary !py-1.5 !text-xs shrink-0"
            title="Recaler les timings de ce sous-titre sur cette référence"
          >
            <Clock className="w-3 h-3" />
            <span className="hidden sm:inline">Utiliser comme référence</span>
          </button>
        )}
      </div>

      {options.length === 0 && (
        <p className="text-xs text-gray-600 italic">Aucun autre sous-titre disponible pour la comparaison.</p>
      )}

      {error && (
        <div className="flex items-center gap-2 text-xs text-red-400 bg-red-500/10 border border-red-500/20 rounded-lg px-3 py-2">
          <AlertCircle className="w-3.5 h-3.5 shrink-0" />
          <span>{error}</span>
        </div>
      )}

      {loading && (
        <div className="flex items-center justify-center py-12">
          <Loader2 className="w-6 h-6 text-brand-400 animate-spin" />
        </div>
      )}

      {!loading && selectedPath && !compareLines && !error && (
        <div className="py-12 text-center text-gray-500 text-sm">Aucun contenu disponible.</div>
      )}

      {/* Single column (default): the translation fills the whole width. */}
      {!loading && !isComparing && (
        <SubtitleViewer lines={primaryLines} loading={false} />
      )}

      {/* Two columns (comparison chosen): translation left, comparison right. */}
      {!loading && isComparing && (
        <div className="grid grid-cols-1 md:grid-cols-2 rounded-2xl overflow-hidden border border-white/[0.06] bg-white/[0.03]">
          <div className="border-b md:border-b-0 md:border-r border-white/[0.06] flex flex-col">
            <CompareColumnHeader label={primaryLabel || 'Traduction'} count={primaryLines.length} />
            <div
              ref={leftRef}
              onScroll={() => syncScroll(leftRef.current, rightRef.current)}
              className="overflow-y-auto max-h-[60vh] min-h-[300px] scroll-smooth divide-y divide-white/[0.04] flex-1"
            >
              {paired.map((row, idx) => (
                <CompareLineRow key={idx} line={row.left} />
              ))}
            </div>
          </div>
          <div className="flex flex-col">
            <CompareColumnHeader
              label={selectedOption ? selectedOption.label : 'Comparaison'}
              count={compareLines.length}
            />
            <div
              ref={rightRef}
              onScroll={() => syncScroll(rightRef.current, leftRef.current)}
              className="overflow-y-auto max-h-[60vh] min-h-[300px] scroll-smooth divide-y divide-white/[0.04] flex-1"
            >
              {paired.map((row, idx) => (
                <CompareLineRow key={idx} line={row.right} />
              ))}
            </div>
          </div>
        </div>
      )}
    </div>
  );
}
