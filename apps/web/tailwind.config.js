/** @type {import('tailwindcss').Config} */
export default {
  content: ["./index.html", "./src/**/*.{ts,tsx}"],
  theme: {
    extend: {
      colors: {
        ink: "#14283d",
        sea: "#0f766e",
        mist: "#f3f6fa",
      },
    },
  },
  plugins: [],
};
