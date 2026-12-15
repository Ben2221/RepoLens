import { useQueryClient } from "@tanstack/react-query";
import {
  useCallback,
  useEffect,
  useRef,
  useState,
  useSyncExternalStore,
  type FormEvent,
  type KeyboardEvent,
} from "react";
import { Link, useNavigate, useParams } from "react-router";
import {
  ask,
  getAnswer,
  stopAnswer,
  subscribeAnswers,
  type Citation,
  type LiveAnswer,
} from "../api/answers";
import { messageFor } from "../api/client";
import {
  useConversation,
  useConversations,
  useCreateConversation,
  useDeleteConversation,
  useFile,
  useMessages,
  type Message,
} from "../api/queries";
import { Answer } from "../components/answer";
import { CodeView } from "../components/code-view";
import { ConfirmButton, ErrorNotice, Loading } from "../components/ui";
import { fileUrl } from "../lib/code";
import { useRepositoryContext } from "./repository";

const MAX_QUESTION = 2000;

export default function ChatPage() {
  const { conversationId } = useParams();
  return (
    <div className="flex h-full">
      <ConversationList selected={conversationId} />
      {conversationId ? <Conversation key={conversationId} id={conversationId} /> : <NewQuestion />}
    </div>
  );
}

function useAsk(repositoryId: string) {
  const client = useQueryClient();
  return useCallback(
    async (conversationId: string, question: string) => {
      await ask(conversationId, question);
      await client.invalidateQueries({ queryKey: ["messages", conversationId] });
      // The first question becomes the title.
      await client.invalidateQueries({ queryKey: ["conversations", repositoryId] });
    },
    [client, repositoryId],
  );
}

function ConversationList({ selected }: { selected: string | undefined }) {
  const { repository } = useRepositoryContext();
  const conversations = useConversations(repository.id);
  const base = `/repositories/${repository.id}/ask`;
  const items = conversations.data?.pages.flatMap((p) => p.items) ?? [];
  return (
    <nav
      aria-label="Conversations"
      className={`border-line hidden w-64 shrink-0 overflow-y-auto border-r p-3 text-sm md:block`}
    >
      <Link className="button button-small w-full" to={base}>
        New conversation
      </Link>
      <ErrorNotice error={conversations.error} />
      <ul className="mt-3">
        {items.map((c) => (
          <li key={c.id}>
            <Link
              to={`${base}/${c.id}`}
              aria-current={c.id === selected ? "page" : undefined}
              className={`hover:bg-raised block truncate rounded px-2 py-1.5 ${c.id === selected ? "bg-raised font-medium" : ""}`}
            >
              {c.title ?? "New conversation"}
            </Link>
          </li>
        ))}
      </ul>
      {conversations.hasNextPage && (
        <button
          type="button"
          className="button button-small mt-2 w-full"
          onClick={() => conversations.fetchNextPage()}
        >
          Show older
        </button>
      )}
    </nav>
  );
}

function NewQuestion() {
  const { repository } = useRepositoryContext();
  const navigate = useNavigate();
  const create = useCreateConversation(repository.id);
  const askIn = useAsk(repository.id);
  const conversations = useConversations(repository.id);
  const recent = conversations.data?.pages[0]?.items.slice(0, 8) ?? [];

  const submit = async (question: string) => {
    const conversation = await create.mutateAsync();
    void askIn(conversation.id, question);
    await navigate(conversation.id);
  };

  return (
    <div className="min-w-0 flex-1 overflow-y-auto">
      <div className="mx-auto max-w-2xl px-4 py-[min(16vh,8rem)]">
        <h2 className="text-2xl font-semibold wrap-anywhere">
          What do you want to know about {repository.full_name}?
        </h2>
        <p className="text-muted mt-2 mb-5">
          Answers point to the code they are based on. Naming a function, class or file gives the
          best results.
        </p>
        <Composer onSubmit={submit} autoFocus />
        <div className="mt-3">
          <ErrorNotice error={create.error} />
        </div>
        {recent.length > 0 && (
          <div className="mt-8 md:hidden">
            <h3 className="font-medium">Recent conversations</h3>
            <ul className="mt-1">
              {recent.map((c) => (
                <li key={c.id}>
                  <Link className="block truncate py-1.5 underline" to={c.id}>
                    {c.title ?? "New conversation"}
                  </Link>
                </li>
              ))}
            </ul>
          </div>
        )}
      </div>
    </div>
  );
}

