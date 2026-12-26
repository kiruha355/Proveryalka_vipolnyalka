import { StrictMode } from "react";
import { createRoot } from "react-dom/client";
import "@fontsource/golos-text/400.css";
import "@fontsource/golos-text/500.css";
import "@fontsource/golos-text/600.css";
import "@fontsource/ibm-plex-mono/400.css";
import "@fontsource/ibm-plex-mono/500.css";
import "./styles/app.css";
import "./styles/repositories.css";
import { App } from "./App";
import "./styles/experience.css";
import { registerCoreViews } from "./app/coreViews";
import { loadExtensions } from "./extensions/load";

// A failed module preload can survive a page reload in WebKit.
window.addEventListener("error", ({ target }) => {
  if (target instanceof HTMLLinkElement && target.rel === "modulepreload" && new URL(target.href, location.href).origin === location.origin) {
    target.dataset.failed = "true";
  }
}, true);

registerCoreViews();
loadExtensions();

createRoot(document.getElementById("root")!).render(
  <StrictMode>
    <App />
  </StrictMode>,
);
