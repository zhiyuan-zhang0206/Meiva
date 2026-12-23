// English UI copy shared by more than one component. Copy with a single user
// lives next to that component.
export const LOADING = "Loading…";
export const RETRY = "Retry";
export const SETTINGS_TITLE = "Settings";
export const STATUS_WORKING = "Working";
export const STATUS_MANUAL_UNREAD = "Marked as unread";
export const STATUS_UNREAD = "Unread message";
export const STATUS_OPEN_QUESTION = "Waiting for your answer";
export const SEARCH_AGENTS = "Search agents";
export const STATUS_PANEL_UPDATING = "Status is updating";
export const SOURCE_HARNESS = "Harness";
export const FILES_PATH = "Path";
export const FILES_EMPTY_FOLDER = "Empty folder";
export const FILES_SHARED_CONTEXT = "Shared context";
export const HIDE_SHARED_CONTEXT = "Hide shared context";
export const UNREADABLE_FILE = "This file can't be shown here.";

export function hostNotAnswering(host: string): string {
  return `${host} is not answering`;
}

export function visibilityFailed(error: string): string {
  return `Could not update sidebar visibility: ${error}`;
}

export function filesTruncated(count: number): string {
  return `Showing the first ${count}`;
}

export function harnessSessionScope(harness: string): string {
  return `${harness} session`;
}

// Why an Agent's row asks for the user, or null. An open question outranks unread.
export function attentionStatus(view: {
  readonly unread: boolean;
  readonly manual_unread_revision: string | null;
  readonly has_open_question: boolean;
} | null | undefined): string | null {
  if (view?.has_open_question) return STATUS_OPEN_QUESTION;
  if (!view?.unread) return null;
  return view.manual_unread_revision === null ? STATUS_UNREAD : STATUS_MANUAL_UNREAD;
}
