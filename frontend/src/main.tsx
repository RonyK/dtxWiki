import React from "react";
import ReactDOM from "react-dom/client";
import { I18nextProvider } from "react-i18next";

import { App } from "./app/App";
import { registerVitePreloadErrorRecovery } from "./app/preloadRecovery";
import { requestedDiagramModules } from "./features/pages/diagrams/registry";
import { i18n } from "./shared/i18n";
import { initTheme } from "./shared/theme";
import "./styles/index.css";

initTheme();

registerVitePreloadErrorRecovery({
  entryUrl: import.meta.url,
  pluginUrls: requestedDiagramModules,
});

ReactDOM.createRoot(document.getElementById("root") as HTMLElement).render(
  <React.StrictMode>
    <I18nextProvider i18n={i18n}>
      <App />
    </I18nextProvider>
  </React.StrictMode>,
);
