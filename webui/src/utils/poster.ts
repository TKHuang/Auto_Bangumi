/**
 * The server keeps a 300px thumbnail of every saved poster under
 * `posters/thumb/` with the same file name. Only a saved poster has one: an
 * external URL, or one that is already a thumbnail, is returned as it is.
 * The prefix (`posters/...`, `./posters/...` or `/posters/...`) is kept, so a
 * relative poster still resolves under a sub-path deployment.
 */
export function posterThumbUrl(src: string): string {
  const match = src.match(/^(\.?\/)?posters\/([^/?#]+)$/);
  if (!match) return src;
  return `${match[1] ?? ''}posters/thumb/${match[2]}`;
}
