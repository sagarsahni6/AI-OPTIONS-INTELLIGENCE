import type { Metadata, Viewport } from "next";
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
  manifest: "/manifest.webmanifest",
  icons: {
    icon: [
      { url: "/icon.svg", type: "image/svg+xml" },
      { url: "/icon", sizes: "512x512", type: "image/png" },
    ],
    apple: [{ url: "/apple-icon", sizes: "180x180", type: "image/png" }],
  },
  appleWebApp: {
    capable: true,
    title: "AIOI Terminal",
    statusBarStyle: "black-translucent",
  },
};

// Theme-aware browser chrome (polish B7): matches --terminal-bg per scheme.
export const viewport: Viewport = {
  themeColor: [
    { media: "(prefers-color-scheme: light)", color: "#f5f7fa" },
    { media: "(prefers-color-scheme: dark)", color: "#090e1a" },
  ],
};

// Pre-paint theme script (M8): applies the saved/system theme class before
// first paint so dark-mode users never see a light flash. Runs blocking in
// <head>; TerminalProvider adopts the class it sets.
const THEME_PREPAINT_SCRIPT = `(function(){try{var t=window.localStorage.getItem("ai_options_theme");var dark=t==="dark"||(t!=="light"&&window.matchMedia("(prefers-color-scheme: dark)").matches);document.documentElement.classList.toggle("dark",dark);var d=window.localStorage.getItem("ai_options_density");if(d==="compact"||d==="comfortable"){document.documentElement.dataset.density=d;}}catch(e){}})();`;

export default function RootLayout({
  children,
}: Readonly<{
  children: React.ReactNode;
}>) {
  return (
    <html lang="en" className={`${inter.variable} ${jetbrainsMono.variable}`} suppressHydrationWarning>
      <head>
        <script dangerouslySetInnerHTML={{ __html: THEME_PREPAINT_SCRIPT }} />
      </head>
      <body className="font-sans antialiased bg-terminal-bg text-terminal-text">
        <TerminalProvider>{children}</TerminalProvider>
      </body>
    </html>
  );
}
