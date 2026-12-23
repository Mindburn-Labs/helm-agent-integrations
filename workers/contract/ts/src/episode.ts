// The helm.episode.v1 payload: parsing, validation and the prompts derived from it.

import {
  EPISODE_MEDIA_TYPE,
  GET_TOOL,
  REPORT_TOOL,
  REQUEST_CAPABILITY_TOOL,
  REQUEST_INPUT_TOOL,
  REVIEW_TOOL,
  type ErrorCode,
  type ModelApi,
} from "./constants.js";
import { schemaIssues } from "./schemas.js";

export class EpisodeError extends Error {
  readonly issues: string[];
  constructor(
    readonly code: ErrorCode,
    message: string,
    issues: string[] = [],
  ) {
    super(message);
    this.name = "EpisodeError";
    this.issues = issues;
  }
}

export interface Seat {
  id: string;
  key: string;
  principalId: string;
  instructions: string;
  role: string;
  team: string;
}

export interface Episode {
  episodeId: string;
  workItemId: string;
  evaluation?: { work_item_id: string; episode_id: string; report_attempt_id: string } | null;
  continuation: number;
  organizationId: string;
  organizationVersionId: string;
  seat: Seat;
  goal: string;
  context: Record<string, unknown>;
  acceptance: Record<string, unknown>;
  tools: { mcpUrl: string; allowed: string[] };
  model: { baseUrl: string; api: ModelApi; model: string; maxOutputTokens: number };
  budget: Record<string, unknown>;
  deadline: Date;
  credentialsEnv: string;
}

const RFC3339 = /^\d{4}-\d{2}-\d{2}[Tt]\d{2}:\d{2}:\d{2}(\.\d+)?([Zz]|[+-]\d{2}:\d{2})$/;

/** Parse an RFC 3339 instant that carries a UTC offset (throws RangeError when malformed). */
export function parseRfc3339(value: string): Date {
  const text = value.trim();
  const parsed = RFC3339.test(text) ? new Date(text) : new Date(Number.NaN);
  if (Number.isNaN(parsed.getTime())) {
    throw new RangeError(`not an RFC 3339 date-time with a UTC offset: ${JSON.stringify(value)}`);
  }
  return parsed;
}

type Json = Record<string, any>; // eslint-disable-line @typescript-eslint/no-explicit-any

/** Validate `value` against helm.episode.v1 and return the typed episode. Throws EpisodeError. */
export function parseEpisode(value: unknown): Episode {
  const issues = schemaIssues("episode.v1", value);
  if (issues.length > 0) {
    throw new EpisodeError("INVALID_EPISODE", "episode does not match helm.episode.v1", issues);
  }
  const raw = value as Json;
  let deadline: Date;
  try {
    deadline = parseRfc3339(raw.deadline);
    if (raw.context?.helm_clock) parseRfc3339(raw.context.helm_clock.now);
  } catch (error) {
    throw new EpisodeError("INVALID_EPISODE", "an episode time is not an RFC 3339 instant", [
      (error as Error).message,
    ]);
  }
  return {
    episodeId: raw.episode_id,
    workItemId: raw.work_item_id,
    continuation: raw.continuation ?? 0,
    evaluation: raw.evaluation ?? null,
    organizationId: raw.organization?.id ?? "",
    organizationVersionId: raw.organization?.version_id ?? "",
    seat: {
      id: raw.seat.id,
      key: raw.seat.key,
      principalId: raw.seat.principal_id,
      instructions: raw.seat.instructions,
      role: raw.seat.role ?? "",
      team: raw.seat.team ?? "",
    },
    goal: raw.goal,
    context: raw.context ?? {},
    acceptance: raw.acceptance ?? {},
    tools: { mcpUrl: raw.tools.mcp_url, allowed: [...raw.tools.allowed] },
    model: {
      baseUrl: String(raw.model.base_url).replace(/\/+$/, ""),
      api: raw.model.api,
      model: raw.model.model,
      maxOutputTokens: raw.model.max_output_tokens,
    },
    budget: raw.budget ?? {},
    deadline,
    credentialsEnv: raw.credentials.env,
  };
}

