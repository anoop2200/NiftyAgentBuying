import { defineConfig } from "vite";
import react from "@vitejs/plugin-react";

const api = ["/login", "/home", "/settings", "/kill", "/strategies", "/approvals", "/trades", "/audit", "/market",
  "/chain", "/paper", "/risk", "/lab", "/system", "/reports", "/skipped"];
export default defineConfig({
  plugins: [react()],
  server: { port: 5173, proxy: Object.fromEntries(api.map((p) => [p, "http://127.0.0.1:8765"])) },
  build: { outDir: "dist" },
});
