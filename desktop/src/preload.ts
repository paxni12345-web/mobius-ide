import { contextBridge, ipcRenderer } from "electron";

contextBridge.exposeInMainWorld("mobiusDesktop", {
  platform: "electron",
  getConfig: () => ipcRenderer.invoke("mobius:get-config"),
  setServerUrl: (url: string) => ipcRenderer.invoke("mobius:set-server-url", url),
  checkHealth: (url?: string) => ipcRenderer.invoke("mobius:check-health", url),
  onOpenServerSettings: (callback: () => void) => {
    const listener = () => callback();
    ipcRenderer.on("mobius:open-server-settings", listener);
    return () => ipcRenderer.removeListener("mobius:open-server-settings", listener);
  },
});