/** The episode data part of a wire-format A2A message (`{parts: [...]}`), or undefined. */
export function findEpisodePart(parts: readonly Json[]): unknown {
  for (const part of parts) {
    if (part.mediaType === EPISODE_MEDIA_TYPE && "data" in part) return part.data;
  }
  return undefined;
}

/** Extract and parse the episode from a wire-format A2A message. */
export function episodeFromMessage(message: { parts?: readonly Json[] }): Episode {
  const raw = findEpisodePart(message.parts ?? []);
  if (raw === undefined) {
    throw new EpisodeError("INVALID_EPISODE", `message has no ${EPISODE_MEDIA_TYPE} data part`);
  }
  return parseEpisode(raw);
}

/** Throw EpisodeError(UNSUPPORTED_MODEL_API) unless the adapter can speak episode.model.api. */
export function requireSupportedApi(episode: Episode, supported: readonly string[]): void {
  if (!supported.includes(episode.model.api)) {
    throw new EpisodeError(
      "UNSUPPORTED_MODEL_API",
      `this worker supports ${supported.join(", ")}; the episode asks for ${episode.model.api}`,
    );
  }
}

/**
 * The target of each tool whose target the episode fixes, so the model never chooses it.
 *
 * The episode's own work for helm_work_get, helm_work_report and helm_work_request_input, its
 * organization for helm_org_request_capability, and, in an evaluation episode, the original
 * work it judges for helm_work_review. Every other target (a delegation, a team, a manager's
 * review of a delegated child) stays the model's choice.
 */
export function boundTargets(episode: Episode): Record<string, string> {
  const own = `work:${episode.workItemId}`;
  const targets: Record<string, string> = { [GET_TOOL]: own, [REPORT_TOOL]: own, [REQUEST_INPUT_TOOL]: own };
  if (episode.organizationId) targets[REQUEST_CAPABILITY_TOOL] = `org:${episode.organizationId}`;
  if (episode.evaluation != null) targets[REVIEW_TOOL] = `work:${episode.evaluation.work_item_id}`;
  return targets;
}

// Python's json.dumps(sort_keys=True, separators=(",", ":")), so both languages render alike.
function canonicalJson(value: unknown): string {
  if (Array.isArray(value)) return `[${value.map(canonicalJson).join(",")}]`;
  if (value !== null && typeof value === "object") {
    const entries = Object.entries(value as Json)
      .sort(([a], [b]) => (a < b ? -1 : a > b ? 1 : 0))
      .map(([key, item]) => `${JSON.stringify(key)}:${canonicalJson(item)}`);
    return `{${entries.join(",")}}`;
  }
  return JSON.stringify(value);
}

function utcSeconds(date: Date): string {
  return date.toISOString().replace(/\.\d+Z$/, "Z");
}

/** An instant as a clock in `zone` shows it. Throws RangeError when the zone is no real one. */
function inZone(instant: Date, zone: string): { day: string; time: string } {
  const format = new Intl.DateTimeFormat("en-GB", {
    timeZone: zone, hourCycle: "h23", weekday: "long", year: "numeric", month: "2-digit", day: "2-digit",
    hour: "2-digit", minute: "2-digit", second: "2-digit", timeZoneName: "longOffset",
  });
  const p = Object.fromEntries(format.formatToParts(instant).map(({ type, value }) => [type, value]));
  const offset = p.timeZoneName.slice(3) || "+00:00";
  return { day: p.weekday, time: `${p.year}-${p.month}-${p.day}T${p.hour}:${p.minute}:${p.second}${offset}` };
}

