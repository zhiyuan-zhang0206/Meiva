import type { Quote } from "@/lib/contracts/types";
import type { AgentMessageEnqueued } from "../../contracts/types";
import {
  messageInit,
  MessageDeliveryUnknownError,
  nextDeliveryStep,
  type DeliveryStep,
} from "./plans";
import type { Http } from "./http";

type MessageReceipt = AgentMessageEnqueued & { reconciled?: true };

export function sendMessageWithReconciliation(
  http: Http,
  agentId: number,
  content: string,
  clientMessageId: string,
  quote?: Quote,
  reconcileFirst = false,
): Promise<MessageReceipt> {
  const path = `/api/agents/${agentId}/messages`;
  const init = messageInit(content, clientMessageId, quote);
  const runStep = (step: DeliveryStep): Promise<MessageReceipt> => {
    const { action } = step;
    switch (action.kind) {
      case "post":
      case "reconcile": {
        const target = action.kind === "post" ? path : `${path}/reconcile`;
        return http.jsonTimed<AgentMessageEnqueued>(target, init, action.timeoutMs).then(
          (enqueued): Promise<MessageReceipt> => {
            const next = nextDeliveryStep(step.state, { kind: "succeeded" });
            if (next.action.kind === "done") {
              return Promise.resolve(action.kind === "reconcile" ? { ...enqueued, reconciled: true } : enqueued);
            }
            return runStep(next);
          },
          (error: unknown): Promise<MessageReceipt> =>
            runStep(nextDeliveryStep(step.state, { kind: "failed", error })),
        );
      }
      case "wait":
        return http
          .wait(action.ms)
          .then(() => runStep(nextDeliveryStep(step.state, { kind: "waited" })));
      case "fail":
        return new Promise<never>(() => {
          throw action.error;
        });
      case "unconfirmed":
        return Promise.reject(new MessageDeliveryUnknownError(clientMessageId));
      case "done":
        return Promise.reject(new Error("delivery finished without a receipt"));
    }
  };
  return runStep(nextDeliveryStep({ stage: "start" }, { kind: reconcileFirst ? "resume" : "begin" }));
}