function Conversation({ id }: { id: string }) {
  const { repository, version: activeVersion } = useRepositoryContext();
  const navigate = useNavigate();
  const conversation = useConversation(id);
  const messages = useMessages(id);
  const remove = useDeleteConversation(repository.id);
  const askIn = useAsk(repository.id);
  const live = useSyncExternalStore(subscribeAnswers, () => getAnswer(id));
  const [source, setSource] = useState<Citation | null>(null);
  const end = useRef<HTMLDivElement>(null);
  const scroller = useRef<HTMLDivElement>(null);
  const following = useRef(true);

  const saved = messages.data?.pages.flatMap((p) => p.items) ?? []; // newest first
  // The live copy is shown until the server has the finished one.
  const isSaved =
    live?.messageId != null &&
    !live.running &&
    saved.some((m) => m.id === live.messageId && m.status !== "streaming");
  const shownLive = live && !isSaved ? live : null;
  const history = saved
    .filter((m) => m.id !== shownLive?.messageId && m.id !== shownLive?.userMessageId)
    .reverse();
  // Started in another tab, or before a reload: this page cannot stop it.
  const elsewhere = !live?.running && saved[0]?.status === "streaming";

  useEffect(() => {
    // Follow the text while it grows, unless the reader has scrolled up.
    if (following.current) end.current?.scrollIntoView({ block: "end" });
  }, [live?.text, live?.question, history.length]);

  const submit = (question: string) => {
    following.current = true;
    return askIn(id, question);
  };

  if (conversation.error) {
    return (
      <div className="flex-1 p-6">
        <ErrorNotice error={conversation.error} />
      </div>
    );
  }
  const version = conversation.data?.version_id;
  return (
    <>
      <div className="flex min-w-0 flex-1 flex-col">
        <div
          ref={scroller}
          className="min-h-0 flex-1 overflow-y-auto"
          onScroll={(e) => {
            const box = e.currentTarget;
            following.current = box.scrollHeight - box.scrollTop - box.clientHeight < 80;
          }}
        >
          <div className="mx-auto max-w-2xl px-4 py-5">
            <div className="flex flex-wrap items-center justify-between gap-2">
              <Link
                className="text-sm underline md:hidden"
                to={`/repositories/${repository.id}/ask`}
              >
                New conversation
              </Link>
              <div className="ml-auto">
                <ConfirmButton
                  label="Delete conversation"
                  question="Delete this conversation?"
                  confirm="Delete"
                  disabled={remove.isPending}
                  onConfirm={() => {
                    stopAnswer(id);
                    remove.mutate(id, {
                      onSuccess: () => void navigate(`/repositories/${repository.id}/ask`),
                    });
                  }}
                />
              </div>
            </div>
            {version && version !== activeVersion && (
              <p className="border-line text-muted mt-3 rounded-md border px-3 py-2 text-sm">
                The repository was updated after this conversation started. Answers here are about
                the older version.{" "}
                <Link className="underline" to={`/repositories/${repository.id}/ask`}>
                  Ask about the current one
                </Link>
              </p>
            )}
            <ErrorNotice error={remove.error ?? messages.error} />
            {messages.isPending && !shownLive && <Loading />}
            {messages.hasNextPage && (
              <button
                type="button"
                className="button button-small"
                disabled={messages.isFetchingNextPage}
                onClick={() => {
                  following.current = false;
                  void messages.fetchNextPage();
                }}
              >
                Show earlier messages
              </button>
            )}
            {history.map((m) =>
              m.role === "user" ? (
                <Question key={m.id} text={m.content} />
              ) : (
                <SavedAnswer key={m.id} message={m} onCite={setSource} />
              ),
            )}
            {shownLive && <LiveAnswerView answer={shownLive} onCite={setSource} />}
            <div ref={end} />
          </div>
        </div>
        <div className="border-line border-t px-4 py-3">
          <div className="mx-auto max-w-2xl">
            <Composer
              onSubmit={submit}
              busy={live?.running || elsewhere}
              onStop={live?.running ? () => stopAnswer(id) : undefined}
              // The server did not accept this question: give it back.
              draft={shownLive?.error && !shownLive.userMessageId ? shownLive.question : ""}
            />
          </div>
        </div>
      </div>
      {source && version && (
        <SourcePanel
          key={source.path + source.start_line}
          repositoryId={repository.id}
          version={version}
          citation={source}
          onClose={() => setSource(null)}
        />
      )}
    </>
  );
}

const Question = ({ text }: { text: string }) => (
  <h2 className="mt-8 text-lg font-semibold whitespace-pre-wrap wrap-anywhere">{text}</h2>
);

function SavedAnswer(props: { message: Message; onCite: (c: Citation) => void }) {
  const { message: m, onCite } = props;
  return (
    <article className="mt-3" aria-label="Answer">
      <Answer text={m.content} citations={m.citations} onCite={onCite} />
      {m.status === "streaming" && <Loading label="Still answering" />}
      {m.status === "cancelled" && <Remark>Stopped before the answer was complete.</Remark>}
      {m.status === "failed" && <Remark error>{messageFor(m.error_code ?? "unknown")}</Remark>}
      {m.truncated && <Remark>The answer was cut off because it became too long.</Remark>}
      {m.status === "complete" && <Sources citations={m.citations} onCite={onCite} />}
    </article>
  );
}

