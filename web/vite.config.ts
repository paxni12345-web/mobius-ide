import fs from "node:fs";
import path from "node:path";
import { defineConfig, type Plugin } from "vite";
import react from "@vitejs/plugin-react";

function mobiusPwaPlugin(): Plugin {
  const rootDir = path.resolve(__dirname);
  const manifestPath = path.join(rootDir, "manifest.webmanifest");
  const buildVersion = process.env.MOBIUS_BUILD_VERSION || String(Date.now());

  return {
    name: "mobius-pwa-manifest-and-sw",
    configureServer(server) {
      server.middlewares.use("/manifest.webmanifest", (_req, res) => {
        res.setHeader("Content-Type", "application/manifest+json; charset=utf-8");
        res.setHeader("Cache-Control", "no-cache");
        res.end(fs.readFileSync(manifestPath));
      });
    },
    writeBundle(options) {
      const outDir = options.dir ? path.resolve(options.dir) : path.join(rootDir, "dist");
      if (fs.existsSync(manifestPath)) {
        fs.mkdirSync(outDir, { recursive: true });
        fs.copyFileSync(manifestPath, path.join(outDir, "manifest.webmanifest"));
      }
      const indexHtml = path.join(outDir, "index.html");
      if (fs.existsSync(indexHtml)) {
        const html = fs.readFileSync(indexHtml, "utf-8");
        const updated = html.replace(/\/assets\/manifest-[^"]+\.webmanifest/g, "/manifest.webmanifest");
        if (updated !== html) {
          fs.writeFileSync(indexHtml, updated, "utf-8");
        }
      }
      const assetsDir = path.join(outDir, "assets");
      if (fs.existsSync(assetsDir)) {
        for (const f of fs.readdirSync(assetsDir)) {
          if (/^manifest-.+\.webmanifest$/.test(f)) {
            fs.unlinkSync(path.join(assetsDir, f));
          }
        }
      }
      const swOut = path.join(outDir, "sw.js");
      if (fs.existsSync(swOut)) {
        const content = fs.readFileSync(swOut, "utf-8");
        fs.writeFileSync(swOut, content.replaceAll("__MOBIUS_SW_VERSION__", buildVersion), "utf-8");
      }
    },
  };
}

const devApiTarget = process.env.MOBIUS_API_URL || "http://127.0.0.1:8000";

export default defineConfig({
  plugins: [react(), mobiusPwaPlugin()],
  server: {
    port: 5173,
    proxy: {
      "/v1": devApiTarget,
      "/auth": devApiTarget,
      "/webhooks": devApiTarget,
    },
  },
});
