import { useEffect } from 'react';
import { createPortal } from 'react-dom';
import { motion } from 'framer-motion';
import { History } from 'lucide-react';
import { Button } from './ui';
import { useI18n } from '../lib/i18n';
import type { ExistingProject } from '../lib/api';

/** Confirmation shown before a re-transcription overwrites an existing project.
 *
 *  The safe action is KEEP (the old .mai.json is copied to a timestamped
 *  sibling and remains a normal project in Storage), so it carries the primary
 *  style; overwrite is the danger-styled alternative, never the default.
 *  Portal + backdrop for the same stacking-context reason as every modal here.
 */
export function ExistingProjectDialog({
  existing,
  onKeep,
  onOverwrite,
  onCancel,
}: {
  existing: ExistingProject;
  onKeep: () => void;
  onOverwrite: () => void;
  onCancel: () => void;
}) {
  const { t, tf, lang } = useI18n();

  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      if (e.key === 'Escape') onCancel();
    };
    document.addEventListener('keydown', onKey);
    return () => document.removeEventListener('keydown', onKey);
  }, [onCancel]);

  const when = existing.mtime
    ? new Date(existing.mtime).toLocaleString(
        lang === 'zh' ? 'zh-CN' : 'en-GB', { hour12: false })
    : '—';
  const modeLabel = existing.mode === 'clean'
    ? t('t.tx.mode.clean')
    : existing.mode === 'verbatim' ? t('t.tx.mode.verbatim') : '';
  const meta = [
    existing.model_label ?? '',
    modeLabel,
    existing.hotwords_count != null
      ? tf('t.tx.keywordsN', { n: existing.hotwords_count })
      : '',
  ].filter(Boolean).join(' · ');
  const stem = (existing.name ?? '').replace(/\.mai\.json$/i, '');

  return createPortal(
    <>
      <motion.div
        initial={{ opacity: 0 }}
        animate={{ opacity: 1 }}
        transition={{ duration: 0.16 }}
        className="fixed inset-0 z-[60] bg-black/35"
        onClick={onCancel}
      />
      <div className="pointer-events-none fixed inset-0 z-[61] grid place-items-center p-6">
        {/* y+scale only: an opacity animation on a glass surface isolates the
            compositor layer and breaks backdrop-filter sampling */}
        <motion.div
          initial={{ y: 10, scale: 0.98 }}
          animate={{ y: 0, scale: 1 }}
          transition={{ duration: 0.18, ease: [0.22, 1, 0.36, 1] }}
          role="dialog"
          aria-modal="true"
          aria-labelledby="existing-project-title"
          className="glass-modal pointer-events-auto flex w-full max-w-[480px] flex-col rounded-(--radius-l) p-5"
        >
          <div className="flex items-start gap-3">
            <span className="grid h-9 w-9 shrink-0 place-items-center rounded-(--radius-s) bg-primary-dim text-primary">
              <History size={16} strokeWidth={2} />
            </span>
            <div className="min-w-0 flex-1">
              <p
                id="existing-project-title"
                className="text-[14px] font-semibold text-ink-1"
              >
                {t('t.existing.title')}
              </p>
              <p className="mt-1 text-[12px] leading-relaxed text-ink-2">
                {tf('t.existing.desc', {
                  name: existing.name ?? '', time: when,
                })}
              </p>
            </div>
          </div>

          {meta && (
            <p className="mt-3 rounded-(--radius-s) border border-line-1 bg-ink-1/5 px-3 py-2 font-mono text-[11px] text-ink-2">
              {meta}
            </p>
          )}

          <p className="mt-3 text-[11px] leading-relaxed text-ink-3">
            {tf('t.existing.archiveHint', { stem })}
          </p>

          <div className="mt-4 flex flex-wrap items-center justify-end gap-2">
            <Button variant="ghost" onClick={onCancel}>
              {t('t.existing.cancel')}
            </Button>
            <Button variant="danger" onClick={onOverwrite}>
              {t('t.existing.overwrite')}
            </Button>
            <Button variant="primary" onClick={onKeep} autoFocus>
              {t('t.existing.keep')}
            </Button>
          </div>
        </motion.div>
      </div>
    </>,
    document.body,
  );
}
