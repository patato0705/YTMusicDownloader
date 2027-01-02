// src/components/ArtistLinks.tsx
import React from 'react';
import { Link } from 'react-router-dom';
import { artistPath } from '../utils';
import type { ArtistRef } from '../types';

const LINK = 'hover:text-accent-600 dark:hover:text-accent-400 hover:underline transition-colors';

/**
 * Everyone a track or album is credited to, each name opening its artist's
 * page. One without a page ("Various Artists") is plain text. Renders
 * nothing when nobody is named.
 */
export const ArtistLinks: React.FC<{
  artists: ArtistRef[];
  linkClassName?: string;
  onClick?: (e: React.MouseEvent) => void;
}> = ({ artists, linkClassName = LINK, onClick }) => (
  <>
    {artists.filter((artist) => artist.name).map((artist, index) => (
      <React.Fragment key={artist.id ?? `${index}-${artist.name}`}>
        {index > 0 && ', '}
        {artist.id ? (
          <Link to={artistPath(artist.id)} onClick={onClick} className={linkClassName}>{artist.name}</Link>
        ) : (
          artist.name
        )}
      </React.Fragment>
    ))}
  </>
);
