/**
 * State icons of mirrors and repositories (Bootstrap Icons classes). A busy state uses the same spinner as a
 * building build (buildIcon in buildUtils.js), so all lists and pages show the same icon.
 */

export function mirrorIcon(state) {
  switch (state) {
    case 'ready':      return 'bi-check-lg text-success';
    case 'updating':   return 'build-spinner text-primary';
    case 'publishing': return 'bi-upload text-primary';
    case 'created':    return 'bi-clock text-muted';
    case 'init_error':
    case 'error':      return 'bi-exclamation-triangle text-danger';
    default:           return 'bi-three-dots text-muted';
  }
}

export function repoIcon(state) {
  switch (state) {
    case 'ready': return 'bi-check-lg text-success';
    case 'busy':  return 'build-spinner text-primary';
    case 'error': return 'bi-x-lg text-danger';
    default:      return 'bi-three-dots text-muted';
  }
}
