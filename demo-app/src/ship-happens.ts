/**
 * Ship Happens SDK — Phase 0 (minimal)
 *
 * Captures uncaught JS errors and unhandled promise rejections.
 * Transmits a FailureEnvelope to the backend via navigator.sendBeacon.
 *
 * Phase 1 will add: DOM snapshots, ring buffer, full network log,
 * PII scrubbing, and the ShipHappens.capture() manual trigger API.
 */

const ENDPOINT =
  (import.meta.env.VITE_SHIP_HAPPENS_ENDPOINT as string | undefined) ??
  'http://localhost:8000';

// Stable session ID across page loads within the same tab session.
let sessionId = sessionStorage.getItem('sh_session_id');
if (!sessionId) {
  sessionId = crypto.randomUUID();
  sessionStorage.setItem('sh_session_id', sessionId);
}

// Lightweight interaction recorder — captures clicks with data-testid selectors.
// Phase 1 will extend this to the full interaction sequence with timing.
const interactionSequence: Array<Record<string, unknown>> = [];

document.addEventListener(
  'click',
  (event) => {
    const target = event.target as HTMLElement;
    if (!target) return;
    const testId = target.closest('[data-testid]')?.getAttribute('data-testid');
    interactionSequence.push({
      type: 'click',
      selector: testId ? `[data-testid="${testId}"]` : target.tagName.toLowerCase(),
      timestamp: new Date().toISOString(),
    });
  },
  true,
);

function buildEnvelope(message: string, stack: string) {
  return {
    id: crypto.randomUUID(),
    sessionId,
    timestamp: new Date().toISOString(),
    appVersion: (import.meta.env.VITE_APP_VERSION as string | undefined) ?? '0.1.0',
    deploymentHash: (import.meta.env.VITE_DEPLOYMENT_HASH as string | undefined) ?? 'dev',
    browser: navigator.userAgent,
    viewport: { width: window.innerWidth, height: window.innerHeight },
    url: window.location.href,
    error: {
      message,
      stackTrace: stack,
      sourceMapsRef: null,
    },
    interactionSequence: [...interactionSequence],
    networkLog: [],
    consoleLog: [],
    domSnapshot: { initial: '', atFailure: '' },
  };
}

function transmit(envelope: object) {
  try {
    const blob = new Blob([JSON.stringify(envelope)], { type: 'application/json' });
    navigator.sendBeacon(`${ENDPOINT}/ingest`, blob);
  } catch {
    // sendBeacon failed — silently swallow; never break the app
  }
}

window.addEventListener('error', (event) => {
  if (!event.error) return;
  transmit(buildEnvelope(event.message, event.error.stack ?? ''));
});

window.addEventListener('unhandledrejection', (event) => {
  const err = event.reason as { message?: string; stack?: string } | null;
  transmit(buildEnvelope(err?.message ?? String(event.reason), err?.stack ?? ''));
});

export {};
