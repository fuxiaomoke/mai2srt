import { useEffect, useId, useRef, useState } from 'react';
import { createPortal } from 'react-dom';
import { AnimatePresence, motion } from 'framer-motion';
import { AudioLines, Check, ChevronDown, KeyRound, Plus, X } from 'lucide-react';
import { Card } from './ui';
import { useI18n, type Key } from '../lib/i18n';
import type { TranscribeInfo, TranscribeSettings } from '../lib/api';

/** One row under the subtitle-params card: which playground generation, which
 *  transcript style, and the keyword list. Same anatomy as the params card
 *  (icon chip + one summary line + controls on the right) so the page reads as
 *  one material instead of a second, unrelated toolbar.
 *
 *  The keyword editor EXPANDS THIS CARD IN PLACE (the user rejected a floating
 *  popover: a second surface read as a different material and its colours had
 *  to be re-derived). Everything below the header row therefore uses the same
 *  glass card, the same border tokens and the same text colours as the rest of
 *  the page -- no portal, no second background.
 *
 *  Height-only reveal for the same reason the stage timeline uses one: a glass
 *  card lives inside, and opacity animation breaks backdrop-filter sampling
 *  mid-fade (the "glass flash" bug). */
export function TranscribeOptionsCard({
  info,
  onChange,
}: {
  info: TranscribeInfo | null;
  onChange: (next: TranscribeSettings) => void;
}) {
  const { t, tf } = useI18n();
  const settings = info?.settings;
  const model = info?.models.find((m) => m.key === settings?.model);
  const mode = (settings?.mode ?? 'verbatim') as 'verbatim' | 'clean';
  const terms = settings?.hotwords ?? [];
  const supportsKeywords = !!model?.hotwords;

  const [open, setOpen] = useState(false);
  const [draft, setDraft] = useState('');
  const [error, setError] = useState<string | null>(null);
  const inputRef = useRef<HTMLInputElement>(null);
  const panelId = useId();

  // the model name in the summary IS the generation control: switching is a
  // per-material decision (terminology -> 2.5, a stubborn file -> 2), so it
  // belongs on this page, not two navigations away in Settings.
  const [modelOpen, setModelOpen] = useState(false);
  const modelBtnRef = useRef<HTMLButtonElement>(null);
  const modelMenuRef = useRef<HTMLDivElement>(null);
  const [menuPos, setMenuPos] = useState({ left: 0, top: 0, up: false });

  useEffect(() => {
    if (!modelOpen) return;
    const onPointer = (e: MouseEvent) => {
      const target = e.target as Node;
      if (!modelBtnRef.current?.contains(target)
          && !modelMenuRef.current?.contains(target)) {
        setModelOpen(false);
      }
    };
    const onKey = (e: KeyboardEvent) => {
      if (e.key === 'Escape') setModelOpen(false);
    };
    document.addEventListener('mousedown', onPointer);
    document.addEventListener('keydown', onKey);
    return () => {
      document.removeEventListener('mousedown', onPointer);
      document.removeEventListener('keydown', onKey);
    };
  }, [modelOpen]);

  function toggleModelMenu() {
    if (!modelOpen && modelBtnRef.current) {
      const r = modelBtnRef.current.getBoundingClientRect();
      const h = (info?.models.length ?? 2) * 37 + 8;
      const up = window.innerHeight - r.bottom - 8 < h && r.top - 8 > h;
      setMenuPos({
        left: Math.max(12, Math.min(r.left, window.innerWidth - 232)),
        top: up ? r.top - h - 6 : r.bottom + 6,
        up,
      });
    }
    setModelOpen((v) => !v);
  }

  const limits = info?.limits ?? { terms: 1000, term_chars: 50, chars: 8000 };
  const chars = terms.join('\n').length;

  /** Expanding resets the transient editor state; the saved terms live in the
   *  server-side settings, so nothing is lost by collapsing. */
  function toggleOpen() {
    const next = !open;
    setOpen(next);
    setDraft('');
    setError(null);
    // after the height transition has started, so the input is visible first
    if (next) window.setTimeout(() => inputRef.current?.focus(), 180);
  }

  /** Commit one term (or a pasted list) -- the same rules the playground UI
   *  applies, plus the Chinese comma, because a Chinese keyboard produces it
   *  far more often than the ASCII one. */
  function commit(raw: string) {
    const pieces = raw.split(/[,，\n\r]+/).map((p) => p.trim()).filter(Boolean);
    if (!pieces.length) return;
    let next = [...terms];
    let problem: string | null = null;
    for (const piece of pieces) {
      if (next.length >= limits.terms) {
        problem = tf('t.tx.dialog.tooMany', { n: limits.terms });
        break;
      }
      if (piece.length > limits.term_chars) {
        problem = tf('t.tx.dialog.tooLong', { n: limits.term_chars });
        break;
      }
      if (next.some((x) => x.toLowerCase() === piece.toLowerCase())) {
        problem = t('t.tx.dialog.dup');
        continue;
      }
      const candidate = [...next, piece];
      if (candidate.join('\n').length > limits.chars) {
        problem = tf('t.tx.dialog.tooBig', { max: limits.chars });
        break;
      }
      next = candidate;
    }
    setError(problem);
    if (next.length !== terms.length && settings) {
      onChange({ ...settings, hotwords: next });
    }
    setDraft('');
  }

  function removeTerm(term: string) {
    if (!settings) return;
    setError(null);
    onChange({ ...settings, hotwords: terms.filter((x) => x !== term) });
  }

  function clearAll() {
    if (!settings || !terms.length) return;
    onChange({ ...settings, hotwords: [] });
    setError(null);
  }

  const modeOptions: { id: 'verbatim' | 'clean'; label: Key; hint: Key }[] = [
    { id: 'verbatim', label: 't.tx.mode.verbatim', hint: 't.tx.mode.verbatimHint' },
    { id: 'clean', label: 't.tx.mode.clean', hint: 't.tx.mode.cleanHint' },
  ];

  const modeLabel = t(mode === 'clean' ? 't.tx.mode.clean' : 't.tx.mode.verbatim');
  const kwLabel = terms.length
    ? tf(supportsKeywords ? 't.tx.keywordsN' : 't.tx.keywordsN25',
         { n: terms.length })
    : t('t.tx.keywordsNone');

  return (
    <Card className={`flex flex-col px-4 py-2.5 ${info ? '' : 'invisible'}`}>
      {/* header row: identical height to the collapsed state, so expanding
          only ever adds content below it */}
      <div className="flex flex-wrap items-center gap-3">
        <span className="grid h-7 w-7 shrink-0 place-items-center rounded-(--radius-s) bg-primary-dim text-primary">
          <AudioLines size={13} strokeWidth={2} />
        </span>
        <span className="flex min-w-0 flex-1 items-center gap-1.5 text-[12px] text-ink-2">
          <button
            ref={modelBtnRef}
            type="button"
            onClick={toggleModelMenu}
            aria-haspopup="menu"
            aria-expanded={modelOpen}
            aria-label={t('s.model.title')}
            title={t('s.model.hint')}
            className="-mx-0.5 inline-flex h-7 min-w-0 shrink items-center gap-1 rounded-full border border-line-1 bg-ink-1/5 px-2.5 font-medium text-ink-1 transition-colors duration-(--dur-in) hover:border-primary/40 hover:bg-primary-dim hover:text-primary"
          >
            <span className="truncate">{model?.label ?? '—'}</span>
            <ChevronDown
              size={11}
              strokeWidth={2}
              className={`shrink-0 transition-transform duration-(--dur-in) ${modelOpen ? 'rotate-180' : ''}`}
            />
          </button>
          <span className="shrink-0 text-ink-3">·</span>
          <span className="shrink-0">{modeLabel}</span>
          <span className="shrink-0 text-ink-3">·</span>
          <span className="truncate">{kwLabel}</span>
        </span>
        <div className="flex shrink-0 items-center gap-2">
          <div
            role="radiogroup"
            aria-label={t('t.tx.mode')}
            className="inline-flex h-7 items-center rounded-(--radius-s) border border-line-1 p-0.5"
          >
            {modeOptions.map((o) => {
              const on = mode === o.id;
              return (
                <button
                  key={o.id}
                  type="button"
                  role="radio"
                  aria-checked={on}
                  title={t(o.hint)}
                  onClick={() => settings && !on
                    && onChange({ ...settings, mode: o.id })}
                  className={`h-6 rounded-[6px] px-2.5 text-[11.5px] transition-colors duration-(--dur-in) ${
                    on
                      ? 'bg-primary-dim font-medium text-primary'
                      : 'text-ink-2 hover:bg-hover'
                  }`}
                >
                  {t(o.label)}
                </button>
              );
            })}
          </div>
          {supportsKeywords && (
            <button
              type="button"
              aria-expanded={open}
              aria-controls={open ? panelId : undefined}
              onClick={toggleOpen}
              className={`inline-flex h-7 items-center gap-1.5 rounded-(--radius-s) border px-2.5 text-[11.5px] transition-colors duration-(--dur-in) ${
                open
                  ? 'border-primary/50 bg-primary-dim text-primary'
                  : 'border-line-1 text-ink-2 hover:border-primary/40 hover:bg-hover hover:text-primary'
              }`}
            >
              <KeyRound size={12} strokeWidth={2} />
              {t('t.tx.keywords')}
              {terms.length > 0 && (
                <span className="inline-flex h-4 min-w-[17px] items-center justify-center rounded-[4px] bg-primary-dim px-1 text-[10px] font-medium tabular-nums text-primary">
                  {terms.length}
                </span>
              )}
              <ChevronDown
                size={11}
                strokeWidth={2}
                className={`shrink-0 transition-transform duration-(--dur-in) ${open ? 'rotate-180' : ''}`}
              />
            </button>
          )}
        </div>
      </div>

      {/* the expanded editor: same card, same tokens -- a divider marks the
          boundary instead of a second surface */}
      <AnimatePresence initial={false}>
        {open && settings && (
          <motion.div
            id={panelId}
            key="keywords"
            initial={{ height: 0 }}
            animate={{ height: 'auto' }}
            exit={{ height: 0 }}
            transition={{ duration: 0.2, ease: [0.22, 1, 0.36, 1] }}
            className="overflow-hidden"
          >
            <div className="mt-3 flex flex-col gap-2.5 border-t border-line-1 pt-3">
              <span className="text-[12.5px] font-semibold text-ink-1">
                {t('t.tx.keywords')}
              </span>
              <p className="text-[12px] leading-relaxed text-ink-2">
                {t('t.tx.dialog.desc')}
              </p>

              <div className="glass-input flex max-h-40 min-h-[42px] flex-wrap items-center gap-1.5 overflow-y-auto rounded-(--radius-s) p-1.5">
                {terms.map((term) => (
                  <span
                    key={term}
                    className="inline-flex max-w-full items-center gap-1 rounded-[6px] border border-line-1 bg-surface px-2 py-0.5 text-[12px] text-ink-1"
                  >
                    <span className="truncate">{term}</span>
                    <button
                      type="button"
                      onClick={() => removeTerm(term)}
                      aria-label={`${term} ×`}
                      className="grid h-3.5 w-3.5 shrink-0 place-items-center rounded-[3px] text-ink-3 transition-colors hover:bg-hover hover:text-primary"
                    >
                      <X size={10} strokeWidth={2.4} />
                    </button>
                  </span>
                ))}
                <input
                  ref={inputRef}
                  value={draft}
                  onChange={(e) => setDraft(e.target.value)}
                  onKeyDown={(e) => {
                    // IME safety: while the Chinese/Japanese input method is
                    // composing, Enter and comma belong to the IME, not to us
                    if (e.nativeEvent.isComposing) return;
                    if (e.key === 'Enter' || e.key === ',' || e.key === '，') {
                      e.preventDefault();
                      commit(draft);
                    } else if (e.key === 'Backspace' && !draft && terms.length) {
                      removeTerm(terms[terms.length - 1]);
                    } else if (e.key === 'Escape') {
                      setOpen(false);
                    }
                  }}
                  placeholder={terms.length
                    ? t('t.tx.dialog.chipPlaceholder')
                    : t('t.tx.dialog.placeholder')}
                  className="h-6 min-w-[120px] flex-1 bg-transparent px-1 text-[12.5px] text-ink-1 outline-none placeholder:text-ink-3"
                />
                {draft.trim() && (
                  <button
                    type="button"
                    onClick={() => commit(draft)}
                    className="inline-flex h-6 shrink-0 items-center gap-1 rounded-[5px] border border-line-1 px-2 text-[11px] text-ink-2 transition-colors hover:border-primary/40 hover:bg-hover hover:text-primary"
                  >
                    <Plus size={10} strokeWidth={2.4} /> {t('t.tx.dialog.add')}
                  </button>
                )}
              </div>

              {error && <p className="text-[11.5px] text-err">{error}</p>}

              <div className="flex items-center justify-between gap-3 text-[11.5px] text-ink-2">
                <span>{tf('t.tx.dialog.count', { n: terms.length })}</span>
                <span className="tabular-nums">
                  {tf('t.tx.dialog.chars', { n: chars, max: limits.chars })}
                </span>
              </div>

              <div className="flex items-center justify-between gap-2">
                <button
                  type="button"
                  onClick={clearAll}
                  disabled={!terms.length}
                  className="text-[12px] text-ink-2 transition-colors hover:text-err disabled:cursor-not-allowed disabled:opacity-40"
                >
                  {t('t.tx.dialog.clearAll')}
                </button>
                <button
                  type="button"
                  onClick={() => setOpen(false)}
                  className="inline-flex h-7 items-center gap-1 rounded-(--radius-s) px-2 text-[12px] text-ink-2 transition-colors hover:bg-hover hover:text-ink-1"
                >
                  {t('t.tx.dialog.collapse')}
                  <ChevronDown size={11} strokeWidth={2} className="rotate-180" />
                </button>
              </div>
            </div>
          </motion.div>
        )}
      </AnimatePresence>

      {/* generation menu: portaled for the same stacking-context reason every
          dropdown here is (glass cards make backdrop-filter contexts) */}
      {createPortal(
        <AnimatePresence>
          {modelOpen && settings && info && (
            <motion.div
              ref={modelMenuRef}
              initial={{ opacity: 0, y: menuPos.up ? 5 : -5 }}
              animate={{ opacity: 1, y: 0 }}
              exit={{ opacity: 0, y: menuPos.up ? 5 : -5 }}
              transition={{ duration: 0.16, ease: [0.22, 1, 0.36, 1] }}
              style={{
                position: 'fixed',
                left: menuPos.left,
                top: menuPos.top,
                width: 220,
                zIndex: 60,
              }}
              role="menu"
              aria-label={t('s.model.title')}
              className="glass-menu rounded-(--radius-m) p-1"
            >
              {info.models.map((m) => {
                const on = m.key === settings.model;
                return (
                  <button
                    key={m.key}
                    type="button"
                    role="menuitemradio"
                    aria-checked={on}
                    onClick={() => {
                      onChange({ ...settings, model: m.key });
                      // keyword editing only exists on 2.5: leaving an open
                      // editor behind a now-hidden trigger would be a dead end
                      if (!m.hotwords) setOpen(false);
                      setModelOpen(false);
                    }}
                    className={`flex w-full items-center justify-between gap-2 rounded-(--radius-s) px-2.5 py-2 text-left text-[12.5px] transition-colors duration-(--dur-in) ${
                      on
                        ? 'bg-primary-dim text-primary'
                        : 'text-ink-1 hover:bg-hover'
                    }`}
                  >
                    <span className="truncate">{m.label}</span>
                    {on && <Check size={13} strokeWidth={2.4} className="shrink-0" />}
                  </button>
                );
              })}
            </motion.div>
          )}
        </AnimatePresence>,
        document.body,
      )}
    </Card>
  );
}
