import { useTranslation } from "react-i18next";

import type { ContextMergePreview } from "../../shared/api/pages";

export function ContextCombineSummary({ preview }: { preview: ContextMergePreview }) {
  const { t } = useTranslation("context");
  const destination = preview.bring_in;
  if (!destination) return null;

  return (
    <>
      <p>{destination.destination_version_no == null
        ? t("merge.combineIntoDraft")
        : t("merge.combineIntoVersion", { version: destination.destination_version_no })}</p>
      {destination.source_open_review_count ? (
        <p>{t("merge.combineReviewWithdrawn", { count: destination.source_open_review_count })}</p>
      ) : null}
      {destination.destination_open_review_count ? <p>{t("merge.combineReviewUpdated")}</p> : null}
    </>
  );
}
