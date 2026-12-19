import { ImageResponse } from "next/og";
import { iconArtwork } from "../../icon";

// Maskable PWA icon: artwork inset into the safe zone (20% padding) on a
// full-bleed background so platform masks never clip the mark.
export function GET() {
  return new ImageResponse(iconArtwork(102), { width: 512, height: 512 });
}
