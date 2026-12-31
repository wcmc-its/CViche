export interface StepSummary {
  step_number: number
  stage_id?: string
  step_name: string
  status: string
  duration_seconds?: number
  cost: number | null
  output_files?: string
}

/** The `runs.status` vocabulary, mirroring the backend's `app.models.RunState`
 *  (#298). Named RunState, not RunStatus, for the same reason the backend
 *  does: `RunStatus` already names the run-status response below. */
export type RunState =
  | 'created'
  | 'queued'
  | 'running'
  | 'paused'
  | 'complete'
  | 'failed'
  | 'cancelled'

export interface RunStatus {
  run_id: string
  filename: string
  status: RunState
  /** When the run was created (ISO, from GET /run/{id}/status). */
  started_at?: string
  total_cost: number | null
  total_tokens: number
  input_tokens: number
  output_tokens: number
  total_duration_seconds?: number
  /** Input-scaled wall-clock estimate (s) from upload; stall watchdog scales its
   *  "taking longer than expected" threshold off this. Absent on older runs. */
  estimated_duration_seconds?: number | null
  error_message?: string
  /** CV owner inferred by stage 4; null until inferred. */
  cv_owner_name?: string | null
  /** Who ran it. Admin only. */
  run_by?: RunBy | null
  /** A PDF's scanned pages, whose text is missing from the output (#1282). */
  scanned_pages?: number[]
  /** The images the run executed on, oldest first (#1239); two or more when a
   *  resume or retry crossed a deploy. Admin and staff only; empty otherwise. */
  image_tags?: string[]
  steps: StepSummary[]
}

/** Who ran a run; only sent by GET /api/runs?scope=all (admin or staff). */
export interface RunBy {
  id: number
  display_name: string
  cwid: string | null
  email: string | null
  department: string | null
}

/** One reviewer's submission on a run (scope=all only). */
export interface FeedbackReviewer {
  display_name: string
  role: string
  submitted_at: string | null
}

/** Feedback left on a run by ANY reviewer, including others on your own run. */
export interface RunFeedbackSummary {
  count: number
  given_by_me: boolean
  last_at: string | null
  /** Admin scope=all only, newest first; null under scope=mine. */
  reviewers: FeedbackReviewer[] | null
}

/** One reviewer's corrected copy of a run. uploader and role are null when the
 *  uploader is unknown (a copy stored before copies were kept per uploader). */
export interface CorrectedCopySummary {
  uploader: string | null
  /** 'owner' for the run's submitter, else the uploader's role ('staff' or 'admin'). */
  role: string | null
  uploaded_at: string
}

/** Whether a corrected copy can be downloaded: 'scanning' until the malware scan
 *  passes it; 'threats_found' and 'unscannable' are never served. */
export type CorrectedCopyDownload = 'ready' | 'scanning' | 'threats_found' | 'unscannable'

/** GET /run/:id/feedback/corrected-copies: one copy on the run page. */
export interface CorrectedCopyDetail extends CorrectedCopySummary {
  id: number
  /** Text edits the diff found. */
  changes: number
  /** The reviewer's own Word comments in the copy; CViche's are not counted. */
  comments: number
  /** The viewer's own copy, which their next upload replaces. */
  mine: boolean
  download: CorrectedCopyDownload
}

export interface RunSummary {
  run_id: string
  filename: string
  status: string
  started_at: string
  completed_at: string | null
  total_cost: number | null
  total_duration_seconds: number | null
  /** CV owner inferred by stage 4; null until stage 4 completes or if none was inferred. */
  cv_owner_name?: string | null
  /** "own_cv" (faculty uploaded their own CV) or "authorized_admin". */
  submission_type?: string | null
  /** Populated only with scope=all; null for runs without a user. */
  run_by?: RunBy | null
  /** Advisory 0-100 quality score. Admin scope=all only; null when unscored. */
  quality_score?: number | null
  /** GREEN / YELLOW / RED. Admin scope=all only. */
  quality_band?: QualityBand | null
  /** The hard-fail cap that lowered the score, else null. Admin scope=all only. */
  quality_cap?: number | null
  feedback: RunFeedbackSummary
  /** The batch upload this run belongs to; null for a single upload. */
  batch_id?: string | null
  /** Every reviewer's corrected copy of the run, newest first. */
  corrected_copies?: CorrectedCopySummary[]
}

