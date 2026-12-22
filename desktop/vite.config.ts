// SPDX-License-Identifier: LicenseRef-MITNC-1.0
import { defineConfig } from "vite";
import react from "@vitejs/plugin-react";

export default defineConfig({
  base: "./",
  plugins: [react()],
  clearScreen: false,
  server: { port: 1420, strictPort: true },
  build: { target: "esnext", minify: !process.env.TAURI_DEBUG ? "esbuild" : false },
});
