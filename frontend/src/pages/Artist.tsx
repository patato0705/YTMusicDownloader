// src/pages/Artist.tsx
import { useEffect, useRef, useState } from 'react';
import type { JSX } from 'react';
import { useParams, useNavigate } from 'react-router-dom';
import { useI18n } from '../contexts/I18nContext';
import { useAuth } from '../contexts/AuthContext';
import { useJobActivity } from '../contexts/JobActivityContext';
import { getArtist, followArtist, unfollowArtist } from '../api/artists';
import type { ArtistPage, ArtistRelease } from '../api/artists';
import { deleteLibraryArtist } from '../api/library';
import { getImageUrl } from '../api/media';
import { useLikeSync } from '../hooks/useLikeSync';
import { MEDIA_GRID, MediaCard } from '../components/MediaCard';
import { MediaTag } from '../components/ui/MediaTag';
import { Artwork } from '../components/ui/Artwork';
import { Button } from '../components/ui/Button';
import { BackButton } from '../components/ui/BackButton';
import { LikeButton } from '../components/ui/LikeButton';
import { Toast } from '../components/ui/Toast';
import { ConfirmDialog } from '../components/ui/ConfirmDialog';
import { SectionHeader } from '../components/ui/SectionHeader';
import { GenreChips } from '../components/ui/GenreChips';
import { ExclusionNote } from '../components/ui/ExclusionNote';
import { useCountryName } from '../config/charts';
import { EmptyState, ErrorBanner, LoadingState } from '../components/ui/PageStatus';
import { categorizeAlbums, getAlbumStatus, apiErrorMessage, albumPath, artistPath, isServerUnreachable } from '../utils';
import { Icon } from '../components/ui/icons';

