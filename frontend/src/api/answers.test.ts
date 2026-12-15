import { afterEach, describe, expect, it, vi } from "vitest";
import { ask, forgetAnswers, getAnswer, readEvents, stopAnswer } from "./answers";

const event = (name: string, data: unknown) => `event: ${name}\ndata: ${JSON.stringify(data)}\n\n`;
const source = { label: "C1", chunk_id: 1, path: "a.py", start_line: 1, end_line: 2, symbol: null };
const START = event("start", { user_message_id: "q", message_id: "a", sources: [source] });
const DONE = event("done", { citations: ["C1"], truncated: false });

function bodyOf(chunks: (string | Uint8Array<ArrayBuffer>)[], keepOpen = false) {
  const encoder = new TextEncoder();
  return new ReadableStream<Uint8Array<ArrayBuffer>>({
    start(controller) {
      for (const c of chunks) controller.enqueue(typeof c === "string" ? encoder.encode(c) : c);
      if (!keepOpen) controller.close();
    },
  });
}
const answerWith = (chunks: string[]) =>
  vi.stubGlobal("fetch", () => Promise.resolve(new Response(bodyOf(chunks))));

afterEach(forgetAnswers);

describe("readEvents", () => {
  it("gives the same events however the bytes are cut", async () => {
    const text = START + ": ping\n\n" + event("delta", { text: "größe\n\n[C1]" }) + DONE;
    const bytes = new TextEncoder().encode(text);
    for (const size of [1, 2, 7, bytes.length]) {
      const pieces = [];
      for (let i = 0; i < bytes.length; i += size) pieces.push(bytes.slice(i, i + size));
      const events = [];
      for await (const e of readEvents(bodyOf(pieces))) events.push(e);
      expect(events.map((e) => e.event)).toEqual(["start", "delta", "done"]);
      expect(events[1]?.data).toEqual({ text: "größe\n\n[C1]" });
    }
  });
});

describe("ask", () => {
  it("collects the answer", async () => {
    answerWith([
      START,
      event("delta", { text: "It " }),
      event("delta", { text: "works [C1]" }),
      DONE,
    ]);
    await ask("c", "How?");
    expect(getAnswer("c")).toMatchObject({
      question: "How?",
      text: "It works [C1]",
      running: false,
      messageId: "a",
      citations: ["C1"],
      error: null,
    });
  });

  it("removes the text of a refused answer", async () => {
    answerWith([
      START,
      event("delta", { text: "bad" }),
      event("error", { code: "llm_refused", discard_text: true }),
    ]);
    await ask("c", "How?");
    expect(getAnswer("c")).toMatchObject({ text: "", error: { code: "llm_refused" } });
  });

  it("notices a connection that breaks in the middle", async () => {
    answerWith([START, event("delta", { text: "half" })]);
    await ask("c", "How?");
    expect(getAnswer("c")).toMatchObject({
      text: "half",
      running: false,
      citations: null,
      error: { code: "network_error" },
    });
  });

  it("reports a question the server did not accept", async () => {
    vi.stubGlobal("fetch", () =>
      Promise.resolve(new Response('{"code":"answer_in_progress"}', { status: 409 })),
    );
    await ask("c", "How?");
    expect(getAnswer("c")).toMatchObject({
      userMessageId: null,
      error: { code: "answer_in_progress" },
    });
  });

  it("stops on request, without an error", async () => {
    vi.stubGlobal("fetch", (_: string, init: RequestInit) => {
      const body = new ReadableStream<Uint8Array>({
        start(controller) {
          controller.enqueue(new TextEncoder().encode(START + event("delta", { text: "half" })));
          init.signal?.addEventListener("abort", () =>
            controller.error(new DOMException("aborted", "AbortError")),
          );
        },
      });
      return Promise.resolve(new Response(body));
    });
    const asking = ask("c", "How?");
    await vi.waitFor(() => expect(getAnswer("c")?.text).toBe("half"));
    stopAnswer("c");
    await asking;
    expect(getAnswer("c")).toMatchObject({ text: "half", running: false, error: null });
  });
});
