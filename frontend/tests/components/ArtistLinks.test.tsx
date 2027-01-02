import { render, screen } from '@testing-library/react';
import { MemoryRouter } from 'react-router-dom';
import { describe, expect, it } from 'vitest';
import { ArtistLinks } from '../../src/components/ArtistLinks';
import type { ArtistRef } from '../../src/types';

const show = (artists: ArtistRef[]) =>
  render(<MemoryRouter><p data-testid="line"><ArtistLinks artists={artists} /></p></MemoryRouter>);

describe('ArtistLinks', () => {
  it('links every artist to its own page', () => {
    show([{ id: 'UC1', name: 'Snoop Dogg' }, { id: 'UC2', name: 'Ado' }]);
    expect(screen.getByTestId('line').textContent).toBe('Snoop Dogg, Ado');
    expect(screen.getAllByRole('link').map((a) => a.getAttribute('href'))).toEqual(['/artists/UC1', '/artists/UC2']);
  });

  it('shows one without a page as plain text, and leaves out the nameless', () => {
    show([{ id: null, name: null }, { id: null, name: 'Various Artists' }]);
    expect(screen.getByTestId('line').textContent).toBe('Various Artists');
    expect(screen.queryByRole('link')).toBeNull();
  });
});
