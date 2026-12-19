import React from "react";
import { render } from "@testing-library/react";
import { describe, expect, it } from "vitest";
import { reconcileByKey } from "@/lib/reconcile";

interface Row {
  id: string;
  ltp: string;
  nested: { oi: number };
}

const key = (r: Row) => r.id;

describe("reconcileByKey (D2 row identity)", () => {
  it("reuses previous objects for unchanged rows, including nested payloads", () => {
    const prev: Row[] = [
      { id: "a", ltp: "10.00", nested: { oi: 100 } },
      { id: "b", ltp: "20.00", nested: { oi: 200 } },
    ];
    const next: Row[] = [
      { id: "a", ltp: "10.00", nested: { oi: 100 } },
      { id: "b", ltp: "21.50", nested: { oi: 200 } },
    ];
    const out = reconcileByKey(prev, next, key);
    expect(out[0]).toBe(prev[0]);
    expect(out[1]).toBe(next[1]);
    expect(out[1]).not.toBe(prev[1]);
  });

  it("returns the previous array itself when nothing changed", () => {
    const prev: Row[] = [{ id: "a", ltp: "10.00", nested: { oi: 1 } }];
    const next: Row[] = [{ id: "a", ltp: "10.00", nested: { oi: 1 } }];
    expect(reconcileByKey(prev, next, key)).toBe(prev);
  });

  it("handles added, removed and reordered rows", () => {
    const prev: Row[] = [
      { id: "a", ltp: "1", nested: { oi: 1 } },
      { id: "b", ltp: "2", nested: { oi: 2 } },
    ];
    const next: Row[] = [
      { id: "b", ltp: "2", nested: { oi: 2 } },
      { id: "c", ltp: "3", nested: { oi: 3 } },
    ];
    const out = reconcileByKey(prev, next, key);
    expect(out.map((r) => r.id)).toEqual(["b", "c"]);
    expect(out[0]).toBe(prev[1]);
    expect(out[1]).toBe(next[1]);
  });

  it("memoized rows re-render only when their own data changed", () => {
    const renderCounts = new Map<string, number>();
    const MemoRow = React.memo(function MemoRow({ row }: { row: Row }) {
      renderCounts.set(row.id, (renderCounts.get(row.id) ?? 0) + 1);
      return <div>{`${row.id}:${row.ltp}`}</div>;
    });
    function Table({ rows }: { rows: Row[] }) {
      return (
        <div>
          {rows.map((r) => (
            <MemoRow key={r.id} row={r} />
          ))}
        </div>
      );
    }
    const first: Row[] = [
      { id: "a", ltp: "10.00", nested: { oi: 1 } },
      { id: "b", ltp: "20.00", nested: { oi: 2 } },
      { id: "c", ltp: "30.00", nested: { oi: 3 } },
    ];
    const { rerender } = render(<Table rows={first} />);
    expect(renderCounts.get("a")).toBe(1);

    // Simulate a WS tick: fresh objects, only strike b moved.
    const tick: Row[] = [
      { id: "a", ltp: "10.00", nested: { oi: 1 } },
      { id: "b", ltp: "22.75", nested: { oi: 2 } },
      { id: "c", ltp: "30.00", nested: { oi: 3 } },
    ];
    rerender(<Table rows={reconcileByKey(first, tick, key)} />);
    expect(renderCounts.get("a")).toBe(1);
    expect(renderCounts.get("b")).toBe(2);
    expect(renderCounts.get("c")).toBe(1);
  });
});
