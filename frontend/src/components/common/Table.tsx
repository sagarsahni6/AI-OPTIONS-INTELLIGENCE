"use client";

/**
 * Table primitive (polish B3): one density, sticky header, caption/scope
 * semantics, optional sort affordance with aria-sort, and a mobile card mode
 * (below sm each row becomes a labelled card — no horizontal-scroll hunt for
 * P&L/actions at 390px). Density is driven by the persisted data-density
 * preference via CSS variables; data text never drops below 12px.
 */
import type { ReactNode, ThHTMLAttributes, TdHTMLAttributes, HTMLAttributes } from "react";

export function Table({
  caption,
  mobileCards = false,
  className = "",
  children,
  ...rest
}: {
  /** Accessible name for the table; rendered sr-only unless captionVisible. */
  caption: ReactNode;
  captionVisible?: boolean;
  mobileCards?: boolean;
  className?: string;
  children: ReactNode;
} & HTMLAttributes<HTMLTableElement>) {
  return (
    <div className={`overflow-x-auto ${mobileCards ? "table-cards" : ""}`}>
      <table className={`w-full text-left text-xs font-mono tabular-nums ${className}`} {...rest}>
        <caption className="sr-only">{caption}</caption>
        {children}
      </table>
    </div>
  );
}

export function TableHead({ children }: { children: ReactNode }) {
  return <thead className="terminal-table-head">{children}</thead>;
}

export function Tr({ className = "", children, ...rest }: HTMLAttributes<HTMLTableRowElement>) {
  return (
    <tr className={`border-b border-terminal-border/60 last:border-0 hover:bg-terminal-surface/60 ${className}`} {...rest}>
      {children}
    </tr>
  );
}

export function Th({
  className = "",
  children,
  ...rest
}: ThHTMLAttributes<HTMLTableCellElement>) {
  return (
    <th
      scope="col"
      className={`px-[var(--table-cell-px)] py-[var(--table-cell-py)] text-meta font-semibold uppercase tracking-wide text-terminal-muted ${className}`}
      {...rest}
    >
      {children}
    </th>
  );
}

export function SortableTh({
  label,
  sortState,
  onSort,
  className = "",
}: {
  label: string;
  sortState: "asc" | "desc" | null;
  onSort: () => void;
  className?: string;
}) {
  return (
    <th
      scope="col"
      aria-sort={sortState === "asc" ? "ascending" : sortState === "desc" ? "descending" : undefined}
      className={`px-[var(--table-cell-px)] py-[var(--table-cell-py)] text-meta font-semibold uppercase tracking-wide text-terminal-muted ${className}`}
    >
      <button
        type="button"
        onClick={onSort}
        className="inline-flex min-h-[40px] items-center gap-1 uppercase tracking-wide hover:text-terminal-text"
        aria-label={`Sort by ${label}${sortState ? `, currently ${sortState === "asc" ? "ascending" : "descending"}` : ""}`}
      >
        {label}
        <span aria-hidden="true">{sortState === "asc" ? "↑" : sortState === "desc" ? "↓" : "↕"}</span>
      </button>
    </th>
  );
}

export function Td({
  label,
  className = "",
  children,
  ...rest
}: { label?: string } & TdHTMLAttributes<HTMLTableCellElement>) {
  return (
    <td
      data-label={label}
      className={`px-[var(--table-cell-px)] py-[var(--table-cell-py)] align-top ${className}`}
      {...rest}
    >
      {children}
    </td>
  );
}
