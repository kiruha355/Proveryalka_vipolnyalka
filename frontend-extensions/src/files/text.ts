/** Декодирование содержимого: строгий UTF-8, иначе файл считается двоичным. */
export function decodeText(bytes: Uint8Array): string | null {
  try {
    const text = new TextDecoder("utf-8", { fatal: true }).decode(bytes);
    return text.includes("\u0000") ? null : text;
  } catch {
    return null;
  }
}

export type Token = {
  text: string;
  kind:
    | "plain"
    | "keyword"
    | "string"
    | "comment"
    | "number"
    | "decorator"
    | "builtin";
};

const PYTHON_KEYWORDS = new Set(
  "False None True and as assert async await break class continue def del elif else except finally for from global if import in is lambda nonlocal not or pass raise return try while with yield match case".split(
    " ",
  ),
);
const PYTHON_BUILTINS = new Set(
  "self cls int str bool dict list set tuple len print isinstance super Exception ValueError".split(
    " ",
  ),
);

/**
 * Простая разметка строки Python для читаемости: ключевые слова, строки,
 * комментарии, числа. Многострочные строки и f-string подсвечиваются
 * упрощённо — это только оформление, содержимое показывается без изменений.
 */
export function tokenizePythonLine(line: string): Token[] {
  const tokens: Token[] = [];
  const pattern =
    /(#.*$)|("""|'''|"(?:\\.|[^"\\])*"?|'(?:\\.|[^'\\])*'?)|(@[A-Za-z_][\w.]*)|(\b\d[\d_]*(?:\.\d+)?\b)|([A-Za-z_][A-Za-z0-9_]*)/g;
  let last = 0;
  for (const match of line.matchAll(pattern)) {
    const index = match.index ?? 0;
    if (index > last)
      tokens.push({ text: line.slice(last, index), kind: "plain" });
    const [text, comment, string, decorator, number, word] = match;
    if (comment) tokens.push({ text, kind: "comment" });
    else if (string) tokens.push({ text, kind: "string" });
    else if (decorator) tokens.push({ text, kind: "decorator" });
    else if (number) tokens.push({ text, kind: "number" });
    else if (word)
      tokens.push({
        text,
        kind: PYTHON_KEYWORDS.has(word)
          ? "keyword"
          : PYTHON_BUILTINS.has(word)
            ? "builtin"
            : "plain",
      });
    last = index + text.length;
  }
  if (last < line.length)
    tokens.push({ text: line.slice(last), kind: "plain" });
  return tokens;
}

const TLA_KEYWORDS = new Set(
  "MODULE EXTENDS VARIABLES VARIABLE CONSTANTS CONSTANT INIT NEXT SPECIFICATION INVARIANT INVARIANTS PROPERTY CHECK_DEADLOCK UNCHANGED IF THEN ELSE LET IN CASE OTHER ASSUME THEOREM TRUE FALSE BOOLEAN".split(
    " ",
  ),
);

/** Разметка строки TLA+ и её файла настроек: комментарии, строки, числа, служебные слова. */
export function tokenizeTlaLine(line: string): Token[] {
  const pattern = /(\\\*.*$|\(\*.*?\*\))|("(?:\\.|[^"\\])*"?)|(\b\d+\b)|([A-Za-z_][A-Za-z0-9_]*)/g;
  return tokenizeLine(line, pattern, TLA_KEYWORDS);
}

const JS_KEYWORDS = new Set(
  "import export from default const let var function class extends if else for of in while do switch case break continue return async await new try catch finally throw typeof instanceof this true false null undefined interface type as".split(" "),
);

function tokenizeJsLine(line: string): Token[] {
  const pattern = /(\/\/.*$|\/\*.*?\*\/)|("(?:\\.|[^"\\])*"?|'(?:\\.|[^'\\])*'?|`(?:\\.|[^`\\])*`?)|(\b\d+(?:\.\d+)?\b)|([\w$]+)/g;
  return tokenizeLine(line, pattern, JS_KEYWORDS);
}

function tokenizeLine(line: string, pattern: RegExp, keywords: Set<string>): Token[] {
  const tokens: Token[] = [];
  let last = 0;
  for (const match of line.matchAll(pattern)) {
    const [text, comment, string, number] = match;
    if (match.index > last)
      tokens.push({ text: line.slice(last, match.index), kind: "plain" });
    tokens.push({
      text,
      kind: comment ? "comment" : string ? "string" : number ? "number"
        : keywords.has(text) ? "keyword" : "plain",
    });
    last = match.index + text.length;
  }
  if (last < line.length)
    tokens.push({ text: line.slice(last), kind: "plain" });
  return tokens;
}

/** Разметка по расширению файла; null — показать строку как есть. */
export function tokenizerOf(
  path: string,
  mediaType: string,
): ((line: string) => Token[]) | null {
  if (path.endsWith(".py") || mediaType === "text/x-python")
    return tokenizePythonLine;
  if (/\.(?:[cm]?[jt]sx?|json)$/.test(path)) return tokenizeJsLine;
  return /\.(tla|cfg)$/.test(path) ? tokenizeTlaLine : null;
}
