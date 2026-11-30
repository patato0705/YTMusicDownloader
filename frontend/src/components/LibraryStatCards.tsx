// src/components/LibraryStatCards.tsx
import type { JSX } from 'react';
import { useI18n } from '../contexts/I18nContext';
import type { LibraryStats } from '../api/library';
import { Spinner } from './ui/Spinner';
import { StatCard } from './ui/StatCard';
import { formatNumber } from '../utils';

/**
 * The library in four numbers, on Home and Library: followed artists, albums
 * in the library, downloaded tracks, disk usage. Spinners while `loading`.
 */
export function LibraryStatCards({ stats, loading = false }: { stats: LibraryStats | null; loading?: boolean }): JSX.Element {
  const { t, formatLocale } = useI18n();
  const show = (value: (s: LibraryStats) => string) => (stats ? value(stats) : loading ? <Spinner size="sm" /> : '-');

  return (
    <div className="grid grid-cols-2 lg:grid-cols-4 gap-3 sm:gap-4">
      <StatCard
        icon="mic"
        label={t('library.stats.artists')}
        value={show((s) => formatNumber(s.artists.total, formatLocale))}
      />
      <StatCard
        icon="disc"
        label={t('library.stats.albums')}
        value={show((s) => formatNumber(s.albums.downloaded, formatLocale))}
      />
      <StatCard
        icon="music"
        label={t('library.stats.tracks')}
        value={show((s) => formatNumber(s.tracks.downloaded, formatLocale))}
      />
      <StatCard
        icon="database"
        label={t('library.stats.diskUsage')}
        shortLabel={t('library.stats.diskUsageShort')}
        value={show((s) => `${s.storage.gb.toLocaleString(formatLocale, { minimumFractionDigits: 1, maximumFractionDigits: 1 })} GB`)}
        info={t('library.stats.diskUsageInfo')}
      />
    </div>
  );
}
