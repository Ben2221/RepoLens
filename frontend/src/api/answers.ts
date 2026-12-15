/**
 * Answers being written right now.
 *
 * Kept outside React, so an answer goes on while the user looks at another page
 * (closing the connection would make the server stop the model).
 */
import { ApiError, send, type Schemas } from "./client";

export type Citation = Schemas["CitationOut"];

export type AnswerEvent =
  | { event: "start"; data: { user_message_id: string; message_id: string; sources: Citation[] } }
  | { event: "delta"; data: { text: string } }
  | { event: "done"; data: { citations: string[]; truncated: boolean } }
  | { event: "error"; data: { code: string; discard_text: boolean } };

export interface LiveAnswer {
  question: string;
  running: boolean;
  text: string;
  sources: Citation[];
  citations: string[] | null; // null until the answer is complete
  userMessageId: string | null; // ids are null until the server accepted the question
  messageId: string | null;
  error: unknown;
}

/** Parse a text/event-stream body. Comments (heartbeats) are skipped. */
export async function* readEvents(body: ReadableStream<Uint8Array>): AsyncGenerator<AnswerEvent> {
  const reader = body.getReader();
  const decoder = new TextDecoder();
  let buffer = "";
  try {
    while (true) {
      const { done, value } = await reader.read();
      if (done) return; // an unfinished block is dropped: it was cut off
      buffer += decoder.decode(value, { stream: true });
      let end: number;
      while ((end = buffer.indexOf("\n\n")) !== -1) {
        const block = buffer.slice(0, end);
        buffer = buffer.slice(end + 2);
        let event = "";
        let data = "";
        for (const line of block.split("\n")) {
          if (line.startsWith("event: ")) event = line.slice(7);
          else if (line.startsWith("data: ")) data += line.slice(6);
        }
        if (event && data) yield { event, data: JSON.parse(data) as unknown } as AnswerEvent;
      }
    }
  } finally {
    await reader.cancel().catch(() => undefined);
  }
}

const answers = new Map<string, LiveAnswer>();
const controllers = new Map<string, AbortController>();
const listeners = new Set<() => void>();

export function subscribeAnswers(notify: () => void): () => void {
  listeners.add(notify);
  return () => listeners.delete(notify);
}

export const getAnswer = (conversationId: string): LiveAnswer | undefined =>
  answers.get(conversationId);

function update(id: string, change: Partial<LiveAnswer>): void {
  const current = answers.get(id);
  if (!current) return;
  answers.set(id, { ...current, ...change });
  listeners.forEach((notify) => notify());
}

/** Ask a question. Never rejects: the outcome is in the live answer. Resolves when the
 *  stream has ended, however it ended. */
export async function ask(conversationId: string, question: string): Promise<void> {
  if (answers.get(conversationId)?.running) return;
  const controller = new AbortController();
  controllers.set(conversationId, controller);
  answers.set(conversationId, {
    question,
    running: true,
    text: "",
    sources: [],
    citations: null,
    userMessageId: null,
    messageId: null,
    error: null,
  });
  listeners.forEach((notify) => notify());

  let finished = false;
  try {
    const response = await send(`/conversations/${conversationId}/messages`, {
      body: { content: question } satisfies Schemas["AskRequest"],
      signal: controller.signal,
    });
    if (!response.body) throw new ApiError(response.status, "bad_response");
    for await (const { event, data } of readEvents(response.body)) {
      if (event === "start") {
        update(conversationId, {
          sources: data.sources,
          userMessageId: data.user_message_id,
          messageId: data.message_id,
        });
      } else if (event === "delta") {
        const text = (answers.get(conversationId)?.text ?? "") + data.text;
        update(conversationId, { text });
      } else if (event === "done") {
        finished = true;
        update(conversationId, { citations: data.citations });
      } else if (event === "error") {
        finished = true;
        update(conversationId, {
          error: new ApiError(200, data.code),
          ...(data.discard_text && { text: "" }),
        });
      }
    }
    if (!finished) throw new ApiError(0, "network_error");
  } catch (error) {
    if (!controller.signal.aborted) {
      update(conversationId, {
        error: error instanceof ApiError ? error : new ApiError(0, "network_error"),
      });
    }
  } finally {
    if (controllers.get(conversationId) === controller) controllers.delete(conversationId);
    update(conversationId, { running: false });
  }
}

/** Stop the model. The server keeps what was written so far. */
export function stopAnswer(conversationId: string): void {
  controllers.get(conversationId)?.abort();
}

/** On sign-out: nothing may remain for the next user of this browser. */
export function forgetAnswers(): void {
  controllers.forEach((controller) => controller.abort());
  controllers.clear();
  answers.clear();
  listeners.forEach((notify) => notify());
}
