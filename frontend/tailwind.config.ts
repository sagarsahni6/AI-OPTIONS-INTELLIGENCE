import type { Config } from "tailwindcss";

const config: Config = {
  darkMode: "class",
  content: [
    "./src/pages/**/*.{js,ts,jsx,tsx,mdx}",
    "./src/components/**/*.{js,ts,jsx,tsx,mdx}",
    "./src/app/**/*.{js,ts,jsx,tsx,mdx}",
  ],
  theme: {
    extend: {
      colors: {
        terminal: {
          bg: "rgb(var(--terminal-bg) / <alpha-value>)",
          panel: "rgb(var(--terminal-panel) / <alpha-value>)",
          surface: "rgb(var(--terminal-surface) / <alpha-value>)",
          border: "rgb(var(--terminal-border) / <alpha-value>)",
          "border-strong": "rgb(var(--terminal-border-strong) / <alpha-value>)",
          text: "rgb(var(--terminal-text) / <alpha-value>)",
          secondary: "rgb(var(--terminal-secondary) / <alpha-value>)",
          muted: "rgb(var(--terminal-muted) / <alpha-value>)",
        },
        // Semantic tones (H29): text-profit, bg-loss-bg, border-warn-border, …
        profit: {
          DEFAULT: "rgb(var(--profit) / <alpha-value>)",
          bg: "rgb(var(--profit-bg) / <alpha-value>)",
          border: "rgb(var(--profit-border) / <alpha-value>)",
        },
        loss: {
          DEFAULT: "rgb(var(--loss) / <alpha-value>)",
          bg: "rgb(var(--loss-bg) / <alpha-value>)",
          border: "rgb(var(--loss-border) / <alpha-value>)",
        },
        warn: {
          DEFAULT: "rgb(var(--warn) / <alpha-value>)",
          bg: "rgb(var(--warn-bg) / <alpha-value>)",
          border: "rgb(var(--warn-border) / <alpha-value>)",
        },
        live: {
          DEFAULT: "rgb(var(--live) / <alpha-value>)",
          bg: "rgb(var(--live-bg) / <alpha-value>)",
          border: "rgb(var(--live-border) / <alpha-value>)",
        },
        paper: {
          DEFAULT: "rgb(var(--paper) / <alpha-value>)",
          bg: "rgb(var(--paper-bg) / <alpha-value>)",
          border: "rgb(var(--paper-border) / <alpha-value>)",
        },
        info: {
          DEFAULT: "rgb(var(--info) / <alpha-value>)",
          bg: "rgb(var(--info-bg) / <alpha-value>)",
          border: "rgb(var(--info-border) / <alpha-value>)",
        },
      },
      boxShadow: {
        panel: "0 1px 2px 0 rgb(15 23 42 / 0.04)",
        "panel-md": "0 4px 14px -2px rgb(15 23 42 / 0.07)",
      },
      fontFamily: {
        sans: [
          "var(--font-sans, 'Inter', 'Segoe UI', system-ui, -apple-system, sans-serif)",
        ],
        mono: [
          "var(--font-mono, 'JetBrains Mono', 'Cascadia Mono', Consolas, ui-monospace, monospace)",
        ],
      },
    },
  },
  plugins: [],
};

export default config;
