import type { Metadata } from "next";
import { Inter, JetBrains_Mono } from "next/font/google";
import "./globals.css";
import { TerminalProvider } from "@/components/common/TerminalProvider";

const inter = Inter({
  subsets: ["latin"],
  variable: "--font-sans",
  display: "swap",
});

const jetbrainsMono = JetBrains_Mono({
  subsets: ["latin"],
  variable: "--font-mono",
  display: "swap",
});

export const metadata: Metadata = {
  title: "AI Options Intelligence | Institutional F&O Terminal",
  description:
    "Risk-first semi-automated Indian NSE F&O trading research, quantitative analytics, AI validation, and paper/live execution platform.",
  icons: {
    icon: "/icon.svg",
  },
};

export default function RootLayout({
  children,
}: Readonly<{
  children: React.ReactNode;
}>) {
  return (
    <html lang="en" className={`${inter.variable} ${jetbrainsMono.variable}`}>
      <body className="font-sans antialiased bg-terminal-bg text-terminal-text">
        <TerminalProvider>{children}</TerminalProvider>
      </body>
    </html>
  );
}
