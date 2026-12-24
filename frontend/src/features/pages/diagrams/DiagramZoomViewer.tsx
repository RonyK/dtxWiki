import { useTranslation } from "react-i18next";

import { ZoomPanViewer } from "../../../shared/components/ZoomPanViewer";
import { DiagramSvg } from "./DiagramSvg";
import type { DiagramRenderer } from "./types";

type Props = {
  label: string;
  mount?: DiagramRenderer["mount"];
  svg: string;
  onClose: () => void;
};

export function DiagramZoomViewer({ label, mount, svg, onClose }: Props) {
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
      <DiagramSvg className="diagram-zoom-svg" mount={mount} svg={svg} />
    </ZoomPanViewer>
  );
}
