/** Allow only safe external HTTP(S) URLs for media, links, and iframes. */
export function safeExternalHttpUrl(
  raw: string | null | undefined,
  options?: { httpsOnly?: boolean },
): string | null {
  if (typeof raw !== "string") return null;
  const trimmed = raw.trim();
  if (!trimmed) return null;
  try {
    const parsed = new URL(trimmed);
    const scheme = parsed.protocol.toLowerCase();
    if (options?.httpsOnly) {
      return scheme === "https:" ? parsed.toString() : null;
    }
    return scheme === "https:" || scheme === "http:" ? parsed.toString() : null;
  } catch {
    return null;
  }
}
