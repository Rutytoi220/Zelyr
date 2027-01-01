/** @type {import('tailwindcss').Config} */
export default {
  content: ["./index.html", "./src/**/*.{ts,tsx}"],
  theme: {
    extend: {
      colors: {
        obsidian: "#07070d",
        surface: "#0f101a",
        elevated: "#141624",
        userpill: "#1c1e2e",
        accent: "#a78bfa",
        "accent-hover": "#b49cff",
        ink: "#f4f4fa",
        muted: "#8f91a6",
        faint: "#6f7288",
      },
      fontFamily: {
        sans: ["Inter", "ui-sans-serif", "system-ui", "-apple-system", "sans-serif"],
        mono: ['"JetBrains Mono"', '"Fira Code"', "ui-monospace", "SFMono-Regular", "monospace"],
      },
      transitionTimingFunction: {
        zelyr: "cubic-bezier(0.22, 1, 0.36, 1)",
      },
    },
  },
  plugins: [],
};
