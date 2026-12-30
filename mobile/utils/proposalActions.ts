export const taskDismissalReasons = [
  { reason: 'not_mine', label: "Someone else's task" },
  { reason: 'already_done', label: 'Already done when suggested' },
  { reason: 'not_task', label: 'Not a task' },
] as const;

export type TaskDismissalReason = (typeof taskDismissalReasons)[number]['reason'];

export type ContactChangeGraph = {
  people: { ref: string; display_name: string; birthday: string | null }[];
  relationships: {
    from_ref: string;
    to_ref: string;
    relationship_type: string;
    reciprocal_type: string;
  }[];
};

export type ContactChange =
  | { kind: 'create'; ref: string }
  | { kind: 'birthday'; ref: string; before: string | null }
  | { kind: 'relationship'; index: number; before: [string, string | null] | null };

export function describeChange(
  graph: ContactChangeGraph,
  change: ContactChange,
  formatBirthday: (value: string) => string,
) {
  const name = (ref: string) => graph.people.find((p) => p.ref === ref)?.display_name;
  if (change.kind === 'create') return `Create contact · ${name(change.ref)}`;
  if (change.kind === 'birthday') {
    const birthday = graph.people.find((p) => p.ref === change.ref)?.birthday;
    const before = change.before ? formatBirthday(change.before) : 'Not set';
    return `${name(change.ref)} · Birthday\n${before} → ${formatBirthday(birthday || '')}`;
  }
  const rel = graph.relationships[change.index];
  const pair = (first: string, second?: string | null) =>
    !second || second === first ? first : `${first} / ${second}`;
  const before = change.before ? pair(...change.before) : 'Not linked';
  return `${name(rel.from_ref)} & ${name(rel.to_ref)}\n${before} → ${pair(rel.relationship_type, rel.reciprocal_type)}`;
}

export type ContactChoice = {
  ref: string;
  display_name: string;
  can_create: boolean;
  candidates: { contact_id: string; display_name: string }[];
};

type ProposalActionInput = {
  kind: string;
  payload?: {
    contact_changes?: ContactChangeGraph;
    contact_plan?: { choices: ContactChoice[]; changes?: ContactChange[] };
    requested_status?: string;
    target_status?: string;
  };
};

export function contactChoiceOptions(choice: ContactChoice) {
  return [
    ...choice.candidates.map((candidate) => ({
      value: candidate.contact_id,
      label: candidate.display_name,
    })),
    ...(choice.can_create
      ? [{ value: 'create', label: `Create a new contact for ${choice.display_name}` }]
      : []),
  ];
}

export function pendingContactChoices(
  proposal: ProposalActionInput,
  resolutions: Record<string, string> = {},
): ContactChoice[] {
  if (proposal.kind !== 'contact_change') return [];
  return (proposal.payload?.contact_plan?.choices || []).filter(
    (choice) =>
      !contactChoiceOptions(choice).some((option) => option.value === resolutions[choice.ref]),
  );
}

export function proposalAction(
  proposal: ProposalActionInput,
  resolutions: Record<string, string> = {},
): { label: string; supported: boolean; title?: string } {
  const supported = (label: string) => ({ label, supported: true });
  switch (proposal.kind) {
    case 'profession':
      return supported('Add profession');
    case 'relationship':
      return supported('Add relationship');
    case 'event':
      return supported('Review event');
    case 'task':
      return supported('Create task');
    case 'project_link':
      return supported('Link to project');
    case 'project':
      return supported('Create project');
    case 'task_change':
      return supported(
        proposal.payload?.requested_status === 'cancelled'
          ? 'Cancel task'
          : proposal.payload?.target_status === 'completed'
            ? 'Reopen task'
            : 'Update task',
      );
    case 'contact_change': {
      const graph = proposal.payload?.contact_changes;
      if (!graph?.people.length) break;
      const contactAction = (label: string) => ({
        ...supported(label),
        title: graph.people.map((person) => person.display_name).join(' · '),
      });
      const changes = proposal.payload?.contact_plan?.changes;
      if (changes?.length) {
        if (changes.length > 1) return contactAction('Apply contact changes');
        const change = changes[0];
        if (change.kind === 'create') return contactAction('Create contact');
        return contactAction(`${change.before ? 'Update' : 'Add'} ${change.kind}`);
      }
      const creates = graph.people.filter(
        (person) =>
          person.ref.startsWith('new:') &&
          (!resolutions[person.ref] || resolutions[person.ref] === 'create'),
      ).length;
      const birthdays = graph.people.filter((person) => person.birthday).length;
      if (graph.relationships.length) {
        return contactAction(creates || birthdays ? 'Apply contact changes' : 'Add relationship');
      }
      if (creates) {
        const contactLabel = creates === 1 ? 'Create contact' : 'Create contacts';
        return contactAction(
          birthdays
            ? `${contactLabel} and add ${birthdays === 1 ? 'birthday' : 'birthdays'}`
            : contactLabel,
        );
      }
      if (birthdays) return contactAction(birthdays === 1 ? 'Add birthday' : 'Add birthdays');
      return contactAction('Link contact');
    }
  }
  // Never present an unfamiliar or incomplete action as a profession change.
  return { label: 'Review suggestion', supported: false };
}

// Cover authentication and response parsing too, even if a transport ignores abort.
export async function readProposalList<T>(
  read: (signal: AbortSignal) => Promise<unknown>,
  parent: AbortSignal,
  timeoutMs = 20000,
): Promise<T[]> {
  const request = new AbortController();
  const cancel = () => request.abort();
  if (parent.aborted) throw new Error('Cancelled');
  parent.addEventListener('abort', cancel);
  const timer = setTimeout(cancel, timeoutMs);
  try {
    const cancelled = new Promise<never>((_, reject) => {
      request.signal.addEventListener('abort', () => reject(new Error('Read interrupted')));
    });
    const data = (await Promise.race([read(request.signal), cancelled])) as { proposals?: T[] };
    if (!Array.isArray(data?.proposals)) throw new Error('Missing proposals');
    return data.proposals;
  } finally {
    clearTimeout(timer);
    parent.removeEventListener('abort', cancel);
  }
}
