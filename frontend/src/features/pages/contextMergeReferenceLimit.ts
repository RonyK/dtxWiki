import type { TFunction } from "i18next";

import { apiErrorMessage } from "../../shared/api/client";
import type { ContextMergePreview } from "../../shared/api/pages";

type ReferenceLimit = NonNullable<ContextMergePreview["reference_limit"]>;

export function formatContextMergeReferenceLimit(t: TFunction<"context">, { count, limit }: ReferenceLimit): string {
  return t("merge.referenceLimit", { count, limit, excess: count - limit });
}

export class ContextMergeReferenceLimitError extends Error {
  constructor(t: TFunction<"context">, referenceLimit: ReferenceLimit) {
    super(formatContextMergeReferenceLimit(t, referenceLimit));
    this.name = "ContextMergeReferenceLimitError";
  }
}

/** apiErrorMessage that also shows this module's localized limit refusal. */
export function mergeErrorMessage(error: unknown, fallback: string): string {
  return error instanceof ContextMergeReferenceLimitError ? error.message : apiErrorMessage(error, fallback);
}
