type Filters = { view: string; source: string; exchanges: boolean };
type Batch = { items: unknown[]; next: number | null };

// Serialize each page separately so full exchanges can be released as we go.
// Only hand a file to the browser after the last page succeeds.
export async function feedbackFile(
  filters: Filters,
  fetchPage: (body: Filters & { before: number | null }) => Promise<Batch>,
  progress: (count: number) => void,
) {
  const header = JSON.stringify({
    format: "brain.feedback.v1",
    exported_at: new Date().toISOString(),
    filters,
  });
  const parts: BlobPart[] = [header.slice(0, -1), ',"items":['];
  let before: number | null = null;
  let count = 0;
  do {
    const page: Batch = await fetchPage({ ...filters, before });
    if (page.next !== null && (!Number.isSafeInteger(page.next) ||
        page.next <= 0 || (before !== null && page.next >= before))) {
      throw new Error("Invalid feedback page");
    }
    for (const item of page.items) {
      if (count++) parts.push(",");
      parts.push(new Blob([JSON.stringify(item)]));
    }
    progress(count);
    before = page.next;
  } while (before !== null);
  parts.push("]}");
  return { file: new Blob(parts, { type: "application/json" }), count };
}