export default function Artist(): JSX.Element {
  const { artistId } = useParams<{ artistId: string }>();
  const [page, setPage] = useState<ArtistPage | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [actionLoading, setActionLoading] = useState(false);
  const [toast, setToast] = useState<{ message: string; type: 'success' | 'error' } | null>(null);
  const [unfollowConfirm, setUnfollowConfirm] = useState(false);
  const [deleteConfirm, setDeleteConfirm] = useState(false);
  const [deleteLoading, setDeleteLoading] = useState(false);
  const navigate = useNavigate();
  const { t, locale } = useI18n();
  const countryName = useCountryName();
  const { user } = useAuth();
  const { revision, refresh: refreshJobs, downloadsPausedUntil } = useJobActivity();
  // The queue revision the artist on screen is up to date with
  const fetchedRevision = useRef(revision);
  const isAdmin = user?.role === 'administrator';
  // Visitors are read-only: follow/unfollow and likes are member+ actions on the backend
  const canFollow = isAdmin || user?.role === 'member';

  // Put back if the server says no
  const likeSync = useLikeSync((_, liked, err) => {
    setPage((current) => current && { ...current, liked });
    setToast({ message: t(isServerUnreachable(err) ? 'common.serverUnreachable' : 'artist.likeError'), type: 'error' });
  });

  const fetchArtist = async (id: string): Promise<ArtistPage> => {
    fetchedRevision.current = revision;
    const data = await getArtist(id);
    // A heart clicked but not saved yet keeps what the screen shows
    const liked = likeSync.unsaved().get(data.artist.id);
    return liked === undefined ? data : { ...data, liked };
  };

  useEffect(() => {
    if (!artistId) return;
    let cancelled = false;

    setLoading(true);
    setError(null);
    fetchArtist(artistId)
      .then((data) => { if (!cancelled) setPage(data); })
      .catch((err) => {
        console.error('Failed to load artist:', err);
        if (!cancelled) setError(apiErrorMessage(err, t, t('artist.notFound')));
      })
      .finally(() => { if (!cancelled) setLoading(false); });

    return () => { cancelled = true; };
  // eslint-disable-next-line react-hooks/exhaustive-deps -- reloaded for another artist only (a new revision refreshes below); fetchArtist reads the latest revision when called
  }, [artistId]);

  // Keep the album badges in step with the job queue. Only for artists
  // followed in full: for the others this endpoint goes out to YTMusic
  // (see routers/artists.py), far too costly to repeat here.
  const source = page?.source;
  useEffect(() => {
    if (!artistId || source !== 'database' || revision === fetchedRevision.current) return;
    let cancelled = false;

    fetchArtist(artistId)
      .then((data) => { if (!cancelled) setPage(data); })
      .catch((err) => console.error('Failed to refresh artist:', err));

    return () => { cancelled = true; };
  // eslint-disable-next-line react-hooks/exhaustive-deps -- fetchArtist reads the latest revision when called
  }, [artistId, revision, source]);

  if (loading) return <LoadingState />;

  if (error || !page) {
    return (
      <div className="space-y-6 py-8">
        <ErrorBanner title={t('common.error')}>{error || t('artist.notFound')}</ErrorBanner>
        <Button onClick={() => navigate('/browse')} variant="primary">
          <Icon name="arrowLeft" className="w-4 h-4 mr-2" />{t('common.back')}
        </Button>
      </div>
    );
  }

  const { artist, albums: releases } = page;
  // Its main id, which the link may not have (an artist can have two)
  const id = artist.id;
  const followed = page.subscription_mode === 'full';
  // Only artists of the library can be liked: their similar artists are known
  const inLibrary = page.subscription_mode != null;
  // What an admin can delete: a subscription, or a row left without one
  const deletable = isAdmin && (inLibrary || page.in_library);
  const { albums, singles } = categorizeAlbums(releases);
  // Nothing here to follow or like: it points to the artists of the same name
  const notArtist = page.channel || page.empty;

  const handleFollow = async () => {
    if (followed) {
      setUnfollowConfirm(true);
      return;
    }

    setActionLoading(true);
    try {
      await followArtist(id, artist.name);
      // Following likes it too, which a heart click still waiting mustn't
      // undo; and lifts its exclusion
      setPage((current) => current && { ...current, subscription_mode: 'full', liked: true, excluded: null });
      if (likeSync.unsaved().has(id)) likeSync.toggle(id, true);
      refreshJobs();
    } catch (err: any) {
      console.error('Follow failed:', err);
      setToast({ message: apiErrorMessage(err, t, t('common.error')), type: 'error' });
    } finally {
      setActionLoading(false);
    }
  };

  const handleUnfollow = async () => {
    setActionLoading(true);
    try {
      await unfollowArtist(id);
      setPage((current) => current && { ...current, subscription_mode: 'light', excluded: 'unfollowed' });
      refreshJobs();
    } catch (err: any) {
      console.error('Unfollow failed:', err);
      setToast({ message: apiErrorMessage(err, t, t('common.error')), type: 'error' });
    } finally {
      setActionLoading(false);
      setUnfollowConfirm(false);
    }
  };

  // Flipped right away; the server hears of it once the clicks stop (useLikeSync)
  const toggleLike = () => {
    const liked = !page.liked;
    setPage((current) => current && { ...current, liked });
    likeSync.toggle(id, liked);
  };

  const handleDelete = async () => {
    setDeleteLoading(true);
    try {
      await deleteLibraryArtist(id);
      setToast({ message: t('artist.deleted'), type: 'success' });
      setTimeout(() => navigate('/library'), 1500);
    } catch (err: any) {
      console.error('Delete failed:', err);
      setToast({ message: apiErrorMessage(err, t, t('common.error')), type: 'error' });
    } finally {
      setDeleteLoading(false);
      setDeleteConfirm(false);
    }
  };

  const deleteButton = deletable && (
    <Button onClick={() => setDeleteConfirm(true)} variant="subtleDanger" isLoading={deleteLoading} className="md:ml-auto">
      {t('artist.delete')}
    </Button>
  );

  const releaseGrid = (title: string, list: ArtistRelease[]) => list.length > 0 && (
    <section>
      <SectionHeader>{title}</SectionHeader>
      <div className={MEDIA_GRID}>
        {list.map((album) => (
          <MediaCard
            key={album.id}
            id={album.id}
            title={album.title}
            thumbnail={getImageUrl(album.thumbnail)}
            type="album"
            albumType={album.type}
            year={album.year ?? undefined}
            mediaStatus={getAlbumStatus(album, downloadsPausedUntil !== null)}
            // Its page says what that means
            tag={album.removed_at
              ? <MediaTag kind="removed" />
              : album.excluded ? <MediaTag kind="excluded" title={t('exclusion.album')} /> : undefined}
            to={albumPath(album.id)}
          />
        ))}
      </div>
    </section>
  );

  return (
    <>
      {toast && (
        <Toast message={toast.message} type={toast.type} onClose={() => setToast(null)} />
      )}

      <ConfirmDialog
        isOpen={unfollowConfirm}
        title={t('artist.unfollowTitle')}
        message={t('artist.unfollowMessage')}
        confirmText={t('artist.unfollow')}
        onConfirm={handleUnfollow}
        onCancel={() => setUnfollowConfirm(false)}
        variant="warning"
        isLoading={actionLoading}
      />

      <ConfirmDialog
        isOpen={deleteConfirm}
        title={t('artist.deleteTitle')}
        message={t('artist.deleteMessage')}
        confirmText={t('common.delete')}
        onConfirm={handleDelete}
        onCancel={() => setDeleteConfirm(false)}
        variant="danger"
        isLoading={deleteLoading}
      />

      <div className="space-y-12 pb-12">
        {/* Artist header */}
        <div className="relative bg-white/40 dark:bg-white/5 backdrop-blur-md rounded-3xl p-6 md:p-12 border border-slate-200/50 dark:border-white/10">
          <BackButton className="absolute top-1.5 left-1.5 w-11 h-11 md:top-3 md:left-3 md:w-9 md:h-9" />
          <div className="flex flex-col md:flex-row gap-6 md:gap-8 items-center text-center md:text-left">
            <div className="relative group">
              <Artwork
                src={getImageUrl(artist.thumbnail)}
                kind="artist"
                loading="eager"
                className="w-40 h-40 sm:w-48 sm:h-48 md:w-64 md:h-64 rounded-full shadow-2xl ring-4 ring-white/50 dark:ring-white/10 group-hover:scale-105 transition-transform duration-300"
              />
              {/* Glow effect */}
              <div className="absolute inset-0 rounded-full bg-accent-500/20 blur-2xl -z-10 group-hover:opacity-75 opacity-0 transition-opacity duration-300" />
            </div>

            <div className="flex-1 min-w-0 w-full">
              <h1 className="text-3xl md:text-5xl font-bold tracking-tight text-foreground mb-3 md:mb-4 wrap-break-word">{artist.name.trim() || t('common.unknownArtist')}</h1>

              {notArtist ? (
                <div className="max-w-xl mx-auto md:mx-0">
                  <p className="md:text-lg font-semibold text-foreground mb-1">{t(page.channel ? 'artist.channelTitle' : 'artist.emptyTitle')}</p>
                  <p className="text-muted-foreground">{t(page.channel ? 'artist.channelNotice' : 'artist.emptyNotice')}</p>
                  {deleteButton && <div className="mt-6">{deleteButton}</div>}
                </div>
              ) : (
              <>
              <GenreChips genres={artist.genres} className="justify-center md:justify-start mb-4" />

              <p className="md:text-lg text-muted-foreground mb-6 md:mb-8">
                {t('artist.releaseCount', { count: releases.length })}
              </p>

              <div className="flex flex-wrap items-center justify-center md:justify-start gap-3">
                {canFollow && (
                  <Button
                    onClick={handleFollow}
                    isLoading={actionLoading}
                    variant={followed ? 'secondary' : 'primary'}
                    size="lg"
                  >
                    <Icon name={followed ? 'check' : 'plus'} strokeWidth={2.5} className="w-5 h-5 mr-2" />
                    {followed ? t('artist.unfollow') : t('artist.follow')}
                  </Button>
                )}

                {canFollow && inLibrary && (
                  <LikeButton
                    liked={page.liked}
                    name={artist.name}
                    onToggle={toggleLike}
                    className="w-[52px] h-[52px] border border-slate-200 dark:border-white/10 text-muted-foreground hover:text-foreground hover:bg-slate-200/70 dark:hover:bg-white/10 transition-colors"
                    iconClassName="w-6 h-6"
                  />
                )}

                {/* Last and quiet: it opens a confirmation, the dialog carries the red */}
                {deleteButton}
              </div>
              {followed && page.chart_follow && (
                <ExclusionNote
                  text={t('artist.chartFollow', {
                    charts: new Intl.ListFormat(locale, { type: 'conjunction' }).format(page.chart_follow.map((code) => countryName(code))),
                    count: page.chart_follow.length,
                  })}
                  className="mt-4 max-w-xl mx-auto md:mx-0 text-left"
                />
              )}
              {page.excluded && !followed && (
                <ExclusionNote
                  text={t(page.excluded === 'deleted' ? 'exclusion.artistDeleted' : 'exclusion.artistUnfollowed')}
                  className="mt-4 max-w-xl mx-auto md:mx-0 text-left"
                />
              )}
              </>
              )}
            </div>
          </div>
        </div>

        {notArtist && (
          <section>
            <SectionHeader>{t('artist.namesakes')}</SectionHeader>
            {page.namesakes.length > 0 ? (
              <div className={MEDIA_GRID}>
                {page.namesakes.map((namesake) => (
                  <MediaCard
                    key={namesake.id}
                    id={namesake.id}
                    title={namesake.name}
                    thumbnail={getImageUrl(namesake.thumbnail)}
                    type="artist"
                    to={artistPath(namesake.id)}
                  />
                ))}
              </div>
            ) : (
              <p className="text-muted-foreground">{t('artist.noNamesakes')}</p>
            )}
          </section>
        )}

        {releaseGrid(t('artist.albums'), albums)}
        {releaseGrid(t('artist.singles'), singles)}

        {!notArtist && releases.length === 0 && (
          <EmptyState icon="disc" title={t('artist.noAlbums')}>
            <p>{t('artist.noAlbumsDescription')}</p>
          </EmptyState>
        )}
      </div>
    </>
  );
}
