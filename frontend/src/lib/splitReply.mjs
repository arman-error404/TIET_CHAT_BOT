// splitReply: splits one chat reply into its plain-text part and its visual part.
//
// Architecture: the chat model streams plain text, then a line containing only
// `---visual---`, then OpenUI Lang code describing one visual. The chat bubble
// (Task 5) calls this on every streamed update: it renders `text` as the
// message and hands `visual` to the OpenUI renderer. Pure ES module, no React.

// The exact marker line the model writes between text and visual.
const DELIMITER = "---visual---";

// True when `line` is a non-empty, partial start of the delimiter, e.g. "-",
// "---vis". The full delimiter is not "partial", it is handled separately.
function isPartialDelimiter(line) {
  const t = line.trim();
  return t.length > 0 && t.length < DELIMITER.length && DELIMITER.startsWith(t);
}

/**
 * @param {string} content the full (possibly still streaming) reply
 * @returns {{ text: string, visual: string | null }}
 */
export function splitReply(content) {
  const lines = content.split("\n");

  // Case 1: a line that is exactly the delimiter (whole line, not a substring).
  const at = lines.findIndex((line) => line.trim() === DELIMITER);
  if (at !== -1) {
    const text = lines.slice(0, at).join("\n").trimEnd();
    // Everything after the first delimiter, including any later delimiter lines.
    const visual = lines.slice(at + 1).join("\n").trim();
    return { text, visual: visual === "" ? null : visual };
  }

  // Case 2: streaming stopped mid-delimiter. Hide the partial last line and
  // the newline before it so the user never sees "---vis" flash in the bubble.
  if (isPartialDelimiter(lines[lines.length - 1])) {
    return { text: lines.slice(0, -1).join("\n").trimEnd(), visual: null };
  }

  // Case 3: plain text only, return it untouched.
  return { text: content, visual: null };
}
