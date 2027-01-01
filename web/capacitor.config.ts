import type { CapacitorConfig } from "@capacitor/cli";

const config: CapacitorConfig = {
  appId: "ide.mobius.app",
  appName: "Möbius IDE",
  webDir: "dist",
  android: {
    path: "../android",
    allowMixedContent: true,
    backgroundColor: "#0f1117",
  },
  server: {
    androidScheme: "https",
  },
  plugins: {
    StatusBar: {
      style: "DARK",
      backgroundColor: "#161922",
    },
  },
};

export default config;
