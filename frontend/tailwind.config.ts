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