export type QualityBand = 'GREEN' | 'YELLOW' | 'RED'
/** Whether the doctor checked a scored run, and why not (#1593). */
export type DoctorStatus = 'ran' | 'failed' | 'skipped' | 'not_checked'
export type DoctorSeverity = 'ERROR' | 'WARN' | 'INFO'

/** Plain wording for a score row; every field is null for a row named by an
 *  older scorer build. */
export interface ScoreRowWording {
  /** The scorer's technical name. */
  name: string
  label: string | null
  /** What the row checks. */
  checks: string | null
  /** How the row loses points, or the cap it applies. */
  scoring: string | null
  /** What to do when it loses points. */
  if_lost: string | null
}

export interface QualityDimension extends ScoreRowWording {
  weight: number
  points: number
  can_cap: boolean
}

/** A weight-0 score row whose cap fired. */
export interface QualityGate extends ScoreRowWording {
  cap: number
  /** The doctor lint that reports the same condition. */
  lint: string
}

/** One instance of a lint: where in the CV it is and what it quotes. */
export interface DoctorFindingInstance {
  severity: DoctorSeverity
  /** CV section name; null when the finding names no taxonomy code. */
  section: string | null
  /** The doctor's own message, its entry/code prefix and issue refs removed. */
  detail: string
  /** Text the doctor quotes from the CV or output; ends in "…" where the doctor cut it. */
  quotes: string[]
  /** The doctor's own locators ("row 3: ...", "entry 16"), not CV text. */
  notes: string[]
}

export interface DoctorFindingGroup {
  lint: string
  /** Most severe of the lint's instances. */
  severity: DoctorSeverity
  /** Plain-English explanation of the lint. */
  message: string
  /** Plain title; null for a lint with no wording yet. */
  title: string | null
  what_to_do: string | null
  /** Instances of this lint in the run. */
  count: number
  /** Share of runs the lint fires on (0-1); null when unmeasured. */
  prevalence: number | null
  /** This lint is the gate behind the run's applied cap. */
  caps_score: boolean
  /** Worst first, capped by the server, so `count` can exceed its length. */
  instances: DoctorFindingInstance[]
}

export type FixConfidence = 'high' | 'medium' | 'unmeasured'
export type FixEffort = 'quick' | 'minutes' | 'longer'

/** One finding as the Fix list words it (#1589): no lint key, stage, entry
 *  index or issue number. */
export interface FixListProblem {
  severity: DoctorSeverity
  title: string
  what_to_do: string
  /** From the lint's hand-checked precision. */
  confidence: FixConfidence
  effort: FixEffort
}

/** Every finding about one entry, or one finding that names no entry. */
export interface FixListItem {
  /** Worst first. */
  problems: FixListProblem[]
  /** The text at stake, as the doctor quotes it. */
  quotes: string[]
}

/** One document location, in the document's section order. */
export interface FixListGroup {
  /** Null when the findings name no section. */
  section: string | null
  items: FixListItem[]
}

export interface RunDoctorReport {
  /** Distinct lints per severity (not instances). */
  counts: { error: number; warn: number; info: number }
  /** One row per lint, rarest first. */
  findings: DoctorFindingGroup[]
  /** Lints skipped or unreadable because an input artifact was absent. */
  not_run: number
  /** The CV runner's view, grouped by document location (#1589). */
  fix_list: FixListGroup[]
  /** ERROR/WARN findings left to Diagnostics: below the precision bar, or no plain wording yet. */
  fix_list_held_back: number
  /** What the doctor cannot see, shown on every run. */
  not_checked: string[]
}

/** GET /api/run/:id/fix-list: the Fix list alone, for the run's owner (#1589).
 *  No lint key, score or Diagnostics finding; null when no report was stored. */
export type RunFixList = Pick<RunDoctorReport, 'fix_list' | 'not_checked'>

/** One problem the model review found and the automatic repair took up. */
export interface RepairedFinding {
  title: string
  /** Null for protected data, like the quotes. */
  why: string | null
  fixed: boolean
  /** Why it is still open; null when fixed. */
  reason: string | null
  source_quote: string | null
  output_quote: string | null
  /** Each applied correction, in plain words. */
  changes: string[]
}

