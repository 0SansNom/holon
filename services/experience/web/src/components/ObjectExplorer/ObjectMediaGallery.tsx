import { Tag } from "@blueprintjs/core";
import { safeExternalHttpUrl } from "../../lib/safeUrl";
import type { ObjectMediaItem } from "./objectMedia";

export function ObjectMediaGallery({ items }: { items: ObjectMediaItem[] }) {
  const safeItems = items
    .map((item) => ({ item, href: safeExternalHttpUrl(item.url) }))
    .filter((entry): entry is { item: ObjectMediaItem; href: string } => entry.href != null);

  if (safeItems.length === 0) {
    return (
      <p className="hl-text-muted">
        No images or files on this object.
      </p>
    );
  }

  return (
    <div className="hl-oe-media-gallery">
      {safeItems.map(({ item, href }) => (
        <figure key={`${item.property}-${href}`} className="hl-oe-media-card">
          <a href={href} target="_blank" rel="noreferrer" className="hl-oe-media-card-link">
            <img src={href} alt={item.property} referrerPolicy="no-referrer" className="hl-oe-media-card-img" />
          </a>
          <figcaption className="hl-oe-media-card-caption">
            <span className="hl-mono">{item.property}</span>
            <Tag minimal>{item.kind === "icon" ? "icon" : "media"}</Tag>
          </figcaption>
        </figure>
      ))}
    </div>
  );
}
