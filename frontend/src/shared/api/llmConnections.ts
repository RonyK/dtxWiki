import { apiRequest } from "./client";
import type { components } from "./types.gen";

export type LlmAdapter = components["schemas"]["LLMAdapterView"];
export type LlmAdapterEndpoint = components["schemas"]["LLMAdapterEndpoint"];
export type LlmConnection = components["schemas"]["LLMConnectionView"];
export type LlmModelProfile = components["schemas"]["LLMModelProfile"];
export type LlmVerification = components["schemas"]["LLMVerificationResult"];
export type LlmVerificationData = components["schemas"]["LLMVerificationData"];
export type LlmConnectionCreate = components["schemas"]["LLMConnectionCreate"];
export type LlmConnectionUpdate = components["schemas"]["LLMConnectionUpdate"];
/** A personal connection also names the Workspaces it is used in. */
export type PersonalLlmConnectionCreate = components["schemas"]["PersonalLLMConnectionCreate"];
export type PersonalLlmConnectionUpdate = components["schemas"]["PersonalLLMConnectionUpdate"];
export type LlmCredentialReplace = components["schemas"]["LLMCredentialReplace"];

/** Personal connections belong to the account; shared ones to a Workspace. */
export type LlmConnectionScope =
  | { kind: "user" }
  | { kind: "workspace"; workspaceId: string };

function base(scope: LlmConnectionScope) {
  return scope.kind === "user"
    ? "/api/v1/me"
    : `/api/v1/workspaces/${encodeURIComponent(scope.workspaceId)}`;
}

function connectionPath(scope: LlmConnectionScope, connectionId?: string) {
  const path = `${base(scope)}/llm-connections`;
  return connectionId ? `${path}/${encodeURIComponent(connectionId)}` : path;
}

export async function listLlmAdapters(signal?: AbortSignal) {
  const response = await apiRequest<{ data: LlmAdapter[] }>("/api/v1/llm-adapters", {
    signal,
  });
  return response.data;
}

export async function listLlmConnections(
  scope: LlmConnectionScope,
  signal?: AbortSignal,
) {
  const response = await apiRequest<{ data: LlmConnection[] }>(connectionPath(scope), {
    signal,
  });
  return response.data;
}

export async function createLlmConnection(
  scope: { kind: "user" },
  body: PersonalLlmConnectionCreate,
): Promise<LlmConnection>;
export async function createLlmConnection(
  scope: { kind: "workspace"; workspaceId: string },
  body: LlmConnectionCreate,
): Promise<LlmConnection>;
export async function createLlmConnection(
  scope: LlmConnectionScope,
  body: LlmConnectionCreate | PersonalLlmConnectionCreate,
) {
  const response = await apiRequest<{ data: LlmConnection }>(connectionPath(scope), {
    method: "POST",
    body: JSON.stringify(body),
  });
  return response.data;
}

export async function updateLlmConnection(
  scope: LlmConnectionScope,
  connectionId: string,
  body: LlmConnectionUpdate | PersonalLlmConnectionUpdate,
) {
  const response = await apiRequest<{ data: LlmConnection }>(
    connectionPath(scope, connectionId),
    { method: "PATCH", body: JSON.stringify(body) },
  );
  return response.data;
}

export async function deleteLlmConnection(
  scope: LlmConnectionScope,
  connectionId: string,
  expectedRevision: number,
) {
  await apiRequest(
    `${connectionPath(scope, connectionId)}?expected_revision=${expectedRevision}`,
    { method: "DELETE" },
  );
}

/** Check the stored setup now; the provider may charge for the call. */
export async function verifyLlmConnection(
  scope: LlmConnectionScope,
  connectionId: string,
  expectedRevision: number,
) {
  const response = await apiRequest<{ data: LlmVerificationData }>(
    `${connectionPath(scope, connectionId)}/verify`,
    { method: "POST", body: JSON.stringify({ expected_revision: expectedRevision }) },
  );
  return response.data;
}

/** A new key is checked first and stored only if the check succeeds. */
export async function replaceLlmCredential(
  scope: LlmConnectionScope,
  connectionId: string,
  body: LlmCredentialReplace,
) {
  const response = await apiRequest<{ data: LlmVerificationData }>(
    `${connectionPath(scope, connectionId)}/credential`,
    { method: "PUT", body: JSON.stringify(body) },
  );
  return response.data;
}