/** What the automatic repair did to the document (admin or staff only). */
export interface RunRepairReport {
  status: 'applied' | 'unchanged' | 'failed'
  found: number
  fixed: number
  /** Empty when the change list was not stored. */
  findings: RepairedFinding[]
  /** Lines of the first document the corrected one lacks. */
  lines_lost: string[]
}

/** GET /api/run/:id/run-quality (admin). Score fields are null together when no
 *  score is cached; `doctor` is null when no report was stored. */
export interface RunQualityReport {
  run_id: string
  score: number | null
  band: QualityBand | null
  /** "Ship" / "Needs human cleanup" / "Don't deliver". */
  band_meaning: string | null
  provisional: boolean
  cap: number | null
  cap_reason: string | null
  cap_lint: string | null
  /** Weighted total before the cap. */
  earned: number | null
  total_weight: number | null
  data_complete: boolean | null
  /** Null for a score cached before the status was recorded. */
  doctor_status: DoctorStatus | null
  /** Weighted dimensions in the scorer's order. */
  dimensions: QualityDimension[]
  /** Weight-0 rows whose cap fired. */
  gates_fired: QualityGate[]
  doctor: RunDoctorReport | null
  /** Null when no automatic repair ran. */
  repair: RunRepairReport | null
}

/** GET /api/run/:id/review-note. Never carries the score. */
export interface RunReviewNote {
  needs_cleanup: boolean
  /** False until the score is stored; needs_cleanup is not final before then. */
  scored: boolean
}

export type RunListScope = 'mine' | 'all'

/** Query params for GET /api/runs and /api/runs/filter-options. The filters are
 *  honoured only with scope 'all' (admin or staff); `run_by` is a user id or 'self'. */
export type RunFeedbackFilter = 'given' | 'needed'

/** Whether the uploaded CV was written in the WCM CV template; 'unknown' = not classified. */
export type RunInputFormatFilter = 'wcm' | 'other' | 'unknown'

/** Status pills: 'running' = queued or running; 'failed' = failed runs; 'corrected' = runs with a
 *  reviewer's corrected copy; 'red' = score band RED (scope 'all' only: 403 under scope 'mine'). */
export type RunStatusFilter = 'running' | 'failed' | 'red' | 'corrected'

export interface RunListParams {
  scope?: RunListScope
  /** 'given' = any reviewer left feedback; 'needed' = complete run with none. Both scopes. */
  feedback?: RunFeedbackFilter
  input_format?: RunInputFormatFilter
  /** A user id, 'self' (the faculty member uploaded it) or 'on_behalf' (an authorized admin did). */
  run_by?: number | 'self' | 'on_behalf'
  /** Both scopes; 'red' is admin only. */
  status?: RunStatusFilter
  faculty?: string
  department?: string
}

export interface FilterCount {
  value: string
  count: number
}

/** A faculty option; the API sends these newest run first. */
export interface FacultyOption extends FilterCount {
  last_run_at: string | null
}

export interface RunByOption extends RunBy {
  count: number
}

/** Runs behind each status pill; applies every filter except status. */
export interface StatusFilterCounts {
  all: number
  running: number
  awaiting_feedback: number
  failed: number
  red: number
  corrected: number
}

export interface RunFilterOptions {
  departments: FilterCount[]
  faculty: FacultyOption[]
  run_by: RunByOption[]
  /** Runs where the faculty member uploaded their own CV (run_by = 'self'). */
  self_count: number
  /** Runs an authorized admin submitted on the faculty member's behalf (run_by = 'on_behalf'). */
  on_behalf_count: number
  status: StatusFilterCounts
  /** Runs per feedback filter value; applies every filter except feedback. */
  feedback: { given: number; needed: number }
  /** Runs per input-format filter value; applies every filter except input format. */
  input_format: { wcm: number; other: number; unknown: number }
}

export interface FeedbackStatus {
  run_id: string
  has_feedback: boolean
}

export interface PaginatedRuns {
  runs: RunSummary[]
  total: number
  has_more: boolean
}