function clockRule(clock: { now: string; time_zone?: string }): string {
  const instant = parseRfc3339(clock.now);
  let zone = clock.time_zone;
  let shown = inZone(instant, "UTC");
  try {
    // A name from outside is shown only when it is a real one, so no sentence comes in with it.
    if (zone) shown = inZone(instant, zone);
  } catch {
    zone = undefined;
  }
  return (
    `- This session starts on ${shown.day}, ${shown.time}` +
    (zone ? `, in the time zone ${zone}. ` : ". ") +
    "Take the day and the time from this line and from the times that HELM gives you, never from " +
    "your own belief. " +
    (zone
      ? 'A word such as "today" means the day in that time zone, unless the person names another place.'
      : "The time zone of the organization is not known here. Look for it in what you know about " +
        "the organization before you name a day or an hour.")
  );
}

/** The system prompt and first user message every adapter gives its model. */
export function buildPrompts(episode: Episode): { system: string; user: string } {
  let who = `seat "${episode.seat.key}"`;
  if (episode.seat.role) {
    who += ` (${episode.seat.role}`;
    who += episode.seat.team ? `, team ${episode.seat.team})` : ")";
  }
  const system = [
    `You are the agent for ${who} in a HELM organization.`,
    "",
    episode.seat.instructions.trim(),
    "",
    "Runtime bindings supplied by HELM:",
    `- Work target: work:${episode.workItemId}`,
    `- Episode ID: ${episode.episodeId}`,
    `- Seat ID: ${episode.seat.id}`,
    `- Organization ID: ${episode.organizationId}`,
    `- Organization version ID: ${episode.organizationVersionId}`,
    "",
    "Rules:",
    "- You act only through the tools provided. They are the only way to read or change anything.",
    "- Use the work target above for helm_work_get, helm_work_report and helm_work_request_input. " +
      "Never substitute a seat key or display name for an ID. Use actual IDs returned by HELM for other targets; " +
      "knowing an ID does not grant permission.",
    "- If helm_work_get is available, read your bound work before acting. Its context, outcome, children " +
      "and attempt results describe the current work. " +
      (episode.evaluation != null
        ? "The evaluation evidence contains the original work to judge."
        : "Report your own contribution for review; a report does not itself accept the business outcome. If your bound work names an agent evaluator, submit your draft with helm_work_report first; HELM dispatches that evaluator after your report. Do not wait for the reviewer or ask to assign it before submitting your own contribution."),
    '- Every tool call is a proposal to the HELM gateway. When a tool returns status "escalated", ' +
      "a human must decide first: stop, and do not retry, work around it, or call other tools.",
    episode.evaluation != null
      ? "- This is an independent evaluation. Read your bound work with helm_work_get; its evaluation " +
        "contains the original work, child states, authenticated attempts and applied report. Judge that evidence against its criteria. " +
        `Call helm_work_review on work:${episode.evaluation.work_item_id} with accept or reject and ` +
        "a specific reason. Stop after the applied review. Do not report your own work or execute the producer's task."
      : "- When your work is finished, or you cannot continue, call helm_work_report exactly once " +
        "with status done, blocked or failed and a short summary. The episode is not complete until you do.",
    ...(episode.context.helm_clock ? [clockRule(episode.context.helm_clock as { now: string; time_zone?: string })] : []),
    `- Finish before ${utcSeconds(episode.deadline)}.`,
  ]
    .join("\n")
    .trim();

  const user = ["Goal:", episode.goal.trim()];
  const brief = String(episode.context.brief ?? "").trim();
  if (brief) user.push("", "Brief:", brief);
  const criteria = String(episode.acceptance.criteria ?? "").trim();
  if (criteria) user.push("", "Acceptance criteria:", criteria);
  const required = (episode.acceptance.required_effects as string[] | undefined) ?? [];
  if (required.length > 0) user.push("", `Required effects: ${required.join(", ")}`);
  for (const [key, title] of [
    ["prior_episodes", "Earlier episodes"],
    ["attempt_results", "Results of earlier attempts"],
    ["children", "Delegated work"],
    ["helm_input_answers", "Authenticated human answers"],
    ["helm_review_children", "Children awaiting your review (work IDs)"],
  ] as const) {
    const items = (episode.context[key] as unknown[] | undefined) ?? [];
    if (items.length > 0) user.push("", `${title}:`, canonicalJson(items));
  }
  return { system, user: user.join("\n") };
}
