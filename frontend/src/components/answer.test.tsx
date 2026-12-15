import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { expect, it, vi } from "vitest";
import type { Citation } from "../api/answers";
import { Answer } from "./answer";

const citation = (label: string): Citation => ({
  label,
  chunk_id: 1,
  path: "app/auth.py",
  start_line: 4,
  end_line: 9,
  symbol: null,
});

function show(text: string, labels = ["C1", "C2"]) {
  const onCite = vi.fn();
  const view = render(<Answer text={text} citations={labels.map(citation)} onCite={onCite} />);
  return { onCite, ...view };
}

it("turns known markers into buttons that open the source", async () => {
  const { onCite } = show("Hashes it [C1][C2]. Not a source: [C9].");
  const buttons = screen.getAllByRole("button");
  expect(buttons.map((b) => b.textContent)).toEqual(["C1", "C2"]);
  expect(buttons[0]).toHaveAccessibleName("Source C1: app/auth.py, lines 4 to 9");
  expect(screen.getByText(/Not a source: \[C9\]/)).toBeInTheDocument();
  await userEvent.click(screen.getByRole("button", { name: /Source C2/ }));
  expect(onCite).toHaveBeenCalledWith(citation("C2"));
});

it("leaves markers in code alone", () => {
  show("Use `x[C1]` here");
  expect(screen.queryByRole("button")).toBeNull();
});

it("does not let the answer redirect a citation", () => {
  show("See [C1].\n\n[C1]: https://evil.example");
  expect(screen.getByRole("button", { name: /Source C1/ })).toBeInTheDocument();
  expect(screen.queryByRole("link")).toBeNull();
});

it("renders hostile answers harmlessly", () => {
  const { container } = show(
    [
      '<img src="x" onerror="alert(1)"><script>alert(1)</script>',
      "![stolen](https://evil.example/?q=secret)",
      "[a](javascript:alert(1)) [b](data:text/html,x) [ok](https://example.com)",
      "[fake](#cite-C7)",
    ].join("\n\n"),
  );
  expect(container.querySelector("img, script, iframe")).toBeNull();
  const links = screen.getAllByRole("link");
  expect(links.map((l) => l.getAttribute("href"))).toEqual(["https://example.com"]);
  expect(links[0]).toHaveAttribute("rel", expect.stringContaining("noopener"));
  expect(screen.queryByRole("button")).toBeNull();
});
