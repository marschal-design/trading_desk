import React from "react";
import ReactDOM from "react-dom/client";
import { HashRouter } from "react-router-dom";
import App from "./App";
import { initTheme } from "./store/themeStore";
import "./styles/tokens.css";
import "./styles/global.css";

// Apply the stored (or OS) theme before the first paint, so there is no flash
// of the wrong palette. The listener keeps "auto" following the OS live.
initTheme();

// HashRouter (not BrowserRouter): the built app is loaded via file:// in Electron,
// where path-based routing never matches (the URL is the .html file path) — the body
// renders blank. Hash routing (#/strategy-manager) works under both file:// and localhost.
ReactDOM.createRoot(document.getElementById("root")!).render(
  <React.StrictMode>
    <HashRouter>
      <App />
    </HashRouter>
  </React.StrictMode>
);
