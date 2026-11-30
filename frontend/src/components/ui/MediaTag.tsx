// src/components/ui/MediaTag.tsx
import React from 'react';
import { useI18n } from '../../contexts/I18nContext';
import { Pill } from './Pill';
import { ICON_PATHS } from './icons';

/** A state of an artist or album other than its download status */
export type MediaTagKind = 'excluded' | 'removed';

/** Dashed and muted: something out of the library, or out of YouTube Music (a removed track too) */
export const OUT_TONE = 'bg-slate-500/10 text-slate-700 dark:text-slate-300 border-slate-400/40 dark:border-slate-500/40 border-dashed';

const TAGS: Record<MediaTagKind, { labelKey: string; titleKey?: string; icon: string }> = {
  // Deleted or unfollowed: nothing automatic brings it back
  excluded: { labelKey: 'exclusion.badge', icon: ICON_PATHS.ban },
  // Gone from YouTube Music, nothing replacing it
  removed: { labelKey: 'album.removedTag', titleKey: 'album.removedBadge', icon: ICON_PATHS.info },
};

/** The tag of a card or row, its details on hover (the item's own page explains it in full) */
export const MediaTag: React.FC<{ kind: MediaTagKind; title?: string; className?: string }> = ({ kind, title, className = '' }) => {
  const { t } = useI18n();
  const tag = TAGS[kind];
  return (
    <Pill
      tone={OUT_TONE}
      icon={tag.icon}
      label={t(tag.labelKey)}
      title={title ?? (tag.titleKey ? t(tag.titleKey) : undefined)}
      className={className}
    />
  );
};
