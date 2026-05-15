/** @type {import('tailwindcss').Config} */
export default {
  content: ["./index.html", "./src/**/*.{js,jsx}"],
  theme: {
    extend: {
      colors: {
        // Group D palette: deep near-black background, amber operational accent.
        bg: "#0A0A0F",
        panel: "#11121A",
        "panel-2": "#161824",
        border: "#222433",
        fg: "#E8E8F0",
        muted: "#7A7C8C",
        accent: "#F59E0B",
        "accent-dim": "#B47408",
        ok: "#10B981",
        warn: "#F59E0B",
        danger: "#EF4444",
      },
      fontFamily: {
        mono: ['"JetBrains Mono"', "ui-monospace", "SFMono-Regular", "monospace"],
      },
      boxShadow: {
        glow: "0 0 0 1px rgba(245,158,11,0.4), 0 0 16px -4px rgba(245,158,11,0.4)",
      },
    },
  },
  plugins: [],
};
