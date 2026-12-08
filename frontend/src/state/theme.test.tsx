import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it } from "vitest";
import { THEME_STORAGE_KEY, useTheme } from "./theme";

function ThemeProbe() {
  const { preference, resolved, toggle, setPreference } = useTheme();
  return (
    <div>
      <span data-testid="pref">{preference}</span>
      <span data-testid="resolved">{resolved}</span>
      <button type="button" onClick={toggle}>Переключить</button>
      <button type="button" onClick={() => setPreference("system")}>Система</button>
    </div>
  );
}

describe("useTheme", () => {
  beforeEach(() => {
    localStorage.clear();
    document.head.querySelectorAll('meta[name="color-scheme"]').forEach((node) => node.remove());
  });

  afterEach(() => {
    localStorage.clear();
  });

  it("defaults to dark theme and reflects it in meta[name=color-scheme]", () => {
    render(<ThemeProbe />);
    expect(screen.getByTestId("pref").textContent).toBe("dark");
    expect(screen.getByTestId("resolved").textContent).toBe("dark");
    const meta = document.querySelector<HTMLMetaElement>('meta[name="color-scheme"]');
    expect(meta?.content).toBe("dark");
  });

  it("toggles between dark and light and persists in localStorage", async () => {
    const user = userEvent.setup();
    render(<ThemeProbe />);
    await user.click(screen.getByRole("button", { name: "Переключить" }));
    expect(screen.getByTestId("pref").textContent).toBe("light");
    expect(localStorage.getItem(THEME_STORAGE_KEY)).toBe("light");
    expect(document.querySelector<HTMLMetaElement>('meta[name="color-scheme"]')?.content).toBe("light");

    await user.click(screen.getByRole("button", { name: "Переключить" }));
    expect(screen.getByTestId("pref").textContent).toBe("dark");
    expect(localStorage.getItem(THEME_STORAGE_KEY)).toBe("dark");
    expect(document.querySelector<HTMLMetaElement>('meta[name="color-scheme"]')?.content).toBe("dark");
  });

  it("supports reverting to system preference via light dark meta content", async () => {
    const user = userEvent.setup();
    render(<ThemeProbe />);
    await user.click(screen.getByRole("button", { name: "Система" }));
    expect(screen.getByTestId("pref").textContent).toBe("system");
    expect(localStorage.getItem(THEME_STORAGE_KEY)).toBe("system");
    expect(document.querySelector<HTMLMetaElement>('meta[name="color-scheme"]')?.content).toBe("light dark");
  });
});
