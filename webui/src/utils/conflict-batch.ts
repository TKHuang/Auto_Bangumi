import type {
  HeldMember,
  ResolveRequest,
  SwitchBlock,
  VersionApiError,
  VersionConflict,
} from '#/episode-version';

/**
 * What the owner picked for one held conflict, before anything is sent.
 * `keep_current`, `keep_both` and `recheck` answer every held release of the
 * conflict; `use_this` and `assign_episode` name the one release they move.
 */
export type ConflictDecision =
  | { kind: 'keep_current' }
  | { kind: 'keep_both' }
  | { kind: 'recheck' }
  | { kind: 'reparse' }
  | { kind: 'dismiss' }
  | { kind: 'use_this'; memberId: number }
  | { kind: 'assign_episode'; memberId: number; episodeKey: string };

export type ConflictDecisionKind = ConflictDecision['kind'];

export type ConflictRun =
  | { phase: 'queued' }
  | { phase: 'running' }
  | { phase: 'done'; reply: string }
  | { phase: 'failed'; error: VersionApiError };

export const DECISION_ORDER: readonly ConflictDecisionKind[] = [
  'keep_current',
  'use_this',
  'keep_both',
  'reparse',
  'assign_episode',
  'dismiss',
  'recheck',
];

export function conflictKey(conflict: VersionConflict) {
  return `${conflict.slot_id}-${conflict.reason}`;
}

export function decisionRemovesFiles(decision: ConflictDecision) {
  return decision.kind === 'keep_current' || decision.kind === 'use_this';
}

export function sameDecision(a: ConflictDecision, b: ConflictDecision) {
  switch (a.kind) {
    case 'use_this':
      return b.kind === 'use_this' && a.memberId === b.memberId;
    case 'assign_episode':
      return (
        b.kind === 'assign_episode' &&
        a.memberId === b.memberId &&
        a.episodeKey === b.episodeKey
      );
    default:
      return a.kind === b.kind;
  }
}

/** Whether the API allows this answer for each of these held releases. */
export function allows(
  conflict: VersionConflict,
  kind: ConflictDecisionKind,
  held: readonly HeldMember[] = conflict.held
) {
  return (
    conflict.actions.includes(kind) &&
    held.every((member) => !member.blocked_actions[kind])
  );
}

/** What stops answers to the conflict, each reason once. */
export function conflictBlocks(conflict: VersionConflict): SwitchBlock[] {
  return [
    ...new Set(conflict.held.flatMap((m) => Object.values(m.blocked_actions))),
  ];
}

/** Whether the API offered this choice for the conflict and its release is held. */
export function isOffered(
  conflict: VersionConflict,
  decision: ConflictDecision
) {
  if (decision.kind === 'use_this' || decision.kind === 'assign_episode') {
    const picked = conflict.held.filter(
      (m) => m.member_id === decision.memberId
    );
    return picked.length > 0 && allows(conflict, decision.kind, picked);
  }
  return allows(conflict, decision.kind);
}

/** The resolve calls a decision makes, in order, all for `conflict.slot_id`. */
export function requestsFor(
  conflict: VersionConflict,
  decision: ConflictDecision
): ResolveRequest[] {
  switch (decision.kind) {
    case 'keep_current':
    case 'keep_both':
    case 'recheck':
      return conflict.held.map((member) => ({
        action: decision.kind,
        member_id: member.member_id,
      }));
    case 'use_this':
      return [{ action: 'use_this', member_id: decision.memberId }];
    case 'assign_episode':
      return [
        {
          action: 'assign_episode',
          member_id: decision.memberId,
          episode_key: decision.episodeKey,
        },
      ];
    case 'reparse':
    case 'dismiss':
      return [{ action: decision.kind }];
    default: {
      const _exhaustive: never = decision;
      return _exhaustive;
    }
  }
}

/**
 * Run `work` for every item, `concurrency` lanes at a time, never two items
 * of one slot at once: the items of a slot run one after another, in order.
 */
export async function runBySlot<T>(params: {
  items: readonly T[];
  slotOf: (item: T) => number;
  concurrency: number;
  work: (item: T) => Promise<void>;
}) {
  const lanes = new Map<number, T[]>();
  for (const item of params.items) {
    const slot = params.slotOf(item);
    lanes.set(slot, [...(lanes.get(slot) ?? []), item]);
  }
  const queue = [...lanes.values()];
  async function drain() {
    for (let lane = queue.shift(); lane; lane = queue.shift()) {
      for (const item of lane) await params.work(item);
    }
  }
  const workers = Math.max(1, Math.min(params.concurrency, queue.length));
  await Promise.all(Array.from({ length: workers }, drain));
}
