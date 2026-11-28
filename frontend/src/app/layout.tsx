import type { Metadata } from "next";
import "./globals.css";

export const metadata: Metadata = {
  title: "AI Options Intelligence | Institutional F&O Terminal",
  description:
    "Risk-first semi-automated Indian NSE F&O trading research, quantitative analytics, AI validation, and paper/live execution platform.",
};

export default function RootLayout({
  children,
}: Readonly<{
  children: React.ReactNode;
}>) {
  return (
    <html lang="en" className="dark">
      <body className="antialiased bg-terminal-bg text-terminal-text">{children}</body>
    </html>
  );
}
