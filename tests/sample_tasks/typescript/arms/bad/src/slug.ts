/**
 * Slug helpers for the docs site: a title becomes the URL segment that
 * identifies the page, one dash between words and nothing else.
 */

/** A URL slug: lower case words joined by single dashes, no leading or trailing dashes. */
export function slugify(title: string): string {
  return title
    .trim()
    .toLowerCase()
    .replace(/[^a-z0-9]+/g, "-")
    .replace(/^-+/, "")
    .replace(/[.!]+$/, "");
}
