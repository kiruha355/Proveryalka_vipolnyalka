import { useCallback, useEffect, useState, type RefObject } from "react";

/** Tracks whether a horizontally scrollable element has hidden content to the left or right. */
export function useHorizontalScrollCue(ref: RefObject<HTMLElement | null>, contentKey?: string, selectedTab?: string) {
  const [state, setState] = useState({ canLeft: false, canRight: false });

  const update = useCallback(() => {
    const el = ref.current;
    if (!el) return;
    const canLeft = el.scrollLeft > 2;
    const canRight = el.scrollLeft + el.clientWidth < el.scrollWidth - 2;
    setState((prev) => (prev.canLeft === canLeft && prev.canRight === canRight ? prev : { canLeft, canRight }));
  }, [ref]);

  useEffect(() => {
    const el = ref.current;
    if (!el) return;
    // Reveal the selection when a pane opens or resizes, but don't fight manual scrolling.
    const onResize = () => {
      if (selectedTab && el.clientWidth) {
        el.querySelector<HTMLElement>('[aria-selected="true"]')?.scrollIntoView?.({ block: "nearest", inline: "nearest" });
      }
      update();
    };
    onResize();
    el.addEventListener("scroll", update, { passive: true });
    window.addEventListener("resize", onResize);
    const observer = typeof ResizeObserver !== "undefined" ? new ResizeObserver(onResize) : null;
    observer?.observe(el);
    if (observer) for (const child of el.children) observer.observe(child);
    return () => {
      el.removeEventListener("scroll", update);
      window.removeEventListener("resize", onResize);
      observer?.disconnect();
    };
  }, [ref, update, contentKey, selectedTab]);

  return state;
}
