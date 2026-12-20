import { describe, expect, it } from "vitest";
import {
  cumulativeGeometry,
  gexChartGeometry,
  markerX,
  type GexMarker,
} from "@/components/charts/GexProfileChart";
import type { GexStrikeBar } from "@/components/tools/gexData";

const dims = { width: 640, height: 260 };

function bar(strike: number, call: number | null, put: number | null, net: number | null): GexStrikeBar {
  return { strike, ceOi: 1000, peOi: 1000, callGexCr: call, putGexCr: put, netGexCr: net };
}

const bars: GexStrikeBar[] = [
  bar(24000, 10, -80, -70),
  bar(24500, 50, -50, 0),
  bar(25000, 90, -5, 85),
];

const markers: GexMarker[] = [
  { value: 24520, label: "Spot", kind: "spot" },
  { value: 24300, label: "Flip", kind: "flip" },
  { value: 25000, label: "Call wall", kind: "wall" },
  { value: 26000, label: "Max pain", kind: "maxpain" }, // outside strike range
  { value: null, label: "Put wall", kind: "wall" },
];

describe("gexChartGeometry", () => {
  it("places call bars above the zero line and put bars below it", () => {
    const g = gexChartGeometry(bars, markers, dims);
    expect(g).not.toBeNull();
    const first = g!.bars[0];
    expect(first.call).not.toBeNull();
    expect(first.call!.y).toBeLessThan(g!.zeroY);
    expect(first.call!.y + first.call!.height).toBeCloseTo(g!.zeroY, 6);
    expect(first.put).not.toBeNull();
    expect(first.put!.y).toBeCloseTo(g!.zeroY, 6);
    expect(first.put!.height).toBeGreaterThan(0);
  });

  it("scales the largest |GEX| to the padded half-height", () => {
    const g = gexChartGeometry(bars, [], dims)!;
    // maxAbs = 90 (call at 25000); yMax carries 15% headroom.
    expect(g.yMax).toBeCloseTo(90 * 1.15, 6);
    const biggest = g.bars[2].call!;
    const expectedHeight = (90 / g.yMax) * (g.plotH / 2);
    expect(biggest.height).toBeCloseTo(expectedHeight, 6);
    expect(biggest.height).toBeLessThan(g.plotH / 2);
  });

  it("puts the net marker on the zero line when net GEX is zero", () => {
    const g = gexChartGeometry(bars, [], dims)!;
    expect(g.bars[1].netY).toBeCloseTo(g.zeroY, 6);
    expect(g.bars[0].netY!).toBeGreaterThan(g.zeroY); // negative net → below zero line
    expect(g.bars[2].netY!).toBeLessThan(g.zeroY); // positive net → above
  });

  it("omits zero/missing leg bars instead of drawing flat rects", () => {
    const g = gexChartGeometry([bar(24500, 0, null, 5), bar(25000, 10, -10, 0)], [], dims)!;
    expect(g.bars[0].call).toBeNull();
    expect(g.bars[0].put).toBeNull();
    expect(g.bars[0].netY).not.toBeNull();
  });

  it("keeps in-range markers and drops out-of-range or null ones", () => {
    const g = gexChartGeometry(bars, markers, dims)!;
    const labels = g.markers.map((m) => m.label);
    expect(labels).toContain("Spot");
    expect(labels).toContain("Flip");
    expect(labels).toContain("Call wall");
    expect(labels).not.toContain("Max pain");
    expect(labels).not.toContain("Put wall");
    const spot = g.markers.find((m) => m.label === "Spot")!;
    expect(spot.x).toBeGreaterThan(g.padL);
    expect(spot.x).toBeLessThan(g.padL + g.plotW);
  });

  it("returns null for empty or all-zero input (page shows empty state)", () => {
    expect(gexChartGeometry([], [], dims)).toBeNull();
    expect(gexChartGeometry([bar(24500, 0, 0, 0)], [], dims)).toBeNull();
    expect(gexChartGeometry([bar(24500, null, null, null)], [], dims)).toBeNull();
  });

  it("orders bars by strike position on the x axis", () => {
    const g = gexChartGeometry(bars, [], dims)!;
    const xs = g.bars.map((b) => b.centerX);
    expect(xs).toEqual([...xs].sort((a, b) => a - b));
  });
});

describe("markerX", () => {
  it("maps range ends to plot edges and rejects outside values", () => {
    expect(markerX(100, 100, 200, 50, 400)).toBe(50);
    expect(markerX(200, 100, 200, 50, 400)).toBe(450);
    expect(markerX(150, 100, 200, 50, 400)).toBe(250);
    expect(markerX(99, 100, 200, 50, 400)).toBeNull();
    expect(markerX(201, 100, 200, 50, 400)).toBeNull();
    expect(markerX(null, 100, 200, 50, 400)).toBeNull();
  });
});

describe("cumulativeGeometry", () => {
  const points = [
    { spot: 24000, gexCr: -120 },
    { spot: 24500, gexCr: 30 },
    { spot: 25000, gexCr: 200 },
  ];

  it("builds a polyline with the zero line between min and max", () => {
    const g = cumulativeGeometry(points, 24520, 24380, dims)!;
    expect(g.pointsAttr.split(" ")).toHaveLength(3);
    expect(g.zeroY).toBeGreaterThan(g.padT);
    expect(g.zeroY).toBeLessThan(g.padT + g.plotH);
    expect(g.yMin).toBeLessThan(-120);
    expect(g.yMax).toBeGreaterThan(200);
  });

  it("places spot and flip markers inside the range, drops outside ones", () => {
    const g = cumulativeGeometry(points, 24520, 24380, dims)!;
    expect(g.spotX).not.toBeNull();
    expect(g.flipX).not.toBeNull();
    expect(g.flipX!).toBeLessThan(g.spotX!);
    const outside = cumulativeGeometry(points, 26000, null, dims)!;
    expect(outside.spotX).toBeNull();
    expect(outside.flipX).toBeNull();
  });

  it("returns null with fewer than two points", () => {
    expect(cumulativeGeometry([{ spot: 24500, gexCr: 1 }], 24500, null, dims)).toBeNull();
    expect(cumulativeGeometry([], 24500, null, dims)).toBeNull();
  });
});
