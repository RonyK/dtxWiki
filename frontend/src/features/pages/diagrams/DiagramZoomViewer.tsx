import { useTranslation } from "react-i18next";

import { ZoomPanViewer } from "../../../shared/components/ZoomPanViewer";
import { diagramPaper, DiagramSvg } from "./DiagramSvg";

type Props = {
  label: string;
  surface?: string;
  svg: string;
  onClose: () => void;
};

export function DiagramZoomViewer({ label, surface, svg, onClose }: Props) {
  const { t } = useTranslation("pages");
  return (
    <ZoomPanViewer
      closeLabel={t("diagram.zoom.close", { defaultValue: "Close {{label}} zoom", label })}
      contentLabel={t("diagram.diagram", { defaultValue: "{{label}} diagram", label })}
      controlsLabel={t("diagram.zoom.controls", {
        defaultValue: "{{label}} zoom controls",
        label,
      })}
      onClose={onClose}
    >
      <DiagramSvg className="diagram-zoom-svg" style={diagramPaper(surface)} svg={svg} />
    </ZoomPanViewer>
  );
}
