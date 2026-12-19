import { ImageResponse } from "next/og";

// PWA/browser icon generated at request time (polish B7): the repo carries
// no binary PNG assets, so the icon is drawn from the same design as
// public/icon.svg — dark rounded square, sky polyline, green endpoint dot.
export const size = { width: 512, height: 512 };
export const contentType = "image/png";

export function iconArtwork(pad: number) {
  const inner = 512 - pad * 2;
  const scale = inner / 32;
  const pt = (x: number, y: number) => `${pad + x * scale},${pad + y * scale}`;
  return (
    <div
      style={{
        width: "100%",
        height: "100%",
        display: "flex",
        background: "#0f172a",
        borderRadius: pad > 0 ? 0 : 112,
      }}
    >
      <svg width={512} height={512} viewBox="0 0 512 512">
        <polyline
          points={`${pt(7, 21)} ${pt(13, 15)} ${pt(17.5, 19.5)} ${pt(25, 11)}`}
          stroke="#38bdf8"
          strokeWidth={2.5 * scale}
          strokeLinecap="round"
          strokeLinejoin="round"
          fill="none"
        />
        <circle cx={pad + 25 * scale} cy={pad + 11 * scale} r={2.2 * scale} fill="#10b981" />
      </svg>
    </div>
  );
}

export default function Icon() {
  return new ImageResponse(iconArtwork(0), { ...size });
}
