// src/api/artists.ts
/**
 * Artist API endpoints
 */

import { api } from './client';
import type { AlbumDownloadStatus, AlbumMode, SubscriptionMode } from '../types';
import type { ExclusionReason } from './library';

export interface ArtistRelease {
  id: string;
  title: string;
  /** "Album", "Single", "EP" */
  type: string;
  year: string | null;
  thumbnail: string | null;
  /** Whether the album has a row in the DB, and what it knows of it */
  in_database: boolean;
  mode: AlbumMode | null;
  download_status: AlbumDownloadStatus;
  /** Deleted from the library (itself or with its artist): nothing automatic downloads it */
  excluded: boolean;
  /** No longer on YouTube Music (an album of the library): its files stay */
  removed_at?: string | null;
}

export interface ArtistPage {
  /** "database" for an artist followed in full (refreshed with the job queue), "ytmusic" otherwise */
  source: 'database' | 'ytmusic';
  subscription_mode: SubscriptionMode | null;
  /**
   * Followed by a chart (which unfollows it once out of the charts for a
   * while, unless someone likes it): the followed charts that list or
   * listed it, by country code. Null for any other follow.
   */
  chart_follow: string[] | null;
  /** Unfollowed or deleted: no chart or playlist follows it (Follow lifts that) */
  excluded: ExclusionReason | null;
  /** Whether you like it (only artists of the library, subscription_mode set, can be) */
  liked: boolean;
  /** A YouTube user's channel (what an upload credits), not an artist: nothing to follow */
  channel: boolean;
  /** A page with nothing on it (a second id of an artist): nothing to follow */
  empty: boolean;
  /** For a channel or an empty page: the artists of the same name, where the page points instead */
  namesakes: Array<{ id: string; name: string; thumbnail: string | null }>;
  /** It has a row in the library (an admin can delete it), followed or not */
  in_library: boolean;
  artist: {
    id: string;
    name: string;
    thumbnail: string | null;
    genres: string[];
  };
  albums: ArtistRelease[];
}

/**
 * An artist and its releases: from the DB for an artist followed in full,
 * otherwise from YouTube Music
 */
export async function getArtist(artistId: string): Promise<ArtistPage> {
  return api.get<ArtistPage>(`/artists/${encodeURIComponent(artistId)}`);
}

/**
 * Follow an artist in full: every release is downloaded, and you like it.
 * Returns at once; a sync job fetches the artist and its releases. `name`
 * is shown for it in the library until then.
 */
export async function followArtist(artistId: string, name: string): Promise<void> {
  await api.post(`/artists/${encodeURIComponent(artistId)}/follow`, { name });
}

/**
 * Unfollow an artist: back to a light subscription, its albums to metadata
 * and their pending downloads cancelled. Files stay.
 */
export async function unfollowArtist(artistId: string): Promise<void> {
  await api.delete(`/artists/${encodeURIComponent(artistId)}/follow`);
}

/** Like an artist of the library: its similar artists join your recommendations */
export async function likeArtist(artistId: string): Promise<void> {
  await api.put(`/artists/${encodeURIComponent(artistId)}/like`);
}

export async function unlikeArtist(artistId: string): Promise<void> {
  await api.delete(`/artists/${encodeURIComponent(artistId)}/like`);
}

/** Like or unlike, as `liked` says */
export async function setArtistLiked(artistId: string, liked: boolean): Promise<void> {
  await (liked ? likeArtist(artistId) : unlikeArtist(artistId));
}
