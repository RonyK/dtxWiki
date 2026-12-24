import { createContext } from "react";

/**
 * True inside the editor's live preview, the one view that draws a body as it
 * is typed. Its figures render through the shared scheduler (scheduler.ts).
 */
export const LiveDiagramPreviewContext = createContext(false);