function LiveAnswerView(props: { answer: LiveAnswer; onCite: (c: Citation) => void }) {
  const { answer, onCite } = props;
  const { sources, citations } = answer;
  return (
    <>
      <Question text={answer.question} />
      <article className="mt-3" aria-label="Answer" aria-busy={answer.running}>
        {/* Until the answer is complete, any source the model was given may be cited. */}
        <Answer text={answer.text} citations={sources} onCite={onCite} />
        {answer.running && !answer.text && (
          <p role="status" className="text-muted">
            {answer.messageId
              ? `Reading ${sources.length} passages of code…`
              : "Searching the code…"}
          </p>
        )}
        <div className="mt-3 empty:hidden">
          <ErrorNotice error={answer.error} />
        </div>
        {citations && (
          <Sources citations={sources.filter((s) => citations.includes(s.label))} onCite={onCite} />
        )}
      </article>
    </>
  );
}

const Remark = ({ error, children }: { error?: boolean; children: string }) => (
  <p className={`mt-3 text-sm ${error ? "text-danger" : "text-muted"}`}>{children}</p>
);

function Sources(props: { citations: Citation[]; onCite: (c: Citation) => void }) {
  if (props.citations.length === 0) {
    return <Remark>This answer cites no code. Treat it with caution.</Remark>;
  }
  return (
    <ul aria-label="Sources" className="mt-4 grid gap-1 text-sm">
      {props.citations.map((c) => (
        <li key={c.label}>
          <button
            type="button"
            className="group flex w-full items-baseline gap-2 text-left"
            onClick={() => props.onCite(c)}
          >
            <span className="bg-evidence shrink-0 rounded px-1.5 text-xs leading-5 font-medium">
              {c.label}
            </span>
            <span className="font-mono text-[13px] wrap-anywhere group-hover:underline">
              {c.path}:{c.start_line}-{c.end_line}
            </span>
          </button>
        </li>
      ))}
    </ul>
  );
}

function Composer(props: {
  onSubmit: (question: string) => Promise<void>;
  busy?: boolean | undefined;
  onStop?: (() => void) | undefined;
  draft?: string;
  autoFocus?: boolean;
}) {
  const { draft = "" } = props;
  const [text, setText] = useState(draft);
  const [seenDraft, setSeenDraft] = useState(draft);
  if (draft !== seenDraft) {
    setSeenDraft(draft);
    if (draft && !text) setText(draft);
  }

  const submit = (event?: FormEvent) => {
    event?.preventDefault();
    const question = text.trim();
    if (!question || props.busy) return;
    setText("");
    // Failed before anything was sent: keep what was typed.
    props.onSubmit(question).catch(() => setText((now) => now || question));
  };
  const onKeyDown = (event: KeyboardEvent) => {
    // isComposing: Enter that confirms an input-method suggestion is not "send".
    if (event.key === "Enter" && !event.shiftKey && !event.nativeEvent.isComposing) {
      event.preventDefault();
      submit();
    }
  };

  return (
    <form onSubmit={submit} className="flex items-end gap-2">
      <textarea
        className="field field-sizing-content max-h-48 min-h-11 resize-none"
        aria-label="Question"
        placeholder="Ask about the code"
        rows={1}
        maxLength={MAX_QUESTION}
        value={text}
        onChange={(e) => setText(e.target.value)}
        onKeyDown={onKeyDown}
        autoFocus={props.autoFocus}
      />
      {props.onStop ? (
        <button type="button" className="button min-h-11" onClick={props.onStop}>
          Stop
        </button>
      ) : (
        <button className="button button-primary min-h-11" disabled={props.busy || !text.trim()}>
          Ask
        </button>
      )}
    </form>
  );
}

function SourcePanel(props: {
  repositoryId: string;
  version: string;
  citation: Citation;
  onClose: () => void;
}) {
  const { repositoryId, version, citation: c, onClose } = props;
  const file = useFile(repositoryId, version, c.path);
  const lines = { start: c.start_line, end: c.end_line };

  useEffect(() => {
    const onKey = (e: globalThis.KeyboardEvent) => e.key === "Escape" && onClose();
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [onClose]);

  return (
    <aside
      aria-label="Source"
      className="border-line bg-ground fixed inset-0 z-20 flex flex-col lg:static lg:w-[45%] lg:border-l"
    >
      <div className="border-line flex items-start gap-3 border-b px-4 py-2">
        <div className="min-w-0 flex-1">
          <h2 className="font-mono text-sm wrap-anywhere">{c.path}</h2>
          <p className="text-muted text-sm">
            Lines {c.start_line} to {c.end_line}
            {c.symbol && `, ${c.symbol}`}.{" "}
            <Link className="underline" to={fileUrl(repositoryId, c.path, { lines, version })}>
              Open in Files
            </Link>
          </p>
        </div>
        <button type="button" autoFocus className="button button-small" onClick={onClose}>
          Close
        </button>
      </div>
      <div className="min-h-0 flex-1 overflow-y-auto">
        {file.isPending && <Loading />}
        <ErrorNotice error={file.error} />
        {file.data?.content != null && (
          <CodeView code={file.data.content} language={file.data.language} marked={lines} />
        )}
      </div>
    </aside>
  );
}
