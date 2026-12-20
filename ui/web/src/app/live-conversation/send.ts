import { USER_SEND_OPERATION_PREFIX } from "@/lib/contracts/constants-generated";
import {
  hashPendingContent, loadPendingSends, storePendingSends, type PendingSendIO,
} from "@/lib/transport/api";

export class RetryTextMismatch extends Error {}

export async function preserveLiveSend(
  io: PendingSendIO, agent: string, content: string, newKey: () => string, files: readonly string[] = [],
): Promise<{ key: string; firstAttempt: boolean }> {
  const existing = loadPendingSends(io.storage).get(agent);
  if (existing && !existing.key.startsWith(USER_SEND_OPERATION_PREFIX)) throw new RetryTextMismatch();
  const key = existing?.key ?? `${USER_SEND_OPERATION_PREFIX}${newKey()}`;
  const digest = await hashPendingContent(io.subtle, key, files.length ? JSON.stringify([content, files]) : content);
  const current = loadPendingSends(io.storage);
  const latest = current.get(agent);
  if (latest?.key === key && latest.digest === digest) return { key, firstAttempt: false };
  if (existing || latest) throw new RetryTextMismatch();
  current.set(agent, { key, digest });
  storePendingSends(io.storage, current);
  return { key, firstAttempt: true };
}

export function completeLiveSend(io: PendingSendIO, agent: string, key: string) {
  const current = loadPendingSends(io.storage);
  if (current.get(agent)?.key !== key) return;
  current.delete(agent);
  storePendingSends(io.storage, current);
}
