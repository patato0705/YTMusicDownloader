// src/components/MediaList.tsx
import React from 'react';
import { useI18n } from '../contexts/I18nContext';
import { ArtistLinks } from './ArtistLinks';
import { CardLink, StatusPip, SUBTITLE_CONTROL, albumTypeKey, statusLabelKey } from './MediaCard';
import { Artwork } from './ui/Artwork';
import { artistNames } from '../utils';
import type { ArtistRef, MediaStatus } from '../types';

export type MediaListKind = 'artist' | 'album';

// Column widths are shared by the header and the rows so they line up. Columns
// appear as the viewport grows: phones get thumb + title + status pip, `sm` adds
// the track progress, `lg` the text columns (and the header), `xl` the date.
const COLUMNS = {
  artist: 'hidden lg:block w-44 xl:w-56 2xl:w-72 shrink-0',
  albums: 'hidden lg:block w-16 shrink-0 text-right',
  type: 'hidden lg:block w-16 shrink-0',
  year: 'hidden lg:block w-12 shrink-0',
  tracks: 'hidden sm:block w-36 xl:w-52 shrink-0',
  date: 'hidden xl:block w-28 shrink-0',
  status: 'w-6 lg:w-32 shrink-0',
};

const HEADER_CELL = 'text-xs font-semibold text-muted-foreground truncate';

/** Whether the list has a status column, read by its rows */
const StatusColumn = React.createContext(true);

interface MediaListProps {
  kind: MediaListKind;
  children: React.ReactNode;
  /** Leave out the status column, e.g. when no row has anything to report */
  showStatus?: boolean;
  className?: string;
}

/** Glass panel holding MediaRows of one kind, with a column header on large screens */
export const MediaList: React.FC<MediaListProps> = ({ kind, children, showStatus = true, className = '' }) => {
  const { t } = useI18n();
  const isArtist = kind === 'artist';

  return (
    <div className={`glass rounded-2xl overflow-hidden ${className}`}>
      <div className="hidden lg:flex items-center gap-4 px-4 py-2 border-b border-slate-200/60 dark:border-white/10 bg-slate-50/60 dark:bg-white/3">
        {/* Spacer matching the thumbnail column */}
        <div className="w-12 shrink-0" />
        <div className={`flex-1 min-w-0 ${HEADER_CELL}`}>{t('library.columns.name')}</div>
        {isArtist ? (
          <div className={`${COLUMNS.albums} ${HEADER_CELL}`}>{t('library.columns.albums')}</div>
        ) : (
          <>
            <div className={`${COLUMNS.artist} ${HEADER_CELL}`}>{t('library.columns.artist')}</div>
            <div className={`${COLUMNS.type} ${HEADER_CELL}`}>{t('library.columns.type')}</div>
            <div className={`${COLUMNS.year} ${HEADER_CELL}`}>{t('library.columns.year')}</div>
          </>
        )}
        <div className={`${COLUMNS.tracks} ${HEADER_CELL}`}>{t('library.columns.tracks')}</div>
        <div className={`${COLUMNS.date} ${HEADER_CELL}`}>
          {t(isArtist ? 'library.columns.followed' : 'library.columns.added')}
        </div>
        {showStatus && <div className={`${COLUMNS.status} ${HEADER_CELL}`}>{t('library.columns.status')}</div>}
      </div>

      <div className="divide-y divide-slate-200/60 dark:divide-white/10">
        <StatusColumn.Provider value={showStatus}>{children}</StatusColumn.Provider>
      </div>
    </div>
  );
};

interface MediaRowProps {
  id: string;
  title: string;
  /** Everyone it's credited to, albums only */
  artists?: ArtistRef[];
  thumbnail?: string;
  type: MediaListKind;
  albumType?: string;
  year?: string;
  mediaStatus?: MediaStatus;
  albumsCount?: number;
  tracksTotal?: number;
  tracksDownloaded?: number;
  /** ISO timestamp of when the item joined the library */
  date?: string | null;
  /** Why this item is in the results when it didn't match by name (e.g. a track inside it did) */
  matchHint?: string;
  /** A state besides the download status (a MediaTag: excluded, removed from YouTube Music) */
  tag?: React.ReactNode;
  /** Page the row opens: renders a real link (middle-click, open in new tab) */
  to?: string;
  onClick?: () => void;
  /** A small button right after the title (e.g. a like) */
  titleAction?: React.ReactNode;
}

/** Shown in a column with nothing to show */
const NONE = '-';

function formatDate(iso: string | null | undefined, locale: string): string {
  if (!iso) return NONE;
  const date = new Date(iso);
  if (Number.isNaN(date.getTime())) return NONE;
  return new Intl.DateTimeFormat(locale, { year: 'numeric', month: 'short', day: 'numeric' }).format(date);
}

