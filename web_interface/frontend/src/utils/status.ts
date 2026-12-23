import type { RunStatus } from '../types'

/**
 * Human-readable status label.
 */
export function statusLabel(status: string): string {
  switch (status) {
    case 'complete':
      return 'Complete'
    case 'running':
      return 'Running'
    case 'queued':
      return 'Queued'
    case 'failed':
      return 'Failed'
    case 'cancelled':
      return 'Cancelled'
    default:
      return 'Pending'
  }
}

/**
 * Tailwind color class for status text.
 * Returns classes like "text-green-600", NOT hex values.
 */
export function statusLabelColor(status: string): string {
  switch (status) {
    case 'complete':
      return 'text-green-600'
    case 'running':
      return 'text-blue-600'
    case 'queued':
      return 'text-gray-600'
    case 'failed':
      return 'text-red-600'
    case 'cancelled':
      return 'text-orange-600'
    default:
      return 'text-gray-600'
  }
}

export const CHECKING_DOCUMENT_NOTE = 'Your CV is written. We are now checking it against the original and correcting what we find, which usually takes a few minutes.'

/** Every step is done but the run is not: the server is checking the finished
 *  document and correcting it, so it is not ready to download yet. */
export const isCheckingDocument = ({ status, steps }: Pick<RunStatus, 'status' | 'steps'>): boolean =>
  status === 'running' && steps.length > 0 && steps.every((s) => s.status === 'complete')