export const MediaRow: React.FC<MediaRowProps> = ({
  title,
  artists = [],
  thumbnail,
  type,
  albumType,
  year,
  mediaStatus,
  albumsCount,
  tracksTotal,
  tracksDownloaded,
  date,
  matchHint,
  tag,
  to,
  onClick,
  titleAction,
}) => {
  const { t, formatLocale } = useI18n();
  // A row can lack a name (an artist followed by an id YouTube Music doesn't
  // know): never an empty heading or a link with no text
  const shownTitle = title.trim() || t(type === 'artist' ? 'common.unknownArtist' : 'common.untitled');
  const showStatus = React.useContext(StatusColumn);
  const isArtist = type === 'artist';
  const typeLabel = isArtist ? null : t(albumTypeKey(albumType));

  const total = tracksTotal ?? 0;
  const downloaded = tracksDownloaded ?? 0;
  const hasTracks = total > 0;
  const complete = hasTracks && downloaded >= total;
  const progress = hasTracks ? Math.min(100, Math.round((downloaded / total) * 100)) : 0;
  const tracksText = hasTracks ? `${downloaded}/${total}` : NONE;
  // A complete count needs no "x/x": the same wording as the tracks column
  const tracksLabel = complete ? t('album.trackCount', { count: total }) : t('library.meta.trackCount', { tracks: tracksText });

  // Everything that has no column at the current width gets folded into the
  // line under the title, in the columns' order, so no info is lost on small screens.
  const names = artistNames(artists);
  const artistLinks = names && <ArtistLinks artists={artists} linkClassName={SUBTITLE_CONTROL} />;
  const compactMeta = isArtist
    ? t('library.meta.albumCount', { count: albumsCount ?? 0 })
    : [typeLabel, year].filter(Boolean).join(' · ');

  return (
    <div className="group relative flex items-center gap-3 md:gap-4 px-3 md:px-4 py-2.5 transition-colors duration-200 hover:bg-slate-100/70 dark:hover:bg-white/5">
      <CardLink to={to} onClick={onClick} label={shownTitle} className="w-full focus-visible:ring-inset" />
      <div className="contents pointer-events-none">
        {/* Artwork */}
        <div
          className={`relative w-11 h-11 md:w-12 md:h-12 shrink-0 overflow-hidden bg-slate-200 dark:bg-zinc-800 ring-1 ring-slate-900/5 dark:ring-white/10 ${
            isArtist ? 'rounded-full' : 'rounded-lg'
          }`}
        >
          <Artwork
            src={thumbnail}
            kind={type}
            className="w-full h-full transition-transform duration-500 ease-out group-hover:scale-105"
          />
        </div>

        {/* Title + compact meta */}
        <div className="flex-1 min-w-0">
          <div className="flex items-center gap-1.5 min-w-0">
            <h3 className="font-semibold text-sm text-foreground truncate transition-colors group-hover:text-accent-600 dark:group-hover:text-accent-400">
              {shownTitle}
            </h3>
            {titleAction && <div className="relative z-10 shrink-0 -my-1 pointer-events-auto">{titleAction}</div>}
            {tag && <div className="shrink-0">{tag}</div>}
          </div>
          <p className="text-xs text-muted-foreground truncate lg:hidden">
            {!isArtist && artistLinks}
            {!isArtist && names && compactMeta && ' · '}
            {compactMeta}
            <span className="sm:hidden">
              {(compactMeta || (!isArtist && names)) && ' · '}
              {tracksLabel}
            </span>
          </p>
          {matchHint && (
            <p className="text-xs text-accent-600 dark:text-accent-400 truncate" title={matchHint}>
              {matchHint}
            </p>
          )}
        </div>

        {/* Large-screen columns */}
        {isArtist ? (
          <div className={`${COLUMNS.albums} text-sm tabular-nums text-muted-foreground`}>{albumsCount ?? 0}</div>
        ) : (
          <>
            <div className={`${COLUMNS.artist} text-sm text-muted-foreground truncate`} title={names}>{artistLinks || NONE}</div>
            <div className={COLUMNS.type}>
              <span className="inline-block rounded-full bg-slate-200/70 dark:bg-white/10 px-2 py-0.5 text-xs font-medium text-muted-foreground">
                {typeLabel}
              </span>
            </div>
            <div className={`${COLUMNS.year} text-sm tabular-nums text-muted-foreground`}>{year || NONE}</div>
          </>
        )}

        {/* Track progress: a bar only while there is something left to get */}
        <div className={COLUMNS.tracks}>
          <div className="flex items-center gap-2">
            {hasTracks && !complete && (
              <div className="h-1.5 flex-1 rounded-full bg-slate-200 dark:bg-white/10 overflow-hidden">
                <div
                  className={`h-full rounded-full transition-[width] duration-500 ${
                    mediaStatus === 'failed' ? 'bg-red-600 dark:bg-red-500' : 'bg-accent-600 dark:bg-accent-500'
                  }`}
                  style={{ width: `${progress}%` }}
                />
              </div>
            )}
            <span className={`shrink-0 text-sm tabular-nums text-muted-foreground ${hasTracks && !complete ? 'w-16 text-right' : ''}`}>
              {complete ? tracksLabel : tracksText}
            </span>
          </div>
        </div>

        {/* Date */}
        <div className={`${COLUMNS.date} text-sm text-muted-foreground truncate`}>{formatDate(date, formatLocale)}</div>

        {/* Status: a pip on small screens, pip and label from lg up */}
        {showStatus && (
          <div className={`${COLUMNS.status} flex items-center gap-2`}>
            {mediaStatus && (
              <>
                <StatusPip status={mediaStatus} className="shadow-xs ring-2 ring-white dark:ring-zinc-900" />
                <span className="hidden lg:inline text-xs font-medium text-muted-foreground truncate">
                  {t(statusLabelKey(mediaStatus))}
                </span>
              </>
            )}
          </div>
        )}
      </div>
    </div>
  );
};
